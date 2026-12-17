"""Flask API server for React dashboard and symbol search."""

import hmac
import os
import json
import logging
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, request
from flask_cors import CORS
from pathlib import Path

logger = logging.getLogger("api_server")

app = Flask(__name__)

_DEFAULT_ALLOWED_ORIGINS = (
    "http://localhost:3000,http://127.0.0.1:3000,"
    "http://localhost:3005,http://127.0.0.1:3005,"
    "http://localhost:4000,http://127.0.0.1:4000"
)


def _allowed_origins() -> list[str]:
    configured = os.getenv("DASHBOARD_ALLOWED_ORIGINS", _DEFAULT_ALLOWED_ORIGINS)
    return [origin.strip() for origin in configured.split(",") if origin.strip()]


CORS(app, origins=_allowed_origins())


@app.before_request
def _require_api_token_for_changes():
    """Require DASHBOARD_API_TOKEN for requests that change configuration or state."""
    token = os.getenv("DASHBOARD_API_TOKEN", "").strip()
    if not token or request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    supplied = request.headers.get("X-API-Token", "")
    if not hmac.compare_digest(supplied.encode(), token.encode()):
        return jsonify({"error": "Unauthorized"}), 401
    return None


DAILY_PNL_FILE = Path("logs") / "daily_pnl.json"
DASHBOARD_DATA_FILE = Path("logs") / "dashboard_data.json"
IST = timezone(timedelta(hours=5, minutes=30))


def _today_ist():
    return datetime.now(IST).date()


def _ist_date(value):
    """Calendar date (IST) of an ISO timestamp, or None when it cannot be read."""
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(IST).date() if parsed.tzinfo else parsed.date()

# Initialize database connection
try:
    from core.db_connection import init_db_connection
    init_db_connection()
    logger.info("✅ Database initialized successfully")
except Exception as e:
    logger.warning(f"⚠️  Database initialization skipped: {e}")

# ==================== Symbol Search ====================

# Base indices - ALL strategies use SPOT symbols for initial setup
# At 9:20 IST, the system checks SPOT price and determines ATM strike for CE/PE
BASE_INDICES = [
    "NIFTY",        # Main index for 21EMA, HD, CD, TC, 2BC, BO
    "BANKNIFTY",    # Bank sector index
    "SENSEX",       # BSE index
]


@app.route("/api/symbols/lot-size", methods=["GET"])
def get_symbol_lot_size():
    from core.angel_instruments import InstrumentMaster
    from core.broker import AngelOneBroker

    symbol = AngelOneBroker._normalize_script_name(request.args.get("symbol", ""))
    if not symbol:
        return jsonify({"error": "Broker symbol required"}), 400
    try:
        master = InstrumentMaster.load(today=_today_ist(), cleanup_stale=False)
        lot_size, expiry, exchange = master.option_lot_size(symbol, _today_ist())
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Could not load option lot size for %s", symbol)
        return jsonify({"error": "Current broker instrument metadata is unavailable"}), 503
    return jsonify({"symbol": symbol, "lotSize": lot_size, "expiry": expiry.isoformat(), "exchange": exchange})


@app.route("/api/symbols/search", methods=["GET"])
def search_symbols():
    """
    Search for symbols based on strategy.
    
    Query Parameters:
        q (str): Search query (required)
        strategy (str): Trading strategy - '21EMA' for spot symbols, others for options
    
    For ALL strategies:
    1. User selects base symbol (NIFTY, BANKNIFTY, etc.) during setup
    2. At 9:20 IST ATM lock, system checks SPOT price at that time
    3. System determines ATM strike based on SPOT price
    4. Execution uses CE/PE of the calculated ATM strike
    
    Returns: SPOT symbols (NIFTY, BANKNIFTY, SENSEX)
    """
    query = request.args.get("q", "").upper().strip()
    strategy = request.args.get("strategy", "21EMA").upper().strip()
    
    if not query:
        return jsonify({"symbols": []})
    
    results = []
    
    # All strategies use SPOT symbols for base selection
    # The strategy parameter is for future enhancement (options chain lookup)
    # Currently, all strategies work with spot symbols
    for index in BASE_INDICES:
        if index.startswith(query):
            results.append(index)
    
    # Log the search
    if results:
        logger.info(f"Symbol search '{query}' (strategy: {strategy}) returned: {results}")
    else:
        logger.debug(f"No symbols found for query: {query} (strategy: {strategy})")
    
    # Sort and remove duplicates
    results = sorted(list(set(results)))
    
    return jsonify({
        "symbols": results[:20],  # Limit to 20 results
        "query": query,
        "strategy": strategy,
        "count": len(results)
    })




