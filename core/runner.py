from __future__ import annotations

import logging
import csv
import json
import os
import re
import threading
from datetime import date, datetime, time, timedelta
from time import monotonic
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from core.broker import HistoricalReplayBroker, AngelOneBroker
from core.engine import BaseStrategyEngine, get_atm_strike
from core.indicators import add_indicators
from core.models import PendingEntry, RiskConfig, Signal, StrategyAlert, StrategyConfig
from strategies.base import SignalProvider

logger = logging.getLogger("core.runner")
_IST = ZoneInfo("Asia/Kolkata")


def _now_ist() -> datetime:
    return datetime.now(_IST)


def _now_ist_naive() -> datetime:
    return _now_ist().replace(tzinfo=None)


def _reset_signal_state(engine: BaseStrategyEngine, side_state) -> None:
    """Reset provider-owned setup state when the engine has one."""
    if hasattr(side_state, "setup_active"):
        engine.signal_provider.reset_after_entry(side_state)


def _atm_lock_path(
    trading_day: date,
    script: str,
    strategy_key: Optional[str] = None,
) -> Path:
    suffix = "_HD" if strategy_key == "hd" else ""
    return Path("logs") / f"atm_lock_{script}{suffix}_{trading_day:%Y%m%d}.json"


def _trade_alert_path(trading_day: date, script: str) -> Path:
    return Path("logs") / f"trade_alerts_{script}_{trading_day:%Y%m%d}.csv"


def _has_active_strategy_entry_alert(
    alerts: list[dict[str, str]],
    symbol: str,
) -> bool:
    events = [
        alert
        for alert in alerts
        if symbol in str(alert.get("message") or "")
        and alert.get("category") in {"ENTRY", "EXIT"}
    ]
    if not events:
        return False
    latest = max(events, key=lambda alert: str(alert.get("timestamp") or ""))
    return latest.get("category") == "ENTRY"


def _alert_order_ids(alerts: list[dict[str, str]]) -> set[str]:
    ids: set[str] = set()
    for alert in alerts:
        match = re.search(r"\border_id=([^\s,]+)", str(alert.get("message") or ""))
        if match:
            ids.add(match.group(1))
    return ids


def _runner_checkpoint_path(trading_day: date, script: str, strategy: str) -> Path:
    safe_strategy = re.sub(r"[^A-Za-z0-9_-]+", "_", strategy)
    return Path("logs") / f"runner_checkpoint_{script}_{safe_strategy}_{trading_day:%Y%m%d}.json"


def _load_runner_checkpoint(trading_day: date, script: str, strategy: str) -> dict[str, datetime]:
    path = _runner_checkpoint_path(trading_day, script, strategy)
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8") as handle:
            raw = json.load(handle)
        return {
            side: datetime.fromisoformat(value)
            for side, value in raw.items()
            if side in {"CE", "PE"} and isinstance(value, str)
        }
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("could not load runner checkpoint %s: %s", path, exc)
        return {}


def _save_runner_checkpoint(
    trading_day: date,
    script: str,
    strategy: str,
    checkpoints: dict[str, Optional[datetime]],
) -> None:
    path = _runner_checkpoint_path(trading_day, script, strategy)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(
            {side: timestamp.isoformat() for side, timestamp in checkpoints.items() if timestamp is not None},
            handle,
        )


def _monitoring_csv_path(timestamp: datetime) -> Optional[Path]:
    logs_dir = Path("logs")
    if os.getenv("INSTRUMENT_EXECUTION_MODE", "LIVE").strip().upper() == "TEST":
        instrument_id = os.getenv("INSTRUMENT_ID", "").strip()
        if not instrument_id:
            return None
        return logs_dir / f"monitoring_test_{instrument_id}_{timestamp:%Y%m%d}.csv"
    return logs_dir / f"monitoring_{timestamp:%Y%m%d}.csv"


def _persist_monitoring_row(row: dict[str, object], csv_path: Optional[Path] = None) -> None:
    timestamp = pd.to_datetime(row.get("timestamp"), errors="coerce")
    if pd.isna(timestamp):
        return
    csv_path = csv_path or _monitoring_csv_path(timestamp.to_pydatetime())
    if csv_path is None:
        return
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    txt_path = csv_path.with_suffix(".txt")

    with csv_path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(row))
        if not csv_path.stat().st_size:
            writer.writeheader()
        writer.writerow(row)
    with txt_path.open("a", encoding="utf-8") as handle:
        if not txt_path.stat().st_size:
            handle.write("\t".join(row) + "\n")
        handle.write("\t".join("" if value is None else str(value) for value in row.values()) + "\n")


def _persist_tick_monitoring(symbol: str, ltp: float, tick_time: datetime, sides: str = "") -> None:
    """Persist active-position ticks for the dashboard's live console view."""
    row = {
        "timestamp": tick_time.isoformat(),
        "category": "TICK",
        "status": "ACTIVE",
        "symbol": symbol,
        "entry_price": None,
        "exit_price": None,
        "trade_pnl": None,
        "message": f"Tick {sides}: {symbol} LTP={ltp:.2f}",
    }
    _persist_monitoring_row(row)


def _persist_candle_monitoring(
    symbol: str,
    candle: pd.Series,
    timeframe_minutes: int,
    ema21: object = None,
) -> None:
    """Persist one closed option candle for the dashboard's background feed."""
    candle_time = pd.to_datetime(candle.get("datetime"), errors="coerce")
    if pd.isna(candle_time):
        return
    timestamp = candle_time.to_pydatetime()
    ema_text = "NA" if ema21 is None or pd.isna(ema21) else f"{float(ema21):.2f}"
    row = {
        "timestamp": datetime.now().astimezone().isoformat(),
        "category": "DATA",
        "status": "INFO",
        "symbol": symbol,
        "entry_price": None,
        "exit_price": None,
        "trade_pnl": None,
        "message": (
            f"{timeframe_minutes}m candle {timestamp.strftime('%H:%M:%S')} "
            f"O={float(candle['open']):.2f} H={float(candle['high']):.2f} "
            f"L={float(candle['low']):.2f} C={float(candle['close']):.2f} "
            f"EMA21={ema_text}"
        ),
    }
    csv_path = _monitoring_csv_path(timestamp)
    if csv_path is None:
        return
    candle_key = f"{timeframe_minutes}m candle {timestamp.strftime('%H:%M:%S')}"
    if csv_path.exists():
        try:
            with csv_path.open(newline="", encoding="utf-8") as handle:
                if any(
                    candle_key in str(existing.get("message") or "")
                    and str(existing.get("symbol") or "") == symbol
                    for existing in csv.DictReader(handle)
                ):
                    return
        except OSError as exc:
            logger.warning("could not check duplicate candle monitoring row: %s", exc)
    _persist_monitoring_row(row)


def _persist_setup_status_monitoring(
    engine: BaseStrategyEngine,
    side: str,
    side_state: object,
    candle: pd.Series,
) -> None:
    """Persist the per-side setup counter so Logs survives worker restarts."""
    status = str(engine.signal_provider.format_setup_status(side_state) or "WAITING")
    candle_time = pd.to_datetime(candle.get("datetime"), errors="coerce")
    if pd.isna(candle_time):
        return
    symbol = str(getattr(side_state, "option_symbol", None) or side)
    ohlc = ""
    strategy_key = str(getattr(engine.signal_provider, "strategy_key", "ema21"))
    strategy_label = strategy_key.upper()
    if all(field in candle and pd.notna(candle[field]) for field in ("open", "high", "low", "close")):
        ohlc = (
            f" | O={float(candle['open']):.2f} H={float(candle['high']):.2f}"
            f" L={float(candle['low']):.2f} C={float(candle['close']):.2f}"
        )
    message = (
        f"{side} {strategy_label} setup | {symbol} | {status} | "
        f"candle={candle_time.strftime('%H:%M:%S')}{ohlc}"
    )
    row = {
        "timestamp": datetime.now().astimezone().isoformat(),
        "category": "SETUP_STATUS",
        "status": "INFO",
        "symbol": symbol,
        "entry_price": None,
        "exit_price": None,
        "trade_pnl": None,
        "message": message,
    }
    csv_path = _monitoring_csv_path(candle_time.to_pydatetime())
    if csv_path is None:
        return
    if csv_path.exists():
        try:
            with csv_path.open(newline="", encoding="utf-8") as handle:
                if any(
                    existing.get("category") == "SETUP_STATUS"
                    and existing.get("symbol") == symbol
                    and existing.get("message") == message
                    for existing in csv.DictReader(handle)
                ):
                    return
        except OSError as exc:
            logger.warning("could not check duplicate setup status: %s", exc)
    _persist_monitoring_row(row, csv_path)


def _persist_live_setup_status_monitoring(
    engine: BaseStrategyEngine,
    side: str,
    side_state: object,
    timestamp: datetime,
) -> None:
    """Persist setup status while its confirmation candle is still forming."""
    timeframe_minutes = int(getattr(engine.cfg, "timeframe_minutes", 3))
    candle_start = timestamp.replace(
        minute=timestamp.minute - (timestamp.minute % timeframe_minutes),
        second=0,
        microsecond=0,
    )
    candle = pd.Series({"datetime": candle_start})
    _persist_setup_status_monitoring(engine, side, side_state, candle)


def _cancel_stale_ema21_pending(
    engine: BaseStrategyEngine,
    broker: AngelOneBroker,
    side: str,
    candles: pd.DataFrame,
) -> bool:
    """Cancel a restored EMA21 entry invalidated before worker startup."""
    if getattr(engine.signal_provider, "strategy_key", None) != "ema21":
        return False
    side_state = engine._side_state(side)
    pending = side_state.pending_entry
    if pending is None or candles.empty:
        return False
    created_at = pd.Timestamp(pending.created_at)
    candle_times = pd.to_datetime(candles["datetime"])
    if created_at.tzinfo is not None:
        created_at = created_at.tz_localize(None)
    if candle_times.dt.tz is not None:
        candle_times = candle_times.dt.tz_localize(None)
    invalidated = candles[
        (candle_times > created_at)
        & candles["ema21"].notna()
        & (candles["close"] <= candles["ema21"])
    ]
    if invalidated.empty:
        return False
    candle = invalidated.iloc[0]
    close = float(candle["close"])
    ema_value = float(candle["ema21"])
    if not engine._cancel_pending_entry_order(side, pending, candle["datetime"]):
        return False
    side_state.pending_entry = None
    engine._record_alert(
        candle["datetime"],
        "CANCEL",
        f"{side} pending cancelled on startup: EMA21 close failure "
        f"(close={close:.2f} <= EMA21={ema_value:.2f})",
    )
    logger.info(
        "cancelled stale restored %s EMA21 entry: close=%.2f <= EMA21=%.2f",
        side, close, ema_value,
    )
    return True


