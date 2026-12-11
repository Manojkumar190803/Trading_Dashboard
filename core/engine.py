from __future__ import annotations

import logging
import csv
import json
import math
import os
import hashlib
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from core import db_sync
from core.broker import BrokerInterface
from core.models import (
    BaseSideState,
    DayState,
    OrderSide,
    PendingEntry,
    Position,
    PendingExit,
    RiskConfig,
    Signal,
    StrategyAlert,
    StrategyConfig,
)
from core.option_contracts import select_option_contract, select_option_contract_pair
from core.signal_logger import SignalLogger
from strategies.base import SignalProvider

logger = logging.getLogger("core.engine")

HD_TARGET_PREMIUM = 150.0
HD_MAX_STRIKE_SEARCH_STEPS = 50


def _shared_sl_count_path(trading_day: date) -> Path:
    configured = os.getenv("SHARED_SL_COUNT_FILE", "").strip()
    if configured:
        return Path(configured)
    namespace = os.getenv("SHARED_SL_COUNT_NAMESPACE", "").strip()
    if namespace:
        safe_namespace = "".join(
            char for char in namespace if char.isalnum() or char in "-_"
        )
        if safe_namespace:
            namespaced_path = Path("logs") / (
                f"sl_hits_{trading_day:%Y%m%d}_{safe_namespace}.json"
            )
            legacy_path = Path("logs") / f"sl_hits_{trading_day:%Y%m%d}.json"
            if namespace.upper() == "EMA21" and not namespaced_path.exists() and legacy_path.exists():
                return legacy_path
            return namespaced_path
    return Path("logs") / f"sl_hits_{trading_day:%Y%m%d}.json"


def _read_shared_sl_count(trading_day: date) -> int:
    path = _shared_sl_count_path(trading_day)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return max(0, int(payload.get("count", 0))) if isinstance(payload, dict) else 0
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return 0


def _increment_shared_sl_count(trading_day: date) -> int:
    """Atomically increment the daily SL count shared by live containers."""
    path = _shared_sl_count_path(trading_day)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
        with path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.seek(0)
            try:
                payload = json.load(handle)
            except (json.JSONDecodeError, ValueError):
                payload = {}
            count = max(0, int(payload.get("count", 0))) + 1 if isinstance(payload, dict) else 1
            handle.seek(0)
            handle.truncate()
            json.dump({"trading_day": trading_day.isoformat(), "count": count}, handle)
            handle.flush()
            os.fsync(handle.fileno())
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return count
    except (OSError, TypeError, ValueError):
        logger.exception("could not update shared SL count at %s", path)
        return _read_shared_sl_count(trading_day)


def _read_daily_loss_state(path: Path, trading_day: date) -> dict[str, Any]:
    import fcntl

    try:
        with path.open("r", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            payload = json.load(handle)
        if not isinstance(payload, dict) or payload.get("trading_day") != trading_day.isoformat():
            raise ValueError("daily loss state date or format is invalid")
        open_trade_pnl = payload.get("open_trade_pnl")
        pending = payload.get("pending_reconciliation") or {}
        if not isinstance(open_trade_pnl, dict) or not isinstance(pending, dict):
            raise ValueError("daily loss state fields are invalid")
        losing_trades = int(payload.get("losing_trades", 0))
        if losing_trades < 0:
            raise ValueError("daily loss count is invalid")
        return {
            "losing_trades": losing_trades,
            "open_trade_pnl": open_trade_pnl,
            "pending_reconciliation": pending,
        }
    except FileNotFoundError:
        return {"losing_trades": 0, "open_trade_pnl": {}, "pending_reconciliation": {}}
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        logger.exception("could not read daily loss state at %s", path)
        return {"losing_trades": 0, "open_trade_pnl": {}, "pending_reconciliation": {"state": "unavailable"}}


def _daily_loss_trade_key(symbol: str) -> str:
    return f"{os.getenv('INSTRUMENT_ID', 'default')}|{symbol}"


def _mark_loss_reconciliation(path: Path, trading_day: date, order_id: str) -> None:
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0)
        content = handle.read()
        if not content:
            payload = {"trading_day": trading_day.isoformat(), "losing_trades": 0, "open_trade_pnl": {}}
        else:
            payload = json.loads(content)
            if not isinstance(payload, dict) or payload.get("trading_day") != trading_day.isoformat():
                raise ValueError("invalid daily loss state")
        payload.setdefault("pending_reconciliation", {})[order_id] = "missing broker fill price"
        handle.seek(0)
        handle.truncate()
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())


def _read_open_trade_pnl(path: Path, trading_day: date, symbol: str) -> float:
    state = _read_daily_loss_state(path, trading_day)
    try:
        return float(state["open_trade_pnl"].get(symbol, 0.0))
    except (TypeError, ValueError):
        return 0.0


def _record_daily_trade_exit(
    path: Path,
    trading_day: date,
    symbol: str,
    pnl_delta: float,
    is_final_exit: bool,
    reconciliation_id: Optional[str] = None,
) -> tuple[int, float, bool]:
    """Persist partial P&L and count a losing trade only after its final exit."""
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0)
        content = handle.read()
        if not content:
            payload = {"trading_day": trading_day.isoformat(), "losing_trades": 0, "open_trade_pnl": {}}
        else:
            payload = json.loads(content)
            if not isinstance(payload, dict) or payload.get("trading_day") != trading_day.isoformat():
                raise ValueError("invalid daily loss state")

        open_trade_pnl = payload.setdefault("open_trade_pnl", {})
        if not isinstance(open_trade_pnl, dict):
            raise ValueError("invalid open trade P&L state")
        recorded_stops = payload.setdefault("recorded_stop_fills", {})
        if not isinstance(recorded_stops, dict):
            raise ValueError("invalid recorded stop fill state")
        if reconciliation_id and reconciliation_id in recorded_stops:
            return int(payload.get("losing_trades", 0)), float(recorded_stops[reconciliation_id]), False
        total_trade_pnl = float(open_trade_pnl.get(symbol, 0.0)) + pnl_delta
        losing_trades = max(0, int(payload.get("losing_trades", 0)))
        if is_final_exit:
            if total_trade_pnl < 0:
                losing_trades += 1
            open_trade_pnl.pop(symbol, None)
        else:
            open_trade_pnl[symbol] = total_trade_pnl
        payload["losing_trades"] = losing_trades
        if reconciliation_id:
            payload.setdefault("pending_reconciliation", {}).pop(reconciliation_id, None)
            if is_final_exit:
                recorded_stops[reconciliation_id] = total_trade_pnl

        handle.seek(0)
        handle.truncate()
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return losing_trades, total_trade_pnl, True


def get_atm_strike(spot_price: float, strike_step: int) -> int:
    return int(round(spot_price / strike_step) * strike_step)


def build_option_symbol(index_name: str, expiry_code: str, strike: int, option_type: str) -> str:
    return f"{index_name}{expiry_code}{strike}{option_type}"


def get_current_weekly_expiry(trade_day: date, expiry_weekday: int) -> date:
    days_ahead = (expiry_weekday - trade_day.weekday()) % 7
    return trade_day if days_ahead == 0 else trade_day.fromordinal(trade_day.toordinal() + days_ahead)


def choose_weekly_expiry_for_entry(trade_day: date, expiry_weekday: int) -> date:
    current_weekly_expiry = get_current_weekly_expiry(trade_day, expiry_weekday)
    if trade_day == current_weekly_expiry:
        return trade_day.fromordinal(trade_day.toordinal() + 7)
    return current_weekly_expiry


def choose_monthly_expiry_for_entry(trade_day: date, expiry_weekday: int) -> date:
    """Choose the last configured weekday in the current or next month."""
    month_end = trade_day.replace(day=28) + timedelta(days=4)
    month_end = month_end - timedelta(days=month_end.day)
    while month_end.weekday() != expiry_weekday:
        month_end -= timedelta(days=1)
    if month_end <= trade_day:
        next_month = month_end.replace(day=28) + timedelta(days=4)
        next_month_end = next_month - timedelta(days=next_month.day)
        while next_month_end.weekday() != expiry_weekday:
            next_month_end -= timedelta(days=1)
        return next_month_end
    return month_end


def format_expiry_code(expiry_day: date) -> str:
    return expiry_day.strftime("%d%b%y").upper()