@app.route("/api/symbols/validate", methods=["POST"])
def validate_symbol():
    """
    Validate if a symbol is one of the supported index scripts.
    
    Request body:
        {"symbol": "NIFTY"}
    
    Returns info about whether the symbol is valid.
    """
    data = request.get_json() or {}
    symbol = str(data.get("symbol", "")).upper().strip()
    
    if not symbol:
        return jsonify({"error": "Symbol required"}), 400
    
    # Check against base indices
    is_valid = symbol in BASE_INDICES
    
    response = {
        "symbol": symbol,
        "valid": is_valid,
        "available_symbols": BASE_INDICES,
    }
    
    if is_valid:
        response["message"] = f"✅ '{symbol}' is a valid symbol"
        response["details"] = {
            "symbol": symbol,
            "type": "SPOT INDEX",
            "strategy": "All strategies (21EMA, HD, CD, TC, 2BC, BO)",
            "how_it_works": "At 9:20 IST, system checks SPOT price and determines ATM strike for options trading"
        }
        logger.info(f"Symbol validation: '{symbol}' is VALID")
        return jsonify(response), 200
    else:
        response["message"] = f"❌ '{symbol}' is NOT a valid symbol. Please choose from: {', '.join(BASE_INDICES)}"
        response["suggestion"] = "Use one of the available symbols above"
        logger.warning(f"Symbol validation: '{symbol}' is INVALID")
        return jsonify(response), 400


# ==================== Logs & Dashboard Data ====================

@app.route("/api/logs/<filename>", methods=["GET"])
def get_log_file(filename):
    """Serve JSON files from logs directory."""
    # Security: only allow .json files and prevent path traversal
    if not filename.endswith(".json") or ".." in filename:
        return jsonify({"error": "Invalid filename"}), 400
    
    filepath = Path("logs") / filename
    
    try:
        if filepath.exists():
            with open(filepath, "r") as f:
                data = json.load(f)
            return jsonify(data)
        else:
            return jsonify({"error": "File not found"}), 404
    except Exception as e:
        logger.error(f"Error reading {filepath}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/logs/dashboard_data.json", methods=["GET"])
def get_dashboard_data():
    """Get cached dashboard data from logs."""
    return get_log_file("dashboard_data.json")


@app.route("/api/logs/wallet_data.json", methods=["GET"])
def get_wallet_data():
    """Get cached wallet data from logs."""
    return get_log_file("wallet_data.json")


