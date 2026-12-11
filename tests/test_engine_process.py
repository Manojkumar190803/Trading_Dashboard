"""Focused tests for BaseStrategyEngine tick and square-off behavior."""

import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
import pytest

from core.broker import ConsoleBroker, HistoricalReplayBroker
from core.engine import BaseStrategyEngine
from core.models import BaseSideState, PendingEntry, Position, RiskConfig, Signal, StrategyConfig
import run_strategy
import strategy_daemon
from strategies.base import SignalProvider
from strategies.hd import HDSignalProvider


class StubSignalProvider(SignalProvider):
    def create_side_state(self) -> BaseSideState:
        return BaseSideState()

    def update_state(self, side_state, row, prev_row):
        pass

    def generate_signal(self, side, side_state, row, prev_row):
        return Signal.NONE

    def compute_risk_points(self, side_state, row):
        return 10.0

    def compute_entry_lots(self, row, cfg):
        return 1

    def compute_stop_level(self, side_state, row):
        return float(row["low"] - 1.0)

    def reset_after_entry(self, side_state):
        pass


class TimeoutBroker(ConsoleBroker):
    def place_stop_limit_order(self, *args, **kwargs):
        raise TimeoutError("broker read timeout")


class RecordingBroker(ConsoleBroker):
    def __init__(self):
        super().__init__()
        self.stop_orders = []
        self.modified_stop_orders = []
        self.cancelled_orders = []

    def cancel_order(self, order_id):
        self.cancelled_orders.append(order_id)
        return True

    def get_order_status(self, order_id):
        return {"order_status": "cancelled" if order_id in self.cancelled_orders else "open"}

    def place_stop_limit_order(self, symbol, side, quantity, trigger_price, limit_price):
        self.stop_orders.append((symbol, side, quantity, trigger_price, limit_price))
        return f"OID-{len(self.stop_orders)}"

    def modify_stop_limit_order(self, order_id, symbol, side, quantity, trigger_price, limit_price):
        self.modified_stop_orders.append(
            (order_id, symbol, side, quantity, trigger_price, limit_price)
        )
        return True


class ExistingStopBroker(RecordingBroker):
    requires_position_reconciliation = True

    def __init__(self):
        super().__init__()
        self.open_orders = [{
            "symbol": "NIFTY01SEP2624250PE",
            "action": "SELL",
            "quantity": 130,
            "trigger_price": 90.0,
            "orderid": "EXISTING-SL",
        }]

    def get_open_orders(self):
        return self.open_orders


class FailedModifyBroker(RecordingBroker):
    def modify_stop_limit_order(self, *args, **kwargs):
        return False


class StaleCancelBroker(ExistingStopBroker):
    def cancel_order(self, order_id):
        self.cancelled_orders.append(order_id)
        return True


class ReconciledBroker(RecordingBroker):
    requires_position_reconciliation = True

    def __init__(self, quantity):
        super().__init__()
        self.quantity = quantity
        self.market_orders = []

    def get_position_book(self):
        return [{"symbol": "NIFTY08AUG2625000PE", "quantity": self.quantity}]

    def get_order_status(self, order_id):
        return {"order_status": "complete"}

    def place_market_order(self, symbol, side, quantity):
        self.market_orders.append((symbol, side, quantity))
        return "MKT-1"


class ProtectiveStopFilledBroker(ReconciledBroker):
    def __init__(self):
        super().__init__(130)

    def cancel_order(self, order_id):
        self.cancelled_orders.append(order_id)
        self.quantity = 0
        return False

    def get_order_status(self, order_id):
        return {"order_status": "complete", "average_price": 90.0}


class EMA21StubSignalProvider(StubSignalProvider):
    strategy_key = "ema21"


def _make_engine() -> BaseStrategyEngine:
    return BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65, pending_entry_expiry_candles=3),
        risk=RiskConfig(max_sl_per_day=3),
        broker=ConsoleBroker(ltp_fallback=100.0),
        signal_provider=StubSignalProvider(),
    )


def _row(ts: datetime, high: float = 100.0, low: float = 95.0) -> pd.Series:
    return pd.Series(
        {
            "datetime": ts,
            "open": 97.0,
            "high": high,
            "low": low,
            "close": 98.0,
            "rsi3": 40.0,
            "ema13": 98.0,
            "ema20": 97.0,
            "ema50": 96.0,
            "vwap": 97.5,
            "volume": 1000.0,
        }
    )


def _attach_position(engine: BaseStrategyEngine, side: str = "CE") -> None:
    ss = engine.state.ce if side == "CE" else engine.state.pe
    ss.position = Position(
        option_symbol="NIFTY08AUG2625000CE" if side == "CE" else "NIFTY08AUG2625000PE",
        option_type=side,
        quantity=130,
        initial_quantity=130,
        entry_price=100.0,
        entry_time=datetime(2026, 8, 8, 10, 0),
        option_stop_level=90.0,
        option_entry_trigger=100.0,
        option_risk_points=10.0,
    )


def test_uncertain_entry_submission_blocks_duplicate_order_attempt():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65),
        risk=RiskConfig(max_sl_per_day=3),
        broker=TimeoutBroker(),
        signal_provider=EMA21StubSignalProvider(),
    )
    side_state = engine.state.ce
    side_state.option_symbol = "NIFTY01SEP2624250PE"
    side_state.first_red_high = 88.0  # type: ignore[attr-defined]
    row = _row(datetime(2026, 8, 27, 12, 6), high=87.8, low=86.8)

    engine.place_pending_entry("CE", side_state, row["datetime"], row)
    engine.place_pending_entry("CE", side_state, row["datetime"], row)

    assert side_state.order_submission_uncertain is True
    assert side_state.pending_entry is None
    assert sum("submission uncertain" in alert.message for alert in engine.alerts) == 1


def test_live_entry_places_separate_protective_sell_stop():
    broker = RecordingBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_tick_size=0.05, stop_buffer_points=1.0),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=EMA21StubSignalProvider(),
    )
    position = Position(
        option_symbol="NIFTY01SEP2624250PE",
        option_type="PE",
        quantity=130,
        initial_quantity=130,
        entry_price=94.05,
        entry_time=datetime(2026, 8, 27, 12, 6),
        option_stop_level=90.0,
        option_entry_trigger=94.0,
        option_risk_points=4.0,
    )

    engine._place_protective_stop("PE", position, position.entry_time)

    assert position.protective_stop_order_id == "OID-1"
    assert broker.stop_orders == [
        ("NIFTY01SEP2624250PE", "SELL", 130, 90.0, 89.0)
    ]
    assert any(alert.category == "PROTECTIVE_SL" for alert in engine.alerts)


def test_protective_stop_reuses_existing_matching_order():
    broker = ExistingStopBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_tick_size=0.05, stop_buffer_points=1.0),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=EMA21StubSignalProvider(),
    )
    position = Position(
        option_symbol="NIFTY01SEP2624250PE",
        option_type="PE",
        quantity=130,
        initial_quantity=130,
        entry_price=94.05,
        entry_time=datetime(2026, 8, 27, 12, 6),
        option_stop_level=90.0,
        option_entry_trigger=94.0,
        option_risk_points=4.0,
    )

    engine._place_protective_stop("PE", position, position.entry_time)

    assert position.protective_stop_order_id == "EXISTING-SL"
    assert broker.stop_orders == []


def test_trailing_modifies_existing_protective_stop_without_placing_new_order():
    broker = RecordingBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_tick_size=0.05, stop_buffer_points=1.0),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=EMA21StubSignalProvider(),
    )
    position = Position(
        option_symbol="NIFTY01SEP2624250PE",
        option_type="PE",
        quantity=130,
        initial_quantity=130,
        entry_price=100.0,
        entry_time=datetime(2026, 8, 27, 12, 6),
        option_stop_level=90.0,
        option_entry_trigger=100.0,
        option_risk_points=10.0,
        protective_stop_order_id="OPEN-SL-1",
    )

    position.option_stop_level = 105.0
    engine._refresh_protective_stop("PE", position, position.entry_time)

    assert broker.modified_stop_orders == [
        ("OPEN-SL-1", "NIFTY01SEP2624250PE", "SELL", 130, 105.0, 104.0)
    ]
    assert broker.stop_orders == []
    assert broker.cancelled_orders == []


def test_trailing_keeps_existing_order_id_when_modify_fails():
    broker = FailedModifyBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=EMA21StubSignalProvider(),
    )
    position = Position(
        option_symbol="NIFTY01SEP2624250PE",
        option_type="PE",
        quantity=130,
        initial_quantity=130,
        entry_price=100.0,
        entry_time=datetime(2026, 8, 27, 12, 6),
        option_stop_level=90.0,
        option_entry_trigger=100.0,
        option_risk_points=10.0,
        protective_stop_order_id="OPEN-SL-1",
    )

    engine._refresh_protective_stop("PE", position, position.entry_time)

    assert position.protective_stop_order_id == "OPEN-SL-1"
    assert broker.stop_orders == []
    assert any("update unconfirmed" in alert.message for alert in engine.alerts)


def test_unconfirmed_trailing_update_is_labeled_local():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65),
        risk=RiskConfig(),
        broker=FailedModifyBroker(),
        signal_provider=EMA21StubSignalProvider(),
    )
    _attach_position(engine, "CE")
    engine.state.ce.position.protective_stop_order_id = "OPEN-SL-1"

    engine.process_tick("CE", 115.0, datetime(2026, 8, 8, 10, 3))

    assert any("update unconfirmed" in alert.message for alert in engine.alerts)
    assert any(alert.category == "TSL" and "local SL" in alert.message for alert in engine.alerts)
    assert not any(alert.category == "PROTECTIVE_SL" for alert in engine.alerts)


def test_unconfirmed_stop_is_retried_without_a_new_milestone():
    class RetryBroker(RecordingBroker):
        def modify_stop_limit_order(self, *args, **kwargs):
            self.modified_stop_orders.append((args, kwargs))
            return len(self.modified_stop_orders) > 1

    broker = RetryBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=EMA21StubSignalProvider(),
    )
    _attach_position(engine, "CE")
    position = engine.state.ce.position
    position.protective_stop_order_id = "OPEN-SL-1"
    first_tick = datetime(2026, 8, 8, 10, 3)

    engine.process_tick("CE", 110.0, first_tick)
    engine.process_tick("CE", 110.0, first_tick + timedelta(seconds=14))
    assert len(broker.modified_stop_orders) == 1
    engine.process_tick("CE", 110.0, first_tick + timedelta(seconds=15))

    assert len(broker.modified_stop_orders) == 2
    assert position.protective_stop_retry_at is None


def test_manual_higher_broker_stop_is_adopted_after_rejected_update():
    class ManualStopBroker(FailedModifyBroker):
        def get_open_orders(self):
            return [{
                "orderid": "OPEN-SL-1",
                "symbol": "NIFTY08AUG2625000CE",
                "action": "SELL",
                "quantity": 130,
                "trigger_price": 120.0,
            }]

    engine = BaseStrategyEngine(
        StrategyConfig(), RiskConfig(), ManualStopBroker(), EMA21StubSignalProvider()
    )
    _attach_position(engine)
    position = engine.state.ce.position
    position.protective_stop_order_id = "OPEN-SL-1"
    position.option_stop_level = 110.0
    position.trailing_sl_level = 110.0

    engine._refresh_protective_stop("CE", position, datetime(2026, 8, 8, 10, 3))

    assert position.option_stop_level == 120.0
    assert position.trailing_sl_level == 120.0
    assert position.protective_stop_retry_at is None
    assert any("adopted higher broker SL" in alert.message for alert in engine.alerts)


def test_ema21_fractional_breakeven_anchors_subsequent_trailing_steps():
    engine = BaseStrategyEngine(
        StrategyConfig(t1_rr=1.25, trailing_step_rr=0.5, partial_booking_enabled=False),
        RiskConfig(), RecordingBroker(), EMA21StubSignalProvider(),
    )
    _attach_position(engine)
    engine.state.ce.position.protective_stop_order_id = "OPEN-SL-1"
    ts = datetime(2026, 8, 8, 10, 3)

    engine.process_tick("CE", 112.5, ts)
    assert engine.state.ce.position.option_stop_level == 100.0
    engine.process_tick("CE", 115.0, ts + timedelta(seconds=1))
    assert engine.state.ce.position.option_stop_level == 100.0
    engine.process_tick("CE", 117.5, ts + timedelta(seconds=2))
    assert engine.state.ce.position.option_stop_level == 105.0
    assert any("1.75 RR" in alert.message for alert in engine.alerts)