def _persist_atm_lock(engine: BaseStrategyEngine, spot_price: float) -> None:
    if not engine.state.atm_locked or not engine.state.trading_day:
        return
    strategy_key = "hd" if engine._is_hd_strategy() else None
    path = _atm_lock_path(
        engine.state.trading_day,
        engine.cfg.option_index_symbol,
        strategy_key,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "trading_day": engine.state.trading_day.isoformat(),
        "spot_price": spot_price,
        "ce_symbol": engine.state.ce_symbol,
        "pe_symbol": engine.state.pe_symbol,
        "locked_at": (
            engine.state.atm_locked_at.isoformat()
            if engine.state.atm_locked_at is not None
            else None
        ),
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _scheduled_hd_lock_time(now: datetime, lock_time: time) -> Optional[datetime]:
    initial_lock = datetime.combine(now.date(), lock_time)
    if now < initial_lock:
        return None
    elapsed_hours = int((now - initial_lock).total_seconds() // 3600)
    return initial_lock + timedelta(hours=elapsed_hours)


def _copy_contract_lock(source: BaseStrategyEngine, target: BaseStrategyEngine) -> None:
    lock_time = source.state.atm_locked_at or datetime.combine(
        source.state.trading_day or datetime.now().date(),
        source.cfg.atm_lock_time,
    )
    target.on_day_transition_if_needed(lock_time)
    for side in ("CE", "PE"):
        source_symbol = (
            source.state.ce_symbol if side == "CE" else source.state.pe_symbol
        )
        side_state = target._side_state(side)
        active_symbol = None
        if side_state.position is not None:
            active_symbol = side_state.position.option_symbol
        elif side_state.pending_entry is not None:
            active_symbol = side_state.pending_entry.option_symbol
        assigned_symbol = active_symbol or source_symbol
        if active_symbol is None and side_state.option_symbol != assigned_symbol:
            replacement = target.signal_provider.create_side_state()
            replacement.option_symbol = assigned_symbol
            if side == "CE":
                target.state.ce = replacement
            else:
                target.state.pe = replacement
        if side == "CE":
            target.state.ce_symbol = assigned_symbol
            target.state.ce.option_symbol = assigned_symbol
        else:
            target.state.pe_symbol = assigned_symbol
            target.state.pe.option_symbol = assigned_symbol
    target.state.atm_strike = source.state.atm_strike
    target.state.atm_locked = bool(target.state.ce_symbol or target.state.pe_symbol)
    target.state.atm_locked_at = source.state.atm_locked_at


def _restore_atm_lock(engine: BaseStrategyEngine, trading_day: date) -> bool:
    strategy_key = "hd" if engine._is_hd_strategy() else None
    path = _atm_lock_path(trading_day, engine.cfg.option_index_symbol, strategy_key)
    if not path.exists():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        ce_value = payload.get("ce_symbol")
        pe_value = payload.get("pe_symbol")
        ce_symbol = ce_value if isinstance(ce_value, str) and ce_value else None
        pe_symbol = pe_value if isinstance(pe_value, str) and pe_value else None
        hd_strategy = engine._is_hd_strategy()
        if not (ce_symbol or pe_symbol) or (not hd_strategy and not (ce_symbol and pe_symbol)):
            return False
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("could not restore ATM lock from %s: %s", path, exc)
        return False

    engine.on_day_transition_if_needed(datetime.combine(trading_day, engine.cfg.atm_lock_time))
    engine.state.ce_symbol = ce_symbol
    engine.state.pe_symbol = pe_symbol
    engine.state.ce.option_symbol = ce_symbol
    engine.state.pe.option_symbol = pe_symbol
    engine.state.atm_locked = True
    lock_time = datetime.combine(trading_day, engine.cfg.atm_lock_time)
    locked_at_value = payload.get("locked_at")
    if isinstance(locked_at_value, str):
        try:
            lock_time = datetime.fromisoformat(locked_at_value).replace(tzinfo=None)
        except ValueError:
            logger.warning("invalid locked_at value in %s", path)
    engine.state.atm_locked_at = lock_time
    logger.info("restored ATM lock for %s: CE=%s PE=%s", trading_day, ce_symbol, pe_symbol)
    engine._record_alert(
        _now_ist_naive(),
        "ATM_LOCK",
        f"Restored ATM lock for {trading_day}: CE={ce_symbol or '-'} PE={pe_symbol or '-'}",
    )
    return True


def _restore_atm_lock_from_positions(
    engine: BaseStrategyEngine,
    broker: AngelOneBroker,
    trading_day: date,
) -> bool:
    """Keep a restart aligned with an already-held option instrument."""
    try:
        positions = broker.get_position_book()
    except Exception as exc:
        logger.warning("could not inspect positions while restoring ATM lock: %s", exc)
        return False

    strategy_alerts: list[dict[str, str]] = []
    if engine._is_hd_strategy():
        alert_path = _trade_alert_path(trading_day, engine.cfg.option_index_symbol)
        try:
            if alert_path.exists():
                with alert_path.open(newline="", encoding="utf-8") as handle:
                    strategy_alerts = [
                        row for row in csv.DictReader(handle)
                        if row.get("strategy") == engine.strategy_name
                    ]
        except OSError as exc:
            logger.warning("could not inspect HD alerts while restoring ATM lock: %s", exc)
            return False

    for position in positions:
        symbol = str(position.get("symbol") or "")
        quantity = int(float(position.get("quantity") or 0))
        if quantity <= 0:
            continue
        try:
            root, expiry_code, strike, option_type = _parse_option_symbol(symbol)
        except ValueError:
            continue
        if root != engine.cfg.option_index_symbol:
            continue
        if engine._is_hd_strategy() and not _has_active_strategy_entry_alert(
            strategy_alerts,
            symbol,
        ):
            continue
        ce_symbol = build_option_symbol(root, expiry_code, strike, "CE")
        pe_symbol = build_option_symbol(root, expiry_code, strike, "PE")
        engine.on_day_transition_if_needed(datetime.combine(trading_day, engine.cfg.atm_lock_time))
        engine.state.ce_symbol = ce_symbol
        engine.state.pe_symbol = pe_symbol
        engine.state.ce.option_symbol = ce_symbol
        engine.state.pe.option_symbol = pe_symbol
        engine.state.atm_locked = True
        engine.state.atm_locked_at = datetime.combine(
            trading_day,
            engine.cfg.atm_lock_time,
        )
        logger.warning(
            "restored ATM lock for %s from held broker position: CE=%s PE=%s",
            trading_day, ce_symbol, pe_symbol,
        )
        return True
    return False


def _restore_atm_lock_from_alerts(engine: BaseStrategyEngine, trading_day: date) -> bool:
    """Recover the exact live-day strike from persisted entry alerts."""
    path = _trade_alert_path(trading_day, engine.cfg.option_index_symbol)
    if not path.exists():
        return False
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            rows = [
                row for row in csv.DictReader(handle)
                if row.get("strategy") == engine.strategy_name and row.get("category") == "ENTRY"
            ]
    except OSError as exc:
        logger.warning("could not restore ATM lock from alerts: %s", exc)
        return False
    if not rows:
        return False

    symbols = re.findall(r"\b([A-Z]+\d{2}[A-Z]{3}\d{2}\d+(?:CE|PE))\b", str(rows[-1].get("message") or ""))
    if not symbols:
        return False
    try:
        root, expiry_code, strike, _ = _parse_option_symbol(symbols[-1])
    except ValueError:
        return False
    if root != engine.cfg.option_index_symbol:
        return False

    engine.on_day_transition_if_needed(datetime.combine(trading_day, engine.cfg.atm_lock_time))
    engine.state.ce_symbol = _build_option_symbol(root, expiry_code, strike, "CE")
    engine.state.pe_symbol = _build_option_symbol(root, expiry_code, strike, "PE")
    engine.state.ce.option_symbol = engine.state.ce_symbol
    engine.state.pe.option_symbol = engine.state.pe_symbol
    engine.state.atm_locked = True
    engine.state.atm_locked_at = datetime.combine(
        trading_day,
        engine.cfg.atm_lock_time,
    )
    logger.info(
        "replay restored ATM lock for %s from alerts: CE=%s PE=%s",
        trading_day, engine.state.ce_symbol, engine.state.pe_symbol,
    )
    return True


def _print_persisted_trade_alerts(strategy_name: str, trading_day: date, script: str) -> None:
    path = _trade_alert_path(trading_day, script)
    if not path.exists():
        return
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            rows = [row for row in csv.DictReader(handle) if row.get("strategy") == strategy_name]
    except OSError as exc:
        logger.warning("could not read persisted trade alerts: %s", exc)
        return
    if not rows:
        return
    print(f"\nPast {strategy_name} trades for {trading_day}:")
    for row in rows:
        print(f"[HISTORY][{row.get('category', '?')}] {row.get('timestamp', '?')} {row.get('message', '')}")


def _load_persisted_trade_alerts(
    engine: BaseStrategyEngine,
    trading_day: date,
) -> None:
    """Restore today's actionable alerts so restart deduplication survives."""
    path = _trade_alert_path(trading_day, engine.cfg.option_index_symbol)
    if not path.exists():
        return
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            rows = [
                row for row in csv.DictReader(handle)
                if row.get("strategy") == engine.strategy_name
                and row.get("category") in {
                    "SIGNAL", "PENDING_ENTRY", "ENTRY", "EXIT", "TARGET", "SL",
                    "CANCEL", "ORDER", "RISK", "REJECT", "FAILED", "ERROR", "UNCERTAIN_ENTRY",
                }
            ]
    except (OSError, ValueError) as exc:
        logger.warning("could not load persisted trade alerts: %s", exc)
        return

    for row in rows:
        try:
            timestamp = datetime.fromisoformat(str(row["timestamp"]))
        except (KeyError, TypeError, ValueError):
            continue
        engine.alerts.append(
            StrategyAlert(
                timestamp=timestamp,
                category=str(row["category"]),
                message=str(row.get("message") or ""),
            )
        )


def _restore_ema21_trailing(engine: BaseStrategyEngine, side: str, alerts: list[dict[str, str]]) -> None:
    position = engine._side_state(side).position
    if position is None or not engine._is_ema21_strategy():
        return
    for alert in alerts:
        message = str(alert.get("message") or "")
        if alert.get("category") not in {"TSL", "TARGET"} or not message.startswith(f"{side} "):
            continue
        try:
            alert_time = datetime.fromisoformat(str(alert["timestamp"])).replace(tzinfo=None)
        except (KeyError, TypeError, ValueError):
            continue
        if alert_time < position.entry_time.replace(tzinfo=None):
            continue
        milestone = re.search(r"\b([\d.]+)\s+RR\b", message)
        if milestone is None:
            continue
        level_match = re.search(r"local (?:TSL(?: raised to|=)|SL=)\s*([\d.]+)", message)
        if level_match:
            level = float(level_match.group(1))
        elif "local SL to entry" in message or "local SL moved to entry" in message:
            level = position.entry_price
        else:
            continue
        if not np.isfinite(level):
            continue
        position.breakeven_armed = True
        position.t1_done = True
        position.highest_rr_step = max(position.highest_rr_step, float(milestone.group(1)))
        position.option_stop_level = max(position.option_stop_level, level)
        position.trailing_sl_level = max(position.trailing_sl_level or level, level)


def _restore_open_positions(engine: BaseStrategyEngine, broker: AngelOneBroker, trading_day: date) -> None:
    """Restore matching Angel One positions and open entry orders after restart."""
    path = _trade_alert_path(trading_day, engine.cfg.option_index_symbol)
    try:
        alerts = []
        if path.exists():
            with path.open(newline="", encoding="utf-8") as handle:
                alerts = [row for row in csv.DictReader(handle) if row.get("strategy") == engine.strategy_name]
        print(f"[RESTORE-START] _restore_open_positions called: path exists={path.exists()}, alerts_count={len(alerts)}")
        broker_positions = broker.get_position_book()
        open_orders = broker.get_open_orders()
    except (OSError, ValueError) as exc:
        logger.warning("could not restore persisted positions: %s", exc)
        return

    # A timed-out submission may have been accepted by the broker. Reconcile
    # matching open BUY orders before deciding that the submission failed.
    # An UNCERTAIN_ENTRY record is only "live" if that specific attempt (same
    # side + created_at minute) was never resolved by a later CANCEL - otherwise
    # it is a stale record from an earlier, already-closed attempt and must not
    # be matched against a fresh open order for the same option symbol.
    cancel_pattern = re.compile(r"(CE|PE) alert at (\d{2}:\d{2}); entry missed")
    resolved_alert_keys: set[tuple[str, str]] = set()
    for alert in alerts:
        if alert.get("category") != "CANCEL":
            continue
        match = cancel_pattern.search(str(alert.get("message") or ""))
        if match is None:
            continue
        resolved_alert_keys.add((match.group(1), match.group(2)))

    uncertain_details: dict[str, tuple[str, int, float, float, datetime]] = {}
    uncertain_pattern = re.compile(
        r"Uncertain (CE|PE) (\S+) qty=(\d+) trigger=([\d.]+) SL=([\d.]+)"
    )
    for alert in alerts:
        if alert.get("category") != "UNCERTAIN_ENTRY":
            continue
        match = uncertain_pattern.search(str(alert.get("message") or ""))
        if match is None:
            continue
        side, symbol, quantity, trigger, stop = match.groups()
        try:
            alert_time = datetime.fromisoformat(str(alert["timestamp"]))
        except (KeyError, TypeError, ValueError):
            continue
        if (side, alert_time.strftime("%H:%M")) in resolved_alert_keys:
            # This attempt was already cancelled; a later, unrelated open order
            # for the same symbol must not inherit its stale created_at/SL.
            continue
        uncertain_details[symbol] = (
            side,
            int(quantity),
            float(trigger),
            float(stop),
            alert_time,
        )
    uncertain_symbols = set(uncertain_details.keys())
    stale_uncertain_symbols: set[str] = set()
    for symbol, details in uncertain_details.items():
        _, _, _, _, uncertain_at = details
        entry_times = [
            datetime.fromisoformat(str(alert["timestamp"]))
            for alert in alerts
            if alert.get("category") == "ENTRY"
            and symbol in str(alert.get("message") or "")
            and str(alert.get("timestamp") or "")
        ]
        exit_times = [
            datetime.fromisoformat(str(alert["timestamp"]))
            for alert in alerts
            if alert.get("category") == "EXIT"
            and symbol in str(alert.get("message") or "")
            and str(alert.get("timestamp") or "")
        ]
        if entry_times and exit_times and max(exit_times) > max(entry_times) > uncertain_at:
            stale_uncertain_symbols.add(symbol)
    if uncertain_symbols:
        adopted_symbols: set[str] = set()
        unresolved_open_buy_symbols: set[str] = set()
        if open_orders is not None:
            for order in open_orders:
                symbol = str(order.get("symbol") or "")
                action = str(order.get("action") or order.get("side") or "").upper()
                order_id = str(order.get("orderid") or order.get("order_id") or "")
                if (
                    symbol in uncertain_symbols
                    and action == "BUY"
                    and not engine._is_strategy_order(order, _alert_order_ids(alerts))
                ):
                    unresolved_open_buy_symbols.add(symbol)
                    continue
                details = uncertain_details.get(symbol)
                if symbol not in uncertain_symbols or action != "BUY" or not order_id or details is None:
                    continue
                if symbol in stale_uncertain_symbols:
                    try:
                        broker.cancel_order(order_id)
                    except Exception as exc:
                        logger.warning(
                            "could not cancel stale uncertain entry %s: %s",
                            order_id,
                            exc,
                        )
                    engine._record_alert(
                        datetime.now(), "CANCEL",
                        f"Cancelled stale uncertain BUY order for {symbol} order_id={order_id}",
                    )
                    continue
                side, alert_quantity, alert_trigger, alert_stop, created_at = details
                side_state = engine._side_state(side)
                if side_state.option_symbol != symbol or side_state.position is not None:
                    continue
                quantity = int(float(order.get("quantity") or order.get("qty") or alert_quantity))
                trigger = float(
                    order.get("trigger_price")
                    or order.get("trigger")
                    or order.get("price")
                    or alert_trigger
                )
                side_state.pending_entry = PendingEntry(
                    signal=Signal.BUY_CE if side == "CE" else Signal.BUY_PE,
                    created_at=created_at,
                    option_symbol=symbol,
                    quantity=quantity,
                    option_trigger_level=trigger,
                    option_stop_level=alert_stop,
                    trigger_candle_high=alert_trigger,
                    trigger_candle_low=alert_stop,
                    order_id=order_id,
                )
                side_state.order_submission_uncertain = False
                adopted_symbols.add(symbol)
                engine._record_alert(
                    datetime.now(), "PENDING_ENTRY",
                    f"Reconciled timed-out BUY order for {symbol} order_id={order_id}",
                )
        broker_symbols = {
            str(position.get("symbol") or "")
            for position in broker_positions
            if int(float(position.get("quantity") or 0)) > 0
        }
        for symbol in sorted(
            uncertain_symbols
            - adopted_symbols
            - broker_symbols
            - unresolved_open_buy_symbols
        ):
            already_cleared = any(
                alert.category == "CANCEL" and symbol in alert.message
                for alert in engine.alerts
            )
            if already_cleared:
                continue
            try:
                _, _, _, side = _parse_option_symbol(symbol)
            except ValueError:
                side = None
            if side is not None:
                side_state = engine._side_state(side)
                if side_state.option_symbol == symbol:
                    side_state.order_submission_uncertain = False
                    side_state.pending_entry = None
                    _reset_signal_state(engine, side_state)
            engine._record_alert(
                datetime.now(), "CANCEL",
                f"Cleared stale uncertain entry state for {symbol}; no broker order or position",
            )

    entry_pattern = re.compile(
        r"(?:Entered|Uncertain) (CE|PE) (\S+)(?: @ ([\d.]+),)? qty=(\d+),?\s+"
        r"(?:alert_trigger|trigger)=([\d.]+),?\s+SL=([\d.]+)(?:, option_risk=([\d.]+))?"
    )
    for position in broker_positions:
        position_strategy = next(
            (
                str(position[key]).strip()
                for key in ("strategy", "strategy_tag", "strategy_name")
                if position.get(key) not in (None, "")
            ),
            "",
        )
        if position_strategy and not engine._is_strategy_order(position):
            logger.info(
                "ignoring broker position owned by another strategy (%s): %s",
                position_strategy,
                position.get("symbol"),
            )
            continue
        symbol = str(position.get("symbol") or "")
        quantity = int(float(position.get("quantity") or 0))
        if not symbol or quantity <= 0:
            continue

        # An option symbol is reused across many setup attempts in one day, so
        # matching historical ENTRY/UNCERTAIN_ENTRY alert text by substring can
        # pick up an older, unrelated (and already-cancelled) attempt's trigger
        # and SL. The in-memory pending entry for this fill, when present, is
        # the authoritative source and must be preferred over that alert scan.
        live_pending: Optional[PendingEntry] = None
        live_side: Optional[str] = None
        for candidate_side in ("CE", "PE"):
            candidate_state = engine._side_state(candidate_side)
            candidate_pending = candidate_state.pending_entry
            if candidate_pending is not None and candidate_pending.option_symbol == symbol:
                live_pending = candidate_pending
                live_side = candidate_side
                break

        if (
            engine._is_hd_strategy()
            and live_pending is None
            and not _has_active_strategy_entry_alert(alerts, symbol)
        ):
            logger.warning(
                "ignoring broker position %s without an active HD entry alert",
                symbol,
            )
            continue

        if live_pending is not None:
            side = live_side
            if engine._is_hd_strategy():
                quantity = min(quantity, live_pending.quantity)
            avg_price_raw = position.get("average_price")
            if engine._is_ema21_strategy():
                try:
                    order_status = broker.get_order_status(live_pending.order_id) if live_pending.order_id else {}
                except Exception as exc:
                    logger.warning("cannot confirm entry fill for %s: %s", symbol, exc)
                    continue
                avg_price_raw = order_status.get("average_price")
                restore_state = str(order_status.get("order_status") or order_status.get("status") or "").lower()
                part_filled_and_closed = (
                    restore_state in {"cancelled", "canceled"}
                    and engine._entry_filled_quantity(live_pending, order_status) > 0
                )
                if restore_state not in {"complete", "filled", "executed"} and not part_filled_and_closed:
                    logger.warning("cannot restore %s without a completed entry order", symbol)
                    continue
            elif engine._is_hd_strategy() and live_pending.order_id:
                order_status = broker.get_order_status(live_pending.order_id)
                avg_price_raw = order_status.get("average_price") or avg_price_raw
            try:
                avg_price = float(avg_price_raw) if avg_price_raw else None
            except (ValueError, TypeError):
                avg_price = None
            if engine._is_ema21_strategy() and (avg_price is None or not np.isfinite(avg_price) or avg_price <= 0):
                logger.warning("cannot restore %s without its confirmed entry fill price", symbol)
                continue
            if avg_price is None or avg_price <= 0:
                logger.warning(
                    "position restore: broker missing/invalid average_price for %s; "
                    "broker returned: %s; using order trigger %.2f as fallback (verify manually!)",
                    symbol, avg_price_raw, live_pending.option_trigger_level,
                )
                entry_price = live_pending.option_trigger_level
            else:
                entry_price = avg_price
            trigger = str(live_pending.option_trigger_level)
            stop = str(live_pending.option_stop_level)
            risk = str(abs(live_pending.option_trigger_level - live_pending.option_stop_level))
            entry_time = live_pending.created_at
        elif (
            matching := [
                row for row in alerts
                if row.get("category") in ("ENTRY", "UNCERTAIN_ENTRY")
                and symbol in str(row.get("message") or "")
            ]
        ):
            match = entry_pattern.search(str(matching[-1].get("message") or ""))
            if match is None:
                logger.warning("could not parse persisted entry for open position %s", symbol)
                continue
            side, _, parsed_entry, _, trigger, stop, risk = match.groups()
            entry_alert = matching[-1]
            avg_price_raw = position.get("average_price")
            if parsed_entry:
                avg_price_raw = parsed_entry
            if engine._is_hd_strategy():
                try:
                    quantity = min(quantity, int(match.group(4)))
                except (TypeError, ValueError):
                    logger.warning("could not parse HD entry quantity for %s", symbol)
                    continue
            try:
                avg_price = float(avg_price_raw) if avg_price_raw else None
            except (ValueError, TypeError):
                avg_price = None
            if avg_price is not None and avg_price > 0:
                entry_price = avg_price
            elif parsed_entry:
                logger.warning(
                    "position restore: broker missing/invalid average_price for %s; "
                    "using parsed alert entry price %.2f (verify manually!)",
                    symbol, float(parsed_entry),
                )
                entry_price = float(parsed_entry)
            else:
                logger.warning(
                    "position restore: broker missing/invalid average_price for %s; "
                    "no parsed entry found; using order trigger %.2f as fallback (verify manually!)",
                    symbol, float(trigger),
                )
                entry_price = float(trigger)
            risk = risk or str(abs(float(trigger) - float(stop)))
            entry_time = datetime.fromisoformat(str(entry_alert["timestamp"]))
        else:
            if engine._is_hd_strategy():
                logger.warning(
                    "ignoring broker position %s without an HD-owned entry record",
                    symbol,
                )
                continue
            try:
                _, _, _, side = _parse_option_symbol(symbol)
            except ValueError:
                continue
            entry_price = float(position.get("average_price") or 0)
            if entry_price <= 0:
                logger.warning("cannot restore open position %s without average price", symbol)
                continue
            side_state = engine._side_state(side)
            recovered_trigger = getattr(side_state, "first_red_high", None)
            recovered_stop = getattr(side_state, "setup_candle_low", None)
            if (
                side_state.order_submission_uncertain
                and side_state.option_symbol == symbol
                and recovered_trigger is not None
                and recovered_stop is not None
                and float(recovered_trigger) > float(recovered_stop)
            ):
                trigger = str(recovered_trigger)
                stop = str(recovered_stop)
                risk = str(float(recovered_trigger) - float(recovered_stop))
                logger.info(
                    "restoring uncertain %s entry intent for %s: trigger=%s stop=%s",
                    side, symbol, trigger, stop,
                )
            else:
                risk_points = max(float(engine.cfg.max_option_risk_points), engine.cfg.option_tick_size)
                trigger = str(entry_price)
                stop = str(entry_price - risk_points)
                risk = str(risk_points)
            entry_time = datetime.now()
            if recovered_trigger is None or recovered_stop is None:
                logger.warning(
                    "restoring broker-held %s without ENTRY alert; using fallback SL=%.2f "
                    "from max risk %.2f; verify the original strategy stop manually",
                    symbol, entry_price - risk_points, risk_points,
                )
        side_state = engine._side_state(side)
        was_uncertain = side_state.order_submission_uncertain
        already_restored = side_state.position is not None
        if engine._is_ema21_strategy():
            risk = str(entry_price - float(stop))
        engine.restore_open_position(
            side,
            quantity,
            entry_price,
            entry_time,
            float(stop),
            float(trigger),
            float(risk),
        )
        if not already_restored:
            _restore_ema21_trailing(engine, side, alerts)
            engine._restore_exit_intent(side_state.position)
        side_state.order_submission_uncertain = False
        engine.total_entries = max(
            engine.total_entries,
            sum(row.get("category") == "ENTRY" for row in alerts),
        )
        if open_orders is None and not already_restored:
            engine._record_alert(
                _now_ist_naive(), "RISK",
                f"{side} restored position without broker order confirmation for {symbol}; "
                "check protective SL immediately",
            )
        if open_orders is not None and not already_restored and side_state.position.pending_exit is None:
            protective_orders = [
                order for order in open_orders
                if str(order.get("symbol") or "") == symbol
                and str(order.get("action") or order.get("side") or "").upper() == "SELL"
                and engine._is_strategy_order(order, _alert_order_ids(alerts))
            ]
            restored_position = side_state.position
            matching_protective = None
            if len(protective_orders) == 1:
                order = protective_orders[0]
                try:
                    order_trigger = float(order.get("trigger_price") or order.get("trigger") or 0)
                    order_quantity = int(float(order.get("quantity") or order.get("qty") or 0))
                except (TypeError, ValueError, OverflowError):
                    order_trigger, order_quantity = 0, 0
                order_id = str(order.get("orderid") or order.get("order_id") or "")
                if order_id and np.isfinite(order_trigger) and order_trigger > 0 and order_quantity == quantity:
                    matching_protective = order
                    restored_position.protective_stop_order_id = order_id
                    engine._adopt_higher_stop(restored_position, order_trigger)
                    if order_trigger + 1e-9 < restored_position.option_stop_level:
                        restored_position.protective_stop_retry_at = _now_ist_naive()
            if matching_protective is None:
                engine._place_protective_stop(side, restored_position, entry_time)
        logger.info("restored open %s position from Angel One: %s qty=%s", side, symbol, quantity)

    for order in open_orders or []:
        symbol = str(order.get("symbol") or "")
        action = str(order.get("action") or order.get("side") or "").upper()
        if not symbol or action != "BUY":
            continue
        if not engine._is_strategy_order(order, _alert_order_ids(alerts)):
            continue
        try:
            _, _, _, side = _parse_option_symbol(symbol)
        except ValueError:
            continue
        side_state = engine._side_state(side)
        owned_symbols = {
            getattr(side_state, "option_symbol", None),
            engine.state.ce_symbol if side == "CE" else engine.state.pe_symbol,
        }
        owned_symbols.discard(None)
        if not owned_symbols or symbol not in owned_symbols:
            logger.warning("ignoring unrelated open BUY order during restore: %s", symbol)
            continue
        if side_state.position is not None or side_state.pending_entry is not None:
            continue

        quantity = int(float(order.get("quantity") or order.get("qty") or 0))
        trigger = float(
            order.get("trigger_price")
            or order.get("trigger")
            or order.get("price")
            or 0
        )
        limit_price = float(order.get("price") or trigger or 0)
        order_id = str(order.get("orderid") or order.get("order_id") or "")
        if quantity <= 0 or trigger <= 0 or not order_id:
            logger.warning("could not restore incomplete open order for %s: %s", symbol, order)
            continue

        risk_points = max(float(engine.cfg.max_option_risk_points), engine.cfg.option_tick_size)
        side_state.option_symbol = symbol
        side_state.order_submission_uncertain = False
        pending_created_at = datetime.now()
        for alert in reversed(alerts):
            if (
                alert.get("category") == "PENDING_ENTRY"
                and symbol in str(alert.get("message") or "")
            ):
                try:
                    pending_created_at = datetime.fromisoformat(str(alert["timestamp"]))
                except (KeyError, TypeError, ValueError):
                    pass
                break
        side_state.pending_entry = PendingEntry(
            signal=Signal.BUY_CE if side == "CE" else Signal.BUY_PE,
            created_at=pending_created_at,
            option_symbol=symbol,
            quantity=quantity,
            option_trigger_level=trigger,
            option_stop_level=trigger - risk_points,
            trigger_candle_high=trigger,
            trigger_candle_low=trigger,
            order_id=order_id,
        )
        logger.info(
            "restored open %s entry order from Angel One: %s qty=%s trigger=%.2f limit=%.2f",
            side, symbol, quantity, trigger, limit_price,
        )

    # Ensure counter reflects actual ENTRY fills from CSV, even if no open positions exist
    entry_count = sum(row.get("category") == "ENTRY" for row in alerts)
    engine.total_entries = max(engine.total_entries, entry_count)
    print(f"[RESTORE] post-restore: total_entries={engine.total_entries} from {entry_count} ENTRY records in CSV")
    logger.info("post-restore: total_entries=%d from %d ENTRY records in CSV", 
                engine.total_entries, entry_count)


def _clear_positions_missing_from_broker(
    engines: list[BaseStrategyEngine],
    broker: AngelOneBroker,
) -> None:
    """Drop local positions only after a successful broker position-book read."""
    now = _now_ist_naive()
    pending_sides = set()
    for engine in engines:
        for side in ("CE", "PE"):
            side_state = engine._side_state(side)
            if (
                side_state.position is not None
                and side_state.position.pending_exit is not None
                and engine._reconcile_exit_order(side_state, now)
            ):
                pending_sides.add((id(engine), side))
    try:
        broker_positions = broker.get_position_book()
    except Exception as exc:
        logger.warning("position cleanup unavailable: %s", exc)
        return
    if broker_positions is None or not getattr(broker, "position_book_available", True):
        return
    quantities = {}
    for position in broker_positions:
        if not isinstance(position, dict):
            continue
        symbol = str(position.get("symbol") or "")
        try:
            quantity = position.get("quantity")
            quantities[symbol] = int(float(quantity)) if quantity is not None else None
        except (TypeError, ValueError):
            quantities[symbol] = None
    for engine in engines:
        for side in ("CE", "PE"):
            if (id(engine), side) in pending_sides:
                continue
            side_state = engine._side_state(side)
            position = side_state.position
            if position is None:
                continue
            quantity = quantities.get(position.option_symbol, 0)
            if quantity is None or quantity < 0:
                continue
            if quantity > 0:
                if not getattr(engine.broker, "requires_position_reconciliation", False):
                    continue
                if position.pending_exit is None and quantity < position.quantity:
                    engine._reconcile_reduced_position(side, position, quantity, now)
                    continue
                if position.protective_stop_order_id:
                    try:
                        status = broker.get_order_status(position.protective_stop_order_id)
                    except Exception as exc:
                        logger.warning("protective stop reconciliation unavailable: %s", exc)
                        continue
                    order_status = str(status.get("order_status") or status.get("status") or "").lower()
                    if order_status not in {"cancelled", "canceled", "rejected", "failed"}:
                        continue
                    position.protective_stop_order_id = None
                if quantity >= position.quantity:
                    engine._place_protective_stop(side, position, now)
                continue
            if position.protective_stop_order_id:
                try:
                    order_id = position.protective_stop_order_id
                    status = broker.get_order_status(order_id)
                    closed = {"complete", "filled", "executed", "cancelled", "canceled", "rejected", "failed"}
                    order_status = str(status.get("order_status") or status.get("status") or "").lower()
                    if order_status not in closed:
                        broker.cancel_order(order_id)
                        status = broker.get_order_status(order_id)
                        order_status = str(status.get("order_status") or status.get("status") or "").lower()
                    if order_status not in closed:
                        engine._record_alert(
                            now, "RISK",
                            f"{side} broker position is flat but protective SL {order_id} "
                            "is not confirmed closed; setup monitoring remains blocked",
                        )
                        continue
                    if (
                        order_status in {"complete", "filled", "executed"}
                        and position.pending_exit is None
                    ):
                        try:
                            fill_price = float(
                                status.get("average_price") or position.option_stop_level
                            )
                        except (TypeError, ValueError, OverflowError):
                            fill_price = position.option_stop_level
                        # Book the broker-side stop through the normal exit path so
                        # realized P&L and the losing-trade cap include this loss.
                        engine._complete_position_exit(
                            side_state, now, position.quantity, fill_price,
                            f"Protective SL {order_id} filled at broker",
                            is_hard_sl=not (engine._is_hd_strategy() and position.breakeven_armed),
                        )
                except Exception as exc:
                    logger.warning(
                        "could not cancel stale protective stop %s: %s",
                        position.protective_stop_order_id, exc,
                    )
                    continue
            side_state.position = None
            _reset_signal_state(engine, side_state)
            engine._record_alert(
                now, "EXIT_RECONCILED",
                f"{side} broker confirmed flat for {position.option_symbol}; "
                "protective stop closed, returned to setup monitoring",
            )


def _poll_position_ticks(
    engines: list[BaseStrategyEngine],
    broker: AngelOneBroker,
    on_tick: Optional[Callable[[BaseStrategyEngine, str, str, float, datetime], None]] = None,
) -> set[int]:
    subscriptions: dict[str, list[tuple[BaseStrategyEngine, str, object]]] = {}
    for engine in engines:
        for side in ("CE", "PE"):
            position = engine._side_state(side).position
            if position is not None:
                subscriptions.setdefault(position.option_symbol, []).append((engine, side, position))
    processed = set()
    for symbol, positions in subscriptions.items():
        try:
            ltp = broker.get_ltp(symbol)
        except Exception as exc:
            logger.warning("tick quote failed for %s: %s", symbol, exc)
            continue
        if ltp <= 0:
            continue
        tick_time = _now_ist_naive()
        labels = ",".join(side for _, side, _ in positions)
        print(f"[TICK] {tick_time} side={labels} symbol={symbol} ltp={float(ltp):.2f}")
        _persist_tick_monitoring(symbol, float(ltp), tick_time, labels)
        for engine, side, position in positions:
            engine.process_tick(side, float(ltp), tick_time)
            processed.add(id(position))
            if on_tick is not None:
                on_tick(engine, side, symbol, float(ltp), tick_time)
    return processed


def _reconcile_pending_entry_fills(
    engines: list[BaseStrategyEngine],
    broker: AngelOneBroker,
    trading_day: date,
) -> None:
    """Promote broker-filled pending entries before the next tick is handled."""
    has_pending_entries = any(
        engine._side_state(side).pending_entry is not None
        for engine in engines
        for side in ("CE", "PE")
    )
    if not has_pending_entries:
        return

    for engine in engines:
        for side in ("CE", "PE"):
            pending = engine._side_state(side).pending_entry
            order_id = getattr(pending, "order_id", None) if pending is not None else None
            if pending is None or not order_id:
                continue
            now = _now_ist_naive()
            if engine._is_ema21_strategy() and now.time() >= engine.cfg.entry_cutoff:
                if engine._cancel_pending_entry_order(side, pending, now):
                    side_state = engine._side_state(side)
                    side_state.pending_entry = None
                    _reset_signal_state(engine, side_state)
                    engine._record_alert(
                        now,
                        "CANCEL",
                        f"{side} pending entry cancelled at entry cutoff "
                        f"{engine.cfg.entry_cutoff.strftime('%H:%M')}",
                    )
                continue
            try:
                status = broker.get_order_status(order_id)
            except Exception as exc:
                logger.warning(
                    "pending order status failed for %s %s: %s",
                    side, order_id, exc,
                )
                continue
            order_status = str(
                status.get("order_status") or status.get("status") or ""
            ).lower()
            filled_quantity = engine._entry_filled_quantity(pending, status)
            if order_status in {"cancelled", "canceled", "rejected", "failed"} and filled_quantity <= 0:
                engine._record_alert(
                    datetime.now(), "CANCEL",
                    f"{side} entry order {order_status} before tick activation",
                )
                side_state = engine._side_state(side)
                side_state.pending_entry = None
                _reset_signal_state(engine, side_state)
                continue
            if order_status not in {"complete", "filled", "executed"}:
                if filled_quantity <= 0:
                    continue
                if order_status not in {"cancelled", "canceled", "rejected", "failed"}:
                    # Part-filled entry: cancel the remainder, then protect what filled.
                    closed_status = engine._close_partial_entry(side, pending, now)
                    if closed_status is None:
                        continue

            # Reuse broker position reconciliation so the local Position and
            # protective stop are established before the first live tick.
            _restore_open_positions(engine, broker, trading_day)
            position = engine._side_state(side).position
            if position is not None:
                engine._side_state(side).pending_entry = None
                engine._record_alert(
                    datetime.now(), "ENTRY",
                    f"Entered {side} {pending.option_symbol} @ {position.entry_price:.2f}, "
                    f"qty={position.quantity}, trigger={pending.option_trigger_level:.2f}, "
                    f"SL={pending.option_stop_level:.2f}, option_risk={position.option_risk_points:.2f}, "
                    f"order_id={order_id}; tick monitoring activated",
                )


def _seconds_until_market_open(cfg: StrategyConfig, now: Optional[datetime] = None) -> float:
    """Return the wait until the next weekday market open."""
    current = now or datetime.now()
    next_open = datetime.combine(current.date(), cfg.market_open)
    if current >= next_open or current.weekday() >= 5:
        next_open += timedelta(days=1)
    while next_open.weekday() >= 5:
        next_open += timedelta(days=1)
    return max(1.0, (next_open - current).total_seconds())


def _normalize_history_df(df: pd.DataFrame) -> pd.DataFrame:
    """Convert an Angel One history DataFrame into canonical columns."""
    out = df.copy()
    if isinstance(out.index, pd.DatetimeIndex):
        index_name = out.index.name or "datetime"
        out = out.reset_index().rename(columns={index_name: "datetime"})
    out.columns = [str(c).lower() for c in out.columns]
    if "datetime" not in out.columns:
        for candidate in ("timestamp", "time", "date"):
            if candidate in out.columns:
                out = out.rename(columns={candidate: "datetime"})
                break
    if "datetime" not in out.columns:
        raise RuntimeError(f"history frame missing datetime column: {list(out.columns)}")

    timestamps = pd.to_datetime(out["datetime"])
    if timestamps.dt.tz is not None:
        timestamps = timestamps.dt.tz_convert(ZoneInfo("Asia/Kolkata"))
    out["datetime"] = timestamps.dt.tz_localize(None)
    required = {"datetime", "open", "high", "low", "close", "volume"}
    missing = required - set(out.columns)
    if missing:
        if missing == {"volume"}:
            out["volume"] = 0.0
        else:
            raise RuntimeError(f"history frame missing columns: {sorted(missing)}")

    out = out[["datetime", "open", "high", "low", "close", "volume"]]
    out[["open", "high", "low", "close", "volume"]] = out[
        ["open", "high", "low", "close", "volume"]
    ].apply(pd.to_numeric, errors="coerce")
    ohlc = ["open", "high", "low", "close"]
    valid = out["datetime"].notna() & np.isfinite(out[ohlc]).all(axis=1)
    valid &= out["high"].ge(out[["open", "close"]].max(axis=1))
    valid &= out["low"].le(out[["open", "close"]].min(axis=1))
    out = out.loc[valid]
    out["volume"] = out["volume"].fillna(0.0)
    return out.sort_values("datetime").reset_index(drop=True)


def _parse_option_symbol(symbol: str) -> tuple[str, str, int, str]:
    """Parse <ROOT><DDMMMYY><STRIKE><CE|PE> option symbols."""
    m = re.match(r"^(.*?)(\d{2}[A-Z]{3}\d{2})(\d+)(CE|PE)$", symbol)
    if not m:
        raise ValueError(f"Unrecognized option symbol format: {symbol}")
    root, expiry_code, strike_str, option_type = m.groups()
    return root, expiry_code, int(strike_str), option_type


def _build_option_symbol(root: str, expiry_code: str, strike: int, option_type: str) -> str:
    return f"{root}{expiry_code}{strike}{option_type}"


def _strike_offsets(max_steps: int = 8) -> list[int]:
    """Return 0, +1, -1, +2, -2, ... for nearby strike probing."""
    out = [0]
    for step in range(1, max_steps + 1):
        out.extend([step, -step])
    return out


def _resolve_option_pair_history(
    broker: AngelOneBroker,
    ce_symbol: str,
    pe_symbol: str,
    exchange: str,
    interval: str,
    start_date: str,
    end_date: str,
    strike_step: int,
    max_steps: int = 8,
) -> tuple[pd.DataFrame, pd.DataFrame, str, str, int]:
    """Try ATM and nearby strikes; return first CE/PE pair that has history."""
    ce_root, ce_exp, ce_strike, ce_type = _parse_option_symbol(ce_symbol)
    pe_root, pe_exp, pe_strike, pe_type = _parse_option_symbol(pe_symbol)
    if ce_root != pe_root or ce_exp != pe_exp or ce_type != "CE" or pe_type != "PE":
        raise RuntimeError(
            f"Cannot resolve pair for symbols CE={ce_symbol} PE={pe_symbol}"
        )
    base_strike = ce_strike
    if pe_strike != base_strike:
        base_strike = int(round((ce_strike + pe_strike) / 2))

    last_exc: Optional[Exception] = None
    for off in _strike_offsets(max_steps=max_steps):
        strike = base_strike + off * strike_step
        ce_try = _build_option_symbol(ce_root, ce_exp, strike, "CE")
        pe_try = _build_option_symbol(pe_root, pe_exp, strike, "PE")
        try:
            ce_df = _fetch_history_df(broker, ce_try, exchange, interval, start_date, end_date)
            pe_df = _fetch_history_df(broker, pe_try, exchange, interval, start_date, end_date)
            if ce_df.empty or pe_df.empty:
                continue
            return ce_df, pe_df, ce_try, pe_try, off
        except Exception as exc:
            last_exc = exc
            continue

    if last_exc is not None:
        raise RuntimeError(str(last_exc))
    raise RuntimeError(f"No option history available for {ce_symbol}/{pe_symbol}")


# ===============================================================
#  Live feed runner
# ===============================================================


class _LivePositionCandleSupport:
    def _init_live_history_cache(self) -> None:
        self._option_history_cache = {}
        self._option_history_cache_day = datetime.now().date()

    def _fetch_cached_option_history(self, symbol: str) -> pd.DataFrame:
        today = datetime.now().date()
        if getattr(self, "_option_history_cache_day", None) != today:
            self._init_live_history_cache()
        cached = self._option_history_cache.get(symbol)
        start = today if cached is not None else today - timedelta(days=self.lookback_days)
        raw = self.broker.fetch_history(
            symbol=symbol,
            exchange=self.cfg.exchange_options,
            interval=f"{self.cfg.timeframe_minutes}m",
            start_date=start.strftime("%Y-%m-%d"),
            end_date=today.strftime("%Y-%m-%d"),
        )
        fresh = _normalize_history_df(raw)
        if fresh.empty:
            raise RuntimeError(f"No history data for {symbol}")
        merged = pd.concat([cached, fresh], ignore_index=True) if cached is not None else fresh
        merged = merged.drop_duplicates(subset="datetime", keep="last").sort_values("datetime").reset_index(drop=True)
        self._option_history_cache[symbol] = merged
        return merged.copy()

    def _fetch_option_history_with_retry(self, symbol: str) -> pd.DataFrame:
        for attempt, delay in enumerate((5, 15, None)):
            try:
                data = self._fetch_option_history(symbol)
                if data.empty:
                    raise RuntimeError(f"Empty option history for {symbol}")
                return data
            except Exception as exc:
                message = str(exc).lower().replace("-", " ")
                rate_limited = any(marker in message for marker in (
                    "429", "rate limit", "too many requests", "throttl", "rate exceeded",
                ))
                if delay is None or rate_limited:
                    raise
                logger.warning(
                    "option history retry %s/2 for %s in %ss: %s",
                    attempt + 1, symbol, delay, exc,
                )
                if self._wait_with_countdown(delay, "History retry"):
                    return pd.DataFrame()
        return pd.DataFrame()

    def _init_live_position_candles(self) -> None:
        self._live_position_candles: dict[tuple[int, str], dict[str, object]] = {}
        self._live_position_bars: set[tuple[int, str, datetime]] = set()

    def _observe_position_tick(
        self,
        engine: BaseStrategyEngine,
        side: str,
        symbol: str,
        ltp: float,
        tick_time: datetime,
    ) -> None:
        is_ema21 = getattr(engine, "_is_ema21_strategy", None)
        if not callable(is_ema21) or not is_ema21():
            return
        side_state = engine._side_state(side)
        position = side_state.position
        key = (id(engine), side)
        if position is None or position.option_symbol != symbol:
            getattr(self, "_live_position_candles", {}).pop(key, None)
            return

        timeframe = max(1, int(engine.cfg.timeframe_minutes))
        candle_time = tick_time.replace(
            minute=(tick_time.minute // timeframe) * timeframe,
            second=0,
            microsecond=0,
        )
        candles = getattr(self, "_live_position_candles", None)
        if candles is None:
            self._init_live_position_candles()
            candles = self._live_position_candles
        current = candles.get(key)
        if current is not None and current["position_id"] != id(position):
            candles.pop(key, None)
            current = None
        if current is not None and current["datetime"] < candle_time:
            self._process_live_position_candle(engine, side, current)
            candles.pop(key, None)
            if side_state.position is None:
                return
            current = None

        if current is None:
            candles[key] = {
                "position_id": id(position),
                "symbol": symbol,
                "datetime": candle_time,
                "open": float(ltp),
                "high": float(ltp),
                "low": float(ltp),
                "close": float(ltp),
            }
            return

        current["high"] = max(float(current["high"]), float(ltp))
        current["low"] = min(float(current["low"]), float(ltp))
        current["close"] = float(ltp)

    def _finalize_live_position_candles(self, now: datetime) -> None:
        candles = getattr(self, "_live_position_candles", {})
        engines = {id(engine): engine for engine in self._engines_for_live_candles()}
        for key, candle in list(candles.items()):
            engine = engines.get(key[0])
            if engine is None:
                candles.pop(key, None)
                continue
            timeframe = max(1, int(engine.cfg.timeframe_minutes))
            candle_time = candle["datetime"]
            if candle_time + timedelta(minutes=timeframe) > now:
                continue
            candles.pop(key, None)
            self._process_live_position_candle(engine, key[1], candle)

    def _engines_for_live_candles(self) -> list[BaseStrategyEngine]:
        if hasattr(self, "engines"):
            return [engine for _, engine in self.engines]
        engine = getattr(self, "engine", None)
        return [engine] if engine is not None else []

    def _consume_live_position_bar(
        self,
        engine: BaseStrategyEngine,
        side: str,
        row: pd.Series,
    ) -> bool:
        candle_time = row["datetime"]
        if hasattr(candle_time, "to_pydatetime"):
            candle_time = candle_time.to_pydatetime()
        live_bars = getattr(self, "_live_position_bars", set())
        key = (id(engine), side, candle_time)
        if key not in live_bars:
            return False
        live_bars.discard(key)
        return True

    def _process_live_position_candle(
        self,
        engine: BaseStrategyEngine,
        side: str,
        candle: dict[str, object],
    ) -> None:
        side_state = engine._side_state(side)
        position = side_state.position
        if (
            position is None
            or position.option_symbol != candle["symbol"]
            or not engine._is_ema21_strategy()
        ):
            return

        candle_time = candle["datetime"]
        last_time = self._last_bar_time.get(side)
        if last_time is not None and candle_time <= last_time:
            return

        close = float(candle["close"])
        previous_ema = side_state.last_ema21
        if previous_ema is None:
            logger.warning(
                "cannot evaluate live EMA21 candle for %s: no prior EMA value",
                candle["symbol"],
            )
            return
        alpha = 2.0 / (max(1, int(engine.cfg.ema_period)) + 1.0)
        ema21 = float(previous_ema) + alpha * (close - float(previous_ema))

        def next_ema(previous: Optional[float], period: int) -> Optional[float]:
            if previous is None:
                return None
            factor = 2.0 / (max(1, int(period)) + 1.0)
            return float(previous) + factor * (close - float(previous))

        row = pd.Series(
            {
                "datetime": candle_time,
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": close,
                "volume": 0.0,
                "ema21": ema21,
                "ema13": next_ema(side_state.last_ema13, engine.cfg.ema_fast),
                "ema20": next_ema(side_state.last_ema20, engine.cfg.ema_mid),
                "ema50": next_ema(side_state.last_ema50, engine.cfg.ema_slow),
                "rsi3": side_state.last_rsi,
            }
        )
        engine.process_option_candle(
            side,
            row,
            None,
            allow_entries=False,
        )
        _persist_candle_monitoring(
            str(position.option_symbol), row, engine.cfg.timeframe_minutes, ema21
        )
        _persist_setup_status_monitoring(engine, side, side_state, row)

        if hasattr(self, "engines"):
            live_bars = getattr(self, "_live_position_bars", None)
            if live_bars is None:
                self._init_live_position_candles()
                live_bars = self._live_position_bars
            live_bars.add((id(engine), side, candle_time))
        else:
            self._last_bar_time[side] = candle_time
            _save_runner_checkpoint(
                self._checkpoint_day,
                engine.cfg.option_index_symbol,
                engine.strategy_name,
                self._last_bar_time,
            )


class LiveFeedRunner(_LivePositionCandleSupport):
    """Polls Angel One history at candle boundaries and drives the engine."""

    def __init__(
        self,
        engine: BaseStrategyEngine,
        broker: AngelOneBroker,
        cfg: StrategyConfig,
        lookback_days: int = 5,
        poll_slack_seconds: int = 5,
    ) -> None:
        self.engine = engine
        self.broker = broker
        self.cfg = cfg
        self.lookback_days = lookback_days
        self.poll_slack_seconds = poll_slack_seconds
        self._stop = threading.Event()
        self._last_bar_time: dict[str, Optional[datetime]] = {"CE": None, "PE": None}
        self._init_live_position_candles()
        self._startup_baselined: set[str] = set()
        self._checkpoint_day = datetime.now().date()
        self._checkpoint = _load_runner_checkpoint(
            self._checkpoint_day,
            self.cfg.option_index_symbol,
            getattr(self.engine, "strategy_name", "unknown"),
        )
        self._last_bar_time.update(self._checkpoint)
        self._last_monitoring_candle: Optional[datetime] = None
        self._shown_alert_times: dict[str, Optional[datetime]] = {"ENTRY": None, "EXIT": None}

    def stop(self) -> None:
        self._stop.set()

    def _try_lock_atm(self, now: datetime) -> None:
        engine = self.engine
        was_locked = engine.state.atm_locked
        if not was_locked:
            if _restore_atm_lock(engine, now.date()):
                was_locked = True
                _restore_open_positions(engine, self.broker, now.date())
            elif _restore_atm_lock_from_positions(engine, self.broker, now.date()):
                was_locked = True
                _restore_open_positions(engine, self.broker, now.date())

        if engine._is_hd_strategy():
            lock_ts = _scheduled_hd_lock_time(now, self.cfg.atm_lock_time)
            if lock_ts is None:
                return
            if was_locked:
                last_lock = engine.state.atm_locked_at or datetime.combine(
                    now.date(),
                    self.cfg.atm_lock_time,
                )
                if lock_ts <= last_lock:
                    return
                _restore_open_positions(engine, self.broker, now.date())
            force_refresh = was_locked
        else:
            if was_locked or now.time() < self.cfg.atm_lock_time:
                return
            lock_ts = datetime.combine(now.date(), self.cfg.atm_lock_time)
            force_refresh = False

        previous_symbols = (engine.state.ce_symbol, engine.state.pe_symbol)
        try:
            spot_ltp = self.broker.get_ltp(self.cfg.spot_symbol)
        except Exception as exc:
            logger.warning("spot LTP fetch failed while locking ATM: %s", exc)
            return
        if not spot_ltp:
            logger.warning("spot LTP came back 0/None — will retry next poll")
            return
        engine.on_day_transition_if_needed(lock_ts)
        engine.lock_atm_for_day(
            lock_ts,
            float(spot_ltp),
            force_refresh=force_refresh,
        )
        if engine.state.atm_locked and engine.state.atm_locked_at == lock_ts:
            _persist_atm_lock(engine, float(spot_ltp))
            _restore_open_positions(engine, self.broker, now.date())
            current_symbols = (engine.state.ce_symbol, engine.state.pe_symbol)
            for side, old_symbol, new_symbol in zip(
                ("CE", "PE"),
                previous_symbols,
                current_symbols,
            ):
                if old_symbol != new_symbol:
                    self._last_bar_time[side] = None
                    self._startup_baselined.discard(side)

    def _fetch_option_history(self, option_symbol: str) -> pd.DataFrame:
        today = datetime.now().date()
        base = self._fetch_cached_option_history(option_symbol)
        if base.empty:
            return base
        base = add_indicators(base.reset_index(drop=True), self.cfg)
        session_start = datetime.combine(today, self.cfg.market_open)
        session_end = datetime.combine(today, self.cfg.market_close)
        # Make session times tz-aware if broker data is tz-aware (to avoid comparison errors)
        if base["datetime"].dt.tz is not None:
            import pytz
            tz = base["datetime"].dt.tz
            session_start = pytz.UTC.localize(session_start).astimezone(tz)
            session_end = pytz.UTC.localize(session_end).astimezone(tz)
        base = base[(base["datetime"] >= session_start) & (base["datetime"] < session_end)]
        return base.reset_index(drop=True)

    def _seconds_until_next_boundary(self) -> float:
        now = datetime.now()
        tf = self.cfg.timeframe_minutes
        boundary_min = ((now.minute // tf) + 1) * tf
        next_ts = now.replace(second=5, microsecond=0)
        if boundary_min >= 60:
            next_ts = next_ts.replace(minute=0) + timedelta(hours=1)
        else:
            next_ts = next_ts.replace(minute=boundary_min)
        return max(1.0, (next_ts - now).total_seconds())

    def _process_new_bars_for_side(self, side: str, data: pd.DataFrame) -> None:
        if data.empty:
            return
        now = datetime.now()
        tf_delta = timedelta(minutes=self.cfg.timeframe_minutes)
        closed = data[data["datetime"] + tf_delta <= now]
        if closed.empty:
            return

        last_ts = self._last_bar_time.get(side)
        if side not in self._startup_baselined:
            _cancel_stale_ema21_pending(self.engine, self.broker, side, closed)
            if last_ts is None:
                warmup = closed.iloc[:-1]
            else:
                warmup = closed[closed["datetime"] <= last_ts]
            for i, (_, row) in enumerate(warmup.iterrows()):
                pos_in_full = data.index.get_loc(row.name)
                prev_row = data.iloc[pos_in_full - 1] if pos_in_full > 0 else None
                self.engine.process_option_candle(
                    side,
                    row,
                    prev_row,
                    allow_entries=False,
                    preserve_setup_state=True,
                )
            self._startup_baselined.add(side)
            logger.info(
                "warmed %s through %s without entries; processing new closed bars normally",
                side,
                warmup["datetime"].iloc[-1] if not warmup.empty else "start of session",
            )
            if last_ts is None:
                closed = closed.iloc[-1:]
        if last_ts is not None:
            closed = closed[closed["datetime"] > last_ts]
            if closed.empty:
                return

        for i, (_, row) in enumerate(closed.iterrows()):
            row_idx = row.name if hasattr(row, "name") else None
            prev_row: Optional[pd.Series] = None
            if row_idx is None:
                first_idx = closed.index[0]
                pos_in_full = data.index.get_loc(first_idx) + i
            else:
                pos_in_full = data.index.get_loc(row_idx)
            if pos_in_full > 0:
                prev_row = data.iloc[pos_in_full - 1]
            self.engine.process_option_candle(side, row, prev_row)
            _persist_candle_monitoring(
                str(self.engine._side_state(side).option_symbol or side),
                row,
                self.cfg.timeframe_minutes,
                row.get("ema21"),
            )
            _persist_setup_status_monitoring(
                self.engine,
                side,
                self.engine._side_state(side),
                row,
            )
            ts = row["datetime"]
            self._last_bar_time[side] = (
                ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
            )
            _save_runner_checkpoint(
                self._checkpoint_day,
                self.cfg.option_index_symbol,
                self.engine.strategy_name,
                self._last_bar_time,
            )
            if not self.engine.verbose:
                logger.info(
                    "processed %s bar %s O=%.2f H=%.2f L=%.2f C=%.2f",
                    side, self._last_bar_time[side],
                    row["open"], row["high"], row["low"], row["close"],
                )

    def _poll_once(self) -> None:
        now = datetime.now()
        spot_data: Optional[pd.DataFrame] = None
        try:
            start_date = (now.date() - timedelta(days=1)).strftime("%Y-%m-%d")
            end_date = now.date().strftime("%Y-%m-%d")
            raw_spot = self.broker.fetch_history(
                symbol=self.cfg.spot_symbol,
                exchange=self.cfg.exchange_spot,
                interval=f"{self.cfg.timeframe_minutes}m",
                start_date=start_date,
                end_date=end_date,
            )
            spot_data = add_indicators(_normalize_history_df(raw_spot), self.cfg)
            if not spot_data.empty:
                closed_spot = spot_data[
                    spot_data["datetime"] + timedelta(minutes=self.cfg.timeframe_minutes) <= now
                ]
                if not closed_spot.empty:
                    latest = closed_spot.iloc[-1]
                    candle_time = pd.to_datetime(latest["datetime"])
                else:
                    latest = None
                    candle_time = None
                if latest is not None:
                    self._last_monitoring_candle = candle_time.to_pydatetime()
        except Exception as exc:
            logger.warning("spot monitoring history failed: %s", exc)
        self._try_lock_atm(now)
        if not self.engine.state.atm_locked:
            return
        # Reconcile on every startup/poll boundary so a fresh container can
        # immediately rebuild local positions from the broker before ticking.
        _restore_open_positions(self.engine, self.broker, now.date())

        for side, symbol in (
            ("CE", self.engine.state.ce_symbol),
            ("PE", self.engine.state.pe_symbol),
        ):
            if not symbol:
                continue
            try:
                data = self._fetch_option_history_with_retry(symbol)
                data = _attach_spot_ema_context(data, spot_data)
            except Exception as exc:
                logger.warning("history fetch failed for %s %s: %s", side, symbol, exc)
                continue
            self._process_new_bars_for_side(side, data)

    def _wait_with_countdown(
        self,
        seconds: float,
        label: str = "Next candle",
        poll_active_ticks: bool = True,
    ) -> bool:
        import sys
        deadline = monotonic() + seconds
        while not self._stop.is_set():
            poll_started = monotonic()
            remaining = deadline - poll_started
            if remaining <= 0:
                break
            if poll_active_ticks:
                self._poll_active_ticks()
            remaining = max(0.0, deadline - monotonic())
            mins, secs = divmod(int(remaining), 60)
            sys.stdout.write(f"\r⏳ {label} in {mins:02d}:{secs:02d} ")
            sys.stdout.flush()
            pause = min(remaining, max(0.0, 1.0 - (monotonic() - poll_started)))
            if self._stop.wait(pause):
                sys.stdout.write("\r" + " " * 30 + "\r")
                sys.stdout.flush()
                return True
        sys.stdout.write("\r" + " " * 30 + "\r")
        sys.stdout.flush()
        return False

    def _poll_active_ticks(self) -> None:
        now = _now_ist_naive()
        engine_cfg = getattr(self.engine, "cfg", None)
        force_square_off = getattr(engine_cfg, "force_square_off", time(15, 10))
        if now.time() >= force_square_off:
            for side in ("CE", "PE"):
                self.engine.force_square_off_side(
                    self.engine._side_state(side), now
                )
        processed_positions = _poll_position_ticks(
            [self.engine], self.broker, self._observe_position_tick
        )
        if any(
            getattr(self.engine._side_state(side), "order_submission_uncertain", False)
            for side in ("CE", "PE")
        ):
            _restore_open_positions(self.engine, self.broker, now.date())
        _reconcile_pending_entry_fills([self.engine], self.broker, now.date())
        _clear_positions_missing_from_broker([self.engine], self.broker)
        active_symbols: dict[str, list[tuple[str, object]]] = {}
        for side in ("CE", "PE"):
            side_state = self.engine._side_state(side)
            if side_state.position is not None:
                if id(side_state.position) in processed_positions:
                    continue
                symbol = side_state.position.option_symbol
            elif side_state.pending_entry is not None:
                symbol = side_state.pending_entry.option_symbol
            elif getattr(side_state, "setup_active", False):
                symbol = side_state.option_symbol
            else:
                continue
            if not symbol:
                continue
            active_symbols.setdefault(symbol, []).append((side, side_state))

        for symbol, subscriptions in active_symbols.items():
            try:
                ltp = self.broker.get_ltp(symbol)
            except Exception as exc:
                logger.warning("tick quote failed for %s: %s", symbol, exc)
                continue
            if ltp > 0:
                tick_time = _now_ist_naive()
                active_subscriptions = [
                    (side, side_state)
                    for side, side_state in subscriptions
                    if side_state.position is not None
                ]
                if active_subscriptions:
                    labels = ",".join(side for side, _ in active_subscriptions)
                    print(f"[TICK] {tick_time} side={labels} symbol={symbol} ltp={float(ltp):.2f}")
                    _persist_tick_monitoring(symbol, float(ltp), tick_time, labels)
                for side, side_state in subscriptions:
                    if side_state.position is not None:
                        self.engine.process_tick(side, float(ltp), tick_time)
                        self._observe_position_tick(
                            self.engine, side, symbol, float(ltp), tick_time
                        )
                    elif getattr(side_state, "setup_active", False):
                        self.engine.process_setup_tick(side, float(ltp), tick_time)
                        if hasattr(self.engine, "signal_provider"):
                            _persist_live_setup_status_monitoring(
                                self.engine, side, side_state, tick_time
                            )

    def run_forever(self) -> None:
        logger.info(
            "LiveFeedRunner starting (spot=%s exchange=%s tf=%sm)",
            self.cfg.spot_symbol, self.cfg.exchange_spot, self.cfg.timeframe_minutes,
        )
        _load_persisted_trade_alerts(self.engine, datetime.now().date())
        
        # ── Load total_entries counter from CSV ────────────────────────────
        # Count ENTRY records to restore daily entry limit tracking
        path = _trade_alert_path(datetime.now().date(), self.engine.cfg.option_index_symbol)
        if path.exists():
            try:
                with path.open(newline="", encoding="utf-8") as handle:
                    alerts = [row for row in csv.DictReader(handle) if row.get("strategy") == self.engine.strategy_name]
                    entry_count = sum(1 for row in alerts if row.get("category") == "ENTRY")
                    self.engine.total_entries = entry_count
                    print(f"[INIT] Loaded total_entries={entry_count} from CSV")
                    logger.info("[INIT] Loaded total_entries=%d from CSV", entry_count)
            except (OSError, ValueError) as exc:
                logger.warning("[INIT] Failed to load entry count: %s", exc)
        
        _print_persisted_trade_alerts(
            self.engine.strategy_name,
            datetime.now().date(),
            self.engine.cfg.option_index_symbol,
        )

        # ── Market-hours awareness ───────────────────────────────────────
        if not self._is_market_open():
            logger.info(
                "Market is closed — will sleep and resume at next session open."
            )
            while not self._is_market_open() and not self._stop.is_set():
                wait = _seconds_until_market_open(self.cfg)
                if self._wait_with_countdown(wait, "Market opens", poll_active_ticks=False):
                    break

        while not self._stop.is_set():
            # ── Skip poll if market is closed ────────────────────────────
            if not self._is_market_open():
                sleep_for = _seconds_until_market_open(self.cfg)
                logger.debug("market closed — sleeping %.1fs", sleep_for)
                if self._wait_with_countdown(sleep_for, "Market opens", poll_active_ticks=False):
                    break
                continue
            sleep_for = self._seconds_until_next_boundary()
            logger.debug("sleeping %.1fs until next boundary", sleep_for)
            if self._wait_with_countdown(sleep_for):
                break
            try:
                self._finalize_live_position_candles(_now_ist_naive())
                self._poll_once()
                self._print_cycle_summary()
            except KeyboardInterrupt:
                break
            except Exception as exc:
                logger.exception("live loop iteration error: %s", exc)

    def _is_market_open(self) -> bool:
        """Return True if today is a weekday and current time falls within trading hours."""
        now = datetime.now()
        if now.weekday() >= 5:
            return False
        open_t = datetime.combine(now.date(), self.cfg.market_open)
        close_t = datetime.combine(now.date(), self.cfg.market_close)
        return open_t <= now < close_t

    def _format_side_status(self, side: str) -> str:
        side_state = self.engine._side_state(side)
        symbol = side_state.option_symbol or "NOT LOCKED"
        lines = [f"│ {side}: {symbol}"]

        if self.engine._is_ema21_strategy():
            ema21 = f"{side_state.last_ema21:.1f}" if side_state.last_ema21 is not None else "--"
            ltp = f"{side_state.last_close:.1f}" if side_state.last_close is not None else "--"
            lines.append(f"│     LTP={ltp}  EMA21={ema21}")
            setup_status = self.engine.signal_provider.format_setup_status(side_state)
            if setup_status:
                lines.append(f"│     Setup: {setup_status}")
            if side_state.position is not None:
                pos = side_state.position
                current_ltp = self.engine.broker.get_ltp(pos.option_symbol)
                pnl_entry = self.engine._pnl_entry_price(pos)
                unrealized_pnl = (current_ltp - pnl_entry) * pos.quantity
                lines.append(
                    f"│     Trade: LONG entry={pos.entry_price:.2f} current={current_ltp:.2f} "
                    f"SL={pos.option_stop_level:.2f} qty={pos.quantity}/{pos.initial_quantity} "
                    f"P&L={unrealized_pnl:+.2f}"
                )
                lines.append(f"│     Status: {pos.progress_status}")
                if pos.next_target_rr is not None:
                    lines.append(f"│     Next target: {pos.next_target_rr:.1f}R")
            elif side_state.pending_entry is not None:
                pending = side_state.pending_entry
                lines.append(
                    f"│     Trade: PENDING trigger={pending.option_trigger_level:.2f} "
                    f"SL={pending.option_stop_level:.2f} qty={pending.quantity}"
                )
            elif side_state.order_submission_uncertain:
                lines.append("│     Trade: ORDER UNCERTAIN - reconcile with Angel One before retry")
            else:
                lines.append("│     Trade: FLAT")
            return "\n".join(lines)

        rsi_str = f"{side_state.last_rsi:.1f}" if side_state.last_rsi is not None else "--"
        e13 = f"{side_state.last_ema13:.1f}" if side_state.last_ema13 is not None else "--"
        e20 = f"{side_state.last_ema20:.1f}" if side_state.last_ema20 is not None else "--"
        e50 = f"{side_state.last_ema50:.1f}" if side_state.last_ema50 is not None else "--"
        ltp = f"{side_state.last_close:.1f}" if side_state.last_close is not None else "--"

        if (
            side_state.last_ema13 is not None
            and side_state.last_ema20 is not None
            and side_state.last_ema50 is not None
        ):
            trend = (
                "📈 BULL"
                if (side_state.last_ema13 > side_state.last_ema20 or side_state.last_ema20 > side_state.last_ema50)
                else "📉 BEAR"
            )
        else:
            trend = "--"

        lines.append(f"│     LTP={ltp}  RSI={rsi_str}  EMA13={e13}  EMA20={e20}  EMA50={e50}  {trend}")

        setup_status = self.engine.signal_provider.format_setup_status(side_state)
        if setup_status:
            lines.append(f"│     Setup: {setup_status}")

        if side_state.position is not None:
            pos = side_state.position
            lines.append(
                f"│     Trade: 🟡 LONG  entry={pos.entry_price:.1f}  SL={pos.option_stop_level:.1f}"
                f"  qty={pos.quantity}/{pos.initial_quantity}  BE={'Y' if pos.breakeven_armed else 'N'}"
            )
        elif side_state.pending_entry is not None:
            pend = side_state.pending_entry
            lines.append(
                f"│     Trade: ⏫ PENDING BUY  trigger={pend.option_trigger_level:.1f}"
                f"  SL={pend.option_stop_level:.1f}  qty={pend.quantity}"
            )
        else:
            lines.append(f"│     Trade: — FLAT")

        return "\n".join(lines)

    def _print_cycle_summary(self) -> None:
        now = datetime.now()
        state = self.engine.state
        if not state.atm_locked:
            print(f"\n[{now.strftime('%H:%M:%S')}] Waiting for ATM lock (need spot price at {self.cfg.atm_lock_time})...")
            return

        ce_status = self._format_side_status("CE")
        pe_status = self._format_side_status("PE")

        print(f"\n┌─── {now.strftime('%H:%M:%S')} ─── Strategy Status {'─' * 30}┐")
        print(f"│ Strikes: {state.ce_symbol} / {state.pe_symbol}")
        unrealized_pnl = self.engine._get_unrealized_pnl()
        print(
            f"│ SL hits: {state.sl_hits_today}/{self.engine.risk.max_sl_per_day}"
            f"   Entries today: {self.engine.total_entries}"
            f"   PnL: {self.engine.realized_pnl + unrealized_pnl:+.1f}"
        )
        today_alerts = [
            alert for alert in self.engine.alerts
            if alert.timestamp.date() == state.trading_day
            and alert.category in ("ENTRY", "EXIT")
        ]
        for category in ("ENTRY", "EXIT"):
            matching = [alert for alert in today_alerts if alert.category == category]
            latest = matching[-1] if matching else None
            if latest is not None:
                print(f"│ Last {category.lower()}: [{latest.timestamp.strftime('%H:%M:%S')}] {latest.message}")
            else:
                print(f"│ Last {category.lower()}: --")
        if today_alerts:
            print("│ Trades today:")
            for alert in today_alerts:
                print(f"│   [{alert.timestamp.strftime('%H:%M:%S')}] {alert.category}: {alert.message}")
        print(f"├{'─' * 62}┤")
        print(ce_status)
        print(pe_status)
        print(f"└{'─' * 62}┘")


# ===============================================================
#  Multi-engine live feed runner
# ===============================================================


class MultiEngineLiveFeedRunner(_LivePositionCandleSupport):
    """Feeds same candle data to multiple independent engines."""

    def __init__(
        self,
        engines: list[tuple[str, BaseStrategyEngine]],
        broker: AngelOneBroker,
        cfg: StrategyConfig,
        lookback_days: int = 5,
        poll_slack_seconds: int = 5,
    ) -> None:
        self.engines = engines  # [(name, engine), ...]
        self.broker = broker
        self.cfg = cfg
        self.lookback_days = lookback_days
        self.poll_slack_seconds = poll_slack_seconds
        self._stop = threading.Event()
        self._last_bar_time: dict[str, Optional[datetime]] = {"CE": None, "PE": None}
        self._init_live_position_candles()
        self._startup_baselined: set[str] = set()
        self._checkpoint_day = datetime.now().date()
        self._checkpoint_strategy = "+".join(name for name, _ in self.engines)
        self._last_bar_time.update(
            _load_runner_checkpoint(
                self._checkpoint_day,
                self.cfg.option_index_symbol,
                self._checkpoint_strategy,
            )
        )

    def stop(self) -> None:
        self._stop.set()

    def _try_lock_atm(self, now: datetime) -> None:
        first_engine = self.engines[0][1]
        hd_engine = next(
            (engine for _, engine in self.engines if engine._is_hd_strategy()),
            None,
        )
        if hd_engine is not None:
            previous_symbols = (first_engine.state.ce_symbol, first_engine.state.pe_symbol)
            if not hd_engine.state.atm_locked:
                restored = _restore_atm_lock(hd_engine, now.date())
                if not restored:
                    restored = _restore_atm_lock_from_positions(
                        hd_engine,
                        self.broker,
                        now.date(),
                    )
                if restored:
                    for _, engine in self.engines:
                        _restore_open_positions(engine, self.broker, now.date())
                        if engine is not hd_engine:
                            _copy_contract_lock(hd_engine, engine)

            lock_ts = _scheduled_hd_lock_time(now, self.cfg.atm_lock_time)
            if lock_ts is None:
                return
            was_locked = hd_engine.state.atm_locked
            if was_locked:
                last_lock = hd_engine.state.atm_locked_at or datetime.combine(
                    now.date(),
                    self.cfg.atm_lock_time,
                )
                if lock_ts <= last_lock:
                    for _, engine in self.engines:
                        if engine is not hd_engine:
                            _copy_contract_lock(hd_engine, engine)
                    return
                for _, engine in self.engines:
                    _restore_open_positions(engine, self.broker, now.date())

            try:
                spot_ltp = self.broker.get_ltp(self.cfg.spot_symbol)
            except Exception as exc:
                logger.warning("spot LTP fetch failed while locking HD contracts: %s", exc)
                return
            if not spot_ltp:
                logger.warning("spot LTP came back 0/None — will retry next poll")
                return

            hd_engine.on_day_transition_if_needed(lock_ts)
            hd_engine.lock_atm_for_day(
                lock_ts,
                float(spot_ltp),
                force_refresh=was_locked,
            )
            if hd_engine.state.atm_locked and hd_engine.state.atm_locked_at == lock_ts:
                for _, engine in self.engines:
                    if engine is not hd_engine:
                        _copy_contract_lock(hd_engine, engine)
                    _restore_open_positions(engine, self.broker, now.date())
                _persist_atm_lock(hd_engine, float(spot_ltp))
                current_symbols = (
                    first_engine.state.ce_symbol,
                    first_engine.state.pe_symbol,
                )
                for side, old_symbol, new_symbol in zip(
                    ("CE", "PE"),
                    previous_symbols,
                    current_symbols,
                ):
                    if old_symbol != new_symbol:
                        self._last_bar_time[side] = None
                        self._startup_baselined.discard(side)
            return

        if first_engine.state.atm_locked:
            return
        if _restore_atm_lock(first_engine, now.date()):
            lock_ts = datetime.combine(now.date(), self.cfg.atm_lock_time)
            for _, engine in self.engines[1:]:
                engine.on_day_transition_if_needed(lock_ts)
                engine.state.ce_symbol = first_engine.state.ce_symbol
                engine.state.pe_symbol = first_engine.state.pe_symbol
                engine.state.ce.option_symbol = first_engine.state.ce_symbol
                engine.state.pe.option_symbol = first_engine.state.pe_symbol
                engine.state.atm_locked = True
            for _, engine in self.engines:
                _restore_open_positions(engine, self.broker, now.date())
            return
        if _restore_atm_lock_from_positions(first_engine, self.broker, now.date()):
            lock_ts = datetime.combine(now.date(), self.cfg.atm_lock_time)
            for _, engine in self.engines[1:]:
                engine.on_day_transition_if_needed(lock_ts)
                engine.state.ce_symbol = first_engine.state.ce_symbol
                engine.state.pe_symbol = first_engine.state.pe_symbol
                engine.state.ce.option_symbol = first_engine.state.ce_symbol
                engine.state.pe.option_symbol = first_engine.state.pe_symbol
                engine.state.atm_locked = True
            for _, engine in self.engines:
                _restore_open_positions(engine, self.broker, now.date())
            return
        if now.time() < self.cfg.atm_lock_time:
            return
        try:
            spot_ltp = self.broker.get_ltp(self.cfg.spot_symbol)
        except Exception as exc:
            logger.warning("spot LTP fetch failed while locking ATM: %s", exc)
            return
        if not spot_ltp:
            logger.warning("spot LTP came back 0/None — will retry next poll")
            return
        lock_ts = datetime.combine(now.date(), self.cfg.atm_lock_time)
        for _, engine in self.engines:
            engine.on_day_transition_if_needed(lock_ts)
            engine.lock_atm_for_day(lock_ts, float(spot_ltp))
            _restore_open_positions(engine, self.broker, now.date())
        _persist_atm_lock(first_engine, float(spot_ltp))

    def _fetch_option_history(self, option_symbol: str) -> pd.DataFrame:
        today = datetime.now().date()
        base = self._fetch_cached_option_history(option_symbol)
        if base.empty:
            return base
        base = add_indicators(base.reset_index(drop=True), self.cfg)
        session_start = datetime.combine(today, self.cfg.market_open)
        session_end = datetime.combine(today, self.cfg.market_close)
        # Make session times tz-aware if broker data is tz-aware (to avoid comparison errors)
        if base["datetime"].dt.tz is not None:
            import pytz
            tz = base["datetime"].dt.tz
            session_start = pytz.UTC.localize(session_start).astimezone(tz)
            session_end = pytz.UTC.localize(session_end).astimezone(tz)
        base = base[(base["datetime"] >= session_start) & (base["datetime"] < session_end)]
        return base.reset_index(drop=True)

    def _seconds_until_next_boundary(self) -> float:
        now = datetime.now()
        tf = self.cfg.timeframe_minutes
        boundary_min = ((now.minute // tf) + 1) * tf
        next_ts = now.replace(second=5, microsecond=0)
        if boundary_min >= 60:
            next_ts = next_ts.replace(minute=0) + timedelta(hours=1)
        else:
            next_ts = next_ts.replace(minute=boundary_min)
        return max(1.0, (next_ts - now).total_seconds())

    def _process_new_bars_for_side(self, side: str, data: pd.DataFrame) -> None:
        if data.empty:
            return
        now = datetime.now()
        tf_delta = timedelta(minutes=self.cfg.timeframe_minutes)
        closed = data[data["datetime"] + tf_delta <= now]
        if closed.empty:
            return

        last_ts = self._last_bar_time.get(side)
        if side not in self._startup_baselined:
            for _, engine in self.engines:
                _cancel_stale_ema21_pending(engine, self.broker, side, closed)
            if last_ts is None:
                warmup = closed.iloc[:-1]
            else:
                warmup = closed[closed["datetime"] <= last_ts]
            for _, row in warmup.iterrows():
                pos_in_full = data.index.get_loc(row.name)
                prev_row = data.iloc[pos_in_full - 1] if pos_in_full > 0 else None
                for _, engine in self.engines:
                    if not self._consume_live_position_bar(engine, side, row):
                        engine.process_option_candle(
                            side,
                            row,
                            prev_row,
                            allow_entries=False,
                            preserve_setup_state=True,
                        )
            self._startup_baselined.add(side)
            logger.info(
                "warmed %s through %s without entries; processing new closed bars normally",
                side,
                warmup["datetime"].iloc[-1] if not warmup.empty else "start of session",
            )
            if last_ts is None:
                closed = closed.iloc[-1:]
        if last_ts is not None:
            closed = closed[closed["datetime"] > last_ts]
            if closed.empty:
                return

        for i, (_, row) in enumerate(closed.iterrows()):
            row_idx = row.name if hasattr(row, "name") else None
            prev_row: Optional[pd.Series] = None
            if row_idx is None:
                first_idx = closed.index[0]
                pos_in_full = data.index.get_loc(first_idx) + i
            else:
                pos_in_full = data.index.get_loc(row_idx)
            if pos_in_full > 0:
                prev_row = data.iloc[pos_in_full - 1]
            for _, engine in self.engines:
                if not self._consume_live_position_bar(engine, side, row):
                    engine.process_option_candle(side, row, prev_row)
                _persist_candle_monitoring(
                    str(engine._side_state(side).option_symbol or side),
                    row,
                    self.cfg.timeframe_minutes,
                    row.get("ema21"),
                )
                _persist_setup_status_monitoring(
                    engine,
                    side,
                    engine._side_state(side),
                    row,
                )
            ts = row["datetime"]
            self._last_bar_time[side] = (
                ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
            )
            _save_runner_checkpoint(
                self._checkpoint_day,
                self.cfg.option_index_symbol,
                self._checkpoint_strategy,
                self._last_bar_time,
            )

    def _poll_once(self) -> None:
        now = datetime.now()
        start_date = (now.date() - timedelta(days=1)).strftime("%Y-%m-%d")
        end_date = now.date().strftime("%Y-%m-%d")
        spot_data: Optional[pd.DataFrame] = None
        try:
            raw_spot = self.broker.fetch_history(
                symbol=self.cfg.spot_symbol,
                exchange=self.cfg.exchange_spot,
                interval=f"{self.cfg.timeframe_minutes}m",
                start_date=start_date,
                end_date=end_date,
            )
            spot_data = add_indicators(_normalize_history_df(raw_spot), self.cfg)
        except Exception as exc:
            logger.warning("spot indicator history failed: %s", exc)
        self._try_lock_atm(now)
        first_engine = self.engines[0][1]
        if not first_engine.state.atm_locked:
            return
        for _, engine in self.engines:
            # Reconcile every startup/poll boundary so restored broker
            # positions are available to the active tick poller immediately.
            _restore_open_positions(engine, self.broker, now.date())

        for side, symbol in (
            ("CE", first_engine.state.ce_symbol),
            ("PE", first_engine.state.pe_symbol),
        ):
            if not symbol:
                continue
            try:
                data = self._fetch_option_history_with_retry(symbol)
                data = _attach_spot_ema_context(data, spot_data)
            except Exception as exc:
                logger.warning("history fetch failed for %s %s: %s", side, symbol, exc)
                continue
            self._process_new_bars_for_side(side, data)

    def _wait_with_countdown(
        self,
        seconds: float,
        label: str = "Next candle",
        poll_active_ticks: bool = True,
    ) -> bool:
        import sys
        deadline = monotonic() + seconds
        while not self._stop.is_set():
            poll_started = monotonic()
            remaining = deadline - poll_started
            if remaining <= 0:
                break
            if poll_active_ticks:
                self._poll_active_ticks()
            remaining = max(0.0, deadline - monotonic())
            mins, secs = divmod(int(remaining), 60)
            sys.stdout.write(f"\r⏳ {label} in {mins:02d}:{secs:02d} ")
            sys.stdout.flush()
            pause = min(remaining, max(0.0, 1.0 - (monotonic() - poll_started)))
            if self._stop.wait(pause):
                sys.stdout.write("\r" + " " * 30 + "\r")
                sys.stdout.flush()
                return True
        sys.stdout.write("\r" + " " * 30 + "\r")
        sys.stdout.flush()
        return False

    def _poll_active_ticks(self) -> None:
        now = _now_ist_naive()
        if now.time() >= self.cfg.force_square_off:
            for _, engine in self.engines:
                for side in ("CE", "PE"):
                    engine.force_square_off_side(
                        engine._side_state(side), now
                    )
        engines = [engine for _, engine in self.engines]
        processed_positions = _poll_position_ticks(
            engines, self.broker, self._observe_position_tick
        )
        _reconcile_pending_entry_fills(engines, self.broker, now.date())
        _clear_positions_missing_from_broker(engines, self.broker)
        active_symbols: dict[str, list[tuple[BaseStrategyEngine, str, object]]] = {}
        for _, engine in self.engines:
            for side in ("CE", "PE"):
                side_state = engine._side_state(side)
                if side_state.position is not None:
                    if id(side_state.position) in processed_positions:
                        continue
                    symbol = side_state.position.option_symbol
                elif side_state.pending_entry is not None:
                    symbol = side_state.pending_entry.option_symbol
                elif getattr(side_state, "setup_active", False):
                    symbol = side_state.option_symbol
                else:
                    continue
                if not symbol:
                    continue
                active_symbols.setdefault(symbol, []).append((engine, side, side_state))

        for symbol, subscriptions in active_symbols.items():
            try:
                ltp = self.broker.get_ltp(symbol)
            except Exception as exc:
                logger.warning("tick quote failed for %s: %s", symbol, exc)
                continue
            if ltp > 0:
                now = _now_ist_naive()
                active_subscriptions = [
                    (active_engine, active_side, side_state)
                    for active_engine, active_side, side_state in subscriptions
                    if side_state.position is not None
                ]
                if active_subscriptions:
                    print(f"[TICK] {now} symbol={symbol} ltp={float(ltp):.2f}")
                    _persist_tick_monitoring(symbol, float(ltp), now)
                for active_engine, active_side, side_state in subscriptions:
                    if side_state.position is not None:
                        active_engine.process_tick(active_side, float(ltp), now)
                        self._observe_position_tick(
                            active_engine, active_side, symbol, float(ltp), now
                        )
                    elif getattr(side_state, "setup_active", False):
                        active_engine.process_setup_tick(active_side, float(ltp), now)
                        if hasattr(active_engine, "signal_provider"):
                            _persist_live_setup_status_monitoring(
                                active_engine, active_side, side_state, now
                            )

    def run_forever(self) -> None:
        names = ", ".join(n for n, _ in self.engines)
        logger.info(
            "MultiEngineLiveFeedRunner starting [%s] (spot=%s tf=%sm)",
            names, self.cfg.spot_symbol, self.cfg.timeframe_minutes,
        )
        for name, engine in self.engines:
            _load_persisted_trade_alerts(engine, datetime.now().date())
            _print_persisted_trade_alerts(
                engine.strategy_name,
                datetime.now().date(),
                engine.cfg.option_index_symbol,
            )

        # ── Market-hours awareness ───────────────────────────────────────
        if not self._is_market_open():
            logger.info(
                "Market is closed — will sleep and resume at next session open."
            )
            while not self._is_market_open() and not self._stop.is_set():
                wait = _seconds_until_market_open(self.cfg)
                if self._wait_with_countdown(wait, "Market opens", poll_active_ticks=False):
                    break

        while not self._stop.is_set():
            # ── Skip poll if market is closed ────────────────────────────
            if not self._is_market_open():
                sleep_for = _seconds_until_market_open(self.cfg)
                logger.debug("market closed — sleeping %.1fs", sleep_for)
                if self._wait_with_countdown(sleep_for, "Market opens", poll_active_ticks=False):
                    break
                continue

            sleep_for = self._seconds_until_next_boundary()
            if self._wait_with_countdown(sleep_for):
                break
            try:
                self._finalize_live_position_candles(_now_ist_naive())
                self._poll_once()
                self._print_cycle_summary()
            except KeyboardInterrupt:
                break
            except Exception as exc:
                logger.exception("live loop iteration error: %s", exc)

    def _is_market_open(self) -> bool:
        """Return True if today is a weekday and current time falls within trading hours."""
        now = datetime.now()
        if now.weekday() >= 5:
            return False
        open_t = datetime.combine(now.date(), self.cfg.market_open)
        close_t = datetime.combine(now.date(), self.cfg.market_close)
        return open_t <= now < close_t

    def _print_cycle_summary(self) -> None:
        now = datetime.now()
        first_engine = self.engines[0][1]
        state = first_engine.state
        if not state.atm_locked:
            print(f"\n[{now.strftime('%H:%M:%S')}] Waiting for ATM lock...")
            return

        print(f"\n┌─── {now.strftime('%H:%M:%S')} ─── Multi-Strategy Status {'─' * 24}┐")
        print(f"│ Strikes: {state.ce_symbol} / {state.pe_symbol}")
        for name, engine in self.engines:
            pnl = engine.realized_pnl
            entries = engine.total_entries
            sl = engine.state.sl_hits_today
            print(
                f"│ [{name.upper()}] Entries={entries}  SL_hits={sl}/{engine.risk.max_sl_per_day}"
                f"  PnL={pnl:+.1f}"
            )
            for side in ("CE", "PE"):
                ss = engine._side_state(side)
                setup = engine.signal_provider.format_setup_status(ss)
                if ss.position:
                    pos = ss.position
                    trade = (
                        f"LONG entry={pos.entry_price:.1f} SL={pos.option_stop_level:.1f} "
                        f"qty={pos.quantity}/{pos.initial_quantity} "
                        f"price={pos.current_price if pos.current_price is not None else '-'} "
                        f"status={pos.progress_status}"
                    )
                elif ss.pending_entry:
                    trade = f"PENDING trigger={ss.pending_entry.option_trigger_level:.1f}"
                else:
                    trade = "FLAT"
                print(f"│   {side}: {trade}  | {setup}")
            today_alerts = [
                alert for alert in engine.alerts
                if alert.timestamp.date() == state.trading_day
                and alert.category in ("ENTRY", "EXIT")
            ]
            for alert in today_alerts:
                print(f"│   [{alert.timestamp.strftime('%H:%M:%S')}] {alert.category}: {alert.message}")
        print(f"└{'─' * 62}┘")


# ===============================================================
#  Historical replay
# ===============================================================


def _fetch_history_df(
    broker: AngelOneBroker,
    symbol: str,
    exchange: str,
    interval: str,
    start_date: str,
    end_date: str,
) -> pd.DataFrame:
    raw = broker.fetch_history(
        symbol=symbol, exchange=exchange, interval=interval,
        start_date=start_date, end_date=end_date,
    )
    return _normalize_history_df(raw)


def _iter_trading_days(spot_df: pd.DataFrame) -> list[date]:
    return sorted({ts.date() for ts in spot_df["datetime"]})


def _slice_session(df: pd.DataFrame, day: date, cfg: StrategyConfig) -> pd.DataFrame:
    if df.empty:
        return df.reset_index(drop=True)
    session_start = datetime.combine(day, cfg.market_open)
    session_end = datetime.combine(day, cfg.market_close)
    sub = df[(df["datetime"] >= session_start) & (df["datetime"] < session_end)]
    return sub.reset_index(drop=True)


def _attach_spot_ema_context(
    option_df: pd.DataFrame,
    spot_df: Optional[pd.DataFrame],
) -> pd.DataFrame:
    if option_df.empty or spot_df is None or spot_df.empty:
        return option_df
    spot_columns = {"ema13": "spot_ema13", "ema20": "spot_ema20", "ema50": "spot_ema50"}
    available = [column for column in spot_columns if column in spot_df.columns]
    if not available:
        return option_df

    option = option_df.drop(columns=list(spot_columns.values()), errors="ignore").copy()
    option["_row_order"] = range(len(option))
    context = spot_df[["datetime", *available]].rename(columns=spot_columns).copy()
    option = option.sort_values("datetime")
    context = context.sort_values("datetime")
    merged = pd.merge_asof(option, context, on="datetime", direction="backward")
    return merged.sort_values("_row_order").drop(columns="_row_order").reset_index(drop=True)


def _warmup_and_slice(df: pd.DataFrame, day: date, cfg: StrategyConfig) -> pd.DataFrame:
    if df.empty:
        return df
    full = add_indicators(df.reset_index(drop=True), cfg)
    session_start = datetime.combine(day, cfg.market_open)
    session_end = datetime.combine(day, cfg.market_close)
    sliced = full[(full["datetime"] >= session_start) & (full["datetime"] < session_end)]
    return sliced.reset_index(drop=True)


def _find_atm_lock_price(spot_day: pd.DataFrame, cfg: StrategyConfig) -> Optional[float]:
    target = cfg.atm_lock_time
    for _, row in spot_day.iterrows():
        if row["datetime"].time() == target:
            return float(row["open"])
        if row["datetime"].time() > target:
            return float(row["open"])
    return None


def _write_verbose_trace_csv(trace_rows: list[dict], csv_path: str) -> None:
    if not trace_rows:
        logger.warning("verbose trace CSV skipped: no rows to write")
        return
    out_path = Path(csv_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(trace_rows).to_csv(out_path, index=False)
    logger.info("verbose trace CSV saved: %s (%d rows)", out_path, len(trace_rows))


def run_historical_replay(
    cfg: StrategyConfig,
    risk: RiskConfig,
    signal_provider: SignalProvider,
    start_date: str,
    end_date: str,
    diagnose: bool = False,
    verbose: bool = False,
    verbose_csv_path: Optional[str] = None,
) -> None:
    history_broker = AngelOneBroker(dry_run=True)

    interval = f"{cfg.timeframe_minutes}m"
    logger.info(
        "replay: fetching spot %s %s %s [%s -> %s]",
        cfg.spot_symbol, cfg.exchange_spot, interval, start_date, end_date,
    )
    spot_df = _fetch_history_df(
        history_broker, cfg.spot_symbol, cfg.exchange_spot, interval, start_date, end_date,
    )
    if spot_df.empty:
        raise SystemExit("replay: no spot bars returned")
    logger.info(
        "replay: %d spot bars from %s to %s",
        len(spot_df), spot_df["datetime"].iloc[0], spot_df["datetime"].iloc[-1],
    )

    broker = HistoricalReplayBroker()
    engine = BaseStrategyEngine(cfg, risk, broker, signal_provider)
    engine.diagnose = diagnose
    engine.verbose = verbose
    engine.capture_trace = bool(verbose_csv_path)

    total_bars = 0
    skipped_days = 0
    for day in _iter_trading_days(spot_df):
        spot_day = _warmup_and_slice(spot_df, day, cfg)
        if spot_day.empty:
            continue

        atm_price = _find_atm_lock_price(spot_day, cfg)
        if atm_price is None:
            logger.warning("replay %s: no bar at/after %s — skipping day", day, cfg.atm_lock_time)
            skipped_days += 1
            continue

        engine.reset_for_new_day(day)
        lock_ts = datetime.combine(day, cfg.atm_lock_time)
        if not _restore_atm_lock_from_alerts(engine, day):
            atm_strike = get_atm_strike(atm_price, cfg.strike_step)
            expiry_day = history_broker.resolve_nearest_expiry(
                cfg.option_index_symbol,
                day,
                atm_strike,
                cfg.strike_step,
                preferred_weekday=cfg.weekly_expiry_weekday,
                expiry_policy=cfg.expiry_policy,
            )
            engine.lock_atm_for_day(lock_ts, atm_price, expiry_day_override=expiry_day)
        ce_sym = engine.state.ce_symbol
        pe_sym = engine.state.pe_symbol
        if not ce_sym and not pe_sym:
            skipped_days += 1
            continue

        warmup_start = (day - timedelta(days=5)).strftime("%Y-%m-%d")
        day_str = day.strftime("%Y-%m-%d")
        try:
            if ce_sym and pe_sym and not engine._is_hd_strategy():
                ce_raw, pe_raw, resolved_ce, resolved_pe, off = _resolve_option_pair_history(
                    history_broker,
                    ce_sym,
                    pe_sym,
                    cfg.exchange_options,
                    interval,
                    warmup_start,
                    day_str,
                    cfg.strike_step,
                )
            else:
                ce_raw = (
                    _fetch_history_df(history_broker, ce_sym, cfg.exchange_options, interval, warmup_start, day_str)
                    if ce_sym else pd.DataFrame()
                )
                pe_raw = (
                    _fetch_history_df(history_broker, pe_sym, cfg.exchange_options, interval, warmup_start, day_str)
                    if pe_sym else pd.DataFrame()
                )
                resolved_ce, resolved_pe, off = ce_sym, pe_sym, 0
            if off != 0:
                logger.warning(
                    "replay %s: ATM strike history missing; fallback offset=%+d used (CE=%s PE=%s)",
                    day,
                    off,
                    resolved_ce,
                    resolved_pe,
                )
            ce_sym = resolved_ce
            pe_sym = resolved_pe
            engine.state.ce_symbol = resolved_ce
            engine.state.pe_symbol = resolved_pe
            engine.state.ce.option_symbol = resolved_ce
            engine.state.pe.option_symbol = resolved_pe
        except Exception as exc:
            logger.warning("replay %s: option history fetch failed (%s) — skipping day", day, exc)
            skipped_days += 1
            continue

        if ce_raw.empty and pe_raw.empty:
            logger.warning(
                "replay %s: empty option history (CE=%d PE=%d) — skipping day",
                day, len(ce_raw), len(pe_raw),
            )
            skipped_days += 1
            continue

        ce_day = _warmup_and_slice(ce_raw, day, cfg)
        pe_day = _warmup_and_slice(pe_raw, day, cfg)
        ce_day = _attach_spot_ema_context(ce_day, spot_day)
        pe_day = _attach_spot_ema_context(pe_day, spot_day)

        try:
            ce_fill_raw = (
                _fetch_history_df(history_broker, ce_sym, cfg.exchange_options, "1m", day_str, day_str)
                if ce_sym else pd.DataFrame()
            )
            pe_fill_raw = (
                _fetch_history_df(history_broker, pe_sym, cfg.exchange_options, "1m", day_str, day_str)
                if pe_sym else pd.DataFrame()
            )
        except Exception as exc:
            logger.warning(
                "replay %s: 1m fill history fetch failed (%s); using %sm bars",
                day,
                exc,
                cfg.timeframe_minutes,
            )
            ce_fill_raw = pd.DataFrame()
            pe_fill_raw = pd.DataFrame()

        ce_fill_day = _slice_session(ce_fill_raw, day, cfg)
        pe_fill_day = _slice_session(pe_fill_raw, day, cfg)

        ce_events = [("CE", row, 0) for _, row in ce_day.iterrows()]
        pe_events = [("PE", row, 0) for _, row in pe_day.iterrows()]
        ce_fill_events = [("CE_FILL", row, 1) for _, row in ce_fill_day.iterrows()]
        pe_fill_events = [("PE_FILL", row, 1) for _, row in pe_fill_day.iterrows()]
        spot_events = [("SPOT", row, 0) for _, row in spot_day.iterrows()]
        events = ce_events + pe_events + ce_fill_events + pe_fill_events + spot_events
        events.sort(key=lambda ev: (ev[1]["datetime"], ev[2]))

        prev_by_side: dict[str, Optional[pd.Series]] = {"CE": None, "PE": None}
        for event_type, row, _ in events:
            if event_type == "SPOT":
                broker.set_current_bar(cfg.spot_symbol, row)
                continue
            side = event_type.split("_", 1)[0]
            symbol = ce_sym if side == "CE" else pe_sym
            broker.set_current_bar(symbol, row)
            if event_type.endswith("_FILL"):
                pending = engine._side_state(side).pending_entry
                if pending is not None and row["datetime"] > pending.created_at:
                    engine.try_fill_pending_entry(side, engine._side_state(side), row["datetime"], row)
                side_state = engine._side_state(side)
                if side_state.position is not None:
                    engine.last_processed_candle_time = row["datetime"]
                    engine.monitor_open_position(side_state, row)
                continue
            engine.process_option_candle(side, row, prev_by_side[side])
            prev_by_side[side] = row
            total_bars += 1

        eod_ts = datetime.combine(day, cfg.force_square_off)
        engine.force_square_off_side(engine.state.ce, eod_ts)
        engine.force_square_off_side(engine.state.pe, eod_ts)

    snap = engine.get_status_snapshot()
    print("\n" + "=" * 72)
    print("REPLAY SUMMARY")
    print("=" * 72)
    print(f"Spot symbol       : {cfg.spot_symbol} / {cfg.exchange_spot}")
    print(f"Timeframe         : {cfg.timeframe_minutes}m")
    print(f"Window            : {start_date} -> {end_date}")
    print(f"Days replayed     : {len(_iter_trading_days(spot_df)) - skipped_days}")
    print(f"Days skipped      : {skipped_days}")
    print(f"Option bars fed   : {total_bars}")
    print(f"Total entries     : {snap['total_entries']}")
    print(f"Hard SL hits      : {snap['total_hard_sl_hits']}")
    print(f"Realized PnL (INR): {snap['realized_pnl']:.2f}")
    print("=" * 72)

    entries = [a for a in engine.alerts if a.category == "ENTRY"]
    exits = [a for a in engine.alerts if a.category == "EXIT"]
    order_placed = [
        a for a in engine.alerts
        if a.category in {"PENDING_ENTRY", "UNCERTAIN_ENTRY"}
    ]
    order_outcomes = [
        a for a in engine.alerts
        if a.category in {"CANCEL", "RISK", "REJECT", "FAILED", "ERROR"}
        and any(
            term in a.message.lower()
            for term in ("entry", "order", "trade skipped", "trade cancelled")
        )
    ]
    pending_orders = [
        (side, side_state.pending_entry)
        for side, side_state in (("CE", engine.state.ce), ("PE", engine.state.pe))
        if side_state.pending_entry is not None
    ]
    management_events = [a for a in engine.alerts if a.category in {"TARGET", "TSL"}]

    print("\n─── Trade Log ─────────────────────────────────────────────")
    trade_events = sorted(
        [(evt.timestamp, "ENTRY", i + 1, evt) for i, evt in enumerate(entries)]
        + [(evt.timestamp, "EXIT", i + 1, evt) for i, evt in enumerate(exits)]
        + [(evt.timestamp, "ORDER PLACED", None, evt) for evt in order_placed]
        + [(evt.timestamp, evt.category, None, evt) for evt in order_outcomes]
        + [(evt.timestamp, evt.category, None, evt) for evt in management_events],
        key=lambda event: event[0],
    )
    for _, event_type, event_number, evt in trade_events:
        ts = evt.timestamp.strftime("%H:%M:%S") if hasattr(evt.timestamp, "strftime") else str(evt.timestamp)
        number = f" #{event_number}" if event_number is not None else ""
        msg = evt.message or ""
        display_type = event_type
        if event_type == "EXIT":
            lower = msg.lower()
            if "breakeven" in lower:
                display_type = "BE STOP"
            elif "forced square-off" in lower or "force" in lower:
                display_type = "FORCED SQ OFF"
            elif "stop hit" in lower or "hard sl" in lower:
                display_type = "HARD SL"
        print(f"  [{ts}] {display_type}{number}  {msg}")

    for side, pending in pending_orders:
        print(
            f"  [{pending.created_at.strftime('%H:%M:%S')}] PENDING ORDER  "
            f"{side} {pending.option_symbol} qty={pending.quantity} "
            f"trigger={pending.option_trigger_level:.2f} "
            f"SL={pending.option_stop_level:.2f} | "
            "not executed: replay ended before trigger/fill"
        )

    print("\n─── Summary ───────────────────────────────────────────────")
    print(f"Total entries     : {len(entries)}")
    print(f"Total exits       : {len(exits)}")
    print(f"Orders placed     : {len(order_placed)}")
    print(f"Unexecuted orders : {len(order_placed) - len(entries)}")
    print(f"Pending at end    : {len(pending_orders)}")
    if order_outcomes:
        print("Non-execution reasons:")
        for event in order_outcomes:
            print(f"  - [{event.timestamp.strftime('%H:%M:%S')}] {event.message}")
    print("=" * 72)

    if verbose_csv_path:
        _write_verbose_trace_csv(engine.trace_rows, verbose_csv_path)


def run_multi_historical_replay(
    cfg: StrategyConfig,
    risk: RiskConfig,
    providers: list[tuple[str, SignalProvider]],
    start_date: str,
    end_date: str,
    diagnose: bool = False,
    verbose: bool = False,
    verbose_csv_path: Optional[str] = None,
) -> None:
    """Run multiple independent engines over the same historical data (single fetch)."""
    history_broker = AngelOneBroker(dry_run=True)

    interval = f"{cfg.timeframe_minutes}m"
    spot_df = _fetch_history_df(
        history_broker, cfg.spot_symbol, cfg.exchange_spot, interval, start_date, end_date,
    )
    if spot_df.empty:
        raise SystemExit("replay: no spot bars returned")

    engines: list[tuple[str, BaseStrategyEngine, HistoricalReplayBroker]] = []
    for name, provider in providers:
        broker = HistoricalReplayBroker()
        engine = BaseStrategyEngine(cfg, risk, broker, provider)
        engine.diagnose = diagnose
        engine.verbose = verbose
        engine.capture_trace = bool(verbose_csv_path)
        engines.append((name, engine, broker))

    skipped_days = 0
    total_bars = 0
    for day in _iter_trading_days(spot_df):
        spot_day = _warmup_and_slice(spot_df, day, cfg)
        if spot_day.empty:
            continue

        atm_price = _find_atm_lock_price(spot_day, cfg)
        if atm_price is None:
            skipped_days += 1
            continue

        lock_ts = datetime.combine(day, cfg.atm_lock_time)
        for _, engine, _ in engines:
            engine.reset_for_new_day(day)
        if not _restore_atm_lock_from_alerts(engines[0][1], day):
            atm_strike = get_atm_strike(atm_price, cfg.strike_step)
            expiry_day = history_broker.resolve_nearest_expiry(
                cfg.option_index_symbol,
                day,
                atm_strike,
                cfg.strike_step,
                preferred_weekday=cfg.weekly_expiry_weekday,
                expiry_policy=cfg.expiry_policy,
            )
            engines[0][1].lock_atm_for_day(lock_ts, atm_price, expiry_day_override=expiry_day)
        for _, engine, _ in engines[1:]:
            engine.state.ce_symbol = engines[0][1].state.ce_symbol
            engine.state.pe_symbol = engines[0][1].state.pe_symbol
            engine.state.ce.option_symbol = engine.state.ce_symbol
            engine.state.pe.option_symbol = engine.state.pe_symbol
            engine.state.atm_locked = bool(engine.state.ce_symbol or engine.state.pe_symbol)

        # All engines share the same ATM symbols
        ce_sym = engines[0][1].state.ce_symbol
        pe_sym = engines[0][1].state.pe_symbol
        if not ce_sym and not pe_sym:
            skipped_days += 1
            continue

        warmup_start = (day - timedelta(days=5)).strftime("%Y-%m-%d")
        day_str = day.strftime("%Y-%m-%d")
        try:
            if ce_sym and pe_sym and not engines[0][1]._is_hd_strategy():
                ce_raw, pe_raw, resolved_ce, resolved_pe, off = _resolve_option_pair_history(
                    history_broker,
                    ce_sym,
                    pe_sym,
                    cfg.exchange_options,
                    interval,
                    warmup_start,
                    day_str,
                    cfg.strike_step,
                )
            else:
                ce_raw = (
                    _fetch_history_df(history_broker, ce_sym, cfg.exchange_options, interval, warmup_start, day_str)
                    if ce_sym else pd.DataFrame()
                )
                pe_raw = (
                    _fetch_history_df(history_broker, pe_sym, cfg.exchange_options, interval, warmup_start, day_str)
                    if pe_sym else pd.DataFrame()
                )
                resolved_ce, resolved_pe, off = ce_sym, pe_sym, 0
            if off != 0:
                logger.warning(
                    "replay %s: ATM strike history missing; fallback offset=%+d used (CE=%s PE=%s)",
                    day,
                    off,
                    resolved_ce,
                    resolved_pe,
                )
            ce_sym = resolved_ce
            pe_sym = resolved_pe
            for _, engine, _ in engines:
                engine.state.ce_symbol = resolved_ce
                engine.state.pe_symbol = resolved_pe
                engine.state.ce.option_symbol = resolved_ce
                engine.state.pe.option_symbol = resolved_pe
        except Exception as exc:
            logger.warning("replay %s: option history fetch failed (%s) — skipping", day, exc)
            skipped_days += 1
            continue

        if ce_raw.empty and pe_raw.empty:
            skipped_days += 1
            continue

        ce_day = _warmup_and_slice(ce_raw, day, cfg)
        pe_day = _warmup_and_slice(pe_raw, day, cfg)
        ce_day = _attach_spot_ema_context(ce_day, spot_day)
        pe_day = _attach_spot_ema_context(pe_day, spot_day)

        ce_events = [("CE", row) for _, row in ce_day.iterrows()]
        pe_events = [("PE", row) for _, row in pe_day.iterrows()]
        spot_events = [("SPOT", row) for _, row in spot_day.iterrows()]
        events = ce_events + pe_events + spot_events
        events.sort(key=lambda ev: ev[1]["datetime"])

        prev_by_side: dict[str, Optional[pd.Series]] = {"CE": None, "PE": None}
        for side, row in events:
            if side == "SPOT":
                for _, _, broker in engines:
                    broker.set_current_bar(cfg.spot_symbol, row)
                continue
            symbol = ce_sym if side == "CE" else pe_sym
            for _, engine, broker in engines:
                broker.set_current_bar(symbol, row)
                engine.process_option_candle(side, row, prev_by_side[side])
            prev_by_side[side] = row
            total_bars += 1

        eod_ts = datetime.combine(day, cfg.force_square_off)
        for _, engine, _ in engines:
            engine.force_square_off_side(engine.state.ce, eod_ts)
            engine.force_square_off_side(engine.state.pe, eod_ts)

    # Print combined summary
    days_replayed = len(_iter_trading_days(spot_df)) - skipped_days
    print("\n" + "=" * 72)
    print("MULTI-STRATEGY REPLAY SUMMARY")
    print("=" * 72)
    print(f"Spot symbol       : {cfg.spot_symbol} / {cfg.exchange_spot}")
    print(f"Timeframe         : {cfg.timeframe_minutes}m")
    print(f"Window            : {start_date} -> {end_date}")
    print(f"Days replayed     : {days_replayed}")
    print(f"Days skipped      : {skipped_days}")
    print(f"Option bars fed   : {total_bars}")
    print("-" * 72)

    combined_pnl = 0.0
    for name, engine, _ in engines:
        snap = engine.get_status_snapshot()
        combined_pnl += snap["realized_pnl"]
        print(f"\n  [{name.upper()}]")
        print(f"    Entries       : {snap['total_entries']}")
        print(f"    Hard SL hits  : {snap['total_hard_sl_hits']}")
        print(f"    Realized PnL  : {snap['realized_pnl']:.2f}")

        entry_alerts = [a for a in engine.alerts if a.category == "ENTRY"]
        exit_alerts = [a for a in engine.alerts if a.category == "EXIT"]
        management_events = [a for a in engine.alerts if a.category in {"TARGET", "TSL"}]
        trade_events = sorted(
            [(evt.timestamp, "ENTRY", evt) for evt in entry_alerts]
            + [(evt.timestamp, "EXIT", evt) for evt in exit_alerts]
            + [(evt.timestamp, evt.category, evt) for evt in management_events],
            key=lambda event: event[0],
        )
        for _, event_type, evt in trade_events:
            ts = evt.timestamp.strftime("%H:%M:%S")
            print(f"      [{ts}] {event_type:<6} {evt.message}")

    print(f"\n{'─' * 72}")
    print(f"  COMBINED PnL    : {combined_pnl:.2f}")
    print("=" * 72)

    if verbose_csv_path:
        base = Path(verbose_csv_path)
        for name, engine, _ in engines:
            if len(engines) == 1:
                out_path = base
            else:
                out_path = base.with_name(f"{base.stem}_{name}{base.suffix or '.csv'}")
            _write_verbose_trace_csv(engine.trace_rows, str(out_path))
