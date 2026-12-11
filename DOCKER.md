# Docker Guide

This guide describes the current Compose configuration in
[`docker-compose.yml`](docker-compose.yml). It replaces older Docker setup,
architecture, quick-reference, persistence, and fix notes.

## Prerequisites

- Docker Engine/Desktop with the `docker compose` command.
- A PostgreSQL instance reachable from Docker. PostgreSQL is **not** a
  service in this Compose stack.
- An Angel One SmartAPI app. Put `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`,
  `ANGEL_PIN` and `ANGEL_TOTP_SECRET` in `.env` (see
  [Angel One Setup](#angel-one-setup)); the platform logs in and renews the
  session by itself. OpenAlgo is no longer used.
- A local `.env` containing the database URL and the credentials/settings
  used by the services. Keep credentials local; do not commit them.

Docker Desktop containers reach host services such as PostgreSQL through
`host.docker.internal`. Angel One is reached over the internet. Placing real
orders requires a static public IP registered in your SmartAPI app (set it in
`ANGEL_PUBLIC_IP`); market data, positions and the dashboard do not.

## Angel One Setup

The platform talks to Angel One's SmartAPI directly. A login needs four values
together, set in `.env`:

| Variable | What it is |
| --- | --- |
| `ANGEL_API_KEY` | API key of your SmartAPI app (smartapi.angelone.in, My Apps). |
| `ANGEL_CLIENT_CODE` | Your Angel One login ID (also shown in the app under Profile). |
| `ANGEL_PIN` | Your 4-digit trading PIN (MPIN). |
| `ANGEL_TOTP_SECRET` | The text key shown under the QR code when you enable TOTP on the SmartAPI portal (Enable TOTP). It is not the 6-digit code, which changes every 30 seconds; the platform generates that code itself. |

Optional: `ANGEL_PUBLIC_IP` (the static public IP registered in your SmartAPI
app), `ANGEL_LOCAL_IP`, `ANGEL_MAC_ADDRESS`, `ANGEL_SESSION_FILE` and
`ANGEL_INSTRUMENT_CACHE_DIR`. After editing `.env`, recreate the container:

```sh
docker compose up -d --force-recreate trading_platform
```

How it works:

- **Session.** The client logs in with the client code, PIN and a freshly
  generated TOTP code, and renews the session before it expires (about daily).
  All processes share one session through the `angel_session` volume so they do
  not log each other out. A failed login is not retried for 60 seconds.
- **Missing credentials.** The exporter keeps running and logs
  `Angel One credentials are missing or still placeholders`; the dashboard shows
  the Engine as `Unavailable`. Strategy runners exit until the values are set,
  and the daemon restarts them every few seconds.
- **Instruments.** Symbol tokens, expiries, lot sizes and strike steps come from
  Angel One's instrument master, downloaded once a day into
  `data/angel_instruments_YYYYMMDD.json`.
- **Orders.** Placing real orders requires a static public IP registered in the
  SmartAPI app. Reading data (dashboard, quotes, history) does not.
- **Rate limits.** Requests are spaced per endpoint, rate-limit replies back
  off, and an order is never retried after a network failure, to avoid
  duplicates.
- **Health.** `GET /api/health` reports `broker: configured | not_configured`
  (credentials present, not a live login check).

## Start and Stop

From the repository root:

```sh
# One-time migration from the old four-container configuration:
docker compose down --remove-orphans

docker compose up -d --build
docker compose ps
docker compose logs -f
```

Open the React dashboard at [http://localhost:3005](http://localhost:3005).

Compose publishes ports `3005`, `4000` and `5003` on `127.0.0.1` only, because
the dashboard and its API can change instrument settings and reset records. To
reach it from another device, set `DASHBOARD_BIND_ADDRESS=0.0.0.0` in `.env`
on a trusted network and also set `DASHBOARD_API_TOKEN`. When a token is set,
direct `POST`, `PUT` and `DELETE` calls to the APIs must send it in an
`X-API-Token` header; the dashboard's own proxy adds it for you. Anyone who can
open the dashboard page can still use it, so do not expose it to the internet.
Stop the services with:

```sh
docker compose down
```

The migration command stops the old containers and their managed strategies.
It does not cancel broker orders or close positions. Check those separately.
It is necessary to remove old orphan containers before starting the new
platform, so they cannot keep running strategies or occupy the same ports.

The Compose file bind-mounts `./logs` and `./data` from the host, so those
directories remain after `docker compose down`. Back them up as needed before
manually removing or replacing their contents.

## Container Processes

The single `trading_platform` container runs all these processes:

| Process | Purpose | Host port |
| --- | --- | --- |
| `vite`, `express` | React/Vite frontend and Express helpers/SSE | `3005` (container `3000`), `4000` |
| `strategy_worker` | Flask API and strategy CLI utilities; does not launch a fixed live strategy | `5003` |
| `strategy_daemon` | Polls active dashboard instruments and manages one strategy process per instrument | Internal |
| `dashboard_exporter` | Fetches Angel One account snapshots and writes dashboard data | Internal |

There is no PostgreSQL or Streamlit service in the current
`docker-compose.yml`; older notes that describe either as a current Compose
service are stale.

The frontend proxies `/api/*` to Flask over localhost using `API_TARGET`. The daemon
uses `STRATEGY_DASHBOARD_API_URL` to read active database-backed instruments.
It reconciles instrument settings approximately every five seconds. Only
`ACTIVE` records are managed. Manual `run_strategy.py --mode live` commands
bypass dashboard activation/status.

Deactivating an instrument stops its managed runner at reconciliation, but
does not cancel an order already accepted by Angel One or close an open broker
position. Check and manage those broker-side states separately.

## Data and Persistence

The processes share:

| Host directory | Container directory | Use |
| --- | --- | --- |
| `./logs` | `/app/logs` | Account snapshots, strategy logs, alerts, monitoring, and analytics data |
| `./data` | `/app/data` | Strategy state, cached/backtest data, and the daily Angel One instrument master |

The Angel One login session is kept in the Docker volume `angel_session`
(`/app/session`), not in the synced project folder, so the token is not copied
to cloud storage.

The container also mounts `frontend-react/src` for dashboard development.
The override file
[`docker-compose.override.yml`](docker-compose.override.yml) adds source mounts
and debug logging for development. `docker-compose.yml` defines the production
service topology and ports.

The exporter writes `logs/dashboard_data.json`. It takes a full snapshot every
30 seconds while flat or while a position is active, refreshes
after order fills, and applies active-position LTP websocket updates. Express
streams snapshot changes to the Dashboard page. Positions and Orderbook read
the shared snapshot file directly.

## Useful Commands

```sh
# Inspect service state
docker compose ps

# Follow all processes
docker compose logs -f trading_platform

# Restart/recreate after environment changes
docker compose up -d --force-recreate trading_platform

# Run a one-off backtest
docker compose exec trading_platform python3 run_strategy.py \
  --script NIFTY --strategy ema21 --mode backtest \
  --start 2026-10-01 --end 2026-10-06

# Inspect daemon-managed status
cat logs/strategies_status.json
```

Recreating the platform restarts all its processes and managed strategies;
running containers do not reload `.env` automatically. If any essential process
exits, the supervisor stops the others so Compose can restart the container.
Dashboard instrument edits are read from the database by the daemon and passed
to that instrument's strategy process; they do not require editing `.env`.

For strategy syntax, supported instruments, and strategy-specific controls,
see the relevant specification in [`docs/`](docs/). For dashboard page and
data details, see [DASHBOARD.md](DASHBOARD.md).

## Troubleshooting

| Symptom | Checks |
| --- | --- |
| The container exits or is unhealthy | Run `docker compose ps` and inspect `docker compose logs trading_platform`. |
| Dashboard opens but API calls fail | Check the platform logs, PostgreSQL connectivity, and `API_TARGET`. |
| Dashboard shows `Engine: Unavailable` | The snapshot is missing or not from today. Check exporter messages (Angel One login/API errors), the `ANGEL_*` values in `.env` (then recreate the container), and the `timestamp` in `logs/dashboard_data.json`. |
| Login fails | Check the PIN and `ANGEL_TOTP_SECRET`, and that the container clock is correct (TOTP depends on time). |
| Orders are rejected but data loads | Check that the static IP registered in SmartAPI matches `ANGEL_PUBLIC_IP`. |
| An active instrument has no runner | Confirm its PostgreSQL status is `ACTIVE`; inspect daemon messages and `logs/strategies_status.json`. |
| Port conflict | Check whether ports `3005`, `4000`, or `5003` are already used before starting Compose. |
| Logs are missing | Check host `./logs` permissions and whether the expected dated file has been produced. |

Never infer that a position or order is closed solely from a dashboard
snapshot or a stopped strategy container; verify the broker state.

## Recent Changes

- **One container.** `trading_platform` replaces `react_dashboard`,
  `strategy_worker`, `strategy_daemon` and `dashboard_exporter`. A small
  supervisor (`container_supervisor.py`) runs the processes and stops them
  together on shutdown or if any exits. Remove the old containers once with
  `docker compose down --remove-orphans`.
- **Dashboard port `3005`.** Port `3000` clashed with another local app;
  override with `DASHBOARD_HOST_PORT`.
- **OpenAlgo removed.** Quotes, candles, positions, orders, funds and order
  placement go straight to Angel One (`AngelOneBroker`, `core/angel_client.py`).
  The `openalgo` and `fyers-apiv3` packages, the `OPENALGO_*` settings and
  `set_openalgo_mode.py` were removed; the dashboard always shows the real
  account (Angel One has no analyzer mode).
- **Build fix.** `.dockerignore` now excludes nested `node_modules`, which had
  made builds upload hundreds of megabytes.
- **Dashboard.** Today-only data, stale-snapshot handling, position-book P&L
  and the `/logs/*.json` serving fix are described in
  [DASHBOARD.md](DASHBOARD.md#data-freshness).
- **Cleanup.** Unused scripts and demos, the old launch helpers
  (`start_with_api.sh`, `start_api_server.sh`, `docker-quickstart.sh`),
  `Dockerfile.react`, `core/display.py` and stray iCloud duplicates were
  deleted.
- **Logging.** `logs/dashboard_export.log` now rotates (10 MB, 3 files).
- **Tests.** New suites cover the Angel One client, instrument master, broker,
  dashboard data, exporter, supervisor and today-only API behavior.
  `docker-compose.override.yml` still adds development source mounts.