def test_breakeven_updates_broker_when_partial_booking_disabled():
    broker = RecordingBroker()
    engine = BaseStrategyEngine(
        StrategyConfig(t1_rr=2.5, t2_rr=2.0, partial_booking_enabled=False),
        RiskConfig(), broker, EMA21StubSignalProvider(),
    )
    _attach_position(engine)
    engine.state.ce.position.protective_stop_order_id = "OPEN-SL-1"

    engine.process_tick("CE", 125.0, datetime(2026, 8, 8, 10, 3))

    assert broker.modified_stop_orders[0][4] == 100.0
    assert engine.state.ce.position.option_stop_level == 100.0


def test_restored_milestone_advances_if_corrected_risk_raises_stop():
    broker = RecordingBroker()
    engine = BaseStrategyEngine(
        StrategyConfig(t1_rr=1.5, partial_booking_enabled=False),
        RiskConfig(), broker, EMA21StubSignalProvider(),
    )
    _attach_position(engine)
    position = engine.state.ce.position
    position.entry_price = 186.95
    position.option_stop_level = 293.65
    position.trailing_sl_level = 293.65
    position.option_risk_points = 19.90
    position.breakeven_armed = position.t1_done = True
    position.highest_rr_step = 7.0
    position.protective_stop_order_id = "OPEN-SL-1"

    engine.process_tick("CE", 326.25, datetime(2026, 8, 8, 10, 3))

    assert position.option_stop_level == pytest.approx(296.40)
    assert broker.modified_stop_orders[-1][4] == pytest.approx(296.40)


def test_invalid_rr_risk_does_not_skip_stop_exit():
    engine = BaseStrategyEngine(
        StrategyConfig(), RiskConfig(), ConsoleBroker(ltp_fallback=89.0),
        EMA21StubSignalProvider(),
    )
    _attach_position(engine)
    engine.state.ce.position.option_risk_points = 0.0

    engine.process_tick("CE", 89.0, datetime(2026, 8, 8, 10, 3))

    assert engine.state.ce.position is None


def test_place_adopts_higher_stop_without_cancelling_it():
    broker = ExistingStopBroker()
    broker.open_orders[0]["trigger_price"] = 110.0
    engine = BaseStrategyEngine(StrategyConfig(), RiskConfig(), broker, EMA21StubSignalProvider())
    position = Position(
        option_symbol="NIFTY01SEP2624250PE", option_type="PE", quantity=130,
        initial_quantity=130, entry_price=100.0, entry_time=datetime(2026, 8, 27, 12, 6),
        option_stop_level=90.0, option_entry_trigger=100.0, option_risk_points=10.0,
    )

    engine._place_protective_stop("PE", position, position.entry_time)

    assert broker.cancelled_orders == []
    assert broker.stop_orders == []
    assert position.protective_stop_order_id == "EXISTING-SL"
    assert position.option_stop_level == position.trailing_sl_level == 110.0


def test_trailing_status_reports_next_target_after_partial_booking():
    broker = RecordingBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=StubSignalProvider(),
    )
    position = Position(
        option_symbol="NIFTY01SEP2624250PE",
        option_type="PE",
        quantity=130,
        initial_quantity=130,
        entry_price=100.0,
        entry_time=datetime(2026, 8, 27, 12, 6),
        option_stop_level=90.0,
        option_entry_trigger=100.0,
        option_risk_points=10.0,
        protective_stop_order_id="OPEN-SL-1",
    )
    engine.state.pe.position = position

    engine.process_tick("PE", 120.0, datetime(2026, 8, 27, 12, 10))

    assert position.quantity == 65
    assert position.next_target_rr == 2.5
    assert position.progress_status.endswith("trailing final lot")
    assert broker.cancelled_orders == ["OPEN-SL-1"]
    assert broker.stop_orders[-1][2] == 65

    engine.process_tick("PE", 125.0, datetime(2026, 8, 27, 12, 11))

    assert position.next_target_rr == 3.0
    assert "2.5R reached" in position.progress_status
    assert "SL shifted to 110.00" in position.progress_status
    assert position.progress_status.endswith("trailing final lot")


def test_protective_stop_waits_when_cancelled_order_is_still_open():
    broker = StaleCancelBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_tick_size=0.05, stop_buffer_points=1.0),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=EMA21StubSignalProvider(),
    )
    position = Position(
        option_symbol="NIFTY01SEP2624250PE",
        option_type="PE",
        quantity=65,
        initial_quantity=130,
        entry_price=94.05,
        entry_time=datetime(2026, 8, 27, 12, 6),
        option_stop_level=89.0,
        option_entry_trigger=94.0,
        option_risk_points=5.0,
    )

    engine._place_protective_stop("PE", position, position.entry_time)

    assert broker.cancelled_orders == ["EXISTING-SL"]
    assert broker.stop_orders == []
    assert position.protective_stop_order_id is None


def test_live_exit_waits_for_fill_and_does_not_submit_duplicate_sell(monkeypatch):
    broker = ReconciledBroker(130)
    status = {"order_status": "open"}
    monkeypatch.setattr(broker, "get_order_status", lambda order_id: status)
    engine = _make_engine()
    engine.broker = broker
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    ts = datetime(2026, 8, 8, 11, 0)

    engine._exit_position(engine.state.pe, ts, 130, "test exit")

    assert engine.state.pe.position is position
    assert position.quantity == 130
    assert engine.realized_pnl == 0
    assert not any(alert.category == "EXIT" for alert in engine.alerts)

    engine._exit_position(engine.state.pe, ts, 130, "test exit")
    assert len(broker.market_orders) == 1

    status.update(order_status="complete", average_price=95.0)
    broker.quantity = 0
    engine.process_tick("PE", 95.0, ts)

    assert engine.state.pe.position is None
    assert len(broker.market_orders) == 1
    assert engine.realized_pnl == -650.0
    assert sum(alert.category == "EXIT" for alert in engine.alerts) == 1


def test_exit_retries_after_delayed_stop_cancellation(monkeypatch):
    from core import runner

    broker = ReconciledBroker(130)
    stop_status = {"order_status": "open"}
    monkeypatch.setattr(
        broker, "get_order_status",
        lambda order_id: stop_status if order_id == "OPEN-SL" else {"order_status": "open"},
    )
    engine = _make_engine()
    engine.broker = broker
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    position.protective_stop_order_id = "OPEN-SL"
    timestamp = datetime(2026, 8, 8, 11, 0)

    engine._exit_position(engine.state.pe, timestamp, 130, "EMA exit")
    assert broker.market_orders == []
    assert position.pending_exit is not None
    assert position.pending_exit.phase == "cancelling_stop"
    assert position.pending_exit.reason == "EMA exit"

    stop_status["order_status"] = "cancelled"
    runner._clear_positions_missing_from_broker([engine], broker)
    engine.process_tick("PE", 100.0, timestamp + timedelta(seconds=5))

    assert broker.stop_orders == []
    assert len(broker.market_orders) == 1
    assert position.pending_exit is not None
    assert position.pending_exit.reason == "EMA exit"
    engine.process_tick("PE", 100.0, timestamp + timedelta(seconds=6))
    assert len(broker.market_orders) == 1


def test_exit_fill_is_reconciled_by_poll_without_new_ticks(monkeypatch):
    from core import runner

    broker = ReconciledBroker(130)
    status = {"order_status": "open"}
    monkeypatch.setattr(broker, "get_order_status", lambda order_id: status)
    engine = _make_engine()
    engine.broker = broker
    _attach_position(engine, "PE")
    engine._exit_position(engine.state.pe, datetime(2026, 8, 8, 11, 0), 130, "test exit")

    runner._clear_positions_missing_from_broker([engine], broker)
    assert engine.state.pe.position is not None

    status.update(order_status="complete", average_price=105.0)
    runner._clear_positions_missing_from_broker([engine], broker)

    assert engine.state.pe.position is None
    assert engine.realized_pnl == 650.0
    assert len(broker.market_orders) == 1


@pytest.mark.parametrize("phase", ["cancelling_stop", "submitted", "submission_uncertain"])
def test_pending_exit_survives_restart(monkeypatch, tmp_path, phase):
    from core.models import PendingExit

    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    engine = _make_engine()
    engine.persist_alerts = True
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    position.protective_stop_order_id = "OPEN-SL"
    position.pending_exit = PendingExit(
        "MKT-1" if phase == "submitted" else None,
        130, "EMA exit", False, 99.0, phase=phase,
        cancellation_requested=True, cancel_retry_at=datetime(2026, 8, 8, 11, 0),
    )
    engine._persist_exit_intent(position)

    recovered = _make_engine()
    recovered.persist_alerts = True
    _attach_position(recovered, "PE")
    restored = recovered.state.pe.position
    recovered._restore_exit_intent(restored)

    assert restored.pending_exit == position.pending_exit
    assert restored.protective_stop_order_id == "OPEN-SL"
    restored.pending_exit = None
    recovered._persist_exit_intent(restored)
    assert not recovered._exit_intent_path(restored).exists()


def test_pending_exit_blocks_stop_restoration_and_trailing(monkeypatch):
    from core.models import PendingExit

    broker = ReconciledBroker(130)
    engine = _make_engine()
    engine.broker = broker
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    position.pending_exit = PendingExit(None, 130, "EMA exit", False, 100, phase="cancelling_stop")

    engine._place_protective_stop("PE", position, position.entry_time)
    engine._refresh_protective_stop("PE", position, position.entry_time)

    assert broker.stop_orders == []
    assert broker.modified_stop_orders == []


def test_failed_stop_cancellation_is_retried_without_duplicate_sell(monkeypatch):
    broker = ReconciledBroker(130)
    calls = []
    monkeypatch.setattr(broker, "cancel_order", lambda order_id: calls.append(order_id) or False)
    monkeypatch.setattr(broker, "get_order_status", lambda order_id: {"order_status": "trigger pending"})
    engine = _make_engine()
    engine.broker = broker
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    position.protective_stop_order_id = "OPEN-SL"
    timestamp = datetime(2026, 8, 8, 11, 0)

    engine._exit_position(engine.state.pe, timestamp, 130, "EMA exit")
    engine.process_tick("PE", 110, timestamp + timedelta(seconds=1))
    assert calls == ["OPEN-SL"]
    engine.process_tick("PE", 110, timestamp + timedelta(seconds=16))
    assert calls == ["OPEN-SL", "OPEN-SL"]
    assert broker.market_orders == []
    assert position.pending_exit.reason == "EMA exit"


def test_recovered_uncertain_exit_does_not_resubmit_sell(monkeypatch, tmp_path):
    from core.models import PendingExit

    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    engine = _make_engine()
    engine.persist_alerts = True
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    position.pending_exit = PendingExit(None, 130, "EMA exit", False, 100, phase="submission_uncertain")
    engine._persist_exit_intent(position)
    position.pending_exit = None
    engine._restore_exit_intent(position)
    broker = ReconciledBroker(130)
    engine.broker = broker

    engine.process_tick("PE", 90, datetime(2026, 8, 8, 11, 0))

    assert broker.market_orders == []
    assert position.pending_exit.phase == "submission_uncertain"


@pytest.mark.parametrize("remaining", [130, 65])
def test_rejected_exit_keeps_remaining_position_and_restores_stop(monkeypatch, remaining):
    broker = ReconciledBroker(130)
    status = {"order_status": "open"}
    monkeypatch.setattr(broker, "get_order_status", lambda order_id: status)
    engine = _make_engine()
    engine.broker = broker
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    engine._exit_position(engine.state.pe, datetime(2026, 8, 8, 11, 0), 130, "test exit")

    broker.quantity = remaining
    status.update(order_status="rejected", average_price=95.0)
    engine.process_tick("PE", 95.0, datetime(2026, 8, 8, 11, 1))

    assert engine.state.pe.position is position
    assert position.quantity == remaining
    assert position.pending_exit is None
    assert position.protective_stop_order_id == "OID-1"
    assert broker.stop_orders[-1][2] == remaining
    assert len(broker.market_orders) == 1
    assert engine.realized_pnl == (130 - remaining) * -5.0


