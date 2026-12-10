from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import pandas as pd

from core.indicators import is_hammer_candle, is_strong_green_candle
from core.models import BaseSideState, Signal, StrategyConfig
from strategies.base import SignalProvider


@dataclass
class HDSideState(BaseSideState):
    """Per-option RSI pullback and one-candle alert state."""

    setup_pending: bool = False
    alert_ready: bool = False
    alert_candle_low: Optional[float] = None
    setup_candle_time: Optional[datetime] = None
    last_alert_candle_diagnostic: Optional[str] = None


@dataclass
class HDConfig:
    """HD-strategy-specific parameters (not shared with other strategies)."""

    strong_body_threshold: float = 0.85
    option_tick_size: float = 0.05


class HDSignalProvider(SignalProvider):
    """NIFTY trend + option RSI pullback + alert-candle signal logic."""

    strategy_key = "hd"

    def __init__(self, hd_cfg: Optional[HDConfig] = None) -> None:
        self.hd_cfg = hd_cfg or HDConfig()

    def create_side_state(self) -> HDSideState:
        return HDSideState()

    def update_state(
        self,
        side_state: BaseSideState,
        row: pd.Series,
        prev_row: Optional[pd.Series],
    ) -> None:
        assert isinstance(side_state, HDSideState)
        self._update_setup(side_state, row, prev_row)

    def generate_signal(
        self,
        side: str,
        side_state: BaseSideState,
        row: pd.Series,
        prev_row: Optional[pd.Series],
    ) -> Signal:
        assert isinstance(side_state, HDSideState)

        if side_state.position is not None or side_state.pending_entry is not None:
            return Signal.NONE

        if not side_state.alert_ready:
            return Signal.NONE

        trend_passed, _ = self.trend_filter_status(side, row)
        if trend_passed and side == "CE":
            return Signal.BUY_CE
        if trend_passed and side == "PE":
            return Signal.BUY_PE
        return Signal.NONE

    def compute_risk_points(
        self,
        side_state: BaseSideState,
        row: pd.Series,
    ) -> Optional[float]:
        assert isinstance(side_state, HDSideState)
        if side_state.alert_candle_low is None:
            return None
        return self.compute_entry_trigger_level(side_state, row) - side_state.alert_candle_low

    def compute_entry_lots(self, row: pd.Series, cfg: StrategyConfig) -> int:
        return cfg.full_size_lots

    def compute_stop_level(
        self,
        side_state: BaseSideState,
        row: pd.Series,
    ) -> float:
        assert isinstance(side_state, HDSideState)
        return float(side_state.alert_candle_low if side_state.alert_candle_low is not None else row["low"])

    def compute_entry_trigger_level(
        self,
        side_state: BaseSideState,
        row: pd.Series,
    ) -> float:
        tick_size = float(row.get("option_tick_size", self.hd_cfg.option_tick_size))
        return float(row["high"] + tick_size)

    def entry_limit_buffer(self, cfg: StrategyConfig) -> float:
        return 0.0

    def applies_vwap_room_filter(self) -> bool:
        return False

    def submit_stop_limit_on_signal(self) -> bool:
        return True

    def reset_after_entry(self, side_state: BaseSideState) -> None:
        assert isinstance(side_state, HDSideState)
        side_state.setup_pending = False
        side_state.alert_ready = False
        side_state.alert_candle_low = None
        side_state.setup_candle_time = None
        side_state.last_alert_candle_diagnostic = None

    def format_setup_status(self, side_state: BaseSideState) -> str:
        assert isinstance(side_state, HDSideState)
        if side_state.alert_ready:
            return "ALERT CANDLE READY"
        if side_state.setup_pending:
            return "RSI dipped below 20; looking for a strong candle or hammer"
        return "⏸  Waiting for RSI < 20"

    def diagnose_no_signal(
        self,
        side: str,
        side_state: BaseSideState,
        row: pd.Series,
        prev_row: Optional[pd.Series],
    ) -> Optional[str]:
        assert isinstance(side_state, HDSideState)
        if side_state.alert_ready:
            trend_passed, _ = self.trend_filter_status(side, row)
            return "ALERT_READY" if trend_passed else "EMA_TREND_FILTER_FAILED"
        if side_state.setup_pending:
            return "WAITING_FOR_ALERT_CANDLE"
        if self._market_trend(row) == "AMBIGUOUS":
            return "AMBIGUOUS_MARKET_TREND"
        return "WAITING_FOR_RSI_CROSS_BELOW_20"

    def _market_trend(self, row: pd.Series) -> str:
        ema13 = row.get("spot_ema13")
        ema20 = row.get("spot_ema20")
        ema50 = row.get("spot_ema50")
        if any(value is None or pd.isna(value) for value in (ema13, ema20, ema50)):
            return "AMBIGUOUS"
        bullish = ema13 > ema20 or ema20 > ema50
        bearish = ema13 < ema20 or ema20 < ema50
        if bullish == bearish:
            return "AMBIGUOUS"
        return "BULLISH" if bullish else "BEARISH"

    def trend_filter_status(self, side: str, row: pd.Series) -> tuple[bool, str]:
        trend = self._market_trend(row)
        ema_values = []
        for column, label in (
            ("spot_ema13", "EMA13"),
            ("spot_ema20", "EMA20"),
            ("spot_ema50", "EMA50"),
        ):
            value = row.get(column)
            formatted = "NA" if value is None or pd.isna(value) else f"{float(value):.2f}"
            ema_values.append(f"{label}={formatted}")

        required_trend = "BULLISH" if side == "CE" else "BEARISH"
        passed = trend == required_trend
        status = "PASSED" if passed else "FAILED"
        return passed, (
            f"spot EMA trend filter {status}: {trend} "
            f"({', '.join(ema_values)}); {side} requires {required_trend}"
        )

    def alert_candle_status(self, row: pd.Series) -> tuple[bool, str]:
        open_price = float(row["open"])
        high = float(row["high"])
        low = float(row["low"])
        close = float(row["close"])
        total_range = high - low
        body = close - open_price
        body_percent = abs(body) / total_range * 100 if total_range > 0 else 0.0
        threshold_percent = self.hd_cfg.strong_body_threshold * 100

        if close <= open_price:
            return False, (
                f"next candle FAILED: red close {close:.2f} <= open {open_price:.2f}"
            )
        if is_strong_green_candle(row, self.hd_cfg.strong_body_threshold):
            return True, (
                f"next candle PASSED: strong green body {body_percent:.1f}% "
                f"(threshold {threshold_percent:.0f}%)"
            )
        if is_hammer_candle(row):
            return True, "next candle PASSED: green hammer"
        return False, (
            f"next candle FAILED: green body {body_percent:.1f}% is below "
            f"the {threshold_percent:.0f}% strong-candle threshold and it is not a hammer"
        )

    def _is_alert_candle(self, row: pd.Series) -> bool:
        passed, _ = self.alert_candle_status(row)
        return passed

    def _update_setup(
        self,
        ss: HDSideState,
        row: pd.Series,
        prev_row: Optional[pd.Series],
    ) -> None:
        ss.alert_ready = False
        rsi = row.get("rsi3")
        if ss.setup_pending:
            ss.setup_pending = False
            alert_candle_passed, diagnostic = self.alert_candle_status(row)
            ss.last_alert_candle_diagnostic = diagnostic
            if alert_candle_passed:
                ss.alert_ready = True
                ss.alert_candle_low = float(row["low"])

        prev_rsi = None if prev_row is None else prev_row.get("rsi3")
        if (
            rsi is not None
            and not pd.isna(rsi)
            and prev_rsi is not None
            and not pd.isna(prev_rsi)
            and prev_rsi >= 20
            and rsi < 20
        ):
            ss.setup_pending = True
            ss.setup_candle_time = row.get("datetime")
            ss.alert_candle_low = None
            ss.last_alert_candle_diagnostic = None