class BaseStrategyEngine:
    """Strategy-agnostic trade engine. Signal logic is delegated to a SignalProvider."""

    def __init__(
        self,
        cfg: StrategyConfig,
        risk: RiskConfig,
        broker: BrokerInterface,
        signal_provider: SignalProvider,
    ) -> None:
        self.cfg = cfg
        self.risk = risk
        self.broker = broker
        self.signal_provider = signal_provider
        self.state = DayState()
        self.alerts: list[StrategyAlert] = []
        self.realized_pnl: float = 0.0
        self.last_processed_candle_time: Optional[datetime] = None
        self.total_entries: int = 0
        self.total_hard_sl_hits: int = 0
        self.diagnose: bool = False
        self.verbose: bool = False
        self._verbose_header_printed: bool = False
        self.capture_trace: bool = False
        self.trace_rows: list[dict[str, Any]] = []
        self.persist_alerts: bool = False
        self._db_config_saved: bool = False

    @property
    def strategy_name(self) -> str:
        return self.signal_provider.__class__.__name__

    def _trace_enabled(self) -> bool:
        return self.verbose or self.capture_trace

    def _is_ema21_strategy(self) -> bool:
        return getattr(self.signal_provider, "strategy_key", None) == "ema21"

    def _is_hd_strategy(self) -> bool:
        return getattr(self.signal_provider, "strategy_key", None) == "hd"

    def _is_strategy_order(
        self,
        order: dict[str, object],
        known_order_ids: Optional[set[str]] = None,
    ) -> bool:
        order_id = str(order.get("orderid") or order.get("order_id") or "")
        if order_id and order_id in (known_order_ids or set()):
            return True
        strategy = next(
            (
                str(order[key]).strip()
                for key in ("strategy", "strategy_tag", "strategy_name")
                if order.get(key) not in (None, "")
            ),
            "",
        )
        if not strategy:
            return not self._is_hd_strategy()
        expected = str(
            getattr(
                self.broker,
                "strategy_tag",
                "HD" if self._is_hd_strategy() else "Strategy",
            )
        ).strip()
        return bool(strategy and strategy.casefold() == expected.casefold())

    def _uses_broker_confirmed_fill(self) -> bool:
        return self._is_ema21_strategy() or self._is_hd_strategy()

    def _round_option_price(self, price: float) -> float:
        tick_size = max(float(getattr(self.cfg, "option_tick_size", 0.05)), 0.0001)
        return round(round(float(price) / tick_size) * tick_size, 10)

    def _fmt_signal(self, signal: Signal) -> str:
        return signal.value if isinstance(signal, Signal) else str(signal)

    def _safe_value(self, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, pd.Timestamp):
            return value.to_pydatetime().isoformat(sep=" ")
        if isinstance(value, datetime):
            return value.isoformat(sep=" ")
        if pd.isna(value):
            return None
        return value

    def _record_trace_row(
        self,
        side: str,
        side_state: BaseSideState,
        row: pd.Series,
        signal: Signal,
        trade_initiated: bool,
        remark: str,
    ) -> None:
        if not self._trace_enabled():
            return

        trace = {
            "strategy": self.strategy_name,
            "script": side_state.option_symbol or (self.state.ce_symbol if side == "CE" else self.state.pe_symbol) or "",
            "spot_symbol": self.cfg.spot_symbol,
            "timestamp": self._safe_value(row.get("datetime")),
            "side": side,
            "signal": self._fmt_signal(signal),
            "trade_initiated": trade_initiated,
            "remark": remark,
            "sl_hits_today": self.state.sl_hits_today,
            "sl_cap": self.risk.max_sl_per_day,
            "losing_trades_today": self.state.losing_trades_today,
            "losing_trade_cap": self.cfg.max_losing_trades_per_day,
            "atm_locked": self.state.atm_locked,
            "has_position": side_state.position is not None,
            "has_pending_entry": side_state.pending_entry is not None,
            "setup_status": self.signal_provider.format_setup_status(side_state),
        }

        for col, value in row.items():
            trace[str(col)] = self._safe_value(value)

        pos = side_state.position
        if pos is not None:
            trace.update(
                {
                    "position_symbol": pos.option_symbol,
                    "position_qty": pos.quantity,
                    "position_entry_price": pos.entry_price,
                    "position_stop": pos.option_stop_level,
                }
            )

        pend = side_state.pending_entry
        if pend is not None:
            trace.update(
                {
                    "pending_symbol": pend.option_symbol,
                    "pending_qty": pend.quantity,
                    "pending_trigger": pend.option_trigger_level,
                    "pending_stop": pend.option_stop_level,
                }
            )

        for attr in (
            "p1_price",
            "p1_rsi",
            "p1_candle_time",
            "p2_price",
            "p2_rsi",
            "p2_candle_time",
        ):
            if hasattr(side_state, attr):
                trace[attr] = self._safe_value(getattr(side_state, attr))

        self.trace_rows.append(trace)

    # ── helpers ──────────────────────────────────────────────────────

    def _record_alert(self, ts: datetime, category: str, message: str) -> None:
        if category in {"ATM_LOCK", "SIGNAL", "PENDING_ENTRY", "SETUP"} and any(
            alert.timestamp.date() == ts.date()
            and alert.category == category
            and alert.message == message
            for alert in self.alerts
        ):
            return
        self.alerts.append(StrategyAlert(timestamp=ts, category=category, message=message))
        if len(self.alerts) > 500:
            self.alerts = self.alerts[-500:]
        if self.persist_alerts and category in (
            "ATM_LOCK", "SIGNAL", "PENDING_ENTRY", "SETUP", "ENTRY", "EXIT", "TARGET", "SL", "CANCEL",
            "ORDER", "PROTECTIVE_SL", "TSL", "RISK", "REJECT", "FAILED", "ERROR", "UNCERTAIN_ENTRY",
        ):
            record_test_alert = getattr(self.broker, "record_alert", None)
            if callable(record_test_alert):
                record_test_alert(ts, category, message)
            else:
                self._persist_trade_alert(ts, category, message)
                if not self._db_config_saved:
                    self._db_config_saved = True
                    db_sync.save_strategy_config(self.strategy_name, self.cfg, self.risk)
                db_sync.save_alert(self.strategy_name, ts, category, message)
        print(f"[ENGINE][{category}] {message}")

    def _sync_shared_sl_count(self, trading_day: date) -> None:
        if self.broker.is_replay:
            return
        self.state.sl_hits_today = max(
            self.state.sl_hits_today,
            _read_shared_sl_count(trading_day),
        )

    def _daily_loss_state_path(self, trading_day: date) -> Path:
        configured_path = os.getenv("DAILY_LOSS_STATE_FILE", "").strip()
        if configured_path:
            base_path = Path(configured_path)
        else:
            strategy = getattr(self.signal_provider, "strategy_key", self.strategy_name)
            namespace = f"{strategy}_{self.cfg.option_index_symbol}"
            safe_namespace = "".join(char for char in namespace if char.isalnum() or char in "-_")
            base_path = Path("logs") / f"daily_loss_state_{safe_namespace}.json"
        return base_path.with_name(f"{base_path.stem}_{trading_day:%Y%m%d}{base_path.suffix}")

    def _sync_daily_loss_count(self, trading_day: date) -> None:
        if self.broker.is_replay:
            return
        state = _read_daily_loss_state(self._daily_loss_state_path(trading_day), trading_day)
        self._loss_reconciliation_pending = bool(state["pending_reconciliation"])
        self.state.losing_trades_today = max(
            self.state.losing_trades_today,
            state["losing_trades"],
        )

    def _record_trade_exit_pnl(
        self,
        position: Position,
        trading_day: date,
        pnl_delta: float,
        is_final_exit: bool,
        reconciliation_id: Optional[str] = None,
    ) -> bool:
        if self.broker.is_replay:
            position.realized_pnl += pnl_delta
            if is_final_exit and position.realized_pnl < 0:
                self.state.losing_trades_today += 1
            return True

        try:
            losing_trades, total_trade_pnl, recorded = _record_daily_trade_exit(
                self._daily_loss_state_path(trading_day),
                trading_day,
                _daily_loss_trade_key(position.option_symbol),
                pnl_delta,
                is_final_exit,
                reconciliation_id,
            )
            position.realized_pnl = total_trade_pnl
            self.state.losing_trades_today = max(self.state.losing_trades_today, losing_trades)
            return recorded
        except (OSError, TypeError, ValueError):
            logger.exception("could not persist daily trade loss state")
            position.realized_pnl += pnl_delta
            if is_final_exit and position.realized_pnl < 0:
                self.state.losing_trades_today = max(
                    self.state.losing_trades_today,
                    self.cfg.max_losing_trades_per_day,
                )
            return True

    def _confirmed_stop_fill_price(self, position: Position, status: dict, ts: datetime) -> Optional[float]:
        order_id = str(position.protective_stop_order_id or "")
        try:
            price = float(status.get("average_price") or 0)
        except (TypeError, ValueError, OverflowError):
            price = 0.0
        if math.isfinite(price) and price > 0:
            return price
        path = self._daily_loss_state_path(ts.date())
        state = _read_daily_loss_state(path, ts.date())
        self._loss_reconciliation_pending = True
        if order_id not in state["pending_reconciliation"]:
            _mark_loss_reconciliation(path, ts.date(), order_id)
            self._record_alert(
                ts, "RISK",
                f"{position.option_type} protective SL {order_id} filled but average fill price "
                "is unavailable; strategy entries blocked pending reconciliation",
            )
        return None

    def restore_open_position(
        self,
        side: str,
        quantity: int,
        entry_price: float,
        entry_time: datetime,
        stop_level: float,
        entry_trigger: float,
        risk_points: float,
    ) -> None:
        """Restore broker-confirmed live state after a process restart."""
        side_state = self._side_state(side)
        if side_state.position is not None or quantity <= 0:
            return
        configured_initial_quantity = self.cfg.full_size_lots * self.cfg.option_lot_size
        initial_quantity = max(quantity, configured_initial_quantity)
        is_partial_position = quantity < initial_quantity
        lot_size = max(self.cfg.option_lot_size, 1)
        booked_lots = max(0, (initial_quantity - quantity) // lot_size)
        completed_booking_rungs = booked_lots // max(self.cfg.partial_booking_lots, 1)
        next_booking_rr = (
            self.cfg.t2_rr
            + completed_booking_rungs * self.cfg.partial_booking_interval_rr
        )
        side_state.position = Position(
            option_symbol=side_state.option_symbol or "",
            option_type=side,
            quantity=quantity,
            initial_quantity=initial_quantity,
            entry_price=entry_price,
            realized_pnl=_read_open_trade_pnl(
                self._daily_loss_state_path(entry_time.date()),
                entry_time.date(),
                _daily_loss_trade_key(side_state.option_symbol or ""),
            ),
            entry_time=entry_time,
            option_stop_level=stop_level,
            option_entry_trigger=entry_trigger,
            option_risk_points=risk_points,
            t2_done=is_partial_position,
            next_target_rr=(
                next_booking_rr if is_partial_position and quantity > lot_size else None
            ),
            progress_status=(
                (
                    f"{booked_lots} lot(s) booked; looking for {next_booking_rr:.1f}R"
                    if quantity > lot_size
                    else "Trailing final lot"
                )
                if is_partial_position
                else "Monitoring position"
            ),
        )

    def _persist_trade_alert(self, ts: datetime, category: str, message: str) -> None:
        script = self.cfg.option_index_symbol or self.cfg.spot_symbol or "UNKNOWN"
        path = Path("logs") / f"trade_alerts_{script}_{ts:%Y%m%d}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        needs_header = not path.exists()
        alert_key = (ts.isoformat(sep=" "), self.strategy_name, category, message)
        if not needs_header:
            try:
                with path.open(newline="", encoding="utf-8") as handle:
                    for row in csv.DictReader(handle):
                        existing_key = (
                            row.get("timestamp", ""),
                            row.get("strategy", ""),
                            row.get("category", ""),
                            row.get("message", ""),
                        )
                        if existing_key == alert_key:
                            return
            except OSError as exc:
                logger.warning("could not check persisted alert duplicate: %s", exc)
        with path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if needs_header:
                writer.writerow(("timestamp", "strategy", "category", "message"))
            writer.writerow((ts.isoformat(sep=" "), self.strategy_name, category, message))

    @staticmethod
    def _fmt_candle_context(row: pd.Series, symbol: str, ema21_only: bool = False) -> str:
        if ema21_only:
            ema21 = row.get("ema21")
            ema21_text = "NA" if ema21 is None or pd.isna(ema21) else f"{ema21:.2f}"
            ts = row.get("datetime")
            ts_str = ts.strftime("%Y-%m-%d %H:%M") if ts is not None else "?"
            return (
                f"  >> [{ts_str}] {symbol} O={row['open']:.2f} H={row['high']:.2f} "
                f"L={row['low']:.2f} C={row['close']:.2f} | EMA21={ema21_text}"
            )

        rsi = row.get("rsi3")
        ema13 = row.get("ema13")
        ema20 = row.get("ema20")
        ema50 = row.get("ema50")
        vwap = row.get("vwap")
        ts = row.get("datetime")
        ts_str = ts.strftime("%Y-%m-%d %H:%M") if ts is not None else "?"
        return (
            f"  >> [{ts_str}] {symbol} O={row['open']:.2f} H={row['high']:.2f} "
            f"L={row['low']:.2f} C={row['close']:.2f} | "
            f"RSI3={'NA' if (rsi is None or pd.isna(rsi)) else f'{rsi:.2f}'} "
            f"EMA13={'NA' if (ema13 is None or pd.isna(ema13)) else f'{ema13:.2f}'} "
            f"EMA20={'NA' if (ema20 is None or pd.isna(ema20)) else f'{ema20:.2f}'} "
            f"EMA50={'NA' if (ema50 is None or pd.isna(ema50)) else f'{ema50:.2f}'} "
            f"VWAP={'NA' if (vwap is None or pd.isna(vwap)) else f'{vwap:.2f}'}"
        )

    def _side_state(self, side: str) -> BaseSideState:
        return self.state.ce if side == "CE" else self.state.pe

    def _pnl_entry_price(self, pos: Position) -> float:
        return pos.entry_price

    def _broker_quantity(self, symbol: str) -> Optional[int]:
        if not getattr(self.broker, "requires_position_reconciliation", False):
            return None
        try:
            positions = self.broker.get_position_book()
            if positions is None or not getattr(self.broker, "position_book_available", True):
                logger.warning("position reconciliation unavailable for %s", symbol)
                return None
            for position in positions:
                if str(position.get("symbol") or "") == symbol:
                    quantity = position.get("quantity")
                    return int(float(quantity)) if quantity is not None else None
        except Exception as exc:
            logger.warning("position reconciliation failed for %s: %s", symbol, exc)
            return None
        return 0

    def _place_protective_stop(self, side: str, position: Position, ts: datetime) -> None:
        if position.pending_exit is not None:
            return
        if self.broker.is_replay:
            return
        stop_level = self._round_option_price(position.option_stop_level)
        limit_level = self._round_option_price(
            max(self.cfg.option_tick_size, stop_level - self.cfg.stop_buffer_points)
        )

        # Reconcile before every submission so a delayed cancel or a restart
        # cannot leave multiple active protective sells for one position.
        try:
            open_orders = self.broker.get_open_orders()
        except Exception as exc:
            self._record_alert(
                ts, "RISK",
                f"{side} protective SL blocked: order check failed for {position.option_symbol}: {exc}",
            )
            return
        if open_orders is None:
            self._record_alert(
                ts, "RISK",
                f"{side} protective SL blocked: order check unavailable for {position.option_symbol}",
            )
            return

        protective_orders = [
            order for order in open_orders
            if str(order.get("symbol") or "") == position.option_symbol
            and str(order.get("action") or order.get("side") or "").upper() == "SELL"
            and self._is_strategy_order(
                order,
                {position.protective_stop_order_id}
                if position.protective_stop_order_id
                else set(),
            )
        ]
        if len(protective_orders) > 1:
            self._record_alert(
                ts, "RISK",
                f"{side} protective SL reconciliation blocked: multiple sell orders "
                f"for {position.option_symbol}; check broker orders immediately",
            )
            return
        if len(protective_orders) == 1:
            order = protective_orders[0]
            try:
                existing_trigger = float(order.get("trigger_price") or order.get("trigger") or 0)
                existing_quantity = int(float(order.get("quantity") or order.get("qty") or 0))
            except (TypeError, ValueError, OverflowError):
                existing_trigger, existing_quantity = 0, 0
            order_id = str(order.get("orderid") or order.get("order_id") or "")
            if order_id and math.isfinite(existing_trigger) and existing_trigger > 0:
                self._adopt_higher_stop(position, existing_trigger)
                if existing_quantity == position.quantity:
                    position.protective_stop_order_id = order_id
                    if existing_trigger + 1e-9 < position.option_stop_level:
                        position.protective_stop_retry_at = ts
                    return
                stop_level = self._round_option_price(position.option_stop_level)
                limit_level = self._round_option_price(
                    max(self.cfg.option_tick_size, stop_level - self.cfg.stop_buffer_points)
                )
        matching_order = next(
            (
                order for order in protective_orders
                if abs(float(order.get("trigger_price") or order.get("trigger") or 0) - stop_level)
                <= self.cfg.option_tick_size
                and int(float(order.get("quantity") or order.get("qty") or 0)) == position.quantity
            ),
            None,
        )
        if matching_order is not None:
            position.protective_stop_order_id = str(
                matching_order.get("orderid") or matching_order.get("order_id") or ""
            ) or None
            return

        cancelled_ids: set[str] = set()
        for existing_order in protective_orders:
            order_id = str(existing_order.get("orderid") or existing_order.get("order_id") or "")
            if not order_id or not self.broker.cancel_order(order_id):
                self._record_alert(
                    ts, "RISK",
                    f"{side} protective SL blocked: could not cancel existing order "
                    f"{order_id or '<unknown>'} for {position.option_symbol}",
                )
                return
            cancelled_ids.add(order_id)

        if cancelled_ids:
            try:
                remaining_orders = self.broker.get_open_orders()
            except Exception as exc:
                self._record_alert(
                    ts, "RISK",
                    f"{side} protective SL blocked: could not verify cancelled orders "
                    f"for {position.option_symbol}: {exc}",
                )
                return
            if remaining_orders is None:
                self._record_alert(
                    ts, "RISK",
                    f"{side} protective SL blocked: cancelled-order verification unavailable "
                    f"for {position.option_symbol}",
                )
                return
            still_open = {
                str(order.get("orderid") or order.get("order_id") or "")
                for order in remaining_orders
            }
            if cancelled_ids & still_open:
                self._record_alert(
                    ts, "RISK",
                    f"{side} protective SL blocked: cancelled order still active for "
                    f"{position.option_symbol}; will retry after broker confirmation",
                )
                return

        print(
            f"[TRADE PROTECTION] ABOUT TO PLACE SL ORDER side={side} "
            f"symbol={position.option_symbol} qty={position.quantity} "
            f"type=SL trigger={stop_level:.2f} limit={limit_level:.2f} time={ts}"
        )
        try:
            position.protective_stop_order_id = self.broker.place_stop_limit_order(
                position.option_symbol,
                OrderSide.SELL,
                position.quantity,
                trigger_price=stop_level,
                limit_price=limit_level,
            )
            self._record_alert(
                ts,
                "PROTECTIVE_SL",
                f"{side} protective SL placed for {position.option_symbol} "
                f"qty={position.quantity} trigger={stop_level:.2f} limit={limit_level:.2f} "
                f"order_id={position.protective_stop_order_id}",
            )
        except Exception as exc:
            self._record_alert(
                ts,
                "RISK",
                f"{side} protective SL submission failed for {position.option_symbol}; "
                f"manual protection required: {exc}",
            )

    def _adopt_higher_stop(self, position: Position, trigger: float) -> None:
        if not math.isfinite(trigger) or trigger <= position.option_stop_level:
            return
        position.option_stop_level = trigger
        if trigger >= position.entry_price:
            position.breakeven_armed = True
            position.t1_done = True
            position.highest_rr_step = max(position.highest_rr_step, self.cfg.t1_rr)
            position.trailing_sl_level = max(position.trailing_sl_level or trigger, trigger)

    def _reconcile_reduced_position(
        self,
        side: str,
        position: Position,
        broker_quantity: int,
        ts: datetime,
    ) -> None:
        """Shrink local quantity and the protective SELL after the broker position was reduced."""
        previous_quantity = position.quantity
        position.quantity = broker_quantity
        position.protective_stop_retry_at = None
        self._record_alert(
            ts, "RISK",
            f"{side} broker quantity for {position.option_symbol} is {broker_quantity}, "
            f"below tracked {previous_quantity}; resizing protective SL to match",
        )
        if position.protective_stop_order_id:
            self._refresh_protective_stop(side, position, ts)
        else:
            self._place_protective_stop(side, position, ts)

    def _refresh_protective_stop(self, side: str, position: Position, ts: datetime) -> None:
        """Modify the existing broker stop after its level or quantity changes."""
        if position.pending_exit is not None:
            return
        order_id = position.protective_stop_order_id
        if not order_id:
            self._record_alert(
                ts, "RISK",
                f"{side} protective SL update blocked: existing order ID is missing "
                f"for {position.option_symbol}",
            )
            return

        stop_level = self._round_option_price(position.option_stop_level)
        limit_level = self._round_option_price(
            max(self.cfg.option_tick_size, stop_level - self.cfg.stop_buffer_points)
        )
        try:
            modified = self.broker.modify_stop_limit_order(
                order_id,
                position.option_symbol,
                OrderSide.SELL,
                position.quantity,
                trigger_price=stop_level,
                limit_price=limit_level,
            )
        except Exception as exc:
            modified = False
            logger.warning("%s protective SL modify failed for %s: %s", side, order_id, exc)
        if not modified:
            try:
                orders = self.broker.get_open_orders()
            except Exception as exc:
                orders = None
                logger.warning("%s protective SL reconciliation failed for %s: %s", side, order_id, exc)
            for order in orders or []:
                if (
                    str(order.get("orderid") or order.get("order_id") or "") != str(order_id)
                    or str(order.get("symbol") or "") != position.option_symbol
                    or str(order.get("action") or order.get("side") or "").upper() != "SELL"
                ):
                    continue
                try:
                    trigger = float(order.get("trigger_price") or order.get("trigger") or 0)
                    quantity = int(float(order.get("quantity") or order.get("qty") or 0))
                except (TypeError, ValueError, OverflowError):
                    break
                if math.isfinite(trigger) and trigger > stop_level and quantity == position.quantity:
                    self._adopt_higher_stop(position, trigger)
                    position.protective_stop_retry_at = None
                    self._record_alert(
                        ts, "PROTECTIVE_SL",
                        f"{side} adopted higher broker SL for {position.option_symbol} "
                        f"trigger={trigger:.2f} order_id={order_id}",
                    )
                    return
                break
            position.protective_stop_retry_at = ts + timedelta(seconds=15)
            self._record_alert(
                ts, "RISK",
                f"{side} protective SL update unconfirmed for {position.option_symbol} "
                f"order_id={order_id}; check broker order immediately",
            )
            return
        position.protective_stop_retry_at = None
        self._record_alert(
            ts, "PROTECTIVE_SL",
            f"{side} protective SL modified for {position.option_symbol} "
            f"qty={position.quantity} trigger={stop_level:.2f} limit={limit_level:.2f} "
            f"order_id={order_id}",
        )

    def _get_unrealized_pnl(self) -> float:
        pnl = 0.0
        for side_state in (self.state.ce, self.state.pe):
            pos = side_state.position
            if pos is None:
                continue
            option_ltp = self.broker.get_ltp(pos.option_symbol)
            pnl += (option_ltp - self._pnl_entry_price(pos)) * pos.quantity
        return pnl

    def _exit_intent_path(self, pos: Position) -> Path:
        identity = "|".join((
            os.getenv("INSTRUMENT_ID", "default"), self.strategy_name,
            pos.option_symbol, str(pos.entry_time.date()),
        ))
        key = hashlib.sha256(identity.encode()).hexdigest()[:24]
        return Path(os.getenv("LOGS_DIR", "logs")) / f"pending_exit_{key}.json"

    def _persist_exit_intent(self, pos: Position) -> None:
        if not self.persist_alerts:
            return
        path = self._exit_intent_path(pos)
        if pos.pending_exit is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps({
            "entry_price": pos.entry_price,
            "protective_stop_order_id": pos.protective_stop_order_id,
            "pending_exit": asdict(pos.pending_exit),
        }, default=lambda value: value.isoformat()), encoding="utf-8")
        os.replace(temporary, path)

    def _restore_exit_intent(self, pos: Position) -> None:
        if not self.persist_alerts:
            return
        path = self._exit_intent_path(pos)
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not math.isclose(float(payload["entry_price"]), pos.entry_price, abs_tol=0.01):
                raise ValueError("persisted exit entry does not match broker position")
            pending = payload["pending_exit"]
            if pending.get("cancel_retry_at"):
                pending["cancel_retry_at"] = datetime.fromisoformat(pending["cancel_retry_at"])
            pos.pending_exit = PendingExit(**pending)
            if pos.pending_exit.phase not in {"cancelling_stop", "submitted", "submission_uncertain"}:
                raise ValueError("unknown pending exit phase")
            pos.protective_stop_order_id = payload.get("protective_stop_order_id")
            pos.progress_status = f"Recovered exit - {pos.pending_exit.phase}"
        except (OSError, ValueError, TypeError, KeyError) as exc:
            pos.pending_exit = PendingExit(
                None, pos.quantity, "Exit recovery requires manual reconciliation", False,
                pos.entry_price, phase="submission_uncertain",
            )
            pos.progress_status = "Exit recovery uncertain - manual reconciliation required"
            logger.error("Cannot safely recover pending exit for %s: %s", pos.option_symbol, exc)

    def _reconcile_exit_order(self, side_state: BaseSideState, ts: datetime) -> bool:
        pos = side_state.position
        if pos is None or pos.pending_exit is None:
            return False
        pending = pos.pending_exit
        if pending.phase == "cancelling_stop":
            self._continue_position_exit(
                side_state, ts, pending.quantity, pending.reason, pending.is_hard_sl,
            )
            return True
        if not pending.order_id:
            return True
        try:
            status = self.broker.get_order_status(pending.order_id)
        except Exception as exc:
            logger.warning("exit status unavailable for %s: %s", pending.order_id, exc)
            return True
        order_status = str(status.get("order_status") or status.get("status") or "").lower()
        if order_status in {"complete", "filled", "executed"}:
            price = float(status.get("average_price") or pending.price)
            pos.pending_exit = None
            self._persist_exit_intent(pos)
            self._complete_position_exit(
                side_state, ts, pending.quantity, price, pending.reason, pending.is_hard_sl,
            )
        elif order_status in {"cancelled", "canceled", "rejected", "failed"}:
            broker_quantity = self._broker_quantity(pos.option_symbol)
            if broker_quantity is None:
                return True
            filled = min(pending.quantity, max(0, pos.quantity - broker_quantity))
            pos.pending_exit = None
            self._persist_exit_intent(pos)
            pos.progress_status = "Monitoring position"
            if filled:
                price = float(status.get("average_price") or pending.price)
                self._complete_position_exit(
                    side_state, ts, filled, price, pending.reason, pending.is_hard_sl,
                )
            elif broker_quantity > 0:
                self._place_protective_stop(pos.option_type, pos, ts)
            self._record_alert(
                ts, "RISK",
                f"{pos.option_type} exit order {pending.order_id} {order_status}; "
                f"filled={filled}, remaining={pos.quantity}",
            )
        return True

    def _exit_position(
        self,
        side_state: BaseSideState,
        ts: datetime,
        quantity: int,
        reason: str,
        is_hard_sl: bool = False,
        row: Optional[pd.Series] = None,
    ) -> None:
        pos = side_state.position
        if pos is None:
            return
        if self._reconcile_exit_order(side_state, ts):
            return

        if getattr(self.broker, "requires_position_reconciliation", False):
            pos.pending_exit = PendingExit(
                None, min(quantity, pos.quantity), reason, is_hard_sl,
                float(pos.current_price or pos.entry_price), phase="cancelling_stop",
            )
            pos.progress_status = "Exit requested - awaiting protective stop cancellation"
            self._persist_exit_intent(pos)
        self._continue_position_exit(side_state, ts, quantity, reason, is_hard_sl, row)

    def _continue_position_exit(
        self,
        side_state: BaseSideState,
        ts: datetime,
        quantity: int,
        reason: str,
        is_hard_sl: bool = False,
        row: Optional[pd.Series] = None,
    ) -> None:
        pos = side_state.position
        if pos is None:
            return

        qty = min(quantity, pos.quantity)
        if qty <= 0:
            return

        broker_quantity = self._broker_quantity(pos.option_symbol)
        if getattr(self.broker, "requires_position_reconciliation", False) and broker_quantity is None:
            self._record_alert(
                ts,
                "RISK",
                f"{pos.option_type} exit blocked: broker quantity unavailable for "
                f"{pos.option_symbol}",
            )
            return
        if (
            broker_quantity is not None
            and (
                broker_quantity < 0
                or (broker_quantity < qty and not pos.protective_stop_order_id)
            )
        ):
            side = pos.option_type
            self._record_alert(
                ts,
                "RISK",
                f"{side} exit blocked: broker quantity for {pos.option_symbol} is "
                f"{broker_quantity}, local long quantity is {qty}",
            )
            return

        had_protective_stop = bool(pos.protective_stop_order_id)
        if had_protective_stop:
            protective_order_id = pos.protective_stop_order_id or ""
            try:
                pending = pos.pending_exit
                if pending is None or (
                    not pending.cancellation_requested
                    and (pending.cancel_retry_at is None or ts >= pending.cancel_retry_at)
                ):
                    accepted = self.broker.cancel_order(protective_order_id)
                    if pending is not None:
                        pending.cancellation_requested = accepted
                        pending.cancel_retry_at = ts + timedelta(seconds=15)
                        self._persist_exit_intent(pos)
                protective_status = self.broker.get_order_status(protective_order_id)
            except Exception as exc:
                protective_status = {}
                logger.warning(
                    "%s protective SL cancellation check failed for %s: %s",
                    pos.option_type, protective_order_id, exc,
                )

            protective_order_status = str(
                protective_status.get("order_status")
                or protective_status.get("status")
                or ""
            ).lower()
            if protective_order_status in {"complete", "filled", "executed"}:
                broker_quantity = self._broker_quantity(pos.option_symbol)
                if broker_quantity is None:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{pos.option_type} exit blocked: protective SL {protective_order_id} "
                        "filled but broker quantity is unavailable; manual reconciliation required",
                    )
                    return
                if broker_quantity <= 0:
                    sl_price = self._confirmed_stop_fill_price(pos, protective_status, ts)
                    if sl_price is None:
                        return
                    pos.pending_exit = None
                    self._persist_exit_intent(pos)
                    self._complete_position_exit(
                        side_state,
                        ts,
                        pos.quantity,
                        sl_price,
                        f"Protective SL {protective_order_id} filled",
                        is_hard_sl=not (self._is_hd_strategy() and pos.breakeven_armed),
                        reconciliation_id=protective_order_id,
                    )
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{pos.option_type} protective SL {protective_order_id} filled; "
                        f"broker quantity={broker_quantity}, skipped duplicate MARKET SELL",
                    )
                    return
                pos.quantity = min(pos.quantity, broker_quantity)
                self._record_alert(
                    ts,
                    "RISK",
                    f"{pos.option_type} protective SL {protective_order_id} filled but "
                    f"broker still reports quantity={broker_quantity}; skipped MARKET SELL "
                    "pending reconciliation",
                )
                return

            if protective_order_status not in {"cancelled", "canceled", "rejected", "failed"}:
                self._record_alert(
                    ts,
                    "RISK",
                    f"{pos.option_type} exit blocked: protective SL {protective_order_id} "
                    f"is not confirmed closed (status={protective_order_status or 'unknown'})",
                )
                return

            pos.protective_stop_order_id = None
            self._persist_exit_intent(pos)
            if getattr(self.broker, "requires_position_reconciliation", False):
                broker_quantity = self._broker_quantity(pos.option_symbol)
                if broker_quantity is None:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{pos.option_type} exit blocked: broker quantity unavailable after "
                        f"cancelling protective SL {protective_order_id}",
                    )
                    return
                if broker_quantity <= 0:
                    pos.pending_exit = None
                    self._persist_exit_intent(pos)
                    side_state.position = None
                    if hasattr(side_state, "setup_active"):
                        self.signal_provider.reset_after_entry(side_state)
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{pos.option_type} exit blocked after protective SL cancellation: "
                        f"broker quantity={broker_quantity}; no MARKET SELL submitted",
                    )
                    return
                pos.quantity = min(pos.quantity, broker_quantity)
                qty = min(qty, broker_quantity)

        exit_ltp = self.broker.get_ltp(pos.option_symbol)
        if pos.pending_exit is not None:
            pos.pending_exit.phase = "submission_uncertain"
            self._persist_exit_intent(pos)
        self._record_alert(
            ts,
            "ORDER",
            f"{pos.option_type} exit order placed for {pos.option_symbol} "
            f"qty={qty} reason={reason}",
        )
        try:
            exit_order_id = self.broker.place_market_order(pos.option_symbol, OrderSide.SELL, qty)
        except Exception as exc:
            if getattr(self.broker, "requires_position_reconciliation", False):
                pos.pending_exit = PendingExit(None, qty, reason, is_hard_sl, exit_ltp)
                pos.pending_exit.phase = "submission_uncertain"
                self._persist_exit_intent(pos)
                pos.progress_status = "Exit submission uncertain - manual reconciliation required"
            self._record_alert(
                ts,
                "ERROR",
                f"{pos.option_type} exit order failed for {pos.option_symbol} "
                f"qty={qty}: {exc}",
            )
            if had_protective_stop:
                self._record_alert(
                    ts,
                    "RISK",
                    f"{pos.option_type} exit submission uncertain after protective SL was "
                    f"cancelled for {pos.option_symbol}; verify broker position and restore "
                    "protection manually",
                )
            return
        self._record_alert(
            ts,
            "ORDER",
            f"{pos.option_type} exit order accepted for {pos.option_symbol} "
            f"qty={qty} order_id={exit_order_id}",
        )

        if getattr(self.broker, "requires_position_reconciliation", False):
            pos.pending_exit = PendingExit(exit_order_id, qty, reason, is_hard_sl, exit_ltp)
            self._persist_exit_intent(pos)
            pos.progress_status = "Exit pending broker fill confirmation"
            self._reconcile_exit_order(side_state, ts)
            return
        self._complete_position_exit(side_state, ts, qty, exit_ltp, reason, is_hard_sl, row)

    def _complete_position_exit(
        self,
        side_state: BaseSideState,
        ts: datetime,
        quantity: int,
        exit_ltp: float,
        reason: str,
        is_hard_sl: bool = False,
        row: Optional[pd.Series] = None,
        reconciliation_id: Optional[str] = None,
    ) -> None:
        pos = side_state.position
        if pos is None:
            return
        qty = min(quantity, pos.quantity)
        pnl_entry_price = self._pnl_entry_price(pos)
        trade_pnl = (exit_ltp - pnl_entry_price) * qty
        is_final_exit = qty >= pos.quantity
        recorded = self._record_trade_exit_pnl(pos, ts.date(), trade_pnl, is_final_exit, reconciliation_id)

        if not recorded:
            pos.quantity -= qty
            if pos.quantity <= 0:
                side_state.position = None
                if hasattr(side_state, "setup_active"):
                    self.signal_provider.reset_after_entry(side_state)
            return

        self.realized_pnl += trade_pnl

        pos.quantity -= qty
        pos.progress_status = "Monitoring position"
        self._record_alert(
            ts,
            "EXIT",
            f"{reason}: exited {pos.option_type} {pos.option_symbol} qty={qty} at {exit_ltp:.2f}, "
            f"pnl_entry={pnl_entry_price:.2f}, trade_pnl={trade_pnl:.2f}, "
            f"remaining={pos.quantity}",
        )
        if self.persist_alerts:
            db_sync.save_exit_trade(
                self.strategy_name, pos.option_symbol, pos.entry_time, pnl_entry_price,
                ts, exit_ltp, qty, trade_pnl, pos.quantity, is_hard_sl, reason,
                pos.option_risk_points, self.cfg.trailing_step_rr,
            )
        if row is not None:
            print(self._fmt_candle_context(row, pos.option_symbol, self._is_ema21_strategy()))

        if pos.quantity <= 0:
            side_state.position = None
            if hasattr(side_state, "setup_active"):
                self.signal_provider.reset_after_entry(side_state)
            if self.state.losing_trades_today >= self.cfg.max_losing_trades_per_day:
                self._record_alert(
                    ts,
                    "RISK",
                    f"Daily losing-trade cap reached ({self.state.losing_trades_today}/"
                    f"{self.cfg.max_losing_trades_per_day}) — no new entries today",
                )
        elif not self.broker.is_replay:
            self._place_protective_stop(pos.option_type, pos, ts)

        if is_hard_sl:
            self._record_hard_sl_hit(ts)

    def _record_hard_sl_hit(self, ts: datetime) -> None:
        self.state.sl_hits_today = _increment_shared_sl_count(ts.date())
        self.total_hard_sl_hits += 1
        if self.state.sl_hits_today >= self.risk.max_sl_per_day:
            self._record_alert(
                ts,
                "RISK",
                f"Daily SL cap reached ({self.state.sl_hits_today}/"
                f"{self.risk.max_sl_per_day}) — no new entries today",
            )

    def get_status_snapshot(self) -> dict:
        if self.state.trading_day is not None:
            self._sync_shared_sl_count(self.state.trading_day)
        unrealized_pnl = self._get_unrealized_pnl()
        total_pnl = self.realized_pnl + unrealized_pnl

        def _side_payload(side_state: BaseSideState) -> dict:
            pos = side_state.position
            pending = side_state.pending_entry
            return {
                "watched_symbol": side_state.option_symbol,
                "position": None if pos is None else {
                    "option_symbol": pos.option_symbol,
                    "option_type": pos.option_type,
                    "quantity": pos.quantity,
                    "initial_quantity": pos.initial_quantity,
                    "entry_price": pos.entry_price,
                    "entry_time": pos.entry_time,
                    "option_stop_level": pos.option_stop_level,
                    "option_entry_trigger": pos.option_entry_trigger,
                    "option_risk_points": pos.option_risk_points,
                    "breakeven_armed": pos.breakeven_armed,
                    "current_price": pos.current_price,
                    "progress_status": pos.progress_status,
                    "next_target_rr": pos.next_target_rr,
                },
                "pending_entry": None if pending is None else {
                    "signal": pending.signal.value,
                    "created_at": pending.created_at,
                    "option_symbol": pending.option_symbol,
                    "quantity": pending.quantity,
                    "option_trigger_level": pending.option_trigger_level,
                    "option_stop_level": pending.option_stop_level,
                },
            }

        return {
            "trading_day": self.state.trading_day,
            "atm_locked": self.state.atm_locked,
            "atm_strike": self.state.atm_strike,
            "ce_symbol": self.state.ce_symbol,
            "pe_symbol": self.state.pe_symbol,
            "sl_hits_today": self.state.sl_hits_today,
            "day_closed": self.state.sl_hits_today >= self.risk.max_sl_per_day,
            "losing_trades_today": self.state.losing_trades_today,
            "losing_trade_cap": self.cfg.max_losing_trades_per_day,
            "loss_limit_reached": self.state.losing_trades_today >= self.cfg.max_losing_trades_per_day,
            "ce": _side_payload(self.state.ce),
            "pe": _side_payload(self.state.pe),
            "realized_pnl": self.realized_pnl,
            "unrealized_pnl": unrealized_pnl,
            "total_pnl": total_pnl,
            "total_entries": self.total_entries,
            "total_hard_sl_hits": self.total_hard_sl_hits,
            "last_processed_candle_time": self.last_processed_candle_time,
        }

    # ── session / timing ────────────────────────────────────────────

    def reset_for_new_day(self, new_day: date) -> None:
        self.state = DayState(
            trading_day=new_day,
            ce=self.signal_provider.create_side_state(),
            pe=self.signal_provider.create_side_state(),
        )
        self._sync_daily_loss_count(new_day)
        self.total_entries = 0
        reset_ts = datetime.combine(new_day, self.cfg.market_open)
        print(f"\n{'='*60}")
        print(
            f"  NEW SESSION: {new_day}  |  Max losing trades/day: "
            f"{self.cfg.max_losing_trades_per_day}  |  Max SL/day: {self.risk.max_sl_per_day}"
        )
        print(f"{'='*60}")
        self._record_alert(reset_ts, "SESSION", f"Session reset for {new_day}")

    def on_day_transition_if_needed(self, ts: datetime) -> None:
        if self.state.trading_day != ts.date():
            self.reset_for_new_day(ts.date())

    def in_trade_window(self, ts: datetime) -> bool:
        return self.cfg.market_open <= ts.time() < self.cfg.market_close

    def in_signal_window(self, ts: datetime) -> bool:
        return self.cfg.market_open <= ts.time() < self.cfg.signal_cutoff

    def must_force_square_off(self, ts: datetime) -> bool:
        return ts.time() >= self.cfg.force_square_off

    def lock_atm_for_day(
        self,
        ts: datetime,
        spot_price: float,
        expiry_day_override: Optional[date] = None,
        force_refresh: bool = False,
    ) -> None:
        if self.state.atm_locked and not force_refresh:
            return
        strike = get_atm_strike(spot_price, self.cfg.strike_step)

        if getattr(self.signal_provider, "strategy_key", None) == "hd":
            contracts_by_side: dict[
                str, dict[date, list[tuple[str, float, int]]]
            ] = {
                "CE": {},
                "PE": {},
            }
            latest_premiums: dict[
                str, tuple[Optional[str], Optional[float]]
            ] = {"CE": (None, None), "PE": (None, None)}
            for side in ("CE", "PE"):
                atm_strike = strike
                atm_contract: Optional[dict[str, object]] = None
                atm_expiry: Optional[date] = None
                try:
                    atm_rows = self.broker.search_symbols(
                        f"{self.cfg.option_index_symbol} {atm_strike} {side}",
                        self.cfg.exchange_options,
                    )
                    atm_expiry, atm_contract = select_option_contract(
                        atm_rows,
                        self.cfg.option_index_symbol,
                        atm_strike,
                        side,
                        ts.date(),
                        self.cfg.expiry_policy,
                    )
                except Exception as exc:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"HD {side} option-contract search failed: {exc}",
                    )
                    return

                atm_symbol = (
                    atm_contract.get("symbol")
                    if atm_contract is not None
                    else None
                )
                try:
                    atm_premium = (
                        float(self.broker.get_ltp(atm_symbol))
                        if isinstance(atm_symbol, str)
                        else 0.0
                    )
                except (TypeError, ValueError):
                    atm_premium = 0.0
                latest_premiums[side] = (
                    atm_symbol if isinstance(atm_symbol, str) else None,
                    atm_premium if atm_premium > 0 else None,
                )
                if atm_expiry is None or not isinstance(atm_symbol, str):
                    self._record_alert(
                        ts,
                        "RISK",
                        f"HD {side} ATM contract unavailable; cannot locate the ₹150 premium target",
                    )
                    continue
                if atm_premium <= 0:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"HD {side} ATM premium unavailable; cannot locate the ₹150 premium target",
                    )
                    continue

                if side == "CE":
                    direction = 1 if atm_premium >= HD_TARGET_PREMIUM else -1
                else:
                    direction = -1 if atm_premium >= HD_TARGET_PREMIUM else 1

                for step in range(HD_MAX_STRIKE_SEARCH_STEPS + 1):
                    candidate_strike = atm_strike + direction * step * self.cfg.strike_step
                    if step == 0:
                        expiry, contract = atm_expiry, atm_contract
                        premium = atm_premium
                    else:
                        try:
                            rows = self.broker.search_symbols(
                                f"{self.cfg.option_index_symbol} "
                                f"{candidate_strike} {side}",
                                self.cfg.exchange_options,
                            )
                            expiry, contract = select_option_contract(
                                rows,
                                self.cfg.option_index_symbol,
                                candidate_strike,
                                side,
                                ts.date(),
                                self.cfg.expiry_policy,
                            )
                        except Exception as exc:
                            self._record_alert(
                                ts,
                                "RISK",
                                f"HD {side} option-contract search failed: {exc}",
                            )
                            return
                        symbol = contract.get("symbol") if contract else None
                        try:
                            premium = (
                                float(self.broker.get_ltp(symbol))
                                if isinstance(symbol, str)
                                else 0.0
                            )
                        except (TypeError, ValueError):
                            premium = 0.0
                        if isinstance(symbol, str):
                            latest_premiums[side] = (
                                symbol,
                                premium if premium > 0 else None,
                            )

                    if (
                        expiry is not None
                        and contract is not None
                        and isinstance(contract.get("symbol"), str)
                        and premium >= HD_TARGET_PREMIUM
                    ):
                        contracts_by_side[side].setdefault(expiry, []).append(
                            (str(contract["symbol"]), premium, candidate_strike)
                        )

                    if premium > 0:
                        crossed_target = (
                            premium < HD_TARGET_PREMIUM
                            if direction == (1 if side == "CE" else -1)
                            else premium >= HD_TARGET_PREMIUM
                        )
                        if crossed_target:
                            break

            common_expiries = set(contracts_by_side["CE"]).intersection(
                contracts_by_side["PE"]
            )
            candidate_expiries = common_expiries or (
                set(contracts_by_side["CE"]) | set(contracts_by_side["PE"])
            )
            if not candidate_expiries:
                def premium_detail(side: str) -> str:
                    symbol, premium = latest_premiums[side]
                    if symbol is None:
                        return f"{side} contract unavailable"
                    if premium is None:
                        return f"{side} {symbol} LTP unavailable"
                    return (
                        f"{side} {symbol} LTP ₹{premium:.2f} "
                        f"({'eligible' if premium >= HD_TARGET_PREMIUM else 'below ₹150'})"
                    )

                self._record_alert(
                    ts,
                    "RISK",
                    "HD contracts not locked: no contract found at or above "
                    f"₹{HD_TARGET_PREMIUM:.2f} within "
                    f"{HD_MAX_STRIKE_SEARCH_STEPS} strike steps; "
                    f"{premium_detail('CE')}; {premium_detail('PE')}",
                )
                return

            if ts.date() in candidate_expiries:
                expiry_day = ts.date()
            elif self.cfg.expiry_policy == "monthly":
                nearest_month = min(candidate_expiries).replace(day=1)
                month_expiries = {
                    expiry
                    for expiry in candidate_expiries
                    if expiry.year == nearest_month.year
                    and expiry.month == nearest_month.month
                }
                expiry_day = (
                    max(month_expiries) if month_expiries else min(candidate_expiries)
                )
            else:
                expiry_day = min(candidate_expiries)

            ce_candidates = contracts_by_side["CE"].get(expiry_day, [])
            pe_candidates = contracts_by_side["PE"].get(expiry_day, [])
            ce_candidate = min(ce_candidates, key=lambda item: item[1]) if ce_candidates else None
            pe_candidate = min(pe_candidates, key=lambda item: item[1]) if pe_candidates else None
            ce_symbol = ce_candidate[0] if ce_candidate else None
            pe_symbol = pe_candidate[0] if pe_candidate else None

            if ce_candidate is not None and ce_candidate[2] == strike:
                ce_strike = strike - self.cfg.strike_step
                try:
                    rows = self.broker.search_symbols(
                        f"{self.cfg.option_index_symbol} {ce_strike} CE",
                        self.cfg.exchange_options,
                    )
                    shifted_expiry, shifted_contract = select_option_contract(
                        rows,
                        self.cfg.option_index_symbol,
                        ce_strike,
                        "CE",
                        ts.date(),
                        self.cfg.expiry_policy,
                    )
                    shifted_symbol = shifted_contract.get("symbol") if shifted_contract else None
                    shifted_premium = (
                        float(self.broker.get_ltp(shifted_symbol))
                        if isinstance(shifted_symbol, str)
                        else 0.0
                    )
                    if (
                        shifted_expiry == expiry_day
                        and isinstance(shifted_symbol, str)
                        and shifted_premium >= HD_TARGET_PREMIUM
                    ):
                        ce_symbol = shifted_symbol
                        ce_candidate = (shifted_symbol, shifted_premium, ce_strike)
                    else:
                        ce_symbol = None
                        ce_candidate = None
                except Exception as exc:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"HD CE ITM fallback search failed: {exc}",
                    )
                    return

            if pe_candidate is not None and pe_candidate[2] == strike:
                pe_strike = strike + self.cfg.strike_step
                try:
                    rows = self.broker.search_symbols(
                        f"{self.cfg.option_index_symbol} {pe_strike} PE",
                        self.cfg.exchange_options,
                    )
                    shifted_expiry, shifted_contract = select_option_contract(
                        rows,
                        self.cfg.option_index_symbol,
                        pe_strike,
                        "PE",
                        ts.date(),
                        self.cfg.expiry_policy,
                    )
                    shifted_symbol = shifted_contract.get("symbol") if shifted_contract else None
                    shifted_premium = (
                        float(self.broker.get_ltp(shifted_symbol))
                        if isinstance(shifted_symbol, str)
                        else 0.0
                    )
                    if (
                        shifted_expiry == expiry_day
                        and isinstance(shifted_symbol, str)
                        and shifted_premium >= HD_TARGET_PREMIUM
                    ):
                        pe_symbol = shifted_symbol
                        pe_candidate = (shifted_symbol, shifted_premium, pe_strike)
                    else:
                        pe_symbol = None
                        pe_candidate = None
                except Exception as exc:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"HD PE ITM fallback search failed: {exc}",
                    )
                    return

            premiums = {
                "CE": (ce_symbol, ce_candidate[1] if ce_candidate else None),
                "PE": (pe_symbol, pe_candidate[1] if pe_candidate else None),
            }

            def premium_detail(side: str) -> str:
                symbol, premium = premiums[side]
                if symbol is None:
                    return f"{side} contract unavailable at selected expiry"
                return f"{side} {symbol} LTP ₹{premium:.2f}"

            if ce_symbol is None:
                self._record_alert(ts, "RISK", f"HD CE unavailable: {premium_detail('CE')}")
            if pe_symbol is None:
                self._record_alert(ts, "RISK", f"HD PE unavailable: {premium_detail('PE')}")
        else:
            expiry_day = expiry_day_override
            if expiry_day is None:
                expiry_day = self.broker.resolve_nearest_expiry(
                    self.cfg.option_index_symbol,
                    ts.date(),
                    strike,
                    self.cfg.strike_step,
                    preferred_weekday=self.cfg.weekly_expiry_weekday,
                    expiry_policy=self.cfg.expiry_policy,
                )
            if expiry_day is None:
                if self.cfg.expiry_policy == "monthly":
                    expiry_day = choose_monthly_expiry_for_entry(
                        ts.date(),
                        self.cfg.weekly_expiry_weekday,
                    )
                else:
                    expiry_day = choose_weekly_expiry_for_entry(
                        ts.date(),
                        self.cfg.weekly_expiry_weekday,
                    )
        expiry_code = format_expiry_code(expiry_day)
        if getattr(self.signal_provider, "strategy_key", None) != "hd":
            ce_symbol = build_option_symbol(
                self.cfg.option_index_symbol,
                expiry_code,
                strike,
                "CE",
            )
            pe_symbol = build_option_symbol(
                self.cfg.option_index_symbol,
                expiry_code,
                strike,
                "PE",
            )
        assigned_symbols: dict[str, Optional[str]] = {}
        for side, selected_symbol in (("CE", ce_symbol), ("PE", pe_symbol)):
            side_state = self._side_state(side)
            active_symbol = None
            if side_state.position is not None:
                active_symbol = side_state.position.option_symbol
            elif side_state.pending_entry is not None:
                active_symbol = side_state.pending_entry.option_symbol
            assigned_symbol = active_symbol or selected_symbol
            assigned_symbols[side] = assigned_symbol
            if active_symbol is None and side_state.option_symbol != assigned_symbol:
                replacement = self.signal_provider.create_side_state()
                replacement.option_symbol = assigned_symbol
                if side == "CE":
                    self.state.ce = replacement
                else:
                    self.state.pe = replacement

        ce_symbol = assigned_symbols["CE"]
        pe_symbol = assigned_symbols["PE"]
        self.state.ce_symbol = ce_symbol
        self.state.pe_symbol = pe_symbol
        self.state.atm_strike = strike
        self.state.ce.option_symbol = ce_symbol
        self.state.pe.option_symbol = pe_symbol
        self.state.atm_locked = bool(ce_symbol or pe_symbol)
        if self.state.atm_locked:
            self.state.atm_locked_at = ts
        print()
        print("┌" + "─" * 60 + "┐")
        print(f"│ {'STRATEGY — STRIKES LOCKED':^58s} │")
        print("├" + "─" * 60 + "┤")
        print(f"│  Date   : {ts.date()!s:<47s} │")
        print(f"│  Spot   : {spot_price:<47.2f} │")
        print(f"│  Strike : {strike:<47d} │")
        print(f"│  Expiry : {expiry_code:<47s} │")
        print(f"│  CE     : {str(ce_symbol or '-'):<47s} │")
        print(f"│  PE     : {str(pe_symbol or '-'):<47s} │")
        print("└" + "─" * 60 + "┘")
        print()
        lock_message = f"Strike {strike} | CE={ce_symbol} | PE={pe_symbol}"
        if self._is_hd_strategy():
            lock_message += f" | checked at {ts:%H:%M}"
        self._record_alert(ts, "ATM_LOCK", lock_message)

    def _select_hd_contracts(
        self,
        call_contract: Optional[dict[str, object]],
        put_contract: Optional[dict[str, object]],
    ) -> tuple[
        Optional[str],
        Optional[str],
        dict[str, tuple[Optional[str], Optional[float]]],
    ]:
        selected: dict[str, str] = {}
        premiums: dict[str, tuple[Optional[str], Optional[float]]] = {}
        for side, contract in (("CE", call_contract), ("PE", put_contract)):
            if contract is None:
                premiums[side] = (None, None)
                continue
            symbol = contract.get("symbol")
            if not isinstance(symbol, str) or not symbol:
                premiums[side] = (None, None)
                continue
            try:
                premium = float(self.broker.get_ltp(symbol))
            except (TypeError, ValueError):
                premiums[side] = (symbol, None)
                continue
            premiums[side] = (symbol, premium)
            if premium >= HD_TARGET_PREMIUM:
                selected[side] = symbol

        ce_symbol = selected.get("CE")
        pe_symbol = selected.get("PE")
        return ce_symbol, pe_symbol, premiums

    # ── entry placement ────────────────────────────────────────────

    def _cancel_pending_entry_order(
        self,
        side: str,
        pending: PendingEntry,
        ts: datetime,
    ) -> bool:
        order_id = getattr(pending, "order_id", None)
        if self.broker.is_replay or not order_id:
            return True
        try:
            accepted = bool(self.broker.cancel_order(order_id))
        except Exception as exc:
            logger.warning("%s pending order %s cancellation raised: %s", side, order_id, exc)
            accepted = False
        # Dry-run and virtual brokers have no real order book to confirm against.
        if (
            not getattr(self.broker, "requires_position_reconciliation", False)
            or getattr(self.broker, "dry_run", False)
        ):
            if accepted:
                return True
            self._record_alert(
                ts,
                "RISK",
                f"{side} pending order {order_id} cancellation failed; keeping it tracked",
            )
            return False

        # A cancel request can race a fill. Only clear the entry once the
        # broker confirms the order is closed with nothing filled.
        try:
            status = self.broker.get_order_status(order_id)
        except Exception as exc:
            logger.warning("%s pending order %s status unavailable: %s", side, order_id, exc)
            status = {}
        order_state = self._order_state(status)
        filled = self._entry_filled_quantity(pending, status)
        if filled > 0:
            self._record_alert(
                ts,
                "RISK",
                f"{side} pending order {order_id} has {filled} filled unit(s) "
                f"(status={order_state or 'unknown'}); keeping it tracked for fill reconciliation",
            )
            return False
        if order_state in self._ORDER_CLOSED_UNFILLED:
            return True
        self._record_alert(
            ts,
            "RISK",
            f"{side} pending order {order_id} cancellation "
            f"{'requested but not confirmed' if accepted else 'failed'} "
            f"(status={order_state or 'unknown'}); keeping it tracked",
        )
        return False

    _FILL_PRICE_WAIT_SECONDS = 30
    _ORDER_COMPLETE = frozenset({"complete", "filled", "executed"})
    _ORDER_CLOSED_UNFILLED = frozenset({"cancelled", "canceled", "rejected", "failed"})

    @staticmethod
    def _order_state(status: dict) -> str:
        return str(status.get("order_status") or status.get("status") or "").lower()

    def _entry_filled_quantity(self, pending: PendingEntry, status: dict) -> int:
        """Units of a BUY entry order that the broker reports as filled."""
        if self._order_state(status) in self._ORDER_COMPLETE:
            return pending.quantity
        try:
            filled = int(float(status.get("filled_quantity") or 0))
        except (TypeError, ValueError, OverflowError):
            return 0
        return max(0, min(filled, pending.quantity))

    def _close_partial_entry(
        self,
        side: str,
        pending: PendingEntry,
        ts: datetime,
    ) -> Optional[dict]:
        """Cancel the unfilled remainder of a part-filled entry; None until confirmed closed."""
        order_id = pending.order_id or ""
        try:
            self.broker.cancel_order(order_id)
        except Exception as exc:
            logger.warning("%s partial entry %s remainder cancel raised: %s", side, order_id, exc)
        try:
            status = self.broker.get_order_status(order_id)
        except Exception as exc:
            logger.warning("%s partial entry %s status unavailable: %s", side, order_id, exc)
            status = {}
        order_state = self._order_state(status)
        if order_state in self._ORDER_COMPLETE or order_state in self._ORDER_CLOSED_UNFILLED:
            return status
        self._record_alert(
            ts,
            "RISK",
            f"{side} entry order {order_id} is partially filled "
            f"({self._entry_filled_quantity(pending, status)}/{pending.quantity}); "
            "cancelling the remainder, not yet confirmed",
        )
        return None

    def _cancel_pending_entry_with_reason(
        self,
        side: str,
        side_state: BaseSideState,
        ts: datetime,
        reason: str,
        order_already_closed: bool = False,
    ) -> bool:
        pending = side_state.pending_entry
        if pending is None:
            return True
        if not order_already_closed and not self._cancel_pending_entry_order(side, pending, ts):
            return False
        side_state.pending_entry = None
        self.signal_provider.reset_after_entry(side_state)
        alert_time = pending.created_at.strftime("%H:%M")
        self._record_alert(
            ts,
            "CANCEL",
            f"{side} alert at {alert_time}; entry missed: {reason}. "
            "Pending order cancelled; waiting for next alert candle.",
        )
        return True

    def _clear_stale_entry_ready(
        self,
        side: str,
        side_state: BaseSideState,
        ts: datetime,
        reason: str,
    ) -> None:
        """Clear a completed setup that never got a live generate_signal() call.

        Covers the case where entry_ready/first_red_high was set by a warmup
        replay (allow_entries=False) or the setup outlived the entry/signal
        window before a real order was ever attempted - without this, the
        side would show ENTRY_READY forever with no chance to place an order.
        """
        if side_state.position is not None or side_state.pending_entry is not None:
            return
        if not getattr(side_state, "entry_ready", False):
            return
        self.signal_provider.reset_after_entry(side_state)
        self._record_alert(
            ts,
            "CANCEL",
            f"{side} entry-ready setup cleared: {reason}",
        )

    def _cancel_uncertain_entry_order(self, side: str, side_state: BaseSideState, ts: datetime) -> bool:
        if self.broker.is_replay or not side_state.order_submission_uncertain:
            return True
        try:
            open_orders = self.broker.get_open_orders()
        except Exception as exc:
            self._record_alert(ts, "RISK", f"{side} uncertain entry cancellation check failed: {exc}")
            return False
        if open_orders is None:
            self._record_alert(ts, "RISK", f"{side} uncertain entry cancellation check unavailable")
            return False
        matching_orders = [
            order for order in open_orders
            if str(order.get("symbol") or "") == str(side_state.option_symbol or "")
            and str(order.get("action") or order.get("side") or "").upper() == "BUY"
        ]
        for order in matching_orders:
            order_id = str(order.get("orderid") or order.get("order_id") or "")
            if order_id and not self.broker.cancel_order(order_id):
                self._record_alert(ts, "RISK", f"{side} uncertain BUY order cancellation failed: {order_id}")
                return False
            if order_id:
                self._record_alert(ts, "CANCEL", f"{side} cancelled uncertain BUY order order_id={order_id}")
        return True

    def place_pending_entry(
        self,
        side: str,
        side_state: BaseSideState,
        ts: datetime,
        row: pd.Series,
    ) -> None:
        pending_ema_failure = False
        if (
            side_state.position is not None
            or side_state.pending_entry is not None
            or side_state.order_submission_uncertain
        ):
            if side_state.order_submission_uncertain:
                print(
                    f"[TRADE BLOCKED] {side} entry is uncertain for "
                    f"{side_state.option_symbol}; reconcile with Angel One before retry"
                )
            return

        self._sync_daily_loss_count(ts.date())
        if getattr(self, "_loss_reconciliation_pending", False):
            side_state.entry_block_reason = "daily-loss-reconciliation-pending"
            self._record_alert(ts, "RISK", "Trade skipped: daily loss reconciliation pending")
            return
        if self.state.losing_trades_today >= self.cfg.max_losing_trades_per_day:
            side_state.entry_block_reason = "daily-losing-trade-cap"
            self._record_alert(
                ts,
                "RISK",
                f"Trade skipped: daily losing-trade cap reached "
                f"({self.state.losing_trades_today}/{self.cfg.max_losing_trades_per_day})",
            )
            return

        if not self.broker.is_replay and side_state.option_symbol:
            try:
                open_orders = self.broker.get_open_orders()
            except Exception as exc:
                self._record_alert(ts, "RISK", f"{side} entry blocked: order check failed: {exc}")
                return
            if open_orders is None:
                self._record_alert(ts, "RISK", f"{side} entry blocked: order check unavailable")
                return
            matching_orders = [
                order for order in open_orders
                if str(order.get("symbol") or "") == side_state.option_symbol
                and str(order.get("action") or order.get("side") or "BUY").upper() == "BUY"
            ]
            for duplicate_order in matching_orders[1:]:
                order_id = str(duplicate_order.get("orderid") or duplicate_order.get("order_id") or "")
                if order_id:
                    self.broker.cancel_order(order_id)
            if matching_orders:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{side} entry skipped: active broker order exists "
                        f"for {side_state.option_symbol}",
                    )
                    return
            try:
                broker_positions = self.broker.get_position_book()
            except Exception as exc:
                self._record_alert(ts, "RISK", f"{side} entry blocked: position check failed: {exc}")
                return
            if broker_positions is None or not getattr(self.broker, "position_book_available", True):
                self._record_alert(ts, "RISK", f"{side} entry blocked: position check unavailable")
                return
            for broker_position in broker_positions:
                symbol = str(broker_position.get("symbol") or "")
                quantity = int(float(broker_position.get("quantity") or 0))
                if symbol == side_state.option_symbol and quantity > 0:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{side} entry skipped: broker position already exists "
                        f"for {symbol} qty={quantity}",
                    )
                    return

        if self._is_hd_strategy() and ts.time() >= self.cfg.entry_cutoff:
            self._record_alert(
                ts,
                "RISK",
                f"{side} entry blocked: HD entry cutoff reached at "
                f"{self.cfg.entry_cutoff.strftime('%H:%M')}",
            )
            return

        if self._is_ema21_strategy():
            if ts.time() < self.cfg.entry_start or ts.time() >= self.cfg.entry_cutoff:
                self._record_alert(
                    ts,
                    "RISK",
                    f"{side} entry blocked: outside EMA21 entry window",
                )
                return
            if any(
                other.position is not None or other.pending_entry is not None
                for other in (self.state.ce, self.state.pe)
                if other is not side_state
            ):
                self._record_alert(ts, "RISK", f"{side} trade skipped: another side is active")
                return
        if self.state.sl_hits_today >= self.risk.max_sl_per_day:
            self._record_alert(
                ts, "RISK",
                f"Trade skipped: daily SL cap ({self.state.sl_hits_today}/{self.risk.max_sl_per_day})",
            )
            return

        if side_state.option_symbol is None:
            self._record_alert(ts, "RISK", f"{side} trade skipped: ATM symbol not locked yet")
            return

        risk_points = self.signal_provider.compute_risk_points(side_state, row)
        if risk_points is None:
            self._record_alert(
                ts, "RISK", f"{side} trade cancelled: missing swing reference",
            )
            return

        if not self._is_ema21_strategy() and risk_points > self.cfg.max_option_risk_points:
            self._record_alert(
                ts, "RISK",
                f"{side} trade cancelled: risk {risk_points:.2f} > {self.cfg.max_option_risk_points:.2f}",
            )
            return

        entry_level = self.signal_provider.compute_entry_trigger_level(side_state, row)
        stop_level = self.signal_provider.compute_stop_level(side_state, row)
        if self._is_ema21_strategy():
            entry_level = self._round_option_price(entry_level)
            stop_level = self._round_option_price(stop_level)
            risk_points = entry_level - stop_level
            if risk_points > self.cfg.max_option_risk_points:
                self._record_alert(
                    ts, "RISK",
                    f"{side} trade cancelled before order: entry-SL gap {risk_points:.2f} "
                    f"> {self.cfg.max_option_risk_points:.2f} points",
                )
                # This trigger/stop pair is permanently invalid (same setup_low
                # and first_red_high would keep failing), so reset the
                # confirmation candle instead of leaving the side stuck in
                # ENTRY_READY waiting for an expiry timeout.
                self.signal_provider.reset_after_entry(side_state)
                return

        # Legacy strategies retain the existing VWAP room filter.
        if self.signal_provider.applies_vwap_room_filter():
            # VWAP room filter: entry below VWAP must have at least 1.5 RR of headroom.
            vwap = float(row["vwap"]) if not pd.isna(row["vwap"]) else None
            if vwap is not None and entry_level < vwap:
                room = vwap - entry_level
                required = self.cfg.min_vwap_room_rr * risk_points
                if room < required:
                    self._record_alert(
                        ts, "RISK",
                        f"{side} trade cancelled: VWAP room {room:.2f} < {self.cfg.min_vwap_room_rr} RR ({required:.2f})",
                    )
                    return
        lots = self.signal_provider.compute_entry_lots(row, self.cfg)
        quantity = lots * self.cfg.option_lot_size

        trigger_level = entry_level

        if self.signal_provider.submit_stop_limit_on_signal():
            limit_level = trigger_level + self.signal_provider.entry_limit_buffer(self.cfg)
            print(
                f"[TRADE PREVIEW] ABOUT TO PLACE ENTRY ORDER "
                f"side={side} symbol={side_state.option_symbol} qty={quantity} "
                f"type=SL trigger={trigger_level:.2f} limit={limit_level:.2f} "
                f"stop={stop_level:.2f} time={ts}"
            )
            try:
                order_id = self.broker.place_stop_limit_order(
                    side_state.option_symbol,
                    OrderSide.BUY,
                    quantity,
                    trigger_price=trigger_level,
                    limit_price=limit_level,
                )
            except Exception as exc:
                # A timeout is ambiguous: the broker may have accepted the order.
                # Block this side rather than submitting a duplicate.
                side_state.order_submission_uncertain = True
                self._record_alert(
                    ts,
                    "RISK",
                    f"{side} entry submission uncertain for {side_state.option_symbol}; "
                    f"manual broker reconciliation required: {exc}",
                )
                self._record_alert(
                    ts,
                    "UNCERTAIN_ENTRY",
                    f"Uncertain {side} {side_state.option_symbol} qty={quantity} "
                    f"trigger={trigger_level:.2f} SL={stop_level:.2f}",
                )
                return
        else:
            order_id = None

        side_state.pending_entry = PendingEntry(
            signal=Signal.BUY_CE if side == "CE" else Signal.BUY_PE,
            created_at=ts,
            option_symbol=side_state.option_symbol,
            quantity=quantity,
            option_trigger_level=trigger_level,
            option_stop_level=stop_level,
            trigger_candle_high=float(row["high"]),
            trigger_candle_low=float(row["low"]),
            order_id=order_id,
        )

        self._record_alert(
            ts, "PENDING_ENTRY",
            f"Pending {side} {side_state.option_symbol} qty={quantity} "
            f"trigger={trigger_level:.2f} SL={stop_level:.2f} lots={lots} "
            f"option_risk={risk_points:.2f}"
            + (
                f" order_id={order_id}"
                if self._is_hd_strategy() and order_id
                else ""
            ),
        )
        print(self._fmt_candle_context(row, side_state.option_symbol, self._is_ema21_strategy()))

    def try_fill_pending_entry(
        self,
        side: str,
        side_state: BaseSideState,
        ts: datetime,
        row: pd.Series,
    ) -> None:
        if side_state.order_submission_uncertain:
            return
        pending = side_state.pending_entry
        if pending is None:
            return

        if self._is_ema21_strategy() and ts.time() >= self.cfg.entry_cutoff:
            self._cancel_pending_entry_with_reason(
                side,
                side_state,
                ts,
                f"entry cutoff reached at {self.cfg.entry_cutoff.strftime('%H:%M')}",
            )
            return

        candle_seconds = max(1, self.cfg.timeframe_minutes * 60)
        # Normalize datetimes to handle timezone-aware vs timezone-naive mismatch
        ts_normalized = ts.replace(tzinfo=None) if ts.tzinfo else ts
        created_at_normalized = pending.created_at.replace(tzinfo=None) if pending.created_at.tzinfo else pending.created_at
        elapsed_seconds = max(0.0, (ts_normalized - created_at_normalized).total_seconds())
        candles_elapsed = int(elapsed_seconds // candle_seconds)
        if not self._is_hd_strategy() and candles_elapsed > self.cfg.pending_entry_expiry_candles:
            self._cancel_pending_entry_with_reason(
                side,
                side_state,
                ts,
                f"entry window expired after {candles_elapsed} candles "
                f"(limit={self.cfg.pending_entry_expiry_candles})",
            )
            return

        if not self._is_ema21_strategy() and float(row["low"]) <= pending.option_stop_level:
            self._cancel_pending_entry_with_reason(
                side,
                side_state,
                ts,
                f"SL breached (low={float(row['low']):.2f} <= SL={pending.option_stop_level:.2f})",
            )
            return

        if float(row["high"]) >= pending.option_trigger_level:
            limit_price = (
                pending.option_trigger_level
                + self.signal_provider.entry_limit_buffer(self.cfg)
            )
            if float(row["low"]) > limit_price:
                self._cancel_pending_entry_with_reason(
                    side,
                    side_state,
                    ts,
                    f"trigger missed in gap (low={float(row['low']):.2f} > limit={limit_price:.2f})",
                )
                return

        if self._uses_broker_confirmed_fill() and not self.broker.is_replay:
            status = self.broker.get_order_status(pending.order_id or "")
            order_status = self._order_state(status)
            filled_quantity = self._entry_filled_quantity(pending, status)
            if order_status in self._ORDER_CLOSED_UNFILLED and filled_quantity <= 0:
                self._cancel_pending_entry_with_reason(
                    side,
                    side_state,
                    ts,
                    f"broker order was {order_status}",
                    order_already_closed=True,
                )
            elif order_status in self._ORDER_COMPLETE or filled_quantity > 0:
                if order_status not in self._ORDER_COMPLETE | self._ORDER_CLOSED_UNFILLED:
                    # Policy: keep the filled units, cancel the unfilled remainder.
                    closed_status = self._close_partial_entry(side, pending, ts)
                    if closed_status is None:
                        return
                    status = closed_status
                    order_status = self._order_state(status)
                    filled_quantity = self._entry_filled_quantity(pending, status)
                    if filled_quantity <= 0:
                        self._cancel_pending_entry_with_reason(
                            side,
                            side_state,
                            ts,
                            f"broker order was {order_status}",
                            order_already_closed=True,
                        )
                        return
                quantity = filled_quantity
                broker_quantity = self._broker_quantity(pending.option_symbol)
                if broker_quantity == 0:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{side} completed entry order has no broker position; "
                        f"clearing stale pending state for {pending.option_symbol}",
                    )
                    side_state.pending_entry = None
                    self.signal_provider.reset_after_entry(side_state)
                    return
                if broker_quantity is not None and broker_quantity < quantity:
                    side_state.order_submission_uncertain = True
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{side} entry fill blocked: broker quantity for {pending.option_symbol} "
                        f"is {broker_quantity}, expected long quantity is {quantity}",
                    )
                    return
                if self._is_ema21_strategy():
                    try:
                        option_ltp = float(status.get("average_price") or 0)
                    except (TypeError, ValueError, OverflowError):
                        option_ltp = 0.0
                    if not math.isfinite(option_ltp) or option_ltp <= 0:
                        if pending.fill_price_missing_since is None:
                            pending.fill_price_missing_since = ts
                            self._record_alert(
                                ts, "RISK",
                                f"{side} entry fill price unavailable for {pending.option_symbol}; "
                                f"waiting up to {self._FILL_PRICE_WAIT_SECONDS}s for the broker average",
                            )
                            return
                        if (ts - pending.fill_price_missing_since).total_seconds() < self._FILL_PRICE_WAIT_SECONDS:
                            return
                        # The filled units must not stay unprotected indefinitely, so
                        # estimate the fill from the entry trigger and flag it.
                        option_ltp = float(pending.option_trigger_level)
                        self._record_alert(
                            ts, "RISK",
                            f"{side} entry fill price still unavailable for {pending.option_symbol}; "
                            f"using trigger {option_ltp:.2f} as an estimate - verify the broker fill",
                        )
                else:
                    option_ltp = float(
                        status.get("average_price") or status.get("price") or pending.option_trigger_level
                    )
                actual_risk = option_ltp - pending.option_stop_level
                if actual_risk > self.cfg.max_option_risk_points:
                    self._record_alert(
                        ts,
                        "RISK",
                        f"{side} fill risk {actual_risk:.2f} exceeds limit "
                        f"{self.cfg.max_option_risk_points:.2f}; exiting {pending.option_symbol}",
                    )
                    try:
                        exit_order_id = self.broker.place_market_order(
                            pending.option_symbol,
                            OrderSide.SELL,
                            quantity,
                        )
                    except Exception as exc:
                        self._record_alert(
                            ts,
                            "ERROR",
                            f"{side} risk-breach exit failed for {pending.option_symbol}: {exc}",
                        )
                        side_state.order_submission_uncertain = True
                        return
                    # Track the emergency exit until the broker confirms it, so a
                    # delayed, rejected or part-filled SELL is never forgotten.
                    breach_position = Position(
                        option_symbol=pending.option_symbol,
                        option_type=side,
                        quantity=quantity,
                        initial_quantity=quantity,
                        entry_price=option_ltp,
                        entry_time=ts,
                        option_stop_level=pending.option_stop_level,
                        option_entry_trigger=pending.option_trigger_level,
                        option_risk_points=actual_risk,
                        progress_status="Risk-breach exit pending broker fill confirmation",
                    )
                    breach_position.pending_exit = PendingExit(
                        exit_order_id,
                        quantity,
                        f"Fill risk {actual_risk:.2f} exceeded limit",
                        False,
                        option_ltp,
                    )
                    side_state.position = breach_position
                    self._persist_exit_intent(breach_position)
                    side_state.pending_entry = None
                    self.signal_provider.reset_after_entry(side_state)
                    self._reconcile_exit_order(side_state, ts)
                    return
                side_state.position = Position(
                    option_symbol=pending.option_symbol,
                    option_type=side,
                    quantity=quantity,
                    initial_quantity=quantity,
                    entry_price=option_ltp,
                    entry_time=ts,
                    option_stop_level=pending.option_stop_level,
                    option_entry_trigger=pending.option_trigger_level,
                    option_risk_points=actual_risk,
                )
                if actual_risk <= 0:
                    self._record_alert(
                        ts, "RISK",
                        f"{side} fill price is at or below the initial SL for {pending.option_symbol}; "
                        "RR trailing unavailable, check broker position immediately",
                    )
                self._place_protective_stop(side, side_state.position, ts)
                side_state.pending_entry = None
                self.total_entries += 1
                self.signal_provider.reset_after_entry(side_state)
                self._record_alert(
                    ts, "ENTRY",
                    f"Entered {side} {pending.option_symbol} @ {option_ltp:.2f}, "
                    f"qty={quantity}, trigger={pending.option_trigger_level:.2f}, "
                    f"SL={pending.option_stop_level:.2f}, "
                    f"option_risk={actual_risk:.2f}"
                    + (
                        f", order_id={pending.order_id}"
                        if self._is_hd_strategy() and pending.order_id
                        else ""
                    ),
                )
            return

        if self._is_ema21_strategy():
            ema21 = row.get("ema21")
            if ema21 is not None and not pd.isna(ema21) and float(row["close"]) <= float(ema21):
                self._cancel_pending_entry_with_reason(
                    side,
                    side_state,
                    ts,
                    f"EMA21 close failure (close={float(row['close']):.2f} <= EMA21={float(ema21):.2f})",
                )
                return

        # Cancel pending after configured number of candles from setup bar.
        if float(row["high"]) < pending.option_trigger_level:
            return

        option_symbol = pending.option_symbol
        risk_points = abs(pending.option_trigger_level - pending.option_stop_level)

        # FRD §5.1: entry via STOP_LIMIT (trigger + 0.5 limit buffer).
        simulated_fill = self.broker.simulate_stop_limit_fill(
            option_symbol,
            pending.option_trigger_level,
            limit_price,
        )
        if simulated_fill is not None:
            option_ltp = simulated_fill
        else:
            if self.broker.is_replay:
                # A stop-limit order remains working when a candle gaps above
                # its limit; expiry, EMA failure, cutoff, or strategy-specific
                # invalidation owns cancellation. Do not invent a fill here.
                return
            option_ltp = self.broker.get_ltp(option_symbol)

        try:
            print(
                f"[TRADE PREVIEW] ABOUT TO PLACE ENTRY ORDER "
                f"side={side} symbol={option_symbol} qty={pending.quantity} "
                f"type=SL trigger={pending.option_trigger_level:.2f} "
                f"limit={limit_price:.2f} stop={pending.option_stop_level:.2f} time={ts}"
            )
            self.broker.place_stop_limit_order(
                option_symbol, OrderSide.BUY, pending.quantity,
                trigger_price=pending.option_trigger_level,
                limit_price=limit_price,
            )
        except Exception as exc:
            # The request may have reached the broker even without a response.
            side_state.order_submission_uncertain = True
            self._record_alert(
                ts,
                "RISK",
                f"{side} entry submission uncertain for {option_symbol}; "
                f"manual broker reconciliation required: {exc}",
            )
            self._record_alert(
                ts,
                "UNCERTAIN_ENTRY",
                f"Uncertain {side} {option_symbol} qty={pending.quantity} "
                f"trigger={pending.option_trigger_level:.2f} SL={pending.option_stop_level:.2f}",
            )
            return

        if self._uses_broker_confirmed_fill():
            risk_points = option_ltp - pending.option_stop_level
        side_state.position = Position(
            option_symbol=option_symbol,
            option_type=side,
            quantity=pending.quantity,
            initial_quantity=pending.quantity,
            entry_price=option_ltp,
            entry_time=ts,
            option_stop_level=pending.option_stop_level,
            option_entry_trigger=pending.option_trigger_level,
            option_risk_points=risk_points,
        )
        self._place_protective_stop(side, side_state.position, ts)
        side_state.pending_entry = None
        self.total_entries += 1
        self.signal_provider.reset_after_entry(side_state)

        self._record_alert(
            ts, "ENTRY",
            f"Entered {side} {option_symbol} @ {option_ltp:.2f}, "
            f"trigger={pending.option_trigger_level:.2f}, "
            f"SL={pending.option_stop_level:.2f}, option_risk={risk_points:.2f}"
            + (
                f", order_id={pending.order_id}"
                if self._is_hd_strategy() and pending.order_id
                else ""
            ),
        )
        print(self._fmt_candle_context(row, option_symbol, self._is_ema21_strategy()))

    # ── position monitoring ────────────────────────────────────────

    def compute_rr_progress(self, pos: Position, row: pd.Series) -> float:
        if pos.option_risk_points <= 0:
            return 0.0
        rr_entry = pos.entry_price if self._uses_broker_confirmed_fill() else pos.option_entry_trigger
        favorable_move = float(row["high"]) - rr_entry
        return favorable_move / pos.option_risk_points

    def execute_partial_exit(
        self,
        side_state: BaseSideState,
        exit_quantity: int,
        reason: str,
    ) -> None:
        pos = side_state.position
        if pos is None:
            return
        qty = min(exit_quantity, pos.quantity)
        if qty <= 0:
            return
        self._exit_position(
            side_state,
            self.last_processed_candle_time or pos.entry_time,
            qty,
            reason,
            is_hard_sl=False,
        )

    def _partial_booking_plan(self, pos: Position) -> tuple[float, int]:
        lot_size = max(self.cfg.option_lot_size, 1)
        initial_lots = max(pos.initial_quantity // lot_size, 0)
        remaining_lots = max(pos.quantity // lot_size, 0)
        booked_lots = max(initial_lots - remaining_lots, 0)
        lots_per_booking = max(self.cfg.partial_booking_lots, 1)
        completed_rungs = booked_lots // lots_per_booking
        target_rr = self.cfg.t2_rr + completed_rungs * self.cfg.partial_booking_interval_rr
        lots_available_to_book = max(remaining_lots - 1, 0)
        lots_to_book = min(lots_per_booking, lots_available_to_book)
        return target_rr, lots_to_book * lot_size

    def _manage_partial_booking(
        self,
        side_state: BaseSideState,
        rr: float,
        ts: datetime,
        source: str,
    ) -> None:
        pos = side_state.position
        if (
            pos is None
            or not self.cfg.partial_booking_enabled
        ):
            return

        target_rr, partial_quantity = self._partial_booking_plan(pos)
        if partial_quantity <= 0 or rr < target_rr:
            return

        lot_size = max(self.cfg.option_lot_size, 1)
        booked_lots = partial_quantity // lot_size
        self.execute_partial_exit(
            side_state,
            partial_quantity,
            f"{target_rr:.1f} RR ({source}) — booked {booked_lots} lot(s)",
        )
        pos = side_state.position
        if pos is None or pos.pending_exit is not None:
            return

        pos.t2_done = pos.quantity < pos.initial_quantity
        next_target_rr, next_partial_quantity = self._partial_booking_plan(pos)
        pos.next_target_rr = next_target_rr if next_partial_quantity > 0 else None
        pos.progress_status = (
            f"{target_rr:.1f}R reached - booked {booked_lots} lot(s); "
            f"looking for {next_target_rr:.1f}R"
            if next_partial_quantity > 0
            else f"{target_rr:.1f}R reached - trailing final lot"
        )

    def manage_targets(self, side_state: BaseSideState, row: pd.Series) -> None:
        """FRD §6: Step-trailing SL logic.

                - At 1.0 RR arm breakeven for every position size.
                - Book configured lots at the initial RR, then at each configured
                    RR interval while retaining one lot for trailing.
                - Trail the final lot until the strategy's exit rules trigger.
        """
        pos = side_state.position
        if pos is None:
            return

        rr = self.compute_rr_progress(pos, row)
        ir = pos.option_risk_points

        # At 1.0 RR — arm breakeven for every position size.
        if rr >= self.cfg.t1_rr and not pos.t1_done:
            pos.breakeven_armed = True
            pos.t1_done = True
            pos.trailing_sl_level = pos.entry_price
            pos.option_stop_level = pos.entry_price
            pos.highest_rr_step = self.cfg.t1_rr
            pos.next_target_rr = self.cfg.t2_rr
            pos.progress_status = f"{self.cfg.t1_rr:.1f}R reached - looking for {self.cfg.t2_rr:.1f}R"
            target_rr, partial_quantity = self._partial_booking_plan(pos)
            if not (self.cfg.partial_booking_enabled and partial_quantity > 0 and rr >= target_rr):
                self._refresh_protective_stop(pos.option_type, pos, self.last_processed_candle_time or pos.entry_time)
            self._record_alert(
                self.last_processed_candle_time or pos.entry_time,
                "TARGET",
                f"{pos.option_type} {self.cfg.t1_rr} RR hit — local SL={pos.option_stop_level:.2f}",
            )

        self._manage_partial_booking(
            side_state,
            rr,
            self.last_processed_candle_time or pos.entry_time,
            "candle",
        )
        pos = side_state.position
        if pos is None or pos.pending_exit is not None:
            return

        if self._is_hd_strategy():
            self._advance_hd_trailing(
                side_state,
                rr,
                self.last_processed_candle_time or pos.entry_time,
            )
            return

        # Step-trailing: at 1.5R protect 0.5R, then advance by 0.5R.
        if pos.breakeven_armed and ir > 0:
            step = max(self.cfg.trailing_step_rr, 0.01)
            current_step = (
                self.cfg.t1_rr + int((rr - self.cfg.t1_rr + 1e-9) / step) * step
                if self._is_ema21_strategy() else int(rr / step) * step
            )
            if current_step >= pos.highest_rr_step:
                trail_offset = self.cfg.t1_rr if self._is_ema21_strategy() else 1.5
                new_sl = pos.entry_price + (current_step - trail_offset) * ir
                if pos.trailing_sl_level is None or new_sl > pos.trailing_sl_level:
                    pos.trailing_sl_level = new_sl
                    pos.option_stop_level = new_sl
                    pos.highest_rr_step = current_step
                    self._refresh_protective_stop(pos.option_type, pos, self.last_processed_candle_time or pos.entry_time)
                    new_sl = pos.option_stop_level
                    pos.next_target_rr = current_step + step
                    next_booking_rr, next_partial_quantity = self._partial_booking_plan(pos)
                    if self.cfg.partial_booking_enabled and next_partial_quantity <= 0:
                        trailing_status = "trailing final lot"
                    elif self.cfg.partial_booking_enabled:
                        trailing_status = f"next booking at {next_booking_rr:.1f}R"
                    else:
                        trailing_status = "trailing position"
                    pos.progress_status = (
                        f"{current_step:.1f}R reached - local SL shifted to {new_sl:.2f}; "
                        f"{trailing_status}"
                    )
                    self._record_alert(
                        self.last_processed_candle_time or pos.entry_time,
                        "TSL",
                        f"{pos.option_type} {current_step} RR — local TSL raised to {new_sl:.2f}",
                    )

    def _advance_hd_trailing(
        self,
        side_state: BaseSideState,
        rr: float,
        ts: datetime,
    ) -> None:
        pos = side_state.position
        if pos is None or not pos.breakeven_armed or pos.option_risk_points <= 0:
            return
        step = float(self.cfg.trailing_step_rr)
        if step <= 0:
            return
        milestone = max(float(self.cfg.t1_rr), pos.highest_rr_step) + step
        while rr + 1e-9 >= milestone:
            new_stop = pos.entry_price + (milestone - self.cfg.t1_rr) * pos.option_risk_points
            if pos.trailing_sl_level is None or new_stop > pos.trailing_sl_level:
                pos.trailing_sl_level = new_stop
                pos.option_stop_level = new_stop
                self._refresh_protective_stop(pos.option_type, pos, ts)
                self._record_alert(
                    ts,
                    "TSL",
                    f"{pos.option_type} {milestone:.2f} RR milestone hit — local TSL raised to {new_stop:.2f}",
                )
            pos.highest_rr_step = milestone
            pos.next_target_rr = milestone + step
            pos.progress_status = (
                f"{milestone:.2f}R reached - local SL shifted to {pos.option_stop_level:.2f}; "
                f"looking for {pos.next_target_rr:.2f}R"
            )
            milestone += step

    def check_trailing_stop(self, side_state: BaseSideState, row: Optional[pd.Series] = None) -> None:
        """Exit if the candle low or live LTP drops to the trailing SL level."""
        pos = side_state.position
        if pos is None or not pos.breakeven_armed:
            return
        sl_level = pos.trailing_sl_level if pos.trailing_sl_level is not None else pos.entry_price
        if row is not None:
            observed_price = float(row["low"])
            if observed_price > sl_level:
                return
            reason = f"Trailing stop hit: candle low {observed_price:.2f} <= TSL {sl_level:.2f}"
        else:
            observed_price = self.broker.get_ltp(pos.option_symbol)
            if observed_price <= 0 or observed_price > sl_level:
                return
            reason = f"Trailing stop hit: LTP {observed_price:.2f} <= TSL {sl_level:.2f}"
        if observed_price <= sl_level:
            self._exit_position(
                side_state,
                self.last_processed_candle_time or pos.entry_time,
                pos.quantity,
                reason,
                is_hard_sl=False,
                row=row,
            )

    def monitor_open_position(self, side_state: BaseSideState, row: pd.Series) -> None:
        """Check HD live candle stops and replay candle-based stop/target logic."""
        pos = side_state.position
        if pos is None:
            return

        if not self.broker.is_replay:
            if not self._is_hd_strategy():
                return
            candle_time = row["datetime"]
            entry_time = pos.entry_time
            candle_time = candle_time.replace(tzinfo=None) if candle_time.tzinfo else candle_time
            entry_time = entry_time.replace(tzinfo=None) if entry_time.tzinfo else entry_time
            if candle_time <= entry_time:
                return

        option_low = float(row["low"])

        if option_low <= pos.option_stop_level:
            trailing_hit = self._is_hd_strategy() and pos.breakeven_armed
            self._exit_position(
                side_state,
                self.last_processed_candle_time or pos.entry_time,
                pos.quantity,
                (
                    f"Trailing stop hit: option low {option_low:.2f} <= TSL {pos.option_stop_level:.2f}"
                    if trailing_hit
                    else f"Catastrophic stop hit: option low {option_low:.2f} <= SL {pos.option_stop_level:.2f}"
                ),
                is_hard_sl=not trailing_hit,
                row=row,
            )
            return

        if not self.broker.is_replay:
            return

        self.manage_targets(side_state, row)
        self.check_trailing_stop(side_state, row=row)

    def force_square_off_side(self, side_state: BaseSideState, ts: datetime) -> None:
        pending = side_state.pending_entry
        if pending is not None:
            side = "CE" if side_state is self.state.ce else "PE"
            if self._cancel_pending_entry_order(side, pending, ts):
                side_state.pending_entry = None
                self._record_alert(
                    ts,
                    "CANCEL",
                    f"{side} pending entry cancelled at replay end: trigger/fill not reached "
                    f"for {pending.option_symbol} (trigger={pending.option_trigger_level:.2f})",
                )
        pos = side_state.position
        if pos is None:
            return
        self._exit_position(
            side_state, ts, pos.quantity,
            f"Forced square-off at {ts.time()} for {pos.option_symbol}",
            is_hard_sl=False,
        )

    # ── tick-level monitoring (FRD §5.2 / §6) ──────────────────────

    def process_setup_tick(self, side: str, ltp: float, ts: datetime) -> bool:
        """Process a setup tick; EMA21 entries are confirmed on closed candles only."""
        side_state = self._side_state(side)
        process_setup_tick = getattr(self.signal_provider, "process_setup_tick", None)
        if (
            not callable(process_setup_tick)
            or side_state.position is not None
            or side_state.pending_entry is not None
            or not getattr(side_state, "setup_active", False)
        ):
            return False

        armed = bool(process_setup_tick(side_state, float(ltp), ts))
        if not armed:
            return False

        live_high = float(side_state.live_confirmation_high or ltp)
        live_low = float(side_state.live_confirmation_low or ltp)
        row = pd.Series(
            {
                "datetime": ts,
                "open": float(side_state.live_confirmation_open or ltp),
                "high": live_high,
                "low": live_low,
                "close": float(ltp),
                "ema21": side_state.last_ema21,
            }
        )
        signal = self.signal_provider.generate_signal(side, side_state, row, None)
        if signal not in (Signal.BUY_CE, Signal.BUY_PE):
            return False

        self._record_alert(
            ts,
            "SIGNAL",
            f"{side} {signal.value} signal during live red confirmation "
            f"at LTP={float(ltp):.2f} symbol={side_state.option_symbol or '-'}",
        )
        had_pending = side_state.pending_entry is not None
        self.place_pending_entry(side, side_state, ts, row)
        return not had_pending and side_state.pending_entry is not None

    def process_tick(self, side: str, ltp: float, ts: datetime) -> None:
        """Called on every WebSocket tick for a side with an active position.

        Handles:
        - Hard SL exit
        - Step-trailing SL advancement + exit
        - Partial exit at 2.0 RR for multi-lot positions
        - Breakeven at 1.5 RR and trailing for every position size
        """
        self._sync_shared_sl_count(self.state.trading_day or ts.date())
        side_state = self._side_state(side)
        if self._reconcile_exit_order(side_state, ts):
            return
        pos = side_state.position
        if pos is None:
            return

        self.last_processed_candle_time = ts
        pos.current_price = float(ltp)
        ir = pos.option_risk_points

        # Hard SL check.
        if ltp <= pos.option_stop_level:
            trailing_hit = self._is_hd_strategy() and pos.breakeven_armed
            self._exit_position(
                side_state, ts, pos.quantity,
                (
                    f"Trailing stop hit (tick): LTP {ltp:.2f} <= TSL {pos.option_stop_level:.2f}"
                    if trailing_hit
                    else f"Hard SL hit (tick): LTP {ltp:.2f} <= SL {pos.option_stop_level:.2f}"
                ),
                is_hard_sl=not trailing_hit,
            )
            return

        if ir <= 0:
            return

        if pos.protective_stop_retry_at is not None and ts >= pos.protective_stop_retry_at:
            self._refresh_protective_stop(pos.option_type, pos, ts)

        # Compute current RR from tick LTP.
        rr_entry = pos.entry_price if self._uses_broker_confirmed_fill() else pos.option_entry_trigger
        rr = (ltp - rr_entry) / ir
        lot_qty = self.cfg.option_lot_size

        # At 1.0 RR — arm breakeven for both 1-lot and 2-lot positions.
        if rr >= self.cfg.t1_rr and not pos.t1_done:
            pos.breakeven_armed = True
            pos.t1_done = True
            pos.trailing_sl_level = pos.entry_price
            pos.option_stop_level = pos.entry_price
            pos.highest_rr_step = self.cfg.t1_rr
            pos.next_target_rr = self.cfg.t2_rr
            pos.progress_status = f"{self.cfg.t1_rr:.1f}R reached - looking for {self.cfg.t2_rr:.1f}R"
            target_rr, partial_quantity = self._partial_booking_plan(pos)
            if not (self.cfg.partial_booking_enabled and partial_quantity > 0 and rr >= target_rr):
                self._refresh_protective_stop(pos.option_type, pos, ts)
            self._record_alert(
                ts,
                "TSL",
                f"{pos.option_type} {self.cfg.t1_rr} RR (tick) — local SL to entry"
                if pos.option_stop_level == pos.entry_price
                else f"{pos.option_type} {self.cfg.t1_rr} RR (tick) — local TSL={pos.option_stop_level:.2f}",
            )

        self._manage_partial_booking(side_state, rr, ts, "tick")
        pos = side_state.position
        if pos is None or pos.pending_exit is not None:
            return

        if self._is_hd_strategy():
            self._advance_hd_trailing(side_state, rr, ts)
            return

        # Step-trailing: at 1.5R protect 0.5R, then advance by 0.5R.
        if pos.breakeven_armed and ir > 0:
            step = max(self.cfg.trailing_step_rr, 0.01)
            current_step = (
                self.cfg.t1_rr + int((rr - self.cfg.t1_rr + 1e-9) / step) * step
                if self._is_ema21_strategy() else int(rr / step) * step
            )
            if current_step >= pos.highest_rr_step:
                trail_offset = self.cfg.t1_rr if self._is_ema21_strategy() else 1.5
                new_sl = pos.entry_price + (current_step - trail_offset) * ir
                if pos.trailing_sl_level is None or new_sl > pos.trailing_sl_level:
                    pos.trailing_sl_level = new_sl
                    pos.option_stop_level = new_sl
                    pos.highest_rr_step = current_step
                    self._refresh_protective_stop(pos.option_type, pos, ts)
                    new_sl = pos.option_stop_level
                    pos.next_target_rr = current_step + step
                    next_booking_rr, next_partial_quantity = self._partial_booking_plan(pos)
                    if self.cfg.partial_booking_enabled and next_partial_quantity <= 0:
                        trailing_status = "trailing final lot"
                    elif self.cfg.partial_booking_enabled:
                        trailing_status = f"next booking at {next_booking_rr:.1f}R"
                    else:
                        trailing_status = "trailing position"
                    pos.progress_status = (
                        f"{current_step:.1f}R reached - local SL shifted to {new_sl:.2f}; "
                        f"{trailing_status}"
                    )
                    self._record_alert(ts, "TSL", f"{pos.option_type} {current_step} RR (tick) — local TSL={new_sl:.2f}")

        # Check trailing stop on this tick.
        if pos.breakeven_armed:
            sl_level = pos.trailing_sl_level if pos.trailing_sl_level is not None else pos.entry_price
            if ltp <= sl_level:
                self._exit_position(
                    side_state, ts, pos.quantity,
                    f"TSL hit (tick): LTP {ltp:.2f} <= TSL {sl_level:.2f}",
                    is_hard_sl=False,
                )

    # ── main per-bar entry point ────────────────────────────────────

    def process_option_candle(
        self,
        side: str,
        row: pd.Series,
        prev_row: Optional[pd.Series],
        allow_entries: bool = True,
        preserve_setup_state: bool = False,
    ) -> None:
        ts = row["datetime"]
        self.last_processed_candle_time = ts
        self.on_day_transition_if_needed(ts)
        self._sync_shared_sl_count(ts.date())

        side_state = self._side_state(side)
        if self._reconcile_exit_order(side_state, ts):
            self._record_trace_row(side, side_state, row, Signal.NONE, False, "EXIT_PENDING")
            return
        signal: Signal = Signal.NONE
        remark = "NO_ENTRY"
        trade_initiated = False
        state_updated = False
        had_pending_before = side_state.pending_entry is not None
        had_position_before = side_state.position is not None

        # Update indicator cache for status display.
        side_state.last_close = float(row["close"])
        ema21_val = row.get("ema21")
        side_state.last_ema21 = None if (ema21_val is None or pd.isna(ema21_val)) else float(ema21_val)
        rsi_val = row.get("rsi3")
        side_state.last_rsi = None if (rsi_val is None or pd.isna(rsi_val)) else float(rsi_val)
        for attr, col in (("last_ema13", "ema13"), ("last_ema20", "ema20"), ("last_ema50", "ema50")):
            v = row.get(col)
            setattr(side_state, attr, None if (v is None or pd.isna(v)) else float(v))

        if self.must_force_square_off(ts):
            self.force_square_off_side(side_state, ts)
            remark = "FORCE_SQUARE_OFF"
            self._record_trace_row(side, side_state, row, signal, False, remark)
            return

        if (
            self._is_ema21_strategy()
            and side_state.position is not None
            and ema21_val is not None
            and not pd.isna(ema21_val)
            and float(row["close"]) < float(ema21_val)
        ):
            self.monitor_open_position(side_state, row)
            exit_remark = "EMA_CLOSE_EXIT"
            if side_state.position is not None:
                self._exit_position(
                    side_state,
                    ts,
                    side_state.position.quantity,
                    "EMA-21 close exit",
                    is_hard_sl=False,
                    row=row,
                )
            else:
                exit_remark = "POSITION_EXITED_BY_PROTECTION"
            if side_state.position is None and had_position_before:
                self.signal_provider.reset_after_entry(side_state)
            self._record_trace_row(side, side_state, row, signal, False, exit_remark)
            return

        if not self.in_trade_window(ts):
            remark = "OUTSIDE_TRADE_WINDOW"
            self._record_trace_row(side, side_state, row, signal, False, remark)
            return

        if side_state.option_symbol is None:
            remark = "ATM_NOT_LOCKED"
            self._record_trace_row(side, side_state, row, signal, False, remark)
            return

        if self._is_ema21_strategy() and ts.time() >= self.cfg.entry_cutoff:
            if side_state.pending_entry is not None:
                self._cancel_pending_entry_with_reason(
                    side,
                    side_state,
                    ts,
                    f"entry cutoff reached at {self.cfg.entry_cutoff.strftime('%H:%M')}",
                )
            else:
                self._clear_stale_entry_ready(
                    side, side_state, ts,
                    f"entry cutoff reached at {self.cfg.entry_cutoff.strftime('%H:%M')}",
                )
            self.monitor_open_position(side_state, row)
            remark = "OUTSIDE_ENTRY_WINDOW"
            self._record_trace_row(side, side_state, row, signal, False, remark)
            return

        if not self.in_signal_window(ts):
            if side_state.pending_entry is not None:
                self._cancel_pending_entry_with_reason(
                    side,
                    side_state,
                    ts,
                    f"entry cutoff reached at {self.cfg.signal_cutoff.strftime('%H:%M')}",
                )
            else:
                self._clear_stale_entry_ready(
                    side, side_state, ts,
                    f"entry cutoff reached at {self.cfg.signal_cutoff.strftime('%H:%M')}",
                )
            self.monitor_open_position(side_state, row)
            remark = "OUTSIDE_SIGNAL_WINDOW"
            self._record_trace_row(side, side_state, row, signal, False, remark)
            return

        if not allow_entries:
            if preserve_setup_state:
                self.signal_provider.update_state(side_state, row, prev_row)
                state_updated = True
            self.monitor_open_position(side_state, row)
            if (
                self._is_ema21_strategy()
                and side_state.position is not None
                and float(row["close"]) < float(row["ema21"])
            ):
                self._exit_position(
                    side_state,
                    ts,
                    side_state.position.quantity,
                    "EMA-21 close exit",
                    is_hard_sl=False,
                    row=row,
                )
            if not preserve_setup_state:
                self.signal_provider.reset_after_entry(side_state)
            self._record_trace_row(side, side_state, row, signal, False, "STATE_WARMUP")
            return

        if (
            self._is_ema21_strategy()
            and side_state.order_submission_uncertain
            and side_state.option_symbol
            and row.get("ema21") is not None
            and not pd.isna(row.get("ema21"))
            and float(row["close"]) <= float(row["ema21"])
        ):
            if self._cancel_uncertain_entry_order(side, side_state, ts):
                side_state.order_submission_uncertain = False
                self.signal_provider.reset_after_entry(side_state)
                self._record_alert(
                    ts,
                    "CANCEL",
                    f"{side} uncertain entry cancelled: EMA21 close failure "
                    f"(close={float(row['close']):.2f} <= EMA21={float(row['ema21']):.2f})",
                )
                return
        if side_state.pending_entry is not None:
            self.try_fill_pending_entry(side, side_state, ts, row)
        self.monitor_open_position(side_state, row)

        if had_position_before and side_state.position is None:
            self.signal_provider.reset_after_entry(side_state)
            self._record_trace_row(side, side_state, row, signal, False, "POSITION_EXITED_NO_REENTRY")
            return

        # Delegate signal generation to the strategy provider.
        setup_was_active = getattr(side_state, "setup_active", False)
        hd_setup_candle_time = (
            getattr(side_state, "setup_candle_time", None)
            if self._is_hd_strategy()
            and getattr(side_state, "setup_pending", False)
            and side_state.position is None
            and side_state.pending_entry is None
            else None
        )
        if not state_updated:
            self.signal_provider.update_state(side_state, row, prev_row)
        if (
            self._is_hd_strategy()
            and side_state.position is None
            and side_state.pending_entry is None
            and getattr(side_state, "setup_pending", False)
            and getattr(side_state, "setup_candle_time", None) == ts
        ):
            trend_status = getattr(self.signal_provider, "trend_filter_status", None)
            trend_passed, trend_message = (
                trend_status(side, row)
                if callable(trend_status)
                else (False, "spot EMA trend filter status unavailable")
            )
            current_trend_status = "currently passes" if trend_passed else "currently fails"
            self._record_alert(
                ts,
                "SETUP",
                f"{side} RSI(3) dipped below 20 on {side_state.option_symbol or '-'} "
                f"at {ts.strftime('%H:%M')}; {trend_message} ({current_trend_status}). "
                "Waiting for the next candle to be a strong green candle or hammer; "
                "the EMA trend will be checked again then.",
            )
        if side_state.pending_entry is not None:
            cancellation_reason = self.signal_provider.pending_entry_cancellation_reason(
                side, side_state, row, prev_row
            )
            if cancellation_reason:
                self._cancel_pending_entry_with_reason(
                    side, side_state, ts, cancellation_reason
                )
                self._record_trace_row(
                    side, side_state, row, signal, False, "PENDING_ENTRY_CANCELLED"
                )
                return
        if (
            self._is_ema21_strategy()
            and not setup_was_active
            and getattr(side_state, "setup_active", False)
        ):
            ema21 = row.get("ema21")
            ema_text = "NA" if ema21 is None or pd.isna(ema21) else f"{float(ema21):.2f}"
            self._record_alert(
                ts,
                "SIGNAL",
                f"{side} EMA21 green candle crossed above EMA21: "
                f"symbol={side_state.option_symbol or '-'} "
                f"close={float(row['close']):.2f} EMA21={ema_text}; "
                "looking for red confirmation candle",
            )
        if self._is_ema21_strategy() and getattr(side_state, "ema_failure", False):
            if side_state.pending_entry is not None:
                pending = side_state.pending_entry
                if self._cancel_pending_entry_order(side, pending, ts):
                    side_state.pending_entry = None
                    self._record_alert(ts, "CANCEL", f"{side} pending entry cancelled: confirmation EMA failure")
            if side_state.position is not None:
                self._exit_position(
                    side_state,
                    ts,
                    side_state.position.quantity,
                    "Confirmation EMA failure",
                    is_hard_sl=False,
                    row=row,
                )
            remark = "EMA_FAILURE_CLEANUP"
            self._record_trace_row(side, side_state, row, signal, False, remark)
            return

        if (
            self._is_ema21_strategy()
            and side_state.position is not None
            and float(row["close"]) < float(row["ema21"])
        ):
            self._exit_position(
                side_state,
                ts,
                side_state.position.quantity,
                "EMA-21 close exit",
                is_hard_sl=False,
                row=row,
            )
            remark = "EMA_CLOSE_EXIT"
            self._record_trace_row(side, side_state, row, signal, False, remark)
            return

        first_red_time = getattr(side_state, "first_red_time", None)
        if (
            self._is_ema21_strategy()
            and side_state.position is None
            and side_state.pending_entry is None
            and getattr(side_state, "entry_ready", False)
            and first_red_time is not None
        ):
            # A restart's warmup replay runs with entries disabled, so a setup
            # that completes there freezes first_red_time on a stale candle
            # that never got a live generate_signal() call - it would
            # otherwise sit in ENTRY_READY forever. Expire it like a normal
            # pending order instead of leaving the side permanently stuck.
            candle_seconds = max(1, self.cfg.timeframe_minutes * 60)
            # Normalize datetimes to handle timezone-aware vs timezone-naive mismatch
            row_datetime_normalized = row["datetime"].replace(tzinfo=None) if row["datetime"].tzinfo else row["datetime"]
            first_red_time_normalized = first_red_time.replace(tzinfo=None) if first_red_time.tzinfo else first_red_time
            elapsed_seconds = max(0.0, (row_datetime_normalized - first_red_time_normalized).total_seconds())
            if elapsed_seconds // candle_seconds > self.cfg.pending_entry_expiry_candles:
                self._clear_stale_entry_ready(
                    side, side_state, ts,
                    f"entry window expired ({int(elapsed_seconds // candle_seconds)} candles "
                    f"since first_red={first_red_time.strftime('%H:%M')})",
                )
                remark = "ENTRY_READY_EXPIRED"
                self._record_trace_row(side, side_state, row, signal, False, remark)
                return

        signal = self.signal_provider.generate_signal(side, side_state, row, prev_row)

        if (
            self._is_hd_strategy()
            and hd_setup_candle_time is not None
            and signal is Signal.NONE
            and side_state.position is None
            and side_state.pending_entry is None
        ):
            trend_status = getattr(self.signal_provider, "trend_filter_status", None)
            _, trend_message = (
                trend_status(side, row)
                if callable(trend_status)
                else (False, "spot EMA trend filter status unavailable")
            )
            candle_message = (
                getattr(side_state, "last_alert_candle_diagnostic", None)
                or "next candle did not qualify as a strong green candle or hammer"
            )
            self._record_alert(
                ts,
                "SETUP",
                f"{side} setup from {hd_setup_candle_time:%H:%M}: "
                f"{trend_message}; {candle_message}. No trade alert generated.",
            )

        if signal in (Signal.BUY_CE, Signal.BUY_PE):
            # Log signal for dashboard display
            if (
                self.signal_provider.strategy_key == "ema21"
                and not callable(getattr(self.broker, "record_alert", None))
            ):
                try:
                    symbol = side_state.option_symbol or side
                    ts = pd.to_datetime(row.get("datetime", datetime.now()))
                    SignalLogger.log_signal(
                        strategy="EMA21",
                        side=side,
                        signal_type="setup",
                        symbol=symbol,
                        message=f"EMA21 Strategy: {side} setup detected - {symbol}",
                        level="INFO",
                        timestamp=ts.to_pydatetime() if hasattr(ts, 'to_pydatetime') else ts,
                    )
                except Exception as e:
                    logger.warning(f"Could not log signal: {e}")
            
            if self._is_hd_strategy():
                trend_status = getattr(self.signal_provider, "trend_filter_status", None)
                _, trend_message = (
                    trend_status(side, row)
                    if callable(trend_status)
                    else (False, "spot EMA trend filter status unavailable")
                )
                candle_message = (
                    getattr(side_state, "last_alert_candle_diagnostic", None)
                    or "strong green candle or hammer confirmed"
                )
                setup_time = hd_setup_candle_time or getattr(
                    side_state,
                    "setup_candle_time",
                    None,
                ) or ts
                signal_message = (
                    f"{side} HD {signal.value} signal: RSI(3) dip at "
                    f"{setup_time:%H:%M}; {candle_message}; {trend_message}. "
                    f"Entry close={float(row['close']):.2f} "
                    f"symbol={side_state.option_symbol or '-'}"
                )
            else:
                signal_message = (
                    f"{side} {signal.value} signal at close={float(row['close']):.2f} "
                    f"symbol={side_state.option_symbol or '-'} "
                    f"EMA21={float(row['ema21']):.2f}"
                    if row.get("ema21") is not None and not pd.isna(row.get("ema21"))
                    else f"{side} {signal.value} signal at close={float(row['close']):.2f} "
                    f"symbol={side_state.option_symbol or '-'} EMA21=NA"
                )
            self._record_alert(ts, "SIGNAL", signal_message)
            had_pending_after_pre_checks = side_state.pending_entry is not None
            self.place_pending_entry(side, side_state, ts, row)
            if side_state.pending_entry is not None and not had_pending_after_pre_checks:
                trade_initiated = True
                remark = "PENDING_ENTRY_CREATED"
            elif side_state.position is not None and not had_position_before:
                trade_initiated = True
                remark = "POSITION_OPENED"
            else:
                remark = "SIGNAL_REJECTED_BY_RISK_OR_STATE"
                if self._is_ema21_strategy() and not side_state.order_submission_uncertain:
                    if getattr(side_state, "entry_ready", False):
                        self._record_alert(
                            ts,
                            "CANCEL",
                            f"{side} EMA21 entry rejected; preserving setup state for visibility",
                        )
                    else:
                        self._record_alert(
                            ts,
                            "CANCEL",
                            f"{side} EMA21 entry rejected; confirmation candle reset",
                        )
        elif self.diagnose:
            self._diagnose_side(side, side_state, ts, row, prev_row)
            reason = self.signal_provider.diagnose_no_signal(side, side_state, row, prev_row)
            remark = f"NO_ENTRY: {reason}" if reason else "NO_ENTRY: SIGNAL_NONE"
        elif side_state.position is not None:
            remark = "POSITION_MANAGEMENT"
        elif side_state.pending_entry is not None:
            remark = "PENDING_ENTRY_WAITING_TRIGGER"
        else:
            reason = self.signal_provider.diagnose_no_signal(side, side_state, row, prev_row)
            remark = f"NO_ENTRY: {reason}" if reason else "NO_ENTRY: SIGNAL_NONE"

        if self.verbose:
            self._print_candle_summary(side, side_state, ts, row)

        self._record_trace_row(side, side_state, row, signal, trade_initiated, remark)

    def process_candle(self, row: pd.Series, prev_row: Optional[pd.Series]) -> None:
        """Feed a single bar to both CE and PE sides."""
        self.process_option_candle("CE", row, prev_row)
        self.process_option_candle("PE", row, prev_row)

    # ── diagnostics / verbose output ────────────────────────────────

    def _diagnose_side(
        self,
        side: str,
        side_state: BaseSideState,
        ts: datetime,
        row: pd.Series,
        prev_row: Optional[pd.Series],
    ) -> None:
        if self._is_ema21_strategy():
            ema21 = row.get("ema21")
            ema21_text = "NA" if ema21 is None or pd.isna(ema21) else f"{ema21:.2f}"
            base = (
                f"[DIAG] {ts.time()} {side} "
                f"O={row['open']:.2f} H={row['high']:.2f} L={row['low']:.2f} C={row['close']:.2f} "
                f"EMA21={ema21_text}"
            )
        else:
            rsi = row.get("rsi3")
            ema13, ema20, ema50 = row.get("ema13"), row.get("ema20"), row.get("ema50")
            base = (
                f"[DIAG] {ts.time()} {side} "
                f"O={row['open']:.2f} H={row['high']:.2f} L={row['low']:.2f} C={row['close']:.2f} "
                f"rsi={'NA' if pd.isna(rsi) else f'{rsi:.1f}'} "
                f"e13={'NA' if pd.isna(ema13) else f'{ema13:.2f}'} "
                f"e20={'NA' if pd.isna(ema20) else f'{ema20:.2f}'} "
                f"e50={'NA' if pd.isna(ema50) else f'{ema50:.2f}'}"
            )

        # Check generic gates first.
        if self.state.sl_hits_today >= self.risk.max_sl_per_day:
            print(f"{base} -> DAILY_SL_CAP ({self.state.sl_hits_today}/{self.risk.max_sl_per_day})")
            return
        if side_state.position is not None:
            rr = self.compute_rr_progress(side_state.position, row)
            print(f"{base} -> HAS_POSITION qty={side_state.position.quantity} RR={rr:.2f}")
            return
        if side_state.pending_entry is not None:
            pend = side_state.pending_entry
            gap = pend.option_trigger_level - float(row["high"])
            print(f"{base} -> HAS_PENDING trigger={pend.option_trigger_level:.2f} gap={gap:+.2f}")
            return

        # Delegate strategy-specific diagnosis.
        reason = self.signal_provider.diagnose_no_signal(side, side_state, row, prev_row)
        if reason:
            print(f"{base} -> {reason}")

    def _print_candle_summary(
        self,
        side: str,
        side_state: BaseSideState,
        ts: datetime,
        row: pd.Series,
    ) -> None:
        from core.indicators import is_hammer_candle, is_strong_green_candle

        ema21_only = self._is_ema21_strategy()
        if not self._verbose_header_printed:
            indicator_header = "EMA21" if ema21_only else "PATTERN / RSI / TREND"
            print(f"  {'TIME':<5s} │ {'SYMBOL':<22s} │ {'OHLC':<42s} │ {indicator_header}")
            print("  ─────┼" + "─" * 24 + "┼" + "─" * 44 + "┼" + "─" * 30)
            self._verbose_header_printed = True

        o, h, l, c = row["open"], row["high"], row["low"], row["close"]
        if ema21_only:
            ema21 = row.get("ema21")
            ema21_str = f"{ema21:.2f}" if ema21 is not None and not pd.isna(ema21) else "--"
            symbol = side_state.option_symbol or side
            print(
                f"  {ts.strftime('%H:%M')} │ {symbol:<22s} │ "
                f"O={o:<7.1f} H={h:<7.1f} L={l:<7.1f} C={c:<7.1f} │ EMA21={ema21_str}"
            )
            if side_state.position is not None:
                pos = side_state.position
                rr = self.compute_rr_progress(pos, row)
                print(f"       │ {'':22s} │ {'':42s} │ IN TRADE entry={pos.entry_price:.1f} SL={pos.option_stop_level:.1f} qty={pos.quantity} RR={rr:.1f}")
            elif side_state.pending_entry is not None:
                pend = side_state.pending_entry
                print(f"       │ {'':22s} │ {'':42s} │ PENDING trigger={pend.option_trigger_level:.1f} SL={pend.option_stop_level:.1f}")
            print("  ─────┼" + "─" * 24 + "┼" + "─" * 44 + "┼" + "─" * 30)
            return

        rsi = row.get("rsi3")
        ema13, ema20, ema50 = row.get("ema13"), row.get("ema20"), row.get("ema50")
        vwap = row.get("vwap")

        total_range = h - l
        body = c - o
        body_pct = (abs(body) / total_range * 100) if total_range > 0 else 0.0

        if is_strong_green_candle(row, 0.85):
            candle_type = "⬆ STRONG_GREEN"
        elif is_hammer_candle(row):
            candle_type = "🔨 HAMMER"
        elif abs(body) <= total_range * 0.1:
            candle_type = "➖ DOJI"
        elif body > 0:
            candle_type = "🟢 GREEN"
        else:
            candle_type = "🔴 RED"

        na = lambda v: "NA" if v is None or (isinstance(v, float) and pd.isna(v)) else v
        ema13_v, ema20_v, ema50_v = na(ema13), na(ema20), na(ema50)
        if ema13_v != "NA" and ema20_v != "NA" and ema50_v != "NA":
            trend = "📈 BULL" if (ema13 > ema20 or ema20 > ema50) else "📉 BEAR"
        else:
            trend = "--"

        div_state = self.signal_provider.format_setup_status(side_state)

        if side_state.position is not None:
            pos = side_state.position
            rr = self.compute_rr_progress(pos, row)
            pos_info = f"🟡 IN TRADE  entry={pos.entry_price:.1f}  SL={pos.option_stop_level:.1f}  qty={pos.quantity}  RR={rr:.1f}"
        elif side_state.pending_entry is not None:
            pend = side_state.pending_entry
            pos_info = f"⏫ PENDING  trigger={pend.option_trigger_level:.1f}  SL={pend.option_stop_level:.1f}"
        else:
            pos_info = "FLAT"

        rsi_str = f"{rsi:.1f}" if rsi is not None and not pd.isna(rsi) else "--"
        vwap_str = f"{vwap:.1f}" if vwap is not None and not pd.isna(vwap) else "--"
        symbol = side_state.option_symbol or side

        print(
            f"  {ts.strftime('%H:%M')} │ {symbol:<22s} │ "
            f"O={o:<7.1f} H={h:<7.1f} L={l:<7.1f} C={c:<7.1f} │ "
            f"{candle_type:<14s} body {body_pct:>3.0f}% │ RSI {rsi_str:>5s}  {trend}"
        )
        print(
            f"       │ {'':22s} │ "
            f"VWAP={vwap_str:<8s} SL_hits={self.state.sl_hits_today}/{self.risk.max_sl_per_day}{'':9s} │ "
            f"{div_state}"
        )
        if pos_info != "FLAT":
            print(f"       │ {'':22s} │ {'':42s} │ {pos_info}")
        print("  ─────┼" + "─" * 24 + "┼" + "─" * 44 + "┼" + "─" * 30)