def test_uncertain_exit_submission_blocks_duplicate_sells(monkeypatch):
    broker = ReconciledBroker(130)

    def uncertain_market_order(symbol, side, quantity):
        broker.market_orders.append((symbol, side, quantity))
        raise TimeoutError("submission timed out")

    monkeypatch.setattr(broker, "place_market_order", uncertain_market_order)
    engine = _make_engine()
    engine.broker = broker
    _attach_position(engine, "PE")
    ts = datetime(2026, 8, 8, 11, 0)

    engine._exit_position(engine.state.pe, ts, 130, "test exit")
    engine._exit_position(engine.state.pe, ts, 130, "retry exit")
    engine.process_tick("PE", 80.0, ts)

    assert engine.state.pe.position is not None
    assert engine.state.pe.position.quantity == 130
    assert len(broker.market_orders) == 1
    assert not any(alert.category == "EXIT" for alert in engine.alerts)


def test_poll_restores_cancelled_stop_for_a_still_open_position(monkeypatch):
    from core import runner

    broker = ReconciledBroker(130)
    monkeypatch.setattr(
        broker, "get_order_status",
        lambda order_id: {"order_status": "cancelled" if order_id == "OLD-SL" else "open"},
    )
    engine = _make_engine()
    engine.broker = broker
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    position.protective_stop_order_id = "OLD-SL"

    runner._clear_positions_missing_from_broker([engine], broker)
    runner._clear_positions_missing_from_broker([engine], broker)

    assert engine.state.pe.position is position
    assert position.protective_stop_order_id == "OID-1"
    assert len(broker.stop_orders) == 1
    assert broker.market_orders == []


def test_live_exit_is_blocked_when_broker_has_short_position():
    broker = ReconciledBroker(-130)
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=StubSignalProvider(),
    )
    _attach_position(engine, "PE")

    engine._exit_position(
        engine.state.pe,
        datetime(2026, 8, 8, 11, 0),
        130,
        "test exit",
    )

    assert broker.market_orders == []
    assert engine.state.pe.position is not None
    assert any("exit blocked" in alert.message for alert in engine.alerts)


@pytest.mark.parametrize("failure_after_cancel", [False, True])
def test_exit_preserves_position_when_position_book_is_unavailable(monkeypatch, failure_after_cancel):
    broker = ReconciledBroker(130)
    broker.position_book_available = True

    def position_book():
        if not failure_after_cancel or broker.cancelled_orders:
            broker.position_book_available = False
            return []
        broker.position_book_available = True
        return [{"symbol": "NIFTY08AUG2625000PE", "quantity": 130}]

    monkeypatch.setattr(broker, "get_position_book", position_book)
    monkeypatch.setattr(
        broker, "get_order_status",
        lambda order_id: {"order_status": "complete" if order_id == "MKT-1" else "cancelled"},
    )
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=StubSignalProvider(),
    )
    _attach_position(engine, "PE")
    position = engine.state.pe.position
    position.protective_stop_order_id = "OPEN-SL"

    engine._exit_position(
        engine.state.pe, datetime(2026, 8, 8, 11, 0), 130, "test exit"
    )

    assert engine.state.pe.position is position
    assert position.quantity == 130
    assert broker.market_orders == []
    assert broker.cancelled_orders == (["OPEN-SL"] if failure_after_cancel else [])
    assert any("quantity unavailable" in alert.message for alert in engine.alerts)

    def recovered_position_book():
        broker.position_book_available = True
        return [{"symbol": "NIFTY08AUG2625000PE", "quantity": 130}]

    monkeypatch.setattr(broker, "get_position_book", recovered_position_book)
    engine._exit_position(
        engine.state.pe, datetime(2026, 8, 8, 11, 1), 130, "retry exit"
    )

    assert engine.state.pe.position is None
    assert len(broker.market_orders) == 1
    assert broker.market_orders[0][2] == 130


@pytest.mark.parametrize("positions", [None, [{"symbol": "NIFTY08AUG2625000PE"}]])
def test_broker_quantity_is_unknown_when_response_or_quantity_is_missing(monkeypatch, positions):
    broker = ReconciledBroker(130)
    monkeypatch.setattr(broker, "get_position_book", lambda: positions)
    engine = _make_engine()
    engine.broker = broker

    assert engine._broker_quantity("NIFTY08AUG2625000PE") is None


def test_exit_does_not_send_market_sell_if_protective_stop_filled_during_cancel():
    broker = ProtectiveStopFilledBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=StubSignalProvider(),
    )
    _attach_position(engine, "PE")
    engine.state.pe.position.protective_stop_order_id = "OPEN-SL"

    engine._exit_position(
        engine.state.pe,
        datetime(2026, 8, 8, 11, 0),
        130,
        "test stop exit",
        is_hard_sl=True,
    )

    assert broker.cancelled_orders == ["OPEN-SL"]
    assert broker.market_orders == []
    assert engine.state.pe.position is None
    assert engine.state.sl_hits_today == 1
    assert any("skipped duplicate MARKET SELL" in alert.message for alert in engine.alerts)


def test_live_entry_fill_is_blocked_when_broker_reports_short_position():
    broker = ReconciledBroker(-130)
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=EMA21StubSignalProvider(),
    )
    side_state = engine.state.pe
    side_state.pending_entry = PendingEntry(
        signal=Signal.BUY_PE,
        created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol="NIFTY08AUG2625000PE",
        quantity=130,
        option_trigger_level=116.25,
        option_stop_level=108.85,
        trigger_candle_high=116.25,
        trigger_candle_low=110.0,
        order_id="OPEN-1",
    )

    engine.try_fill_pending_entry(
        "PE",
        side_state,
        datetime(2026, 8, 8, 10, 3),
        _row(datetime(2026, 8, 8, 10, 3), high=120.0, low=110.0),
    )

    assert side_state.position is None
    assert side_state.order_submission_uncertain is True
    assert any("fill blocked" in alert.message for alert in engine.alerts)


def test_hard_sl_count_is_shared_between_strategy_engines(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    trade_day = datetime(2026, 8, 8, 10, 0)
    first = _make_engine()
    second = _make_engine()
    first.state.trading_day = trade_day.date()
    second.state.trading_day = trade_day.date()
    _attach_position(first, "CE")

    first._exit_position(first.state.ce, trade_day, 130, "hard stop", is_hard_sl=True)
    second._sync_shared_sl_count(trade_day.date())

    assert first.state.sl_hits_today == 1
    assert second.state.sl_hits_today == 1
    assert Path(os.environ["SHARED_SL_COUNT_FILE"]).exists()


def test_candle_low_hits_trailing_stop_after_same_candle_trail_update():
    engine = _make_engine()
    engine.broker = HistoricalReplayBroker()
    side_state = engine.state.ce
    side_state.position = Position(
        option_symbol="NIFTY01SEP2624250PE",
        option_type="PE",
        quantity=65,
        initial_quantity=65,
        entry_price=80.0,
        entry_time=datetime(2026, 8, 27, 12, 0),
        option_stop_level=70.0,
        option_entry_trigger=80.0,
        option_risk_points=10.0,
        breakeven_armed=True,
        t1_done=True,
        trailing_sl_level=80.0,
        highest_rr_step=1.5,
    )
    row = _row(datetime(2026, 8, 27, 12, 6), high=110.0, low=84.0)

    engine.monitor_open_position(side_state, row)

    assert side_state.position is None
    assert any("candle low" in alert.message for alert in engine.alerts)


def test_live_position_does_not_exit_on_historical_candle_low():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65),
        risk=RiskConfig(max_sl_per_day=3),
        broker=ConsoleBroker(ltp_fallback=314.55),
        signal_provider=EMA21StubSignalProvider(),
    )
    side_state = engine.state.ce
    side_state.option_symbol = "NIFTY17NOV2624900CE"
    side_state.position = Position(
        option_symbol="NIFTY17NOV2624900CE",
        option_type="CE",
        quantity=130,
        initial_quantity=130,
        entry_price=258.0,
        entry_time=datetime(2026, 11, 9, 11, 25),
        option_stop_level=293.0,
        option_entry_trigger=258.0,
        option_risk_points=14.0,
        breakeven_armed=True,
        trailing_sl_level=293.0,
    )
    row = _row(datetime(2026, 11, 9, 14, 15), high=316.90, low=287.95)
    row["open"] = 295.0
    row["close"] = 316.35
    row["ema21"] = 270.48

    engine.process_option_candle("CE", row, None)

    assert side_state.position is not None
    assert not any(alert.category == "EXIT" for alert in engine.alerts)


def test_live_hd_position_exits_when_completed_candle_low_breaches_stop():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65),
        risk=RiskConfig(max_sl_per_day=3),
        broker=ConsoleBroker(ltp_fallback=156.5),
        signal_provider=HDSignalProvider(),
    )
    side_state = engine.signal_provider.create_side_state()
    engine.state.ce = side_state
    side_state.option_symbol = "NIFTY01DEC2625750CE"
    side_state.position = Position(
        option_symbol="NIFTY01DEC2625750CE",
        option_type="CE",
        quantity=65,
        initial_quantity=65,
        entry_price=169.05,
        entry_time=datetime(2026, 11, 30, 11, 48, 32),
        option_stop_level=157.95,
        option_entry_trigger=169.05,
        option_risk_points=11.10,
    )
    row = _row(datetime(2026, 11, 30, 11, 57), high=167.9, low=156.5)
    engine.state.trading_day = row["datetime"].date()

    engine.process_option_candle("CE", row, None)

    assert side_state.position is None
    assert engine.total_hard_sl_hits == 1
    assert any("option low 156.50 <= SL 157.95" in alert.message for alert in engine.alerts)


def test_live_hd_position_ignores_candle_that_contains_entry():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65),
        risk=RiskConfig(max_sl_per_day=3),
        broker=ConsoleBroker(ltp_fallback=156.5),
        signal_provider=HDSignalProvider(),
    )
    side_state = engine.signal_provider.create_side_state()
    engine.state.ce = side_state
    side_state.position = Position(
        option_symbol="NIFTY01DEC2625750CE",
        option_type="CE",
        quantity=65,
        initial_quantity=65,
        entry_price=169.05,
        entry_time=datetime(2026, 11, 30, 11, 57, 30),
        option_stop_level=157.95,
        option_entry_trigger=169.05,
        option_risk_points=11.10,
    )
    row = _row(datetime(2026, 11, 30, 11, 57), high=169.0, low=156.5)
    engine.state.trading_day = row["datetime"].date()

    engine.process_option_candle("CE", row, None)

    assert side_state.position is not None
    assert not any(alert.category == "EXIT" for alert in engine.alerts)


def test_process_tick_no_position_is_noop():
    engine = _make_engine()
    engine.process_tick("CE", 110.0, datetime(2026, 8, 8, 10, 1))
    assert engine.state.ce.position is None


@pytest.mark.parametrize("ltp", [89.0, 90.0])
def test_process_tick_hard_stop_exits_position_at_or_below_stop(ltp):
    engine = _make_engine()
    _attach_position(engine, "CE")
    engine.process_tick("CE", ltp, datetime(2026, 8, 8, 10, 2))
    assert engine.state.ce.position is None
    assert engine.total_hard_sl_hits == 1


def test_process_tick_arms_tsl_and_partial_exit_for_two_lot_position():
    engine = _make_engine()
    _attach_position(engine, "CE")

    # 1.5 RR arms breakeven.
    engine.process_tick("CE", 115.0, datetime(2026, 8, 8, 10, 3))
    pos = engine.state.ce.position
    assert pos is not None and pos.breakeven_armed is True

    # 2.0 RR books one lot (65 qty from initial 130).
    engine.process_tick("CE", 120.0, datetime(2026, 8, 8, 10, 4))
    pos = engine.state.ce.position
    assert pos is not None and pos.quantity == 65