@app.route("/api/test-trading", methods=["GET"])
def get_test_trading_data():
    """Return virtual Test activity without mixing it into broker snapshots."""
    instruments = []
    positions = []
    orders = []
    trades = []
    alerts = []
    today = _today_ist()
    for filepath in Path("logs").glob("test_trading_*.json"):
        try:
            payload = json.loads(filepath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Skipping unreadable Test activity file %s: %s", filepath, exc)
            continue
        if not isinstance(payload, dict) or payload.get("execution_mode") != "TEST":
            continue
        instruments.append({
            "id": payload.get("instrument_id"),
            "name": payload.get("instrument_name"),
            "strategy": payload.get("strategy"),
            "updated_at": payload.get("updated_at"),
        })
        # The ledger keeps full history on disk; the dashboard shows today only.
        positions.extend(
            row for row in payload.get("positions", [])
            if isinstance(row, dict) and _ist_date(row.get("opened_at")) == today
        )
        orders.extend(
            row for row in payload.get("orders", [])
            if isinstance(row, dict) and _ist_date(row.get("timestamp")) == today
        )
        trades.extend(
            row for row in payload.get("trades", [])
            if isinstance(row, dict) and _ist_date(row.get("exit_time")) == today
        )
        alerts.extend(row for row in payload.get("alerts", []) if isinstance(row, dict))

    open_pnl = sum(float(position.get("unrealized_pnl", 0) or 0) for position in positions)
    realized_pnl = sum(float(trade.get("pnl", 0) or 0) for trade in trades)
    unique_alerts = []
    seen_alerts = set()
    for alert in alerts:
        category = str(alert.get("category") or "")
        timestamp = str(alert.get("timestamp") or "")
        alert_date = _ist_date(timestamp)
        if alert_date != today:
            continue
        if category == "ATM_LOCK":
            timestamp = alert_date.isoformat()
        key = (
            str(alert.get("instrument_id") or ""),
            timestamp,
            category,
            str(alert.get("message") or ""),
        )
        if key in seen_alerts:
            continue
        seen_alerts.add(key)
        unique_alerts.append(alert)
    return jsonify({
        "execution_mode": "TEST",
        "instruments": instruments,
        "positions": positions,
        "orders": sorted(orders, key=lambda row: str(row.get("timestamp") or ""), reverse=True),
        "trades": sorted(trades, key=lambda row: str(row.get("exit_time") or ""), reverse=True),
        "alerts": sorted(unique_alerts, key=lambda row: str(row.get("timestamp") or ""), reverse=True),
        "summary": {
            "open_positions": len(positions),
            "open_pnl": round(open_pnl, 2),
            "realized_pnl": round(realized_pnl, 2),
            "net_pnl": round(open_pnl + realized_pnl, 2),
            "completed_trades": len(trades),
            "updated_at": max(
                (str(instrument.get("updated_at") or "") for instrument in instruments),
                default="",
            ),
        },
    }), 200


def _empty_analytics_summary(message):
    return {
        "total_pnl": 0,
        "net_pnl": 0,
        "gross_profit": 0,
        "gross_loss": 0,
        "trades_completed": 0,
        "winning_trades": 0,
        "losing_trades": 0,
        "win_rate": 0,
        "profit_factor": 0,
        "expectancy": 0,
        "positions": [],
        "orders": [],
        "message": message,
    }


@app.route("/api/analytics/summary", methods=["GET"])
def get_analytics_summary():
    """
    Extract analytics summary from dashboard_data.json.
    Synthesizes trade data from positions and orders for the Analytics page.
    
    Returns:
    {
        "total_pnl": float,
        "net_pnl": float,
        "gross_profit": float,
        "gross_loss": float,
        "trades_completed": int,
        "winning_trades": int,
        "losing_trades": int,
        "win_rate": float,
        "profit_factor": float,
        "expectancy": float,
        "positions": [...],
        "orders": [...]
    }
    """
    try:
        filepath = Path("logs") / "dashboard_data.json"
        
        if not filepath.exists():
            return jsonify(_empty_analytics_summary("No data available yet"))
        
        with open(filepath, "r") as f:
            data = json.load(f)

        snapshot_date = _ist_date(data.get("timestamp"))
        if snapshot_date != _today_ist():
            shown = snapshot_date.isoformat() if snapshot_date else "unknown date"
            return jsonify({
                **_empty_analytics_summary(f"Account snapshot is from {shown}, not today"),
                "stale": True,
            })
        
        positions = data.get("positions", [])
        orders_data = data.get("orders", {})
        all_orders = orders_data.get("orders", []) if isinstance(orders_data, dict) else []
        
        # Calculate P&L from positions
        total_pnl = sum(float(p.get("pnl", 0)) for p in positions)
        gross_profit = sum(float(p.get("pnl", 0)) for p in positions if float(p.get("pnl", 0)) > 0)
        gross_loss = abs(sum(float(p.get("pnl", 0)) for p in positions if float(p.get("pnl", 0)) < 0))
        
        # Count completed orders as trades
        completed_orders = [o for o in all_orders if o.get("order_status") == "complete"]
        trades_completed = len(completed_orders)
        
        # Winning and losing trades
        winning_trades = sum(1 for p in positions if float(p.get("pnl", 0)) > 0)
        losing_trades = sum(1 for p in positions if float(p.get("pnl", 0)) < 0)
        
        # Win rate
        win_rate = (winning_trades / trades_completed * 100) if trades_completed > 0 else 0
        
        # Profit factor
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else (1 if gross_profit > 0 else 0)
        
        # Expectancy
        expectancy = (total_pnl / trades_completed) if trades_completed > 0 else 0
        
        logger.info(f"Analytics summary: PnL={total_pnl}, Trades={trades_completed}, WinRate={win_rate:.1f}%")
        
        return jsonify({
            "total_pnl": round(total_pnl, 2),
            "net_pnl": round(total_pnl, 2),
            "gross_profit": round(gross_profit, 2),
            "gross_loss": round(gross_loss, 2),
            "trades_completed": trades_completed,
            "winning_trades": winning_trades,
            "losing_trades": losing_trades,
            "win_rate": round(win_rate, 2),
            "profit_factor": round(profit_factor, 2),
            "expectancy": round(expectancy, 2),
            "positions": positions,
            "orders": completed_orders,
            "timestamp": data.get("timestamp", "")
        }), 200
        
    except Exception as e:
        logger.error(f"Error calculating analytics summary: {e}")
        return jsonify({"error": str(e)}), 500


def _load_daily_pnl_from_database(year: int, month: int) -> dict[str, dict[str, float | int]]:
    """Aggregate database daily summaries by calendar day for the requested month."""
    from sqlalchemy import func
    from core.db_connection import DatabaseSession
    from core.db_models import DailyPnL

    with DatabaseSession() as session:
        records = session.query(DailyPnL).filter(
            func.extract("year", DailyPnL.trade_date) == year,
            func.extract("month", DailyPnL.trade_date) == month,
        ).all()

    daily_pnl = {}
    for record in records:
        day_key = str(record.trade_date.day)
        day_data = daily_pnl.setdefault(day_key, {"pnl": 0.0, "trades": 0})
        day_data["pnl"] += float(record.net_pnl or 0)
        day_data["trades"] += int(record.total_trades or 0)
    return daily_pnl


@app.route("/api/analytics/daily", methods=["GET"])
def get_daily_analytics():
    """Return a month of daily P&L from persistent snapshots and the database."""
    try:
        import calendar
        from datetime import date, datetime

        today = datetime.now()
        try:
            year = int(request.args.get("year", today.year))
            month = int(request.args.get("month", today.month))
        except (TypeError, ValueError):
            return jsonify({"error": "year and month must be integers"}), 400
        if year < 1900 or year > 2200 or month < 1 or month > 12:
            return jsonify({"error": "year or month is out of range"}), 400

        archive = {}
        archive_available = False
        archive_error = False
        try:
            with DAILY_PNL_FILE.open("r", encoding="utf-8") as handle:
                archive = json.load(handle)
            if not isinstance(archive, dict):
                raise ValueError("daily P&L archive must contain an object")
            archive_available = True
        except FileNotFoundError:
            pass
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Could not load daily P&L archive: %s", exc)
            archive = {}
            archive_error = True

        month_key = f"{year}-{month:02d}"
        stored_daily_pnl = dict(archive.get(month_key, {}))

        # Database rows fill days that do not yet have an archive snapshot.
        database_available = False
        try:
            database_daily_pnl = _load_daily_pnl_from_database(year, month)
            database_available = True
            for day_key, day_data in database_daily_pnl.items():
                stored_daily_pnl.setdefault(day_key, day_data)
        except Exception as db_err:
            logger.debug("Could not load daily P&L from database: %s", db_err)
        if not database_available and not archive_available:
            return jsonify({"error": "Historical P&L storage is unavailable. Existing records were not reset."}), 503

        current_day_data = None
        if (year, month) == (today.year, today.month) and DASHBOARD_DATA_FILE.exists():
            try:
                from core.dashboard_data import _extract_daily_pnl_snapshot_data

                with DASHBOARD_DATA_FILE.open("r", encoding="utf-8") as handle:
                    data = json.load(handle)
                data_timestamp = datetime.fromisoformat(data.get("timestamp", ""))
                if data_timestamp.date() == today.date():
                    pnl, trades, has_daily_data = _extract_daily_pnl_snapshot_data(data, today.date())
                    if has_daily_data:
                        current_day_data = {"pnl": pnl, "trades": trades}
                        if today.weekday() >= 5:
                            current_day_data["confirmed_trading_activity"] = True
            except (OSError, ValueError, TypeError):
                pass

        days_in_month = calendar.monthrange(year, month)[1]
        days = {}
        for day in range(1, days_in_month + 1):
            day_key = str(day)
            day_data = stored_daily_pnl.get(day_key, {})
            if (
                day == today.day
                and (year, month) == (today.year, today.month)
                and current_day_data is not None
            ):
                day_data = current_day_data
            pnl = float(day_data.get("pnl", 0) or 0)
            trades = int(day_data.get("trades", 0) or 0)
            calendar_date = date(year, month, day)
            if calendar_date.weekday() >= 5 and trades == 0 and pnl != 0 and not day_data.get("confirmed_trading_activity"):
                previous_friday = calendar_date - timedelta(days=calendar_date.weekday() - 4)
                if (previous_friday.year, previous_friday.month) == (year, month):
                    previous_data = stored_daily_pnl.get(str(previous_friday.day))
                else:
                    previous_data = archive.get(previous_friday.strftime("%Y-%m"), {}).get(str(previous_friday.day))
                    if previous_data is None:
                        try:
                            previous_data = _load_daily_pnl_from_database(previous_friday.year, previous_friday.month).get(str(previous_friday.day))
                        except Exception as db_err:
                            logger.debug("Could not load previous daily P&L from database: %s", db_err)
                if previous_data is not None and float(previous_data.get("pnl", 0) or 0) == pnl:
                    pnl = 0.0
            if trades == 0 and pnl == 0:
                color = "gray"
            elif pnl < -2000:
                color = "dark-red"
            elif pnl < 0:
                color = "red"
            elif pnl < 2000:
                color = "green"
            else:
                color = "dark-green"
            days[day_key] = {
                "pnl": round(pnl, 2),
                "trades": trades,
                "color": color
            }

        trading_days = [
            data for data in days.values()
            if data["trades"] > 0 or data["pnl"] != 0
        ]
        total_pnl = sum(data["pnl"] for data in trading_days)
        winning_days = sum(1 for data in trading_days if data["pnl"] > 0)
        losing_days = sum(1 for data in trading_days if data["pnl"] < 0)
        best_day = None
        worst_day = None
        best_pnl = float('-inf')
        worst_pnl = float('inf')
        for day_str, day_data in days.items():
            if day_data["trades"] > 0 or day_data["pnl"] != 0:
                if day_data["pnl"] > best_pnl:
                    best_pnl = day_data["pnl"]
                    best_day = int(day_str)
                if day_data["pnl"] < worst_pnl:
                    worst_pnl = day_data["pnl"]
                    worst_day = int(day_str)

        return jsonify({
            "month": f"{calendar.month_name[month]} {year}",
            "year": year,
            "month_num": month,
            "days": days,
            "history_warning": (
                "Database unavailable; historical P&L may be incomplete."
                if not database_available else
                "P&L archive unavailable; historical P&L may be incomplete."
                if archive_error else None
            ),
            "month_summary": {
                "total_pnl": round(total_pnl, 2),
                "best_day": {"day": best_day, "pnl": round(best_pnl, 2) if best_day else 0},
                "worst_day": {"day": worst_day, "pnl": round(worst_pnl, 2) if worst_day else 0},
                "winning_days": winning_days,
                "losing_days": losing_days,
                "total_trading_days": len(trading_days)
            }
        }), 200
        
    except Exception as e:
        logger.error(f"Error calculating daily analytics: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/analytics/daily/reset", methods=["POST"])
def reset_daily_analytics():
    """Reset daily P&L data for the selected month."""
    try:
        from datetime import datetime
        from sqlalchemy import func

        today = datetime.now()
        try:
            year = int(request.args.get("year", today.year))
            month = int(request.args.get("month", today.month))
        except (TypeError, ValueError):
            return jsonify({"error": "year and month must be integers"}), 400
        if year < 1900 or year > 2200 or month < 1 or month > 12:
            return jsonify({"error": "year or month is out of range"}), 400

        all_data = {}
        if DAILY_PNL_FILE.exists():
            with DAILY_PNL_FILE.open("r", encoding="utf-8") as handle:
                all_data = json.load(handle)
        month_key = f"{year}-{month:02d}"
        all_data[month_key] = {}
        temporary_path = DAILY_PNL_FILE.with_suffix(DAILY_PNL_FILE.suffix + ".tmp")
        temporary_path.write_text(json.dumps(all_data, indent=2), encoding="utf-8")
        os.replace(temporary_path, DAILY_PNL_FILE)

        try:
            from core.db_connection import DatabaseSession
            from core.db_models import DailyPnL
            with DatabaseSession() as session:
                session.query(DailyPnL).filter(
                    func.extract("year", DailyPnL.trade_date) == year,
                    func.extract("month", DailyPnL.trade_date) == month,
                ).delete(synchronize_session=False)
                session.commit()
        except Exception as db_err:
            logger.debug("Could not reset daily P&L database rows: %s", db_err)

        logger.info("Reset daily analytics for %s", month_key)
        return jsonify({"success": True, "message": f"Daily analytics reset for {month_key}"}), 200
    except Exception as e:
        logger.error(f"Error resetting daily analytics: {e}")
        return jsonify({"error": str(e)}), 500


# ==================== Database Endpoints ====================

@app.route("/api/db/trades", methods=["GET"])
def get_trades():
    """Get all trades from database with optional filtering."""
    try:
        from core.db_connection import DatabaseSession
        from core.db_models import Trade
        from datetime import datetime, timedelta
        
        # Query parameters
        strategy = request.args.get("strategy")
        symbol = request.args.get("symbol")
        days = request.args.get("days", default=7, type=int)
        limit = request.args.get("limit", default=100, type=int)
        offset = request.args.get("offset", default=0, type=int)
        if days < 0 or limit < 1 or offset < 0:
            return jsonify({"error": "Invalid trade history pagination"}), 400
        
        with DatabaseSession() as session:
            query = session.query(Trade)
            
            # Filter by strategy
            if strategy:
                query = query.filter(Trade.strategy_name == strategy)
            
            # Filter by symbol
            if symbol:
                query = query.filter(Trade.symbol == symbol)
            
            # Filter by date range
            if days > 0:
                cutoff_date = datetime.utcnow() - timedelta(days=days)
                query = query.filter(Trade.trade_date >= cutoff_date)
            
            # Order by latest first
            records = query.order_by(Trade.trade_date.desc(), Trade.id.desc()).offset(offset).limit(limit + 1).all()
            has_more = len(records) > limit
            trades = records[:limit]
            
            return jsonify({
                "trades": [
                    {
                        "id": t.id,
                        "strategy": t.strategy_name,
                        "symbol": t.symbol,
                        "entry_time": t.entry_time.isoformat() if t.entry_time else None,
                        "entry_price": float(t.entry_price),
                        "entry_qty": t.entry_qty,
                        "exit_time": t.exit_time.isoformat() if t.exit_time else None,
                        "exit_qty": t.exit_qty,
                        "exit_price": float(t.exit_price) if t.exit_price is not None else None,
                        "pnl": float(t.pnl) if t.pnl is not None else None,
                        "pnl_percentage": t.pnl_percentage,
                        "status": t.status.value if t.status else None,
                    }
                    for t in trades
                ],
                "count": len(trades),
                "has_more": has_more,
                "filters": {"strategy": strategy, "symbol": symbol, "days": days}
            }), 200
    
    except Exception as e:
        logger.error(f"Error fetching trades: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/db/positions", methods=["GET"])
def get_positions():
    """Get current open positions from database."""
    try:
        from core.db_connection import DatabaseSession
        from core.db_models import Position
        
        strategy = request.args.get("strategy")
        
        with DatabaseSession() as session:
            query = session.query(Position).filter(Position.is_active == True)
            
            if strategy:
                query = query.filter(Position.strategy_name == strategy)
            
            positions = query.order_by(Position.opened_at.desc()).all()
            
            return jsonify({
                "positions": [
                    {
                        "id": p.id,
                        "strategy": p.strategy_name,
                        "symbol": p.symbol,
                        "qty": p.qty,
                        "side": p.side.value if p.side else None,
                        "entry_price": float(p.entry_price),
                        "current_price": float(p.current_price) if p.current_price else None,
                        "unrealized_pnl": float(p.unrealized_pnl) if p.unrealized_pnl else None,
                        "realized_pnl": float(p.realized_pnl),
                        "sl_price": float(p.sl_price) if p.sl_price else None,
                        "opened_at": p.opened_at.isoformat() if p.opened_at else None,
                    }
                    for p in positions
                ],
                "count": len(positions),
            }), 200
    
    except Exception as e:
        logger.error(f"Error fetching positions: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/db/daily-pnl", methods=["GET"])
def get_daily_pnl():
    """Get daily P&L summary from database."""
    try:
        from core.db_connection import DatabaseSession
        from core.db_models import DailyPnL
        from datetime import datetime, timedelta
        
        strategy = request.args.get("strategy")
        days = request.args.get("days", default=30, type=int)
        
        cutoff_date = datetime.utcnow() - timedelta(days=days)
        
        with DatabaseSession() as session:
            query = session.query(DailyPnL)
            
            if strategy:
                query = query.filter(DailyPnL.strategy_name == strategy)
            
            query = query.filter(DailyPnL.trade_date >= cutoff_date)
            daily_pnls = query.order_by(DailyPnL.trade_date.desc()).all()
            
            return jsonify({
                "daily_pnl": [
                    {
                        "date": p.trade_date.strftime("%Y-%m-%d"),
                        "strategy": p.strategy_name,
                        "total_trades": p.total_trades,
                        "winning_trades": p.winning_trades,
                        "losing_trades": p.losing_trades,
                        "net_pnl": float(p.net_pnl),
                        "win_rate": p.win_rate,
                        "best_trade": float(p.best_trade) if p.best_trade else None,
                        "worst_trade": float(p.worst_trade) if p.worst_trade else None,
                    }
                    for p in daily_pnls
                ],
                "count": len(daily_pnls),
            }), 200
    
    except Exception as e:
        logger.error(f"Error fetching daily P&L: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/db/logs", methods=["GET"])
def get_logs():
    """Get logs from database with filtering."""
    try:
        from core.db_connection import DatabaseSession
        from core.db_models import Log
        from datetime import datetime, timedelta
        
        strategy = request.args.get("strategy")
        symbol = request.args.get("symbol")
        level = request.args.get("level")
        hours = request.args.get("hours", default=24, type=int)
        limit = request.args.get("limit", default=100, type=int)
        
        cutoff_time = datetime.utcnow() - timedelta(hours=hours)
        
        with DatabaseSession() as session:
            query = session.query(Log).filter(Log.timestamp >= cutoff_time)
            
            if strategy:
                query = query.filter(Log.strategy_name == strategy)
            
            if symbol:
                query = query.filter(Log.symbol == symbol)
            
            if level:
                query = query.filter(Log.level == level)
            
            logs = query.order_by(Log.timestamp.desc()).limit(limit).all()
            
            return jsonify({
                "logs": [
                    {
                        "id": l.id,
                        "timestamp": l.timestamp.isoformat(),
                        "level": l.level,
                        "category": l.category,
                        "symbol": l.symbol,
                        "strategy": l.strategy_name,
                        "message": l.message,
                    }
                    for l in logs
                ],
                "count": len(logs),
                "filters": {"strategy": strategy, "symbol": symbol, "level": level, "hours": hours}
            }), 200
    
    except Exception as e:
        logger.error(f"Error fetching logs: {e}")
        return jsonify({"error": str(e)}), 500


# ==================== Instruments Management ====================

@app.route("/api/instruments", methods=["GET"])
def get_instruments():
    """Fetch all configured instruments from database."""
    session = None
    try:
        from core.db_models import Instrument
        from core.db_connection import DatabaseConnection
        
        session = DatabaseConnection.get_session()
        query = session.query(Instrument)
        if request.args.get("includeArchived", "").lower() != "true":
            query = query.filter_by(status="ACTIVE")
        instruments = query.all()
        
        return jsonify({
            "instruments": [
                {
                    "id": i.id,
                    "name": i.name,
                    "brokerSymbol": i.broker_symbol,
                    "monitoringStartTime": i.monitoring_start_time,
                    "monitoringEndTime": i.monitoring_end_time,
                    "entryCutoffTime": i.entry_cutoff_time or "14:40",
                    "lotSizeAdjustment": i.lot_size_adjustment,
                    "calculatedLotSize": i.calculated_lot_size,
                    "partialBookingEnabled": i.partial_booking_enabled,
                    "partialBookingRR": i.partial_booking_rr,
                    "partialBookingLots": i.partial_booking_lots,
                    "partialBookingIntervalRR": i.partial_booking_interval_rr,
                    "maxLosingTradesPerDay": i.max_losing_trades_per_day,
                    "executionMode": i.execution_mode,
                    "strategy": i.strategy,
                    "productType": i.product_type,
                    "premiumMinPrice": i.premium_min_price,
                    "premiumMaxPrice": i.premium_max_price,
                    "maxInitialRiskPoints": i.max_initial_risk_points or 20.0,
                    "premiumOptionStrike": i.premium_option_strike,
                    "status": i.status,
                    "createdAt": i.created_at.isoformat(),
                    "updatedAt": i.updated_at.isoformat(),
                }
                for i in instruments
            ],
            "count": len(instruments)
        }), 200
        
    except Exception as e:
        logger.error(f"Error fetching instruments: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if session is not None:
            session.close()


@app.route("/api/instruments", methods=["POST"])
def create_instrument():
    """Create a new instrument in database."""
    session = None
    try:
        from core.db_models import Instrument
        from core.db_connection import DatabaseConnection
        
        data = request.json
        session = DatabaseConnection.get_session()
        name = str(data.get("name") or "").strip()
        strategy = str(data.get("strategy") or "").strip().upper()
        existing = session.query(Instrument).filter_by(name=name, strategy=strategy).first()

        if existing and existing.status == "ACTIVE":
            return jsonify({
                "error": f"Instrument '{name}' for strategy '{strategy}' is already active"
            }), 409
        
        instrument = existing or Instrument(name=name)
        instrument.name = name
        instrument.broker_symbol = data.get("brokerSymbol")
        instrument.strategy = strategy
        instrument.monitoring_start_time = data.get("monitoringStartTime")
        instrument.monitoring_end_time = data.get("monitoringEndTime")
        instrument.entry_cutoff_time = data.get("entryCutoffTime", "14:40")
        instrument.lot_size_adjustment = float(data.get("lotSizeAdjustment", 1.0))
        instrument.calculated_lot_size = int(data.get("calculatedLotSize"))
        instrument.partial_booking_enabled = bool(data.get("partialBookingEnabled", True))
        instrument.partial_booking_rr = float(data.get("partialBookingRR", 2.0))
        instrument.partial_booking_lots = int(data.get("partialBookingLots", 1))
        instrument.partial_booking_interval_rr = float(data.get("partialBookingIntervalRR", 0.5))
        instrument.max_losing_trades_per_day = int(data.get("maxLosingTradesPerDay", 3))
        instrument.execution_mode = str(data.get("executionMode", instrument.execution_mode or "LIVE")).strip().upper()
        if instrument.execution_mode not in {"LIVE", "TEST"}:
            return jsonify({"error": "Execution mode must be LIVE or TEST"}), 400
        if (
            instrument.partial_booking_rr <= 0
            or instrument.partial_booking_lots < 1
            or instrument.partial_booking_interval_rr <= 0
        ):
            return jsonify({"error": "Partial booking RR, interval, and lots must be greater than zero"}), 400
        if instrument.max_losing_trades_per_day < 1:
            return jsonify({"error": "Max losing trades per day must be at least one"}), 400
        if instrument.partial_booking_rr <= 0 or instrument.partial_booking_lots < 1:
            return jsonify({"error": "Partial booking RR and lots must be greater than zero"}), 400
        instrument.premium_min_price = float(data.get("premiumMinPrice")) if data.get("premiumMinPrice") else None
        instrument.premium_max_price = float(data.get("premiumMaxPrice")) if data.get("premiumMaxPrice") else None
        instrument.max_initial_risk_points = float(data.get("maxInitialRiskPoints", 20.0))
        instrument.product_type = data.get("productType", "SPOT")
        instrument.status = "ACTIVE"

        if existing:
            logger.info("Restoring archived instrument: %s", name)
        else:
            session.add(instrument)

        session.commit()

        logger.info("✅ Instrument created or restored: %s", instrument.name)

        return jsonify({
            "id": instrument.id,
            "name": instrument.name,
            "message": "Instrument restored successfully" if existing else "Instrument created successfully",
        }), 200 if existing else 201

    except Exception as e:
        if session is not None:
            session.rollback()
        error_message = str(e)
        if (
            "uq_instrument_name_strategy" in error_message
            or "instruments.name, instruments.strategy" in error_message
        ):
            return jsonify({"error": "An instrument with this name and strategy already exists"}), 409
        logger.error(f"Error creating instrument: {e}")
        return jsonify({"error": error_message}), 500
    finally:
        if session is not None:
            session.close()


@app.route("/api/instruments/<int:instrument_id>", methods=["PUT"])
def update_instrument(instrument_id):
    """Update an existing instrument."""
    session = None
    try:
        from core.db_models import Instrument
        from core.db_connection import DatabaseConnection
        
        data = request.json
        session = DatabaseConnection.get_session()
        
        instrument = session.query(Instrument).filter_by(id=instrument_id).first()
        if not instrument:
            return jsonify({"error": "Instrument not found"}), 404
        
        # Update fields
        if "name" in data:
            instrument.name = data["name"]
        if "brokerSymbol" in data:
            instrument.broker_symbol = data["brokerSymbol"]
        if "strategy" in data:
            instrument.strategy = str(data["strategy"]).strip().upper()
        if "monitoringStartTime" in data:
            instrument.monitoring_start_time = data["monitoringStartTime"]
        if "monitoringEndTime" in data:
            instrument.monitoring_end_time = data["monitoringEndTime"]
        if "entryCutoffTime" in data:
            instrument.entry_cutoff_time = data["entryCutoffTime"]
        if "lotSizeAdjustment" in data:
            instrument.lot_size_adjustment = float(data["lotSizeAdjustment"])
        if "calculatedLotSize" in data:
            instrument.calculated_lot_size = int(data["calculatedLotSize"])
        if "partialBookingEnabled" in data:
            instrument.partial_booking_enabled = bool(data["partialBookingEnabled"])
        if "partialBookingRR" in data:
            instrument.partial_booking_rr = float(data["partialBookingRR"])
            if instrument.partial_booking_rr <= 0:
                return jsonify({"error": "Partial booking RR must be greater than zero"}), 400
        if "partialBookingLots" in data:
            instrument.partial_booking_lots = int(data["partialBookingLots"])
            if instrument.partial_booking_lots < 1:
                return jsonify({"error": "Partial booking lots must be at least one"}), 400
        if "partialBookingIntervalRR" in data:
            instrument.partial_booking_interval_rr = float(data["partialBookingIntervalRR"])
            if instrument.partial_booking_interval_rr <= 0:
                return jsonify({"error": "Partial booking interval must be greater than zero"}), 400
        if "maxLosingTradesPerDay" in data:
            instrument.max_losing_trades_per_day = int(data["maxLosingTradesPerDay"])
            if instrument.max_losing_trades_per_day < 1:
                return jsonify({"error": "Max losing trades per day must be at least one"}), 400
        if "executionMode" in data:
            execution_mode = str(data["executionMode"]).strip().upper()
            if execution_mode not in {"LIVE", "TEST"}:
                return jsonify({"error": "Execution mode must be LIVE or TEST"}), 400
            instrument.execution_mode = execution_mode
        if "premiumMinPrice" in data:
            instrument.premium_min_price = float(data["premiumMinPrice"]) if data["premiumMinPrice"] else None
        if "premiumMaxPrice" in data:
            instrument.premium_max_price = float(data["premiumMaxPrice"]) if data["premiumMaxPrice"] else None
        if "maxInitialRiskPoints" in data:
            instrument.max_initial_risk_points = float(data["maxInitialRiskPoints"])
        if "premiumOptionStrike" in data:
            instrument.premium_option_strike = int(data["premiumOptionStrike"]) if data["premiumOptionStrike"] else None
        if "status" in data:
            instrument.status = data["status"]

        duplicate = session.query(Instrument).filter(
            Instrument.id != instrument.id,
            Instrument.name == instrument.name,
            Instrument.strategy == instrument.strategy,
        ).first()
        if duplicate:
            return jsonify({
                "error": f"Instrument '{instrument.name}' for strategy "
                f"'{instrument.strategy}' already exists"
            }), 409
        
        session.commit()
        
        logger.info(f"✅ Instrument updated: {instrument.name}")
        
        return jsonify({
            "id": instrument.id,
            "name": instrument.name,
            "message": "Instrument updated successfully"
        }), 200
        
    except Exception as e:
        if session is not None:
            session.rollback()
        logger.error(f"Error updating instrument: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if session is not None:
            session.close()


@app.route("/api/instruments/<int:instrument_id>", methods=["DELETE"])
def delete_instrument(instrument_id):
    """Delete (archive) an instrument."""
    session = None
    try:
        from core.db_models import Instrument
        from core.db_connection import DatabaseConnection
        
        session = DatabaseConnection.get_session()
        
        instrument = session.query(Instrument).filter_by(id=instrument_id).first()
        if not instrument:
            return jsonify({"error": "Instrument not found"}), 404
        
        # Mark as archived instead of hard delete
        instrument.status = "ARCHIVED"
        session.commit()
        
        logger.info(f"✅ Instrument archived: {instrument.name}")
        
        return jsonify({
            "message": "Instrument deleted successfully"
        }), 200
        
    except Exception as e:
        if session is not None:
            session.rollback()
        logger.error(f"Error deleting instrument: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if session is not None:
            session.close()


@app.route("/api/instruments/debug/all", methods=["GET"])
def get_all_instruments_debug():
    """Get all instruments including archived (debug endpoint)."""
    session = None
    try:
        from core.db_models import Instrument
        from core.db_connection import DatabaseConnection
        
        session = DatabaseConnection.get_session()
        instruments = session.query(Instrument).all()  # No filter - get all
        
        return jsonify({
            "instruments": [
                {
                    "id": i.id,
                    "name": i.name,
                    "strategy": i.strategy,
                    "status": i.status,
                    "partialBookingEnabled": i.partial_booking_enabled,
                    "partialBookingRR": i.partial_booking_rr,
                    "partialBookingLots": i.partial_booking_lots,
                    "partialBookingIntervalRR": i.partial_booking_interval_rr,
                    "maxLosingTradesPerDay": i.max_losing_trades_per_day,
                    "executionMode": i.execution_mode,
                    "createdAt": i.created_at.isoformat(),
                }
                for i in instruments
            ],
            "count": len(instruments)
        }), 200
        
    except Exception as e:
        logger.error(f"Error fetching all instruments: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if session is not None:
            session.close()


@app.route("/api/instruments/debug/clear", methods=["POST"])
def clear_all_instruments():
    """Clear all instruments (debug endpoint)."""
    session = None
    try:
        from core.db_models import Instrument
        from core.db_connection import DatabaseConnection
        
        session = DatabaseConnection.get_session()
        session.query(Instrument).delete()
        session.commit()
        
        logger.warning("🔴 CLEARED ALL INSTRUMENTS (DEBUG)")
        
        return jsonify({
            "message": "All instruments cleared"
        }), 200
        
    except Exception as e:
        if session is not None:
            session.rollback()
        logger.error(f"Error clearing instruments: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if session is not None:
            session.close()


# ==================== Health Check ====================

@app.route("/api/health", methods=["GET"])
def health():
    """Health check endpoint."""
    db_status = "connected"
    try:
        from core.db_connection import DatabaseConnection
        if not DatabaseConnection.is_initialized():
            db_status = "not_initialized"
    except Exception as e:
        db_status = f"error: {str(e)[:30]}"
    
    try:
        from core.angel_client import AngelCredentials
        AngelCredentials.from_env()
        broker_status = "configured"
    except RuntimeError:
        broker_status = "not_configured"

    return jsonify({
        "status": "healthy",
        "broker": broker_status,
        "database": db_status
    })


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    if not os.getenv("DASHBOARD_API_TOKEN", "").strip():
        logger.warning(
            "DASHBOARD_API_TOKEN is not set: instrument and reset endpoints are "
            "unauthenticated. Keep the port on localhost or set a token."
        )
    app.run(host=os.getenv("API_BIND_HOST", "0.0.0.0"), port=5003, debug=False)
