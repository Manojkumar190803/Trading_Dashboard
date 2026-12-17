# Trading Dashboard Guide

This guide covers the React dashboard pages, their data sources, and how
dashboard instrument settings reach the Python strategy processes. The
dashboard is for monitoring and configuration; it is not an order-entry
terminal.

For container setup and operations, see [DOCKER.md](DOCKER.md). Strategy
behavior is specified separately in [`docs/`](docs/).

## Application and Data Flow

The React/Vite frontend listens on port `3000` inside the container and is
published on host port `3005` by default (`DASHBOARD_HOST_PORT` overrides it),
so open <http://localhost:3005>. All three ports (`3005`, `4000`, `5003`) are
published on `127.0.0.1` only; see [DOCKER.md](DOCKER.md) for
`DASHBOARD_BIND_ADDRESS` and `DASHBOARD_API_TOKEN`. It calls the Flask API
(port `5003`) for database-backed instrument and analytics data. Express
(port `4000`) serves selected files, reset operations, and the dashboard
snapshot stream. SQLite is the primary store for instruments and trading data;
the account snapshot comes directly from Angel One (SmartAPI). An optional,
isolated PostgreSQL service stores periodic backups, not live application data.

```text
Angel One -> dashboard_exporter -> logs/dashboard_data.json
                                      |                  |
                                      v                  v
                               Express SSE         Positions /
                               -> Dashboard         Orderbook

React Instruments -> Flask API -> SQLite -> strategy_daemon -> strategy runners
            |
            v
          backup worker -> PostgreSQL snapshots
```

The browser never receives the Angel One credentials or connects directly to the
broker websocket. The dashboard snapshot stream is independent of the Python
strategy runner's market-data and order-execution connection.

## Pages

### Home (`/` or `/dashboard`)

Shows account summary information such as Net MTM, Available Margin, active
trades, broker identity, and strategy/status cards. The page receives account
snapshots over Express `/dashboard-stream` (SSE) and has a 120-second local
snapshot fetch as a fallback.