def test_hd_partial_booking_exits_configured_lot_and_keeps_trailing():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(
            option_lot_size=65,
            partial_booking_enabled=True,
            partial_booking_lots=1,
        ),
        risk=RiskConfig(max_sl_per_day=3),
        broker=ConsoleBroker(ltp_fallback=100.0),
        signal_provider=HDSignalProvider(),
    )
    _attach_position(engine, "CE")

    engine.process_tick("CE", 120.0, datetime(2026, 8, 8, 10, 4))

    position = engine.state.ce.position
    assert position is not None and position.quantity == 65
    assert position.t2_done is True
    assert position.breakeven_armed is True
    assert any("booked 1 lot(s)" in alert.message for alert in engine.alerts)


def test_ema21_partial_booking_exits_configured_lot_at_two_rr():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65, partial_booking_enabled=True, partial_booking_lots=1),
        risk=RiskConfig(max_sl_per_day=3),
        broker=ConsoleBroker(ltp_fallback=100.0),
        signal_provider=EMA21StubSignalProvider(),
    )
    _attach_position(engine, "CE")

    engine.process_tick("CE", 110.0, datetime(2026, 8, 8, 10, 3))
    engine.process_tick("CE", 120.0, datetime(2026, 8, 8, 10, 4))

    position = engine.state.ce.position
    assert position is not None and position.quantity == 65
    assert position.t2_done is True
    assert any("booked 1 lot(s)" in alert.message for alert in engine.alerts)


@pytest.mark.parametrize(
    ("initial_lots", "booking_prices", "expected_quantities"),
    [
        (3, [120.0, 125.0], [130, 65]),
        (4, [120.0, 125.0, 130.0], [195, 130, 65]),
    ],
)
def test_ema21_partial_booking_ladder_keeps_one_lot_trailing(
    initial_lots, booking_prices, expected_quantities
):
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(
            option_lot_size=65,
            full_size_lots=initial_lots,
            partial_booking_enabled=True,
            partial_booking_lots=1,
            partial_booking_interval_rr=0.5,
        ),
        risk=RiskConfig(max_sl_per_day=3),
        broker=HistoricalReplayBroker(),
        signal_provider=EMA21StubSignalProvider(),
    )
    _attach_position(engine, "CE")
    position = engine.state.ce.position
    position.quantity = initial_lots * 65
    position.initial_quantity = initial_lots * 65

    for index, (ltp, expected_quantity) in enumerate(
        zip(booking_prices, expected_quantities), start=1
    ):
        engine.process_tick("CE", ltp, datetime(2026, 8, 8, 10, index))
        assert engine.state.ce.position.quantity == expected_quantity

    engine.process_tick("CE", booking_prices[-1] + 5.0, datetime(2026, 8, 8, 10, 10))

    position = engine.state.ce.position
    assert position is not None and position.quantity == 65
    assert sum(alert.category == "EXIT" for alert in engine.alerts) == initial_lots - 1
    assert position.progress_status.endswith("trailing final lot")


def test_replay_partial_booking_uses_configured_rr_interval():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(
            option_lot_size=65,
            full_size_lots=3,
            partial_booking_enabled=True,
            partial_booking_lots=1,
            partial_booking_interval_rr=0.5,
        ),
        risk=RiskConfig(max_sl_per_day=3),
        broker=HistoricalReplayBroker(),
        signal_provider=EMA21StubSignalProvider(),
    )
    _attach_position(engine, "CE")
    position = engine.state.ce.position
    position.quantity = 195
    position.initial_quantity = 195

    engine.manage_targets(engine.state.ce, _row(datetime(2026, 8, 8, 10, 1), high=120.0))
    assert engine.state.ce.position.quantity == 130

    engine.manage_targets(engine.state.ce, _row(datetime(2026, 8, 8, 10, 2), high=125.0))
    assert engine.state.ce.position.quantity == 65
    assert engine.state.ce.position.progress_status.endswith("trailing final lot")


def test_ema21_partial_booking_can_be_disabled():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65, partial_booking_enabled=False),
        risk=RiskConfig(max_sl_per_day=3),
        broker=ConsoleBroker(ltp_fallback=100.0),
        signal_provider=EMA21StubSignalProvider(),
    )
    _attach_position(engine, "CE")

    engine.process_tick("CE", 110.0, datetime(2026, 8, 8, 10, 3))
    engine.process_tick("CE", 120.0, datetime(2026, 8, 8, 10, 4))

    position = engine.state.ce.position
    assert position is not None and position.quantity == 130
    assert position.t2_done is False


def test_partial_booking_settings_reach_runner_environment(monkeypatch):
    monkeypatch.setenv("PARTIAL_BOOKING_ENABLED", "false")
    monkeypatch.setenv("PARTIAL_BOOKING_RR", "2.5")
    monkeypatch.setenv("PARTIAL_BOOKING_LOTS", "2")
    monkeypatch.setenv("PARTIAL_BOOKING_INTERVAL_RR", "0.75")
    cfg = StrategyConfig()

    run_strategy._apply_partial_booking_policy(cfg)

    assert cfg.partial_booking_enabled is False
    assert cfg.t2_rr == 2.5
    assert cfg.partial_booking_lots == 2
    assert cfg.partial_booking_interval_rr == 0.75


@pytest.mark.parametrize("strategy", ["21EMA", "HD"])
def test_strategy_daemon_exports_global_partial_booking_settings(strategy):
    environment = strategy_daemon._strategy_environment(
        {
            "strategy": strategy,
            "partialBookingEnabled": False,
            "partialBookingRR": 3.0,
            "partialBookingLots": 3,
            "partialBookingIntervalRR": 1.0,
        },
        {
            "partialBookingEnabled": True,
            "partialBookingRR": 2.5,
            "partialBookingLots": 2,
            "partialBookingIntervalRR": 0.75,
        },
    )

    assert environment["PARTIAL_BOOKING_ENABLED"] == "true"
    assert environment["PARTIAL_BOOKING_RR"] == "2.5"
    assert environment["PARTIAL_BOOKING_LOTS"] == "2"
    assert environment["PARTIAL_BOOKING_INTERVAL_RR"] == "0.75"


def test_strategy_daemon_exports_test_mode_identity():
    environment = strategy_daemon._strategy_environment({
        "id": 17,
        "name": "NIFTY Test",
        "brokerSymbol": "NIFTY",
        "strategy": "21EMA",
        "executionMode": "TEST",
    })

    assert environment["INSTRUMENT_EXECUTION_MODE"] == "TEST"
    assert environment["INSTRUMENT_ID"] == "17"
    assert environment["INSTRUMENT_NAME"] == "NIFTY Test"


def test_strategy_daemon_shares_daily_loss_state_by_strategy_and_mode():
    live_nifty = strategy_daemon._strategy_environment({
        "id": 10,
        "strategy": "21EMA",
        "brokerSymbol": "NIFTY",
        "executionMode": "LIVE",
    })
    live_banknifty = strategy_daemon._strategy_environment({
        "id": 11,
        "strategy": "EMA21",
        "brokerSymbol": "BANKNIFTY",
        "executionMode": "LIVE",
    })
    test_nifty = strategy_daemon._strategy_environment({
        "id": 12,
        "strategy": "EMA21",
        "brokerSymbol": "NIFTY",
        "executionMode": "TEST",
    })

    assert live_nifty["DAILY_LOSS_STATE_FILE"] == live_banknifty["DAILY_LOSS_STATE_FILE"]
    assert live_nifty["DAILY_LOSS_STATE_FILE"] != test_nifty["DAILY_LOSS_STATE_FILE"]


def test_strategy_daily_cap_uses_lowest_active_limit_per_mode():
    instruments = {
        10: {"id": 10, "strategy": "21EMA", "executionMode": "LIVE", "maxLosingTradesPerDay": 2},
        11: {"id": 11, "strategy": "EMA21", "executionMode": "LIVE", "maxLosingTradesPerDay": 4},
        12: {"id": 12, "strategy": "EMA21", "executionMode": "TEST", "maxLosingTradesPerDay": 3},
    }
    resolved = strategy_daemon._apply_shared_loss_limits(instruments)
    assert strategy_daemon._strategy_environment(resolved[10])["MAX_LOSING_TRADES_PER_DAY"] == "2"
    assert strategy_daemon._strategy_environment(resolved[11])["MAX_LOSING_TRADES_PER_DAY"] == "2"
    assert strategy_daemon._strategy_environment(resolved[12])["MAX_LOSING_TRADES_PER_DAY"] == "3"


def test_shared_loss_counter_isolates_partial_pnl_for_same_symbol(monkeypatch, tmp_path):
    monkeypatch.setenv("DAILY_LOSS_STATE_FILE", str(tmp_path / "shared.json"))
    day = datetime(2026, 8, 8).date()
    first = _make_engine()
    second = _make_engine()
    _attach_position(first, "CE")
    _attach_position(second, "CE")

    monkeypatch.setenv("INSTRUMENT_ID", "10")
    first._record_trade_exit_pnl(first.state.ce.position, day, -20.0, False)
    monkeypatch.setenv("INSTRUMENT_ID", "11")
    second._record_trade_exit_pnl(second.state.ce.position, day, 10.0, True)
    monkeypatch.setenv("INSTRUMENT_ID", "10")
    first._record_trade_exit_pnl(first.state.ce.position, day, 5.0, True)

    assert first.state.losing_trades_today == 1
    assert first.state.ce.position.realized_pnl == -15.0
    assert second.state.ce.position.realized_pnl == 10.0


def test_two_losses_across_instruments_block_next_strategy_entry(monkeypatch, tmp_path):
    monkeypatch.setenv("DAILY_LOSS_STATE_FILE", str(tmp_path / "shared.json"))
    day = datetime(2026, 8, 8).date()
    first = _make_engine()
    second = _make_engine()
    first.cfg.max_losing_trades_per_day = 2
    second.cfg.max_losing_trades_per_day = 2
    _attach_position(first, "CE")
    _attach_position(second, "PE")
    monkeypatch.setenv("INSTRUMENT_ID", "10")
    first._record_trade_exit_pnl(first.state.ce.position, day, -20.0, True)
    monkeypatch.setenv("INSTRUMENT_ID", "11")
    second._record_trade_exit_pnl(second.state.pe.position, day, -10.0, True)
    second.state.pe.position = None
    second.state.pe.option_symbol = "NIFTY08AUG2625000PE"
    monkeypatch.setattr(second.broker, "get_open_orders", lambda: pytest.fail("broker called after cap"))

    second.place_pending_entry("PE", second.state.pe, datetime(2026, 8, 8, 11, 0), pd.Series({}))

    assert second.state.pe.pending_entry is None
    assert second.state.losing_trades_today == 2
    assert any("daily losing-trade cap reached (2/2)" in alert.message for alert in second.alerts)


def test_same_broker_stop_fill_is_counted_once_after_reconciliation(monkeypatch, tmp_path):
    monkeypatch.setenv("DAILY_LOSS_STATE_FILE", str(tmp_path / "shared.json"))
    monkeypatch.setenv("SHARED_SL_COUNT_FILE", str(tmp_path / "sl.json"))
    engine = _make_engine()
    timestamp = datetime(2026, 8, 8, 11, 0)
    _attach_position(engine, "CE")
    engine._complete_position_exit(engine.state.ce, timestamp, 130, 90.0, "stop", True, reconciliation_id="STOP-1")
    _attach_position(engine, "CE")
    engine._complete_position_exit(engine.state.ce, timestamp, 130, 90.0, "stop", True, reconciliation_id="STOP-1")

    assert engine.state.ce.position is None
    assert engine.state.losing_trades_today == 1
    assert engine.realized_pnl == -1300.0
    assert engine.state.sl_hits_today == 1


