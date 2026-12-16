# Option Buying Setups

[![Python](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

Automated trading system for **Nifty weekly options** using RSI divergence strategies on 3-minute candles. Supports multiple independent strategies running simultaneously with real-time WebSocket monitoring and step-trailing stop loss.

---

## Strategies

| Strategy | Signal Logic | Entry Gate |
|----------|-------------|------------|
| **HD** (Hidden Divergence) | Price HL + RSI LL (trend continuation) | EMA trend filter + 1 trigger candle |
| **CD** (Classic Divergence) | Price LL + RSI HL (reversal) | No trend filter + 2 consecutive confirmation candles |
| **TC** (Trend Continuation) | 2 bullish momentum candles + high-volume red pullback | EMA alignment + red candle structure/volume rules |

Both strategies share the same engine infrastructure: ATM strike locking, VWAP position sizing, risk caps, and step-trailing SL.

---

## Quick Start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # Add your Angel One credentials
```

Set `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN` and `ANGEL_TOTP_SECRET` in
`.env`. The TOTP secret is the text key shown when you enable TOTP on the
SmartAPI portal, not the changing 6-digit code. See
[DOCKER.md](DOCKER.md#angel-one-setup) for where each value comes from.

---

## Running

### PostgreSQL Backup

SQLite remains the primary database. The optional `backup` Compose profile runs
an isolated PostgreSQL server and a separate worker that saves a compressed,
integrity-checked SQLite snapshot every hour. Each snapshot also includes the
available `daily_pnl*.json`, `test_trading*.json`, analytics reset and trade
files, and instrument configuration from `logs/`. File snapshots are captured
separately from SQLite and are not an atomic cross-file transaction. Other
runtime files, including strategy checkpoints and broker credentials, are not
included. The Analytics page displays the last successful backup and warns if
the backup is unavailable or overdue.

The backup services do not expose PostgreSQL to the host. A separate password
must be stored in `data/.backup_postgres_password` with permissions `600`; keep
that file locally available and backed up securely. For a new backup setup,
create the password only if it does not already exist:

```bash
if [ ! -e data/.backup_postgres_password ]; then
  umask 077
  openssl rand -base64 -out data/.backup_postgres_password 48
fi
```

Do not replace an existing password: PostgreSQL retains the original password
in its persistent volume. Once the password exists, start only the backup
services with:

```bash
docker compose --profile backup up -d --no-deps backup_postgres backup_worker
```

The worker takes an initial snapshot on startup and retries failures after one
minute. Set `BACKUP_INTERVAL_SECONDS` to change the default 3600-second interval
(minimum 60 seconds). PostgreSQL stores append-only compressed snapshot
archives, not continuously synchronized queryable copies or an automatic
failover database. Check worker logs with:

```bash
docker compose --profile backup logs --tail=50 backup_worker
```

To list snapshots and restore one into a new directory without replacing the
live database, replace `ID` with a snapshot ID:

```bash
docker compose --profile backup exec backup_worker python3 /backup/backup_sqlite_to_postgres.py --list
docker compose --profile backup exec backup_worker python3 /backup/backup_sqlite_to_postgres.py --restore ID --target /backup/status/restore-ID
```

The restored files appear under `logs/restore-ID/`. Review them before any
manual recovery; never replace the live database while trading is active.
Snapshots are never deleted automatically and consume disk space. PostgreSQL's
Docker volume is on the same machine, so it is not an off-machine backup and
does not protect against loss of the machine or its storage. The hourly interval
means changes since the most recent successful backup may be lost.

### Single Strategy

```bash
# Backtest
python3 run_strategy.py --script NIFTY --strategy hd --mode backtest --start 2026-08-01 --end 2026-08-07

# HD-style spot-proxy report (spot candles only; not option-candle HD signals)
python3 demo_hd_signal_backtest.py --start-date 2026-08-01 --end-date 2026-08-07
# Proxy entries/stops use a 1-point outward buffer; P&L is reported in spot points.

# Paper trading (dry run, real data)
python3 run_strategy.py --script BANKNIFTY --strategy cd --mode paper

# TC strategy
python3 run_strategy.py --script NIFTY --strategy tc --mode paper

# 9:30 OPT-Buy tick backtest
python3 -m strategies.opt_buy_930 \
	--candidates data/opt_buy_candidates.csv \
	--ticks data/opt_buy_ticks.csv \
	--csv logs/opt_buy_930_trades.csv \
	--txt logs/opt_buy_930_trades.txt

# Live trading
python3 run_strategy.py --script SENSEX --strategy hd --mode live

# Smoke test (fetch data, print indicators)
python3 run_strategy.py --script NIFTY --strategy hd --mode smoke
```

The 9:30 OPT-Buy backtest uses a dedicated tick path because selection occurs
at 09:25 and entry confirmation occurs at 09:30. The candidate CSV must contain
`symbol,side,strike,premium` and may include `tradable`. The tick CSV must
contain `timestamp,side,price`, with ISO timestamps in IST. Defaults are a
10-second sustained premium above 180, 130 units, a 20-point stop loss, and a
40-point target. Use `--quantity` and `--sustain-seconds` for overrides.

The HD strategy calculates RSI and evaluates alert candles from selected CE/PE
option candles. NIFTY spot history is used for EMA trend context and the ATM
strike reference. At 09:20, or the configured monitoring start if later, HD
searches from ATM toward OTM when premiums are already at least ₹150, or toward
ITM when ATM premium is below ₹150. It selects the premium closest to ₹150
without going below it, within 50 strike steps; if the best match is ATM, HD
uses the next ITM strike. The contract selection is rechecked hourly from the
lock time.
An open or pending position remains tied to its original contract; refreshed
contracts apply to future signals. If no eligible contract is found within the
50-step search, HD records a risk alert and does not lock that side.

For forward testing, set an instrument's dashboard execution mode to
**FORWARD TEST**. It uses live Angel One market data but stores simulated orders,
positions, alerts, and P&L separately; it does not send orders to the broker.
The dashboard's Forward-Test Signals & Events and position views show that
activity.

### EMA21 Profit Booking and Trailing Stop

EMA21 uses the filled option entry price and initial stop loss to calculate
risk (`1R`). By default, the stop moves to breakeven at `1R` and advances
by `0.5R` at each subsequent `0.5R` milestone. The dashboard's global
breakeven and trailing-step settings override these defaults.

With partial booking enabled, one lot is booked at `2R` by default, leaving
at least one lot trailing. The local stop and broker-confirmed stop can differ
when a broker update fails; check risk alerts and the broker order. A restored
position retains its recorded local trailing level and does not lower an
existing broker stop. Failed or unavailable LTP responses do not trigger a false
trailing-stop exit.

For live entries, the engine blocks new orders and records a risk alert if the
broker position book is unavailable. Check broker connectivity before retrying.

Live entry and exit handling is reconciled against the broker rather than the
order acknowledgement:

- A part-filled entry keeps the filled units: the unfilled remainder is
  cancelled and the protective SL is placed for the filled quantity only.
- A cancelled entry is cleared only after the broker confirms the order is
  closed with nothing filled; otherwise the fill is reconciled first.
- If a fill exceeds the maximum risk, the emergency market SELL is tracked
  until the broker confirms it. A rejected exit re-places the protective SL.
- If the broker position becomes smaller than the tracked quantity (for
  example after a manual partial exit), the protective SL is resized to match.
- A stop that fills at the broker is booked through the normal exit path using
  its confirmed average fill price. New strategy entries remain blocked if the
  fill price is unavailable, until reconciliation succeeds.
- The daily losing-trade count is shared across CE/PE and instruments for each
  strategy and execution mode. LIVE and TEST counts are separate. If active
  instruments use different limits, the lowest limit applies to that group.
- If the broker omits the fill price for a completed EMA21 entry, the engine
  waits 30 seconds and then protects the position using the entry trigger as an
  estimate and raises a risk alert to verify it.

The dashboard shows a "Broker data is stale" warning when a broker section
fails to refresh or its last confirmation is more than 60 seconds old, even if
live prices are still updating. Positions and Orderbook use the snapshot stream
with a five-second local fallback; this does not increase broker request rates.

When upgrading mid-session, existing same-day per-instrument loss counters are
imported into the shared strategy counter without deleting the original files.
Because old counters may have missed broker-side stop losses, new entries stay
blocked until the broker trade history has been reviewed. After confirming the
strategy-wide loss count, use the following maintenance command, replacing the
date and both counts with reviewed values:

```bash
docker compose exec trading_platform python -m scripts.reconcile_daily_loss \
  --strategy 21EMA --mode LIVE --date YYYY-MM-DD \
  --expected-count IMPORTED_COUNT --confirmed-count VERIFIED_COUNT \
  --confirm-broker-history-reviewed
```

The command refuses a changed counter and does not clear unrelated unresolved
stop-fill blocks. Do not remove those blocks without reconciling broker fills.

For a one-week Angel One historical run using 1-minute closes as the available
historical approximation of ticks:

```bash
python3 -m scripts.run_opt_buy_930_openalgo_backtest \
	--start 2026-08-17 \
	--end 2026-08-21 \
	--csv logs/opt_buy_930_week.csv \
	--txt logs/opt_buy_930_week.txt
```

This requires valid Angel One credentials in `.env`. The historical API
does not provide true tick replay in this repository, so the output must not
be treated as equivalent to a tick-accurate backtest.

### Multi-Strategy (Independent Execution)

Both strategies run independently — each has its own positions, SL cap, and PnL.

```bash
# Backtest all (single data fetch, combined summary)
python3 run_strategy.py --strategy hd,cd,tc --mode backtest --start 2026-08-01 --end 2026-08-07

# Paper trade all simultaneously
python3 run_strategy.py --strategy hd,cd,tc --mode paper

# Live trade all simultaneously
python3 run_strategy.py --strategy hd,cd,tc --mode live
```

### CLI Options

| Argument | Description | Default |
|----------|-------------|---------|
| `--script` | Underlying script: `NIFTY`, `BANKNIFTY`, `SENSEX` (strike step, lot size, option root, exchanges, weekly expiry are discovered from the Angel One instrument master) | `NIFTY` |
| `--strategy` | Strategy name(s), comma-separated: `hd`, `cd`, `tc`, `hd,cd,tc` | `hd` |
| `--mode` | `backtest`, `smoke`, `paper`, `live` | `smoke` |
| `--start` | Backtest start date (YYYY-MM-DD) | — |
| `--end` | Backtest end date (YYYY-MM-DD) | today |
| `--symbol` | Manual override for spot/option root symbol after discovery | discovered from `--script` |
| `--exchange` | Override spot exchange | `NSE_INDEX` |
| `--timeframe` | Override candle interval (minutes) | `3` |
| `--max-risk` | Override max option risk points | `20` |
| `--max-sl` | Override max SL hits per day | `3` |
| `--body-threshold` | Strong-green body % threshold | `0.85` |
| `--diagnose` | Print per-candle diagnostic when no signal | off |
| `--verbose` | Print full candle summary every bar | off |
| `--log-level` | Logging level (DEBUG, INFO, WARNING) | `INFO` |

---

## Project Structure

```
openalgo_buying_setups/
├── run_strategy.py         # Unified CLI entry point
├── export_dashboard_data.py # Angel One account snapshot exporter
├── container_supervisor.py # Runs all platform processes in one container
├── core/
│   ├── engine.py           # Strategy-agnostic trade engine (entries, exits, TSL)
│   ├── runner.py           # Live feed + historical replay runners
│   ├── broker.py           # Angel One broker (orders, quotes, history) and virtual Test broker
│   ├── angel_client.py     # Angel One login, shared session, REST calls, field mapping
│   ├── angel_instruments.py # Angel One instrument master (tokens, expiries, lot sizes)
│   ├── dashboard_data.py   # Account snapshot for the dashboard
│   ├── indicators.py       # RSI, EMA, VWAP, candle pattern helpers
│   └── models.py           # Data models (Position, Signal, Config)
├── strategies/
│   ├── base.py             # SignalProvider ABC
│   ├── hd.py              # Hidden Divergence signal logic
│   ├── cd.py              # Classic Divergence signal logic
│   └── tc.py              # Trend Continuation signal logic
├── docs/
│   ├── hd.md              # HD strategy FRD (V3.0)
│   ├── cd.md              # CD strategy FRD (V1.2)
│   └── tc.md              # TC strategy FRD (V1.1)
├── tests/
│   ├── test_cd_strategy.py
│   └── test_vwap_room_and_tsl.py
└── requirements.txt
```

---

## Database

The application uses SQLite for persistent data storage. Docker stores the database in `data/trading.db`, which is mounted into the container.

Docker requires the existing database file and will not silently create an empty replacement if the mount is unavailable. For a genuinely new installation without existing data, initialize it explicitly before starting the application:

```bash
docker compose run --rm --no-deps -e SQLITE_ALLOW_CREATE=true trading_platform python core/db_migrations.py --create
```

For local, read-only database access:

```bash
./sqlite.sh --start   # Check availability and integrity
./sqlite.sh --tables  # List tables
./sqlite.sh --open    # Open sqlite3; enter .quit to exit
```

SQLite is file-based; these commands do not start a database server or trading services. Database records are in `data/trading.db`; logs and other state under `logs/` must be backed up separately.
The optional PostgreSQL backup includes selected analytics and forward-test
files, but not every runtime file; see [PostgreSQL Backup](#postgresql-backup).

The [dashboard guide](DASHBOARD.md) covers the historical Analytics calendar,
paginated stored trade history, backup status, and Active Logs availability
warnings. Stored trade rows do not reliably identify Live versus Test mode.
If macOS offloads active project files, Docker may report I/O errors; keep the
database, backup credential, and active `logs/` files locally available.

### Quick Setup
```bash
# Check database schema
docker compose exec trading_platform python core/db_migrations.py --info

# Test API endpoints
curl http://localhost:5003/api/health
curl http://localhost:5003/api/db/trades
curl http://localhost:5003/api/db/positions
```

### Architecture
- **Database**: SQLite at `data/trading.db` (WAL mode, 30-second busy timeout)
- **ORM**: SQLAlchemy 2.0 with SQLAlchemy ORM models
- **Tables**: Trades, positions, orders, instrument configuration, strategy settings and analytics
- **API**: Flask REST endpoints on port 5003

### Migrating Existing PostgreSQL Data

Do not start the SQLite-backed application before copying data. In a maintenance window, stop application writers and back up the existing PostgreSQL database. Build the new image, set `SOURCE_DB_URL` in the shell to the existing PostgreSQL SQLAlchemy URL (without printing it), then run:

```bash
docker compose run --rm --no-deps -e SOURCE_DB_URL trading_platform python -m scripts.migrate_postgres_to_sqlite
```

The copy uses a read-only consistent PostgreSQL snapshot, checks row counts and foreign keys, and refuses to overwrite an existing `data/trading.db`. It leaves PostgreSQL unchanged. Confirm the copied instrument configuration and account data before starting trading. Changes made to PostgreSQL after the copy are not synchronized. For local execution outside Docker, change any existing `DB_URL` in `.env` to `sqlite:///data/trading.db` after migrating. Back up SQLite with SQLite's backup API rather than copying the database file alone while WAL mode is active.

### Available Database Tables
| Table | Purpose |
|-------|---------|
| `instruments` | Dashboard instrument configuration and status |
| `trades` | Individual trade entry/exit records |
| `positions` | Active positions and P&L |
| `orders` | Broker order details and status |
| `strategy_configs` | Strategy parameter sets |
| `daily_pnl` | Daily P&L summary by strategy |
| `logs` | Event logs, alerts, signals |
| `account_summary` | Account balance snapshots |

### API Endpoints (Port 5003)
```
✅ GET  /api/health                    → Health check
✅ GET  /api/db/trades                 → Trades (days=0 for all dates; limit and offset pagination)
✅ GET  /api/db/positions              → Active positions
✅ GET  /api/db/daily-pnl              → Daily summary (filters: strategy)
✅ GET  /api/db/logs                   → Event logs (filters: hours, level, strategy, symbol)
❌ GET  /api/db/orders                 → (Not implemented yet)
❌ GET  /api/db/strategy_configs       → (Not implemented yet)
❌ GET  /api/db/account_summary        → (Not implemented yet)
```

### Recording Trade Data
```python
from core.db_utils import record_trade
from datetime import datetime

record_trade(
    strategy_name="EMA21",
    symbol="NIFTY",
    entry_time=datetime.now(),
    entry_price=23500.50,
    entry_qty=1,
    entry_side="BUY",
    exit_time=datetime.now(),
    exit_price=23550.00,
    exit_qty=1,
    pnl=49.50,
    pnl_percentage=0.21,
    status="EXIT"
)
```

For dashboard pages, instrument configuration, and the API/data flow, see
[DASHBOARD.md](DASHBOARD.md). Database models are defined in
[`core/db_models.py`](core/db_models.py).

---

## Environment Variables

```env
# Database (local execution; Docker sets its own persistent path)
DB_URL=sqlite:///data/trading.db

# Angel One (SmartAPI)
ANGEL_API_KEY=your_smartapi_key
ANGEL_CLIENT_CODE=your_client_code
ANGEL_PIN=your_trading_pin
ANGEL_TOTP_SECRET=your_totp_secret
STRATEGY_NAME=Strategy
PRODUCT=MIS

# EMA21 policy
EMA21_TIMEFRAME_MINUTES=3
EMA21_MARKET_OPEN=09:15
EMA21_ATM_LOCK_TIME=09:20
EMA21_ENTRY_START=09:20
EMA21_SIGNAL_CUTOFF=14:45
EMA21_ENTRY_CUTOFF=14:45
EMA21_MARKET_CLOSE=15:10
EMA21_FORCE_SQUARE_OFF=15:10
EMA21_MAX_OPTION_RISK_POINTS=20.0
EMA21_MAX_TRADES_PER_DAY=3
```

---

## Tests

```bash
python3 -m pytest tests/ -v
```

---

## Docker

```bash
# Start the dashboard-managed services and active instruments.
# The dashboard is at http://localhost:3005
docker compose up -d

# Follow logs for all services
docker compose logs -f

# Follow dashboard-managed strategy processes
docker compose logs -f trading_platform

# Inspect per-instrument process status
cat logs/strategies_status.json

# Stop
docker compose down
```

### Dashboard-Managed Docker Trading

In the Compose deployment, the single `trading_platform` container runs the
Flask API, dashboard, exporter, and strategy daemon. The daemon polls the API and starts
individual strategy runners for instruments whose dashboard status is
`ACTIVE`; inactive and archived rows are excluded. Compose enables the
supported dashboard strategy types. The image-level `SCRIPT` default is not
used by this workflow.

Deactivating an instrument stops its runner on the next five-second daemon poll
and prevents future strategy signals. It does not cancel an order already at
Angel One or close a broker position. Manage existing orders/positions at the
broker separately.

The API initializes the schema at startup and adds the supported missing
instrument columns (`entry_cutoff_time`, `max_initial_risk_points`) to existing
tables without replacing their rows. Instrument API handlers close sessions and
roll back failed writes to avoid SQLAlchemy pool exhaustion. The React container
health check probes the dashboard and Flask API.

See [DOCKER.md](DOCKER.md) for Compose setup and service/data flow, and
[DASHBOARD.md](DASHBOARD.md) for dashboard pages and instrument configuration.

---

## License

MIT

for backtesting verbose logging with CSV save
 .venv/bin/python run_strategy.py --strategy hd,cd,tc --mode backtest --start 2026-08-10 --end 2026-08-10 --verbose-csv logs/live_runs/verbose_2026-08-10.csv