The **Engine** badge reports whether the page has a usable account snapshot:
`Ready` when today's snapshot loaded, `Connecting` while loading, and
`Unavailable` when the snapshot is missing, unreadable, or not from today (see
[Data Freshness](#data-freshness)). The footer states the reason, for example
`Account data is from 09/12/2026, not today`, and **Last update** is the time
inside the snapshot, not the time the page was opened.

**Net MTM** is the open (unrealised) P&L of positions that still have a net
quantity. Booked P&L of closed positions is reported separately. Both are
derived from Angel One's position book because its funds endpoint can show
`0.00` while the position book already has booked profit. **Net balance**
is Angel One's `net` funds field, the same figure the broker app shows (exposed
as `net_balance`). Angel One's `availablecash` (net minus `utiliseddebits`) and
the other margin fields (`collateral`, ...) are kept unchanged in
`logs/dashboard_data.json` under `account` for comparison.

The exporter fetches a full account snapshot every 120 seconds while flat,
every 30 seconds with an open position, and after order-fill events. It also
applies active-position LTP websocket ticks to the snapshot. The frontend's
`Ready`/`Active` labels are not a health check of the strategy daemon; use the
instrument status and daemon logs to verify that a strategy process is running.

The page's **Test Activity** section is separate from the broker account
snapshot. It shows virtual open positions, P&L, completed trades, and Test
signals/events from `/api/test-trading`. It covers **today only** (IST); older
virtual trades stay in `logs/test_trading_<id>.json` but are not counted.

### Positions (`/positions`)

Reads positions from `logs/dashboard_data.json`, showing symbols, quantities,
entry/current prices, P&L, and related summary cards. It supports CSV export.
The page subscribes to snapshot updates and rereads the local snapshot every
five seconds as a fallback; its ticking clock is not a broker refresh. It does
not submit or close orders.

Live broker positions and Test virtual positions are displayed in separate
sections. Test positions and P&L come from the virtual trading ledger, not the
Angel One account snapshot.

The displayed counts are based on rows in the current snapshot, not a durable
trade-history query. The open-position count currently includes only positive
quantities.

### Orderbook (`/orderbook`)

Displays broker/account orders from the account snapshot, including order
counts, statuses, and CSV export. It subscribes to snapshot updates and rereads
the local snapshot every five seconds as a fallback. It is read-only: it does
not submit, modify, or cancel broker orders,
and it may show orders for instruments that are not currently active in the
Instruments page. Test virtual orders are shown separately and are not broker
orders.

### Analytics (`/analytics`)

Shows P&L and trade metrics, an equity curve, win/loss distribution, daily
performance charts, a daily P&L calendar, and monthly summary metrics. The
charts can change display style; the calendar supports month selection and
CSV export. **Test Performance** contains only virtual trading summaries and
completed Test trades. The remaining metrics, equity curve, trade distribution,
daily performance, calendar, and monthly summary are grouped under **Live
Performance**. Headline Live Performance metrics describe today's snapshot, not
all-time P&L. Historical calendar data can include SQLite records whose execution
mode is not recorded, so their Live/Test provenance cannot always be confirmed.

**Stored Trade History** is a separately paginated view of SQLite trade records,
including earlier dates. The table does not classify records as Live or Test:
the stored trade model does not reliably record execution mode. Missing exit
prices or P&L appear as `—`, not zero. Daily history warns if the database or
an unreadable archive is unavailable, and errors if neither source can be read.
An absent archive does not trigger a warning when the database is available.

The **PostgreSQL backup** indicator shows the last successful snapshot or
`unavailable or overdue` when status is missing, failed, or too old. A healthy
backup indicator does not establish that broker data or strategy runners are
healthy. Backup setup and recovery are described in [README.md](README.md#postgresql-backup).

| API | Purpose |
| --- | --- |
| `GET /api/analytics/summary` | Summary metrics synthesized from today's account snapshot. An older snapshot returns zeros with `stale: true` and a message. |
| `GET /api/analytics/daily?year=YYYY&month=MM` | Daily P&L and monthly summary for the requested period. |
| `GET /api/db/trades?days=0&limit=25&offset=0` | Paginated stored trade history across dates; `has_more` indicates another page. |
| `POST /api/analytics/daily/reset?year=YYYY&month=MM` | Reset saved daily P&L for the selected period. |
| `GET /api/test-trading` | Today's per-instrument Test virtual positions, orders, trades, alerts, and P&L. |

Daily data can combine `logs/daily_pnl.json`, database records, and current
account snapshots. Archive entries take precedence and SQLite fills missing
dates. Older copies such as `logs/daily_pnl 3.json` are preserved and included
in backups but are not automatically merged into the calendar. The calendar's
trade count is based on completed BUY entries; older records may not have a
reliable count. Some trade rows can
fall back to `logs/analytics_trades.csv`, so not every chart or headline is a
single historical ledger.

Resetting analytics clears saved analytics data for its selected scope. It
does not cancel orders or close positions.

### Instruments (`/instruments`)

This page creates, edits, activates/deactivates, and archives strategy
instruments. It provides symbol search/validation, strategy selection, and
configuration for monitoring times, lot adjustment, maximum initial risk,
daily losing-trade limits, and a per-instrument `LIVE` or `TEST` execution
mode. Existing and new instruments default to `LIVE`.

Instrument records are saved through Flask and stored in SQLite. The
strategy daemon polls the API and starts runners for `ACTIVE` instruments.
The normal endpoints are `GET`/`POST /api/instruments` and
`PUT`/`DELETE /api/instruments/<id>`; `DELETE` archives the record rather than
hard-deleting it.
If the database request fails, the page displays an error and retry control
instead of reporting an empty instrument list.

Dashboard values for 21EMA are passed to that instrument's runner as
process-specific environment overrides. They take precedence over `.env`
defaults without rewriting `.env`. The broker symbol selects the underlying;
`lotSizeAdjustment` is the number of option lots, and order quantity is that
number multiplied by the broker-discovered lot size. Monitoring start/end,
entry cutoff, maximum initial risk, partial-booking values, and daily losing
trade limit are also applied. A dashboard monitoring end may bring the
strategy's default 15:10 square-off earlier, but cannot delay it.

The form and instrument list display the current nearest-expiry index-option
lot size from Angel One's instrument master multiplied by the lot adjustment.
They use the broker symbol, not the instrument's display name. If current
metadata is unavailable or inconsistent, the quantity is shown as unavailable
and the form cannot be saved with a guessed lot size. Existing stored calculated
quantities are not silently changed; saving an instrument edit records the
currently calculated quantity. A running strategy uses the contract metadata
loaded at its own startup, so a later broker-master change is not by itself a
change to that running strategy's order quantity.

The daemon detects changes to active instrument settings and restarts the
corresponding runner. Deactivation stops future strategy management on the
next reconciliation; it does **not** cancel broker orders or close positions.
Check the broker separately.

In `TEST` mode, the runner uses live market data for strategy evaluation but
routes orders to its virtual Test broker. Test orders, positions, P&L, and
alerts are persisted separately in `logs/test_trading_<id>.json`; Test mode
does not submit order mutations to the broker or write into the shared Live
monitoring and alert records.

Partial booking is configured once in **Configure Global Trade Management** on
the Instruments page. Its enable flag, initial RR, lots per booking, and RR
interval apply to all existing and new instruments and strategies, including
HD; instrument-level legacy values do not override the shared policy. Defaults
are enabled, 2R, one lot, and 0.5R intervals. HD continues its trailing-stop
rules after each partial booking.

### Logs (`/logs`)

Shows system/strategy logs, ATM lock information when available, triggered
alerts, and **Active Logs** for three-minute setup/candle activity. Active Logs
are grouped by strategy and CE/PE side, with current and previous setup details
and candle history. `Export 3-Min Logs` downloads the displayed setup/candle
events.

Triggered alerts can be exported. `Clear Messages` clears the current browser
messages/toasts. `Reset` hides existing alert rows using a reset marker; it
does not delete the CSV audit history. Dated files under `logs/` are polled
approximately every two seconds, so an empty page can mean no file has been
created for that date. Test signals and events are displayed in a separate
section sourced from `/api/test-trading`; they are not read from the Live alert
CSV files.

Active Logs reads `monitoring_YYYYMMDD.csv` for Live and
`monitoring_test_<id>_YYYYMMDD.csv` for Test. If files are missing, unreadable,
or the server returns HTML instead of CSV, the page reports unavailable
monitoring data. If every request fails, it retains the last available rows and
labels them accordingly; those rows may be stale. Missing candles can also mean
that the strategy could not fetch market data. Check the runner logs and broker
connection rather than assuming an empty list means no activity.

## Shared UI and Account Mode

The shared sidebar provides navigation, a collapsible layout, a browser-local
clock, and a dark/light theme toggle. Theme and other selected UI preferences
are stored in browser local storage; they are not shared across browsers and
are not the durable instrument database.

The account snapshot always shows your real Angel One account; Angel One has
no separate analyzer/paper mode. The per-instrument `LIVE`/`TEST` selector only
decides whether a strategy runner places real orders or virtual ones. Recreate
`trading_platform` for changed container environment values (such as the
`ANGEL_*` credentials) to take effect; this also restarts its managed
strategies. Verify strategy mode before live trading.

## Data Sources and Refresh

| Data | Source | Used by |
| --- | --- | --- |
| Account, funds, positions, and orders | `dashboard_exporter` writes `logs/dashboard_data.json` from Angel One | Home, Positions, Orderbook, some Analytics endpoints |
| Account snapshot stream | Express watches the JSON file and sends `/dashboard-stream` events | Home page |
| Instrument configuration/status | Flask API backed by SQLite | Instruments page and strategy daemon |
| Global trailing and partial-booking policy | `trailingStopsConfig` in `logs/instruments_config.json` | Strategy daemon and all managed strategy runners |
| Strategy monitoring | `logs/monitoring_YYYYMMDD.csv` and `logs/monitoring_test_<id>_YYYYMMDD.csv` | Logs page |
| Strategy alerts | `logs/trade_alerts_<symbol>_YYYYMMDD.csv` | Logs page |
| Test virtual trading activity | `logs/test_trading_<id>.json`, aggregated by `/api/test-trading` (today only) | Dashboard, Positions, Orderbook, Analytics, and Logs Test sections |
| ATM lock | `logs/atm_lock_<symbol>_YYYYMMDD.json` | Logs page |
| Daily P&L history | `logs/daily_pnl.json` and SQLite | Analytics page |
| Analytics fallback/reset state | `logs/analytics_trades.csv` and `logs/analytics_reset.txt` | Analytics page |
| Backup status | `logs/sqlite_backup_status.json` from the independent backup worker | Analytics page |

The Dashboard page listens to SSE with a 120-second snapshot fallback.
Positions and Orderbook receive snapshot events and reread the local snapshot
every five seconds as a fallback. Analytics and Logs use their own API/file
refresh intervals. These UI refreshes do not guarantee that the underlying
broker data is fresh.

## Data Freshness

Live account snapshots and Test activity are scoped to today; historical
analytics and stored trade history can include earlier dates.

- **Account snapshot.** Home, Positions, Orderbook and Analytics ignore a
  `dashboard_data.json` whose `broker_snapshot_at` (or, in older files,
  `timestamp`) is not today. The page shows the
  Engine as `Unavailable` with the snapshot's date instead of yesterday's
  balance, positions, orders and P&L. This usually means the exporter cannot
  log in to Angel One (missing or wrong `ANGEL_*` values); see
  [DOCKER.md](DOCKER.md#angel-one-setup).
- **Stale broker data.** `broker_snapshot_at` advances only after a complete
  broker refresh; price ticks update `timestamp` but not the confirmation time.
  The exporter also records separate confirmation times and success flags for
  positions, orders, and account data. When a section's last refresh fails, or
  its confirmation is more than 60 seconds old, Home, Positions and Orderbook
  show a red "Broker data is stale" banner identifying the affected sections.
  Cached data is retained, and prices may still move while position, order and
  stop-loss details are outdated. Verify with the broker. Partial snapshots are
  not written to historical P&L or database summaries. A running container does
  not guarantee the broker connection works; check exporter logs for HTTP 403 or
  login errors.
- **Test activity.** `/api/test-trading` returns only orders, trades and
  positions dated today (IST). When a Test ledger starts, any virtual order
  still open, and any virtual position still held, from an earlier day is
  cancelled/dropped, because intraday virtual orders and positions do not
  carry over. Completed trades remain in the ledger file.
- **History.** The Analytics calendar and monthly summary intentionally show
  past days, from `logs/daily_pnl.json` and SQLite. Stored Trade History is a
  separate SQLite query and may contain both Live and Test records.
- **Backup.** The Analytics indicator reads a status file updated by the backup
  worker. It warns on reported failure, unavailable status, or a last success
  older than twice the configured backup interval.

Opening the Angel One app or website does not feed the dashboard. The exporter
logs in itself with the `ANGEL_*` values.

## Run the Frontend Locally

The full application also needs Flask, SQLite, Angel One credentials, and (for
managed live strategies) the Python daemon. PostgreSQL is optional for backups.
Running the frontend alone is useful for UI work but does not start those services.

```sh
cd frontend-react
npm install
npm run dev
```

Useful frontend checks, run from `frontend-react/`:

```sh
npm run type-check
npm run lint
npm run build
```

## Ports and Troubleshooting

| Port | Service |
| --- | --- |
| `3005` (container `3000`) | React/Vite frontend |
| `4000` | Express helper and SSE stream |
| `5003` | Flask API |
| `5432` | Optional backup PostgreSQL, internal to the backup network only; not published on the host |

- If API-backed pages fail, check Flask logs, the SQLite file and mount, and
  the frontend `API_TARGET`. Docker requires the existing database and will not
  silently create a replacement if it is missing.
- If the Engine shows `Unavailable`, check `logs/dashboard_data.json`'s
  `timestamp`, the exporter messages (`docker compose logs trading_platform`),
  and the `ANGEL_*` credentials. A wrong PIN or TOTP secret stops the login and
  the exporter logs the Angel One error.
- If an instrument does not start, confirm its database status is `ACTIVE`
  and inspect `strategy_daemon` and per-instrument strategy logs.
- If Logs is empty or reports unavailable monitoring data, check the dated
  files, strategy logs, candle-history errors, and broker connectivity.
- If backups are unavailable or overdue, inspect
  `docker compose --profile backup logs backup_worker` and check storage space
  and the backup services.
- On macOS, cloud-offloaded (`dataless`) files under `data/` or `logs/` can
  cause I/O errors in Docker. Keep active runtime files locally available;
  investigate any move outside cloud-synced storage during a maintenance window.
- An inactive instrument may still appear in Orderbook or historical Logs;
  those pages are not proof that its runner is active.

## Source Files

| File | Responsibility |
| --- | --- |
| `frontend-react/src/pages/` | Dashboard, Positions, Orderbook, Analytics, Instruments, and Logs pages |
| `frontend-react/src/components/Layout.tsx` | Navigation, theme control, and shared layout |
| `frontend-react/src/hooks/useInstruments.ts` | Instrument API requests and mapping |
| `frontend-react/src/hooks/useData.ts` | Snapshot and analytics data access, including the stale-snapshot check |
| `frontend-react/src/utils/snapshot-freshness.js` | Decides whether a snapshot is from today |
| `frontend-react/vite.config.ts` | Dev server; serves `/logs/*` before Vite's page fallback |
| `frontend-react/server.js` | Express file helpers, resets, and SSE |
| `api_server.py` | Flask API |
| `core/db_models.py` | Database models |
| `export_dashboard_data.py` | Angel One account snapshot exporter (REST, price and order websockets) |
| `core/angel_client.py` | Angel One login, session sharing, REST calls and field mapping |
| `core/angel_instruments.py` | Angel One instrument master (symbol tokens, expiries, lot sizes) |
| `core/dashboard_data.py` | Builds the account snapshot and the daily P&L archive |
| `scripts/backup_sqlite_to_postgres.py` | Creates and restores PostgreSQL backup snapshots |
| `strategy_daemon.py` | Active instrument reconciliation |
| `run_strategy.py` | Strategy runner entry point |
| `docker-compose.yml` | Service and runtime configuration |