def test_daily_loss_cutover_preserves_legacy_counts_and_requires_review(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(strategy_daemon, "LOGS_DIR", tmp_path)
    day = datetime(2026, 8, 8).date()
    (tmp_path / "daily_loss_state_10_20260808.json").write_text(json.dumps({
        "trading_day": "2026-08-08", "losing_trades": 1,
        "open_trade_pnl": {"NIFTYCE": 15.0},
    }))
    (tmp_path / "daily_loss_state_11_20260808.json").write_text(json.dumps({
        "trading_day": "2026-08-08", "losing_trades": 1,
        "open_trade_pnl": {"NIFTYCE": -5.0},
    }))
    instruments = [
        {"id": 10, "strategy": "21EMA", "executionMode": "LIVE", "status": "ACTIVE"},
        {"id": 11, "strategy": "EMA21", "executionMode": "LIVE", "status": "ARCHIVED"},
        {"id": 12, "strategy": "EMA21", "executionMode": "TEST", "status": "ACTIVE"},
    ]

    strategy_daemon._prepare_daily_loss_states(instruments, day)
    strategy_daemon._prepare_daily_loss_states(instruments, day)

    shared = json.loads((tmp_path / "daily_loss_state_EMA21_LIVE_20260808.json").read_text())
    assert shared["losing_trades"] == 2
    assert shared["open_trade_pnl"] == {"10|NIFTYCE": 15.0, "11|NIFTYCE": -5.0}
    assert "legacy-import" in shared["pending_reconciliation"]
    assert (tmp_path / "daily_loss_state_10_20260808.json").exists()


def test_daily_loss_reconciliation_requires_review_and_preserves_other_blocks(tmp_path):
    import json
    from scripts.reconcile_daily_loss import reconcile_legacy_loss_count

    path = tmp_path / "daily_loss_state_EMA21_LIVE_20260808.json"
    path.write_text(json.dumps({
        "trading_day": "2026-08-08", "losing_trades": 1,
        "open_trade_pnl": {"10|NIFTYCE": 15.0},
        "pending_reconciliation": {"legacy-import": "review", "FILLED-SL": "missing price"},
    }))

    with pytest.raises(ValueError, match="changed"):
        reconcile_legacy_loss_count(path, datetime(2026, 8, 8).date(), 0, 2)
    reconcile_legacy_loss_count(path, datetime(2026, 8, 8).date(), 1, 2)

    payload = json.loads(path.read_text())
    assert payload["losing_trades"] == 2
    assert payload["open_trade_pnl"] == {"10|NIFTYCE": 15.0}
    assert payload["pending_reconciliation"] == {"FILLED-SL": "missing price"}
    with pytest.raises(ValueError, match="legacy"):
        reconcile_legacy_loss_count(path, datetime(2026, 8, 8).date(), 2, 2)


def test_corrupt_daily_loss_state_blocks_new_entry(monkeypatch, tmp_path):
    state_file = tmp_path / "shared_20260808.json"
    state_file.write_text("{broken")
    monkeypatch.setenv("DAILY_LOSS_STATE_FILE", str(tmp_path / "shared.json"))
    engine = _make_engine()
    engine.state.ce.option_symbol = "NIFTY08AUG2625000CE"

    engine.place_pending_entry("CE", engine.state.ce, datetime(2026, 8, 8, 11, 0), pd.Series({}))

    assert engine.state.ce.pending_entry is None
    assert any("daily loss reconciliation pending" in alert.message for alert in engine.alerts)
    assert state_file.read_text() == "{broken"


def test_unmapped_legacy_loss_state_requires_review(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(strategy_daemon, "LOGS_DIR", tmp_path)
    day = datetime(2026, 8, 8).date()
    (tmp_path / "daily_loss_state_99_20260808.json").write_text(json.dumps({
        "trading_day": "2026-08-08", "losing_trades": 1, "open_trade_pnl": {},
    }))
    strategy_daemon._prepare_daily_loss_states([
        {"id": 10, "strategy": "EMA21", "executionMode": "LIVE", "status": "ACTIVE"},
    ], day)

    shared = json.loads((tmp_path / "daily_loss_state_EMA21_LIVE_20260808.json").read_text())
    assert "legacy-import" in shared["pending_reconciliation"]
    assert "99" in shared["pending_reconciliation"]["legacy-import"]


def test_legacy_loss_file_requires_review_across_modes(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(strategy_daemon, "LOGS_DIR", tmp_path)
    day = datetime(2026, 8, 8).date()
    (tmp_path / "daily_loss_state_10_20260808.json").write_text(json.dumps({
        "trading_day": "2026-08-08", "losing_trades": 1, "open_trade_pnl": {},
    }))
    strategy_daemon._prepare_daily_loss_states([
        {"id": 10, "strategy": "EMA21", "executionMode": "TEST", "status": "ACTIVE"},
        {"id": 11, "strategy": "EMA21", "executionMode": "LIVE", "status": "ACTIVE"},
    ], day)

    for mode in ("LIVE", "TEST"):
        shared = json.loads((tmp_path / f"daily_loss_state_EMA21_{mode}_20260808.json").read_text())
        assert "legacy-import" in shared["pending_reconciliation"]


def test_execution_mode_change_restarts_only_the_instrument():
    instrument = {"strategy": "21EMA", "brokerSymbol": "NIFTY", "executionMode": "LIVE"}
    changed = {**instrument, "executionMode": "TEST"}

    assert strategy_daemon._runtime_signature(instrument, {}) != (
        strategy_daemon._runtime_signature(changed, {})
    )


def test_test_alerts_are_not_written_to_live_trade_logs(monkeypatch, tmp_path):
    class TestAlertBroker(ConsoleBroker):
        def __init__(self):
            super().__init__()
            self.test_alerts = []

        def record_alert(self, timestamp, category, message):
            self.test_alerts.append((timestamp, category, message))

    engine = _make_engine()
    broker = TestAlertBroker()
    engine.broker = broker
    engine.persist_alerts = True
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "core.engine.db_sync.save_strategy_config",
        lambda *args, **kwargs: pytest.fail("Test alert reached Live database config"),
    )
    monkeypatch.setattr(
        "core.engine.db_sync.save_alert",
        lambda *args, **kwargs: pytest.fail("Test alert reached Live database logs"),
    )

    timestamp = datetime(2026, 11, 22, 10, 0)
    engine._record_alert(timestamp, "SIGNAL", "Test signal")
    engine._record_alert(timestamp, "ATM_LOCK", "Strike 25000 | CE=CE-24950 | PE=PE-25050")

    assert broker.test_alerts == [
        (timestamp, "SIGNAL", "Test signal"),
        (timestamp, "ATM_LOCK", "Strike 25000 | CE=CE-24950 | PE=PE-25050"),
    ]
    assert not (tmp_path / "logs").exists()


def _make_hd_event_engine():
    class TestAlertBroker(ConsoleBroker):
        def __init__(self):
            super().__init__()
            self.test_alerts = []

        def record_alert(self, timestamp, category, message):
            self.test_alerts.append((timestamp, category, message))

    broker = TestAlertBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=HDSignalProvider(),
    )
    engine.persist_alerts = True
    engine.state.trading_day = datetime(2026, 11, 25).date()
    engine.state.atm_locked = True
    engine.state.ce = engine.signal_provider.create_side_state()
    engine.state.ce.option_symbol = "NIFTY25NOV2624950CE"
    return engine, broker


def test_hd_rsi_dip_event_explains_current_ema_filter_state():
    engine, broker = _make_hd_event_engine()
    previous = _row(datetime(2026, 11, 25, 9, 57))
    previous["rsi3"] = 25.0
    current = _row(datetime(2026, 11, 25, 10, 0))
    current["rsi3"] = 19.0
    current["spot_ema13"] = 101.0
    current["spot_ema20"] = 100.0
    current["spot_ema50"] = 99.0

    engine.process_option_candle("CE", current, previous)

    setup_alerts = [alert for alert in broker.test_alerts if alert[1] == "SETUP"]
    assert len(setup_alerts) == 1
    assert setup_alerts[0][0:2] == (current["datetime"], "SETUP")
    assert "RSI(3) dipped below 20" in setup_alerts[0][2]
    assert "spot EMA trend filter PASSED: BULLISH" in setup_alerts[0][2]
    assert "Waiting for the next candle" in setup_alerts[0][2]


def test_hd_follow_up_event_explains_weak_candle_when_ema_passes():
    engine, broker = _make_hd_event_engine()
    previous = _row(datetime(2026, 11, 25, 9, 57))
    previous["rsi3"] = 25.0
    pullback = _row(datetime(2026, 11, 25, 10, 0))
    pullback["rsi3"] = 19.0
    confirmation = _row(
        datetime(2026, 11, 25, 10, 3),
        high=160.0,
        low=149.0,
    )
    confirmation["open"] = 150.0
    confirmation["close"] = 155.0
    confirmation["rsi3"] = 25.0
    for row in (pullback, confirmation):
        row["spot_ema13"] = 101.0
        row["spot_ema20"] = 100.0
        row["spot_ema50"] = 99.0

    engine.process_option_candle("CE", pullback, previous)
    engine.process_option_candle("CE", confirmation, pullback)

    setup_alerts = [alert for alert in broker.test_alerts if alert[1] == "SETUP"]
    assert len(setup_alerts) == 2
    assert "spot EMA trend filter PASSED: BULLISH" in setup_alerts[1][2]
    assert "next candle FAILED: green body 45.5%" in setup_alerts[1][2]
    assert "not a hammer" in setup_alerts[1][2]
    assert "No trade alert generated" in setup_alerts[1][2]
    assert engine.state.ce.pending_entry is None


def test_hd_follow_up_event_explains_ema_failure_when_candle_passes():
    engine, broker = _make_hd_event_engine()
    previous = _row(datetime(2026, 11, 25, 9, 57))
    previous["rsi3"] = 25.0
    pullback = _row(datetime(2026, 11, 25, 10, 0))
    pullback["rsi3"] = 19.0
    confirmation = _row(
        datetime(2026, 11, 25, 10, 3),
        high=160.0,
        low=149.0,
    )
    confirmation["open"] = 150.0
    confirmation["close"] = 159.5
    confirmation["rsi3"] = 25.0
    for row in (pullback, confirmation):
        row["spot_ema13"] = 99.0
        row["spot_ema20"] = 100.0
        row["spot_ema50"] = 101.0

    engine.process_option_candle("CE", pullback, previous)
    engine.process_option_candle("CE", confirmation, pullback)

    setup_alerts = [alert for alert in broker.test_alerts if alert[1] == "SETUP"]
    assert len(setup_alerts) == 2
    assert "spot EMA trend filter FAILED: BEARISH" in setup_alerts[1][2]
    assert "CE requires BULLISH" in setup_alerts[1][2]
    assert "next candle PASSED: strong green body" in setup_alerts[1][2]
    assert "No trade alert generated" in setup_alerts[1][2]
    assert engine.state.ce.pending_entry is None


def test_hd_signal_event_confirms_all_setup_filters_passed():
    engine, broker = _make_hd_event_engine()
    previous = _row(datetime(2026, 11, 25, 9, 57))
    previous["rsi3"] = 25.0
    pullback = _row(datetime(2026, 11, 25, 10, 0))
    pullback["rsi3"] = 19.0
    confirmation = _row(
        datetime(2026, 11, 25, 10, 3),
        high=160.0,
        low=149.0,
    )
    confirmation["open"] = 150.0
    confirmation["close"] = 159.5
    confirmation["rsi3"] = 25.0
    for row in (pullback, confirmation):
        row["spot_ema13"] = 101.0
        row["spot_ema20"] = 100.0
        row["spot_ema50"] = 99.0

    engine.process_option_candle("CE", pullback, previous)
    engine.process_option_candle("CE", confirmation, pullback)

    signal_alerts = [alert for alert in broker.test_alerts if alert[1] == "SIGNAL"]
    assert len(signal_alerts) == 1
    assert "RSI(3) dip at 10:00" in signal_alerts[0][2]
    assert "next candle PASSED: strong green body 86.4%" in signal_alerts[0][2]
    assert "spot EMA trend filter PASSED: BULLISH" in signal_alerts[0][2]


def test_test_runner_does_not_write_to_live_monitoring_file(monkeypatch, tmp_path):
    from core.runner import _persist_monitoring_row

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INSTRUMENT_EXECUTION_MODE", "TEST")
    timestamp = datetime(2026, 11, 22, 10, 0)

    _persist_monitoring_row({
        "timestamp": timestamp.isoformat(),
        "category": "SETUP_STATUS",
        "symbol": "NIFTYTESTCE",
        "message": "Test setup",
    })

    assert not (tmp_path / "logs" / "monitoring_20261122.csv").exists()


def test_test_runner_writes_monitoring_to_instrument_specific_file(monkeypatch, tmp_path):
    from core.runner import _persist_monitoring_row

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INSTRUMENT_EXECUTION_MODE", "TEST")
    monkeypatch.setenv("INSTRUMENT_ID", "23")
    timestamp = datetime(2026, 11, 22, 10, 0)

    _persist_monitoring_row({
        "timestamp": timestamp.isoformat(),
        "category": "DATA",
        "symbol": "NIFTYTESTCE",
        "message": "3m candle 10:00:00 O=150 H=155 L=149 C=153",
    })

    test_file = tmp_path / "logs" / "monitoring_test_23_20261122.csv"
    assert test_file.exists()
    assert "NIFTYTESTCE" in test_file.read_text(encoding="utf-8")
    assert not (tmp_path / "logs" / "monitoring_20261122.csv").exists()


def test_ema21_dashboard_rejects_fractional_lot_adjustment():
    with pytest.raises(ValueError, match="EMA21 lotSizeAdjustment must be a positive integer"):
        strategy_daemon._strategy_environment({
            "strategy": "21EMA",
            "lotSizeAdjustment": 2.5,
        })


def test_ema21_dashboard_settings_override_env_defaults(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    preferences_path = tmp_path / "logs" / "dashboard_preferences.json"
    preferences_path.parent.mkdir()
    preferences_path.write_text('{"lots": 5}', encoding="utf-8")
    monkeypatch.setenv("EMA21_FULL_SIZE_LOTS", "4")
    monkeypatch.setenv("NIFTY_MAX_OPTION_RISK_POINTS", "30")
    monkeypatch.setenv("EMA21_MARKET_OPEN", "09:00")
    monkeypatch.setenv("EMA21_ATM_LOCK_TIME", "09:20")
    monkeypatch.setenv("EMA21_ENTRY_START", "09:20")
    monkeypatch.setenv("EMA21_ENTRY_CUTOFF", "14:40")
    monkeypatch.setenv("EMA21_SIGNAL_CUTOFF", "14:40")
    monkeypatch.setenv("EMA21_MARKET_CLOSE", "15:10")
    monkeypatch.setenv("EMA21_FORCE_SQUARE_OFF", "15:10")

    environment = strategy_daemon._strategy_environment({
        "id": 9,
        "strategy": "21EMA",
        "brokerSymbol": "NIFTY",
        "lotSizeAdjustment": 2.0,
        "monitoringStartTime": "09:30",
        "monitoringEndTime": "15:00",
        "entryCutoffTime": "14:45",
        "maxInitialRiskPoints": 18,
        "maxLosingTradesPerDay": 2,
        "partialBookingEnabled": True,
        "partialBookingRR": 3.0,
        "partialBookingLots": 3,
        "partialBookingIntervalRR": 1.0,
    }, {
        "partialBookingEnabled": False,
        "partialBookingRR": 2.5,
        "partialBookingLots": 2,
        "partialBookingIntervalRR": 0.75,
    })
    assert environment["DASHBOARD_EMA21_FULL_SIZE_LOTS"] == "2"
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    cfg = StrategyConfig()
    run_strategy._apply_ema21_policy(cfg, "NIFTY")
    run_strategy._apply_partial_booking_policy(cfg)

    assert cfg.full_size_lots == 2
    assert cfg.market_open == time(9, 30)
    assert cfg.entry_start == time(9, 30)
    assert cfg.atm_lock_time == time(9, 30)
    assert cfg.market_close == time(15, 0)
    assert cfg.force_square_off == time(15, 0)
    assert cfg.entry_cutoff == time(14, 45)
    assert cfg.signal_cutoff == time(14, 45)
    assert cfg.max_option_risk_points == 18
    assert cfg.max_losing_trades_per_day == 2
    assert cfg.partial_booking_enabled is False
    assert cfg.t2_rr == 2.5
    assert cfg.partial_booking_lots == 2
    assert cfg.partial_booking_interval_rr == 0.75


def test_ema21_dashboard_window_must_be_valid(monkeypatch):
    monkeypatch.setenv("DASHBOARD_EMA21_MONITORING_START_TIME", "10:00")
    monkeypatch.setenv("DASHBOARD_EMA21_MONITORING_END_TIME", "09:00")
    monkeypatch.setenv("DASHBOARD_EMA21_ENTRY_CUTOFF", "09:30")

    with pytest.raises(ValueError, match="monitoring start must be earlier"):
        run_strategy._apply_dashboard_ema21_overrides(StrategyConfig())


def test_process_tick_modifies_sl_once_for_high_rr_tick():
    broker = RecordingBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65),
        risk=RiskConfig(max_sl_per_day=3),
        broker=broker,
        signal_provider=EMA21StubSignalProvider(),
    )
    _attach_position(engine, "CE")
    engine.state.ce.position.protective_stop_order_id = "EXISTING-SL"

    engine.process_tick("CE", 125.0, datetime(2026, 8, 8, 10, 5))
    assert len(broker.modified_stop_orders) == 1

    engine.process_tick("CE", 125.0, datetime(2026, 8, 8, 10, 6))
    assert len(broker.modified_stop_orders) == 1


def test_force_square_off_side_clears_pending_and_position():
    engine = _make_engine()
    _attach_position(engine, "PE")
    ss = engine.state.pe
    ss.pending_entry = PendingEntry(
        signal=Signal.BUY_PE,
        created_at=datetime(2026, 8, 8, 15, 0),
        option_symbol="NIFTY08AUG2625000PE",
        quantity=65,
        option_trigger_level=100.0,
        option_stop_level=90.0,
        trigger_candle_high=100.0,
        trigger_candle_low=90.0,
    )
    engine.force_square_off_side(ss, datetime(2026, 8, 8, 15, 16))
    assert ss.pending_entry is None
    assert ss.position is None


def test_day_transition_resets_daily_entry_count():
    engine = _make_engine()
    engine.total_entries = 1

    engine.reset_for_new_day(datetime(2026, 8, 11).date())

    assert engine.total_entries == 0


def test_replay_ignores_shared_live_sl_count(tmp_path, monkeypatch):
    shared_count = tmp_path / "sl_hits.json"
    shared_count.write_text('{"count": 3}', encoding="utf-8")
    monkeypatch.setenv("SHARED_SL_COUNT_FILE", str(shared_count))
    engine = BaseStrategyEngine(
        StrategyConfig(),
        RiskConfig(max_sl_per_day=3),
        HistoricalReplayBroker(),
        StubSignalProvider(),
    )
    engine.state.trading_day = datetime(2026, 9, 11).date()

    engine._sync_shared_sl_count(engine.state.trading_day)

    assert engine.state.sl_hits_today == 0


def test_pending_entry_expires_after_3_candles():
    engine = _make_engine()
    engine.state.trading_day = datetime(2026, 8, 8).date()
    ss = engine.state.ce
    ss.option_symbol = "NIFTY08AUG2625000CE"
    ss.pending_entry = PendingEntry(
        signal=Signal.BUY_CE,
        created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol=ss.option_symbol,
        quantity=65,
        option_trigger_level=120.0,
        option_stop_level=90.0,
        trigger_candle_high=119.0,
        trigger_candle_low=95.0,
    )

    # 4 candles elapsed (12 minutes on 3m TF) -> should expire.
    row = _row(datetime(2026, 8, 8, 10, 12), high=110.0, low=95.0)
    engine.try_fill_pending_entry("CE", row=row, side_state=ss, ts=row["datetime"])

    assert ss.pending_entry is None
    assert any("expired after" in a.message for a in engine.alerts)


def test_live_pending_entry_cancellation_cancels_broker_order():
    broker = RecordingBroker()
    engine = _make_engine()
    engine.broker = broker
    engine.state.trading_day = datetime(2026, 8, 8).date()
    side_state = engine.state.ce
    side_state.pending_entry = PendingEntry(
        signal=Signal.BUY_CE,
        created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol="NIFTY08AUG2625000CE",
        quantity=65,
        option_trigger_level=120.0,
        option_stop_level=90.0,
        trigger_candle_high=119.0,
        trigger_candle_low=95.0,
        order_id="OPEN-1",
    )

    row = _row(datetime(2026, 8, 8, 10, 12), high=110.0, low=95.0)
    engine.try_fill_pending_entry("CE", row=row, side_state=side_state, ts=row["datetime"])

    assert broker.cancelled_orders == ["OPEN-1"]
    assert side_state.pending_entry is None


def test_pending_entry_still_valid_at_3rd_candle():
    engine = _make_engine()
    engine.state.trading_day = datetime(2026, 8, 8).date()
    ss = engine.state.ce
    ss.option_symbol = "NIFTY08AUG2625000CE"
    ss.pending_entry = PendingEntry(
        signal=Signal.BUY_CE,
        created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol=ss.option_symbol,
        quantity=65,
        option_trigger_level=120.0,
        option_stop_level=90.0,
        trigger_candle_high=119.0,
        trigger_candle_low=95.0,
    )

    # Exactly 3 candles elapsed (9 minutes) -> still allowed.
    row = _row(datetime(2026, 8, 8, 10, 9), high=110.0, low=95.0)
    engine.process_option_candle("CE", row, None)

    assert ss.pending_entry is not None


def test_lock_atm_uses_expiry_override_date():
    engine = _make_engine()
    lock_ts = datetime(2026, 8, 8, 9, 20)
    # Override to a known monthly code date.
    engine.lock_atm_for_day(lock_ts, spot_price=57746.45, expiry_day_override=date(2026, 8, 25))

    assert engine.state.atm_locked is True
    assert engine.state.ce_symbol is not None
    assert engine.state.pe_symbol is not None
    assert "25AUG26" in engine.state.ce_symbol
    assert "25AUG26" in engine.state.pe_symbol


def test_hd_contract_lock_selects_the_closest_premium_across_otm_strikes():
    class ChainBroker(ConsoleBroker):
        searches = []

        def search_symbols(self, query, exchange):
            self.searches.append(query)
            root, strike, option_type = query.split()
            return [{
                "symbol": f"{option_type}-{strike}",
                "name": root,
                "strike": int(strike),
                "instrumenttype": option_type,
                "expiry": "25-AUG-26",
            }]

        def get_ltp(self, symbol):
            return {
                "CE-25000": 190.0,
                "CE-25050": 151.25,
                "CE-25100": 149.0,
                "PE-25000": 190.0,
                "PE-24950": 150.75,
                "PE-24900": 149.0,
            }.get(symbol, 0.0)

    broker = ChainBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(premium_min_price=120, premium_max_price=180),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=HDSignalProvider(),
    )

    engine.lock_atm_for_day(
        datetime(2026, 8, 8, 9, 20),
        spot_price=25020,
        expiry_day_override=date(2026, 8, 25),
    )

    assert engine.state.ce_symbol == "CE-25050"
    assert engine.state.pe_symbol == "PE-24950"
    assert engine.state.atm_locked is True


def test_hd_contract_lock_does_not_apply_a_premium_ceiling():
    class ChainBroker(ConsoleBroker):
        def search_symbols(self, query, exchange):
            root, strike, option_type = query.split()
            return [{
                "symbol": f"{option_type}-{strike}",
                "name": root,
                "strike": int(strike),
                "instrumenttype": option_type,
                "expiry": "25-AUG-26",
            }]

        def get_ltp(self, symbol):
            return 200.0

    engine = BaseStrategyEngine(
        cfg=StrategyConfig(premium_min_price=120, premium_max_price=180),
        risk=RiskConfig(),
        broker=ChainBroker(),
        signal_provider=HDSignalProvider(),
    )

    engine.lock_atm_for_day(
        datetime(2026, 8, 8, 9, 20),
        spot_price=25020,
        expiry_day_override=date(2026, 8, 25),
    )

    assert engine.state.atm_locked is True
    assert engine.state.ce_symbol == "CE-24950"
    assert engine.state.pe_symbol == "PE-25050"
    assert engine.alerts[-1].category == "ATM_LOCK"


def test_hd_hourly_refresh_records_lock_event_even_when_contracts_are_unchanged():
    class ChainBroker(ConsoleBroker):
        def search_symbols(self, query, exchange):
            root, strike, option_type = query.split()
            return [{
                "symbol": f"{option_type}-{strike}",
                "name": root,
                "strike": int(strike),
                "instrumenttype": option_type,
                "expiry": "25-AUG-26",
            }]

        def get_ltp(self, symbol):
            return 200.0

    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=ChainBroker(),
        signal_provider=HDSignalProvider(),
    )
    initial_lock = datetime(2026, 8, 8, 9, 20)
    refresh_lock = datetime(2026, 8, 8, 10, 20)

    engine.lock_atm_for_day(initial_lock, spot_price=25020)
    initial_symbols = (engine.state.ce_symbol, engine.state.pe_symbol)
    engine.lock_atm_for_day(
        refresh_lock,
        spot_price=25020,
        force_refresh=True,
    )

    lock_alerts = [alert for alert in engine.alerts if alert.category == "ATM_LOCK"]
    assert (engine.state.ce_symbol, engine.state.pe_symbol) == initial_symbols
    assert [alert.timestamp for alert in lock_alerts] == [initial_lock, refresh_lock]
    assert "checked at 09:20" in lock_alerts[0].message
    assert "checked at 10:20" in lock_alerts[1].message


def test_hd_contract_lock_ignores_legacy_premium_range_settings():
    class ChainBroker(ConsoleBroker):
        def search_symbols(self, query, exchange):
            root, strike, option_type = query.split()
            return [{
                "symbol": f"{option_type}-{strike}",
                "name": root,
                "strike": int(strike),
                "instrumenttype": option_type,
                "expiry": "25-AUG-26",
            }]

        def get_ltp(self, symbol):
            return 150.0

    engine = BaseStrategyEngine(
        cfg=StrategyConfig(premium_min_price=180, premium_max_price=120),
        risk=RiskConfig(),
        broker=ChainBroker(),
        signal_provider=HDSignalProvider(),
    )

    engine.lock_atm_for_day(
        datetime(2026, 8, 8, 9, 20),
        spot_price=25020,
        expiry_day_override=date(2026, 8, 25),
    )

    assert engine.state.atm_locked is True
    assert engine.state.ce_symbol == "CE-24950"
    assert engine.state.pe_symbol == "PE-25050"


def test_hd_contract_lock_always_checks_premium_floor_even_if_legacy_range_disabled():
    class ChainBroker(ConsoleBroker):
        def search_symbols(self, query, exchange):
            root, strike, option_type = query.split()
            return [{
                "symbol": f"{option_type}-{strike}",
                "name": root,
                "strike": int(strike),
                "instrumenttype": option_type,
                "expiry": "25-AUG-26",
            }]

        def get_ltp(self, symbol):
                return 150.0

    engine = BaseStrategyEngine(
        cfg=StrategyConfig(premium_range_enabled=False),
        risk=RiskConfig(),
        broker=ChainBroker(),
        signal_provider=HDSignalProvider(),
    )

    engine.lock_atm_for_day(
        datetime(2026, 8, 8, 9, 20),
        spot_price=25020,
        expiry_day_override=date(2026, 8, 25),
    )

    assert engine.state.atm_locked is True
    assert engine.state.ce_symbol == "CE-24950"
    assert engine.state.pe_symbol == "PE-25050"


def test_hd_contract_lock_accepts_premium_above_legacy_maximum_on_both_sides():
    class ChainBroker(ConsoleBroker):
        def search_symbols(self, query, exchange):
            root, strike, option_type = query.split()
            return [{
                "symbol": f"{option_type}-{strike}",
                "name": root,
                "strike": int(strike),
                "instrumenttype": option_type,
                "expiry": "25-AUG-26",
            }]

        def get_ltp(self, symbol):
            return 150.0 if symbol == "CE-24950" else 200.0

    engine = BaseStrategyEngine(
        cfg=StrategyConfig(premium_min_price=120, premium_max_price=180),
        risk=RiskConfig(),
        broker=ChainBroker(),
        signal_provider=HDSignalProvider(),
    )

    engine.lock_atm_for_day(
        datetime(2026, 8, 8, 9, 20),
        spot_price=25020,
        expiry_day_override=date(2026, 8, 25),
    )

    assert engine.state.atm_locked is True
    assert engine.state.ce_symbol == "CE-24950"
    assert engine.state.pe_symbol == "PE-25050"


def test_hd_contract_refresh_preserves_open_position_contract():
    class ChainBroker(ConsoleBroker):
        def search_symbols(self, query, exchange):
            root, strike, option_type = query.split()
            return [{
                "symbol": f"{option_type}-{strike}",
                "name": root,
                "strike": int(strike),
                "instrumenttype": option_type,
                "expiry": "25-AUG-26",
            }]

        def get_ltp(self, symbol):
            return 150.0

    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=ChainBroker(),
        signal_provider=HDSignalProvider(),
    )
    engine.lock_atm_for_day(
        datetime(2026, 8, 8, 9, 20),
        spot_price=25020,
    )
    held_contract = engine.state.ce_symbol
    position = Position(
        option_symbol=held_contract,
        option_type="CE",
        quantity=65,
        initial_quantity=65,
        entry_price=150.0,
        entry_time=datetime(2026, 8, 8, 9, 30),
        option_stop_level=140.0,
        option_entry_trigger=151.0,
        option_risk_points=10.0,
    )
    engine.state.ce.position = position

    engine.lock_atm_for_day(
        datetime(2026, 8, 8, 10, 20),
        spot_price=25120,
        force_refresh=True,
    )

    assert engine.state.ce.position is position
    assert engine.state.ce_symbol == held_contract
    assert engine.state.pe_symbol == "PE-25150"
    assert engine.state.atm_locked_at == datetime(2026, 8, 8, 10, 20)


def test_hd_contract_lock_does_not_fall_back_from_missing_one_step_itm_strike():
    class ChainBroker(ConsoleBroker):
        def search_symbols(self, query, exchange):
            root, strike, option_type = query.split()
            rows = [
                {
                    "symbol": f"ATM-{option_type}",
                    "name": root,
                    "strike": 25000,
                    "instrumenttype": option_type,
                    "expiry": "25-AUG-26",
                },
                {
                    "symbol": f"OTM-{option_type}",
                    "name": root,
                    "strike": 25100,
                    "instrumenttype": option_type,
                    "expiry": "25-AUG-26",
                },
            ]
            if option_type == "PE":
                rows.append({
                    "symbol": "ITM-PE",
                    "name": root,
                    "strike": int(strike),
                    "instrumenttype": option_type,
                    "expiry": "25-AUG-26",
                })
            return rows

        def get_ltp(self, symbol):
            return 150.0

    engine = BaseStrategyEngine(
        cfg=StrategyConfig(premium_min_price=120, premium_max_price=180),
        risk=RiskConfig(),
        broker=ChainBroker(),
        signal_provider=HDSignalProvider(),
    )

    engine.lock_atm_for_day(
        datetime(2026, 8, 8, 9, 20),
        spot_price=25020,
        expiry_day_override=date(2026, 8, 25),
    )

    assert engine.state.atm_locked is True
    assert engine.state.ce_symbol is None
    assert engine.state.pe_symbol == "ITM-PE"


def test_hd_trailing_uses_global_rr_steps_without_partial_exit():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(
            option_lot_size=65,
            t1_rr=1.25,
            trailing_step_rr=0.5,
            partial_booking_enabled=False,
        ),
        risk=RiskConfig(),
        broker=RecordingBroker(),
        signal_provider=HDSignalProvider(),
    )
    side_state = engine.state.ce
    side_state.position = Position(
        option_symbol="NIFTY-CE",
        option_type="CE",
        quantity=130,
        initial_quantity=130,
        entry_price=100.0,
        entry_time=datetime(2026, 8, 8, 10, 0),
        option_stop_level=90.0,
        option_entry_trigger=99.0,
        option_risk_points=10.0,
    )

    engine.process_tick("CE", 112.5, datetime(2026, 8, 8, 10, 1))
    assert side_state.position.option_stop_level == 100.0
    assert side_state.position.highest_rr_step == 1.25

    engine.process_tick("CE", 117.5, datetime(2026, 8, 8, 10, 2))
    assert side_state.position.option_stop_level == 105.0
    assert side_state.position.highest_rr_step == 1.75

    engine.process_tick("CE", 120.0, datetime(2026, 8, 8, 10, 3))
    assert side_state.position.quantity == 130
    assert side_state.position.option_stop_level == 105.0


def test_hd_trailing_stop_hit_does_not_count_as_hard_sl():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65, t1_rr=1.25, trailing_step_rr=0.5),
        risk=RiskConfig(),
        broker=RecordingBroker(),
        signal_provider=HDSignalProvider(),
    )
    side_state = engine.state.ce
    side_state.position = Position(
        option_symbol="NIFTY-CE",
        option_type="CE",
        quantity=65,
        initial_quantity=65,
        entry_price=100.0,
        entry_time=datetime(2026, 8, 8, 10, 0),
        option_stop_level=100.0,
        option_entry_trigger=99.0,
        option_risk_points=10.0,
        breakeven_armed=True,
        t1_done=True,
        trailing_sl_level=100.0,
        highest_rr_step=1.25,
    )

    engine.process_tick("CE", 99.0, datetime(2026, 8, 8, 10, 1))

    assert side_state.position is None
    assert engine.state.sl_hits_today == 0
    assert engine.total_hard_sl_hits == 0


def test_hd_pending_order_survives_cutoff_and_generic_expiry():
    broker = RecordingBroker()
    broker.is_replay = True
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(entry_cutoff=time(14, 40), pending_entry_expiry_candles=3),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=HDSignalProvider(),
    )
    side_state = engine.state.ce
    side_state.option_symbol = "NIFTY-CE"
    side_state.pending_entry = PendingEntry(
        signal=Signal.BUY_CE,
        created_at=datetime(2026, 8, 8, 14, 0),
        option_symbol="NIFTY-CE",
        quantity=65,
        option_trigger_level=120.0,
        option_stop_level=90.0,
        trigger_candle_high=119.0,
        trigger_candle_low=95.0,
    )

    engine.try_fill_pending_entry(
        "CE",
        side_state,
        datetime(2026, 8, 8, 14, 45),
        _row(datetime(2026, 8, 8, 14, 45), high=110.0, low=95.0),
    )

    assert side_state.pending_entry is not None


def test_hd_pending_order_cancels_when_stop_is_breached():
    broker = RecordingBroker()
    broker.is_replay = True
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=HDSignalProvider(),
    )
    engine.reset_for_new_day(date(2026, 8, 8))
    side_state = engine.state.ce
    side_state.pending_entry = PendingEntry(
        signal=Signal.BUY_CE,
        created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol="NIFTY-CE",
        quantity=65,
        option_trigger_level=120.0,
        option_stop_level=90.0,
        trigger_candle_high=119.0,
        trigger_candle_low=95.0,
    )

    engine.try_fill_pending_entry(
        "CE",
        side_state,
        datetime(2026, 8, 8, 10, 3),
        _row(datetime(2026, 8, 8, 10, 3), high=110.0, low=89.0),
    )

    assert side_state.pending_entry is None


def test_hd_dashboard_settings_reach_strategy_config(monkeypatch):
    environment = strategy_daemon._strategy_environment(
        {
            "strategy": "HD",
            "premiumMinPrice": 125,
            "premiumMaxPrice": 175,
            "maxInitialRiskPoints": 18,
            "lotSizeAdjustment": 3.0,
            "monitoringStartTime": "09:30",
            "monitoringEndTime": "15:00",
            "entryCutoffTime": "14:45",
        },
        {"breakEvenRR": 1.25, "trailStepRR": 0.5},
    )
    for name, value in environment.items():
        if name.startswith("HD_"):
            monkeypatch.setenv(name, value)

    cfg = StrategyConfig()
    run_strategy._apply_hd_policy(cfg)

    assert cfg.premium_min_price == 125
    assert cfg.premium_max_price == 175
    assert cfg.premium_range_enabled is True
    assert cfg.max_option_risk_points == 18
    assert cfg.full_size_lots == 3
    assert cfg.market_open.strftime("%H:%M") == "09:30"
    assert cfg.market_close.strftime("%H:%M") == "15:00"
    assert cfg.force_square_off.strftime("%H:%M") == "15:00"
    assert cfg.atm_lock_time.strftime("%H:%M") == "09:30"
    assert cfg.entry_cutoff.strftime("%H:%M") == "14:45"
    assert cfg.t1_rr == 1.25
    assert cfg.trailing_step_rr == 0.5


def test_hd_dashboard_values_override_inherited_runtime_defaults(monkeypatch):
    monkeypatch.setenv("HD_MONITORING_START_TIME", "10:00")
    monkeypatch.setenv("HD_MAX_OPTION_RISK_POINTS", "7")

    environment = strategy_daemon._strategy_environment(
        {"strategy": "HD"},
        {"maxInitialRiskPoints": 15},
    )

    assert environment["HD_MONITORING_START_TIME"] == "09:15"
    assert environment["HD_MONITORING_END_TIME"] == "15:30"
    assert environment["HD_ENTRY_CUTOFF"] == "14:40"
    assert environment["HD_MAX_OPTION_RISK_POINTS"] == "20"
    assert environment["HD_FULL_SIZE_LOTS"] == "1"
    assert environment["HD_PREMIUM_RANGE_ENABLED"] == "False"
    assert environment["HD_PREMIUM_MIN_PRICE"] == "150"
    assert environment["HD_PREMIUM_MAX_PRICE"] == "180"
    for name, value in environment.items():
        if name.startswith("HD_"):
            monkeypatch.setenv(name, value)
    cfg = StrategyConfig()
    run_strategy._apply_hd_policy(cfg)
    assert cfg.premium_range_enabled is False


def test_hd_dashboard_accepts_minimum_without_premium_ceiling():
    environment = strategy_daemon._strategy_environment({
        "strategy": "HD",
        "premiumMinPrice": 150,
    })

    assert environment["HD_PREMIUM_MIN_PRICE"] == "150"
    assert environment["HD_PREMIUM_RANGE_ENABLED"] == "True"


def test_hd_entry_order_uses_dashboard_risk_and_lot_settings():
    broker = RecordingBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(
            option_lot_size=65,
            full_size_lots=2,
            max_option_risk_points=12.0,
        ),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=HDSignalProvider(),
    )
    engine.reset_for_new_day(date(2026, 8, 8))
    side_state = engine.state.ce
    side_state.option_symbol = "NIFTY-CE"
    side_state.alert_ready = True
    side_state.alert_candle_low = 100.0
    row = pd.Series({
        "datetime": datetime(2026, 8, 8, 10, 0),
        "open": 105.0,
        "high": 110.0,
        "low": 100.0,
        "close": 109.5,
    })

    engine.place_pending_entry("CE", side_state, row["datetime"], row)

    assert broker.stop_orders == [("NIFTY-CE", "BUY", 130, 110.05, 110.05)]
    assert side_state.pending_entry is not None

    rejected_broker = RecordingBroker()
    rejected_engine = BaseStrategyEngine(
        cfg=StrategyConfig(
            option_lot_size=65,
            full_size_lots=2,
            max_option_risk_points=10.0,
        ),
        risk=RiskConfig(),
        broker=rejected_broker,
        signal_provider=HDSignalProvider(),
    )
    rejected_engine.reset_for_new_day(date(2026, 8, 8))
    rejected_state = rejected_engine.state.ce
    rejected_state.option_symbol = "NIFTY-CE"
    rejected_state.alert_ready = True
    rejected_state.alert_candle_low = 100.0

    rejected_engine.place_pending_entry("CE", rejected_state, row["datetime"], row)

    assert rejected_broker.stop_orders == []
    assert rejected_state.pending_entry is None


@pytest.mark.parametrize(
    ("available", "positions", "expect_order", "alert"),
    [
        (False, [], False, "position check unavailable"),
        (True, [], True, None),
        (True, [{"symbol": "NIFTY-CE", "quantity": 65}], False, "broker position already exists"),
    ],
)
def test_entry_requires_available_position_book(
    monkeypatch, tmp_path, available, positions, expect_order, alert
):
    monkeypatch.chdir(tmp_path)
    broker = RecordingBroker()
    broker.position_book_available = available
    broker.get_position_book = lambda: positions
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(option_lot_size=65, full_size_lots=2, max_option_risk_points=12.0),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=HDSignalProvider(),
    )
    engine.reset_for_new_day(date(2026, 8, 8))
    side_state = engine.state.ce
    side_state.option_symbol = "NIFTY-CE"
    side_state.alert_ready = True
    side_state.alert_candle_low = 100.0
    row = pd.Series({
        "datetime": datetime(2026, 8, 8, 10, 0),
        "open": 105.0,
        "high": 110.0,
        "low": 100.0,
        "close": 109.5,
    })

    engine.place_pending_entry("CE", side_state, row["datetime"], row)

    assert bool(broker.stop_orders) is expect_order
    assert (side_state.pending_entry is not None) is expect_order
    if alert:
        assert any(alert in item.message for item in engine.alerts)
    if not available:
        broker.position_book_available = True
        engine.place_pending_entry("CE", side_state, row["datetime"], row)
        assert len(broker.stop_orders) == 1
        assert side_state.pending_entry is not None


def test_hd_dashboard_monitoring_start_change_restarts_instrument():
    instrument = {
        "strategy": "HD",
        "brokerSymbol": "NIFTY",
        "monitoringStartTime": "09:15",
        "monitoringEndTime": "15:00",
    }
    changed = {**instrument, "monitoringStartTime": "09:30"}

    assert strategy_daemon._runtime_signature(instrument, {}) != (
        strategy_daemon._runtime_signature(changed, {})
    )


def test_partial_booking_change_restarts_instrument():
    instrument = {
        "strategy": "21EMA",
        "brokerSymbol": "NIFTY",
    }
    trailing = {
        "partialBookingEnabled": True,
        "partialBookingRR": 2.0,
        "partialBookingLots": 1,
        "partialBookingIntervalRR": 0.5,
    }
    changed_trailing = {**trailing, "partialBookingIntervalRR": 0.75}

    assert strategy_daemon._runtime_signature(instrument, trailing) != (
        strategy_daemon._runtime_signature(instrument, changed_trailing)
    )


def test_ema21_pending_fill_waits_for_order_average():
    class FilledBroker(RecordingBroker):
        requires_position_reconciliation = True

        def get_order_status(self, order_id):
            return {"order_status": "complete", "average_price": 0, "price": 116.5}

        def get_position_book(self):
            return [{"symbol": "NIFTY-CE", "quantity": 65}]

    broker = FilledBroker()
    engine = BaseStrategyEngine(StrategyConfig(), RiskConfig(), broker, EMA21StubSignalProvider())
    side_state = engine.state.ce
    side_state.option_symbol = "NIFTY-CE"
    side_state.pending_entry = PendingEntry(
        signal=Signal.BUY_CE,
        created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol="NIFTY-CE",
        quantity=65,
        option_trigger_level=116.0,
        option_stop_level=106.0,
        trigger_candle_high=116.0,
        trigger_candle_low=110.0,
        order_id="ENTRY-1",
    )

    engine.try_fill_pending_entry(
        "CE", side_state, datetime(2026, 8, 8, 10, 3),
        _row(datetime(2026, 8, 8, 10, 3), high=116.0, low=110.0),
    )

    assert side_state.position is None
    assert side_state.pending_entry is not None
    assert broker.stop_orders == []
    assert any("entry fill price unavailable" in alert.message for alert in engine.alerts)

    engine.try_fill_pending_entry(
        "CE", side_state, datetime(2026, 8, 8, 10, 4),
        _row(datetime(2026, 8, 8, 10, 4), high=116.0, low=110.0),
    )

    assert side_state.position is not None
    assert side_state.position.entry_price == 116.0
    assert len(broker.stop_orders) == 1
    assert any("using trigger" in alert.message for alert in engine.alerts)


def test_ema21_broker_fill_uses_actual_risk_for_trailing():
    class FilledBroker(RecordingBroker):
        requires_position_reconciliation = True

        def get_order_status(self, order_id):
            return {"order_status": "complete", "average_price": 102.0}

        def get_position_book(self):
            return [{"symbol": "NIFTY-CE", "quantity": 65}]

    engine = BaseStrategyEngine(StrategyConfig(), RiskConfig(), FilledBroker(), EMA21StubSignalProvider())
    side = engine.state.ce
    side.option_symbol = "NIFTY-CE"
    side.pending_entry = PendingEntry(
        signal=Signal.BUY_CE, created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol="NIFTY-CE", quantity=65, option_trigger_level=101.0,
        option_stop_level=90.0, trigger_candle_high=101.0,
        trigger_candle_low=95.0, order_id="ENTRY-1",
    )

    engine.try_fill_pending_entry(
        "CE", side, datetime(2026, 8, 8, 10, 3),
        _row(datetime(2026, 8, 8, 10, 3), high=102, low=100),
    )

    assert side.position.option_risk_points == 12.0
    assert any("option_risk=12.00" in alert.message for alert in engine.alerts)


def test_hd_broker_fill_sets_actual_entry_and_initial_risk():
    class FilledBroker(RecordingBroker):
        requires_position_reconciliation = True

        def get_order_status(self, order_id):
            return {"order_status": "complete", "average_price": 102.0}

        def get_position_book(self):
            return [{"symbol": "NIFTY-CE", "quantity": 65}]

    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=FilledBroker(),
        signal_provider=HDSignalProvider(),
    )
    engine.reset_for_new_day(date(2026, 8, 8))
    side_state = engine.state.ce
    side_state.option_symbol = "NIFTY-CE"
    side_state.pending_entry = PendingEntry(
        signal=Signal.BUY_CE,
        created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol="NIFTY-CE",
        quantity=65,
        option_trigger_level=101.0,
        option_stop_level=90.0,
        trigger_candle_high=100.95,
        trigger_candle_low=90.0,
        order_id="ENTRY-1",
    )

    engine.try_fill_pending_entry(
        "CE",
        side_state,
        datetime(2026, 8, 8, 10, 3),
        _row(datetime(2026, 8, 8, 10, 3), high=101.0, low=100.0),
    )

    assert side_state.position.entry_price == 102.0
    assert side_state.position.option_risk_points == 12.0
    assert side_state.pending_entry is None


def test_hd_broker_fill_over_risk_limit_is_exited():
    class FilledBroker(RecordingBroker):
        requires_position_reconciliation = True

        def __init__(self):
            super().__init__()
            self.market_orders = []

        def get_order_status(self, order_id):
            return {"order_status": "complete", "average_price": 111.0}

        def get_position_book(self):
            return [{"symbol": "NIFTY-CE", "quantity": 65}]

        def place_market_order(self, symbol, side, quantity):
            self.market_orders.append((symbol, side, quantity))
            return "EXIT-1"

    broker = FilledBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(max_option_risk_points=20.0),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=HDSignalProvider(),
    )
    engine.reset_for_new_day(date(2026, 8, 8))
    side_state = engine.state.ce
    side_state.option_symbol = "NIFTY-CE"
    side_state.pending_entry = PendingEntry(
        signal=Signal.BUY_CE,
        created_at=datetime(2026, 8, 8, 10, 0),
        option_symbol="NIFTY-CE",
        quantity=65,
        option_trigger_level=101.0,
        option_stop_level=90.0,
        trigger_candle_high=100.95,
        trigger_candle_low=90.0,
        order_id="ENTRY-1",
    )

    engine.try_fill_pending_entry(
        "CE",
        side_state,
        datetime(2026, 8, 8, 10, 3),
        _row(datetime(2026, 8, 8, 10, 3), high=101.0, low=100.0),
    )

    assert side_state.position is None
    assert side_state.pending_entry is None
    assert broker.market_orders == [("NIFTY-CE", "SELL", 65)]