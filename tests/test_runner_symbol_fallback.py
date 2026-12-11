"""Tests for replay option symbol fallback helpers in core.runner."""

import json
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

import core.runner as runner
from core.broker import ConsoleBroker
from core.engine import BaseStrategyEngine
from core.models import PendingEntry, Position, RiskConfig, Signal, StrategyConfig
from strategies.ema21 import EMA21SignalProvider


def _sample_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "datetime": [datetime(2026, 8, 8, 9, 20)],
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.5],
            "volume": [1000.0],
        }
    )


@pytest.mark.parametrize("runner_type", [runner.LiveFeedRunner, runner.MultiEngineLiveFeedRunner])
def test_live_option_history_backfills_once_then_refreshes_today(monkeypatch, runner_type):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 8, 10, 10, 0)

    class HistoryBroker:
        def __init__(self):
            self.calls = []
            self.responses = [
                pd.DataFrame(
                    {
                        "datetime": [
                            datetime(2026, 8, 6, 9, 20),
                            datetime(2026, 8, 10, 9, 20),
                        ],
                        "open": [90.0, 100.0],
                        "high": [91.0, 101.0],
                        "low": [89.0, 99.0],
                        "close": [90.5, 100.5],
                        "volume": [1000.0, 1100.0],
                    }
                ),
                pd.DataFrame(
                    {
                        "datetime": [
                            datetime(2026, 8, 10, 9, 20),
                            datetime(2026, 8, 10, 9, 23),
                        ],
                        "open": [101.0, 102.0],
                        "high": [102.0, 103.0],
                        "low": [100.0, 101.0],
                        "close": [101.5, 102.5],
                        "volume": [1200.0, 1300.0],
                    }
                ),
            ]

        def fetch_history(self, **kwargs):
            self.calls.append(kwargs)
            return self.responses.pop(0)

    monkeypatch.setattr(runner, "datetime", FixedDateTime)
    live_runner = runner_type.__new__(runner_type)
    live_runner.cfg = StrategyConfig()
    live_runner.broker = HistoryBroker()
    live_runner.lookback_days = 5
    live_runner._init_live_history_cache()

    first = live_runner._fetch_option_history("NIFTY10AUG2625000CE")
    second = live_runner._fetch_option_history("NIFTY10AUG2625000CE")

    assert [call["start_date"] for call in live_runner.broker.calls] == [
        "2026-08-05",
        "2026-08-10",
    ]
    assert live_runner.broker.calls[0]["end_date"] == "2026-08-10"
    assert first["datetime"].tolist() == [datetime(2026, 8, 10, 9, 20)]
    assert second["datetime"].tolist() == [
        datetime(2026, 8, 10, 9, 20),
        datetime(2026, 8, 10, 9, 23),
    ]
    assert second["close"].tolist() == [101.5, 102.5]


@pytest.mark.parametrize("runner_type", [runner.LiveFeedRunner, runner.MultiEngineLiveFeedRunner])
def test_option_history_retries_failed_fetch_without_waiting_next_candle(runner_type):
    live_runner = runner_type.__new__(runner_type)
    responses = [RuntimeError("No data available"), pd.DataFrame(), _sample_df()]
    waits = []

    def fetch(symbol):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    live_runner._fetch_option_history = fetch
    live_runner._wait_with_countdown = lambda seconds, label: waits.append(seconds) or False

    result = live_runner._fetch_option_history_with_retry("PE")

    assert result.equals(_sample_df())
    assert waits == [5, 15]
    assert responses == []


@pytest.mark.parametrize("error", ["429 Too many requests", "No data available"])
def test_option_history_retries_are_bounded(error):
    live_runner = runner.LiveFeedRunner.__new__(runner.LiveFeedRunner)
    calls = []

    def fetch(symbol):
        calls.append(symbol)
        raise RuntimeError(error)

    live_runner._fetch_option_history = fetch
    live_runner._wait_with_countdown = lambda seconds, label: False

    with pytest.raises(RuntimeError, match=error):
        live_runner._fetch_option_history_with_retry("PE")

    assert len(calls) == (1 if "429" in error else 3)


def test_normalize_history_drops_invalid_ohlc_rows_and_fills_volume():
    raw = pd.DataFrame(
        {
            "datetime": [
                datetime(2026, 8, 8, 9, 20),
                datetime(2026, 8, 8, 9, 25),
                datetime(2026, 8, 8, 9, 30),
            ],
            "open": [100.0, None, 102.0],
            "high": [101.0, 103.0, 103.0],
            "low": [99.0, 101.0, 101.0],
            "close": [100.5, 102.0, float("inf")],
            "volume": [1000.0, None, 1200.0],
        }
    )

    normalized = runner._normalize_history_df(raw)

    assert normalized["datetime"].tolist() == [datetime(2026, 8, 8, 9, 20)]
    assert normalized["volume"].tolist() == [1000.0]


def test_hd_replay_fetches_and_processes_only_the_available_option_side(monkeypatch):
    history = _sample_df()

    class ReplayHistoryBroker:
        fetched_symbols = []

        def __init__(self, **kwargs):
            pass

        def fetch_history(self, symbol, **kwargs):
            self.fetched_symbols.append(symbol)
            return history

    class ReplayEngine:
        processed_sides = []

        def __init__(self, *args):
            self.state = SimpleNamespace(
                ce_symbol="NIFTY08AUG2625000CE",
                pe_symbol=None,
                ce=SimpleNamespace(option_symbol="NIFTY08AUG2625000CE", pending_entry=None, position=None),
                pe=SimpleNamespace(option_symbol=None, pending_entry=None, position=None),
                atm_locked=True,
            )
            self.alerts = []
            self.trace_rows = []
            self.processed_sides = []

        def reset_for_new_day(self, day):
            pass

        def _is_hd_strategy(self):
            return True

        def process_option_candle(self, side, row, previous):
            ReplayEngine.processed_sides.append(side)

        def force_square_off_side(self, side_state, timestamp):
            pass

        def get_status_snapshot(self):
            return {"total_entries": 0, "total_hard_sl_hits": 0, "realized_pnl": 0.0}

        def _side_state(self, side):
            return self.state.ce if side == "CE" else self.state.pe

    monkeypatch.setattr(runner, "AngelOneBroker", ReplayHistoryBroker)
    monkeypatch.setattr(runner, "HistoricalReplayBroker", lambda: SimpleNamespace(set_current_bar=lambda *args: None))
    monkeypatch.setattr(runner, "BaseStrategyEngine", ReplayEngine)
    monkeypatch.setattr(runner, "_restore_atm_lock_from_alerts", lambda *args: True)

    runner.run_historical_replay(
        StrategyConfig(option_index_symbol="NIFTY"),
        RiskConfig(),
        EMA21SignalProvider(),
        "2026-08-08",
        "2026-08-08",
    )

    assert ReplayHistoryBroker.fetched_symbols == [
        "NIFTY",
        "NIFTY08AUG2625000CE",
        "NIFTY08AUG2625000CE",
    ]
    assert ReplayEngine.processed_sides == ["CE"]


class PositionBookBroker(ConsoleBroker):
    requires_position_reconciliation = True

    def __init__(self, positions, available=True):
        super().__init__()
        self.positions = positions
        self.position_book_available = available

    def get_position_book(self):
        return self.positions


class CancelTrackingBroker(ConsoleBroker):
    def __init__(self):
        super().__init__()
        self.cancelled = []

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return True


class OpenOrderBroker(PositionBookBroker):
    def __init__(self, orders):
        super().__init__([])
        self.orders = orders
        self.cancelled = []

    def get_open_orders(self):
        return self.orders

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return True


def _engine_with_position():
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=ConsoleBroker(),
        signal_provider=EMA21SignalProvider(),
    )
    engine.state.ce.position = Position(
        option_symbol="NIFTY08SEP2623950CE",
        option_type="CE",
        quantity=130,
        initial_quantity=130,
        entry_price=130.75,
        entry_time=datetime(2026, 9, 4, 11, 26),
        option_stop_level=120.0,
        option_entry_trigger=130.0,
        option_risk_points=10.0,
    )
    return engine


def test_position_reconciliation_clears_local_position_when_broker_is_flat():
    engine = _engine_with_position()
    broker = PositionBookBroker([])

    runner._clear_positions_missing_from_broker([engine], broker)

    assert engine.state.ce.position is None


def test_filled_protective_stop_counts_toward_daily_cap_and_blocks_entry(
    monkeypatch,
    tmp_path,
):
    count_file = tmp_path / "sl_hits.json"
    count_file.write_text('{"count": 0}', encoding="utf-8")
    monkeypatch.setenv("SHARED_SL_COUNT_FILE", str(count_file))
    loss_state_file = tmp_path / "daily_loss_state_EMA21_LIVE_20260904.json"
    loss_state_file.write_text(
        '{"trading_day":"2026-09-04","losing_trades":1,"open_trade_pnl":{}}',
        encoding="utf-8",
    )
    monkeypatch.setenv("DAILY_LOSS_STATE_FILE", str(tmp_path / "daily_loss_state_EMA21_LIVE.json"))
    monkeypatch.setattr(runner, "_now_ist_naive", lambda: datetime(2026, 9, 4, 12, 0))

    engine = _engine_with_position()
    engine.risk.max_sl_per_day = 5
    engine.cfg.max_losing_trades_per_day = 2
    engine.broker = PositionBookBroker([])
    engine.state.ce.position.protective_stop_order_id = "FILLED-SL"
    broker = engine.broker
    monkeypatch.setattr(
        broker,
        "get_order_status",
        lambda order_id: {"order_status": "complete", "average_price": 119.5},
    )

    runner._clear_positions_missing_from_broker([engine], broker)

    assert engine.state.ce.position is None
    assert engine.state.sl_hits_today == 1
    assert engine.total_hard_sl_hits == 1
    assert json.loads(loss_state_file.read_text())["losing_trades"] == 2

    engine.state.ce.option_symbol = "NIFTY08SEP2623950CE"
    engine.place_pending_entry(
        "CE",
        engine.state.ce,
        datetime(2026, 9, 4, 12, 0),
        pd.Series({}),
    )

    assert engine.state.ce.pending_entry is None
    assert any("daily losing-trade cap reached (2/2)" in alert.message for alert in engine.alerts)


def test_stop_fill_without_average_price_blocks_new_entries_until_reconciled(monkeypatch, tmp_path):
    state_file = tmp_path / "daily_loss_state_EMA21_LIVE.json"
    monkeypatch.setenv("DAILY_LOSS_STATE_FILE", str(state_file))
    monkeypatch.setattr(runner, "_now_ist_naive", lambda: datetime(2026, 9, 4, 12, 0))
    engine = _engine_with_position()
    engine.cfg.max_losing_trades_per_day = 2
    engine.broker = PositionBookBroker([])
    position = engine.state.ce.position
    position.protective_stop_order_id = "FILLED-SL"
    status = {"order_status": "complete", "average_price": 0}
    monkeypatch.setattr(engine.broker, "get_order_status", lambda order_id: status)

    runner._clear_positions_missing_from_broker([engine], engine.broker)

    assert engine.state.ce.position is position
    other_engine = _engine_with_position()
    other_engine.cfg.max_losing_trades_per_day = 2
    other_engine._sync_daily_loss_count(datetime(2026, 9, 4).date())
    assert other_engine._loss_reconciliation_pending is True
    other_engine.state.ce.position = None
    other_engine.state.ce.option_symbol = "NIFTY08SEP2623950CE"
    other_engine.place_pending_entry("CE", other_engine.state.ce, datetime(2026, 9, 4, 12, 0), pd.Series({}))
    assert other_engine.state.ce.pending_entry is None
    assert any("daily loss reconciliation pending" in alert.message for alert in other_engine.alerts)

    status["average_price"] = 119.5
    runner._clear_positions_missing_from_broker([engine], engine.broker)
    assert engine.state.ce.position is None
    saved = json.loads((tmp_path / "daily_loss_state_EMA21_LIVE_20260904.json").read_text())
    assert saved["losing_trades"] == 1
    assert not saved.get("pending_reconciliation")
    other_engine._sync_daily_loss_count(datetime(2026, 9, 4).date())
    assert other_engine._loss_reconciliation_pending is False


def test_position_reconciliation_preserves_local_position_when_book_unavailable():
    engine = _engine_with_position()
    broker = PositionBookBroker([], available=False)

    runner._clear_positions_missing_from_broker([engine], broker)

    assert engine.state.ce.position is not None


def test_position_reconciliation_waits_for_leftover_stop_cancellation(monkeypatch):
    engine = _engine_with_position()
    broker = PositionBookBroker([])
    engine.broker = broker
    position = engine.state.ce.position
    position.protective_stop_order_id = "LEFTOVER-SL"
    status = {"order_status": "open"}
    monkeypatch.setattr(broker, "cancel_order", lambda order_id: False)
    monkeypatch.setattr(broker, "get_order_status", lambda order_id: status)

    runner._clear_positions_missing_from_broker([engine], broker)

    assert engine.state.ce.position is position

    status["order_status"] = "cancelled"
    runner._clear_positions_missing_from_broker([engine], broker)

    assert engine.state.ce.position is None
    assert any(alert.category == "EXIT_RECONCILED" for alert in engine.alerts)


def test_position_reconciliation_preserves_position_with_missing_quantity():
    engine = _engine_with_position()
    broker = PositionBookBroker([{"symbol": engine.state.ce.position.option_symbol}])

    runner._clear_positions_missing_from_broker([engine], broker)

    assert engine.state.ce.position is not None


def test_startup_cancels_pending_order_on_any_later_ema21_failure():
    broker = CancelTrackingBroker()
    engine = BaseStrategyEngine(
        cfg=StrategyConfig(),
        risk=RiskConfig(),
        broker=broker,
        signal_provider=EMA21SignalProvider(),
    )
    engine.state.pe.pending_entry = PendingEntry(
        signal=Signal.BUY_PE,
        created_at=datetime(2026, 9, 8, 12, 48),
        option_symbol="NIFTY15SEP2623700PE",
        quantity=130,
        option_trigger_level=128.70,
        option_stop_level=118.30,
        trigger_candle_high=128.70,
        trigger_candle_low=125.05,
        order_id="stale-order",
    )
    candles = pd.DataFrame(
        {
            "datetime": [
                datetime(2026, 9, 8, 12, 51),
                datetime(2026, 9, 8, 12, 54),
                datetime(2026, 9, 8, 12, 57),
            ],
            "close": [126.0, 122.0, 123.75],
            "ema21": [123.5, 123.0, 123.37],
        }
    )

    assert runner._cancel_stale_ema21_pending(engine, broker, "PE", candles)
    assert broker.cancelled == ["stale-order"]
    assert engine.state.pe.pending_entry is None


def test_restore_clears_confirmed_flat_uncertain_entry_state(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    alert_path = logs / "trade_alerts_NIFTY_20260908.csv"
    alert_path.write_text(
        "timestamp,strategy,category,message\n"
        "2026-09-08 12:48:00,EMA21SignalProvider,UNCERTAIN_ENTRY,"
        "Uncertain PE NIFTY15SEP2623700PE qty=130 trigger=128.70 SL=118.30\n",
        encoding="utf-8",
    )

    broker = PositionBookBroker([])
    provider = EMA21SignalProvider()
    engine = BaseStrategyEngine(
        StrategyConfig(option_index_symbol="NIFTY"),
        RiskConfig(),
        broker,
        provider,
    )
    engine.state.pe = provider.create_side_state()
    state = engine.state.pe
    state.option_symbol = "NIFTY15SEP2623700PE"
    state.order_submission_uncertain = True
    state.setup_active = True

    runner._restore_open_positions(engine, broker, datetime(2026, 9, 8).date())

    assert state.order_submission_uncertain is False
    assert state.setup_active is False


def test_restore_does_not_reclear_setup_formed_after_stale_uncertain_entry_resolved(
    tmp_path, monkeypatch
):
    """Regression: a setup that forms later in the day must not be wiped by
    every subsequent poll just because the (day-fixed) option symbol matches
    an already-resolved UNCERTAIN_ENTRY alert from earlier in the session."""
    monkeypatch.chdir(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    alert_path = logs / "trade_alerts_NIFTY_20260908.csv"
    alert_path.write_text(
        "timestamp,strategy,category,message\n"
        "2026-09-08 09:30:00,EMA21SignalProvider,UNCERTAIN_ENTRY,"
        "Uncertain CE NIFTY15SEP2623700CE qty=130 trigger=177.80 SL=159.55\n",
        encoding="utf-8",
    )

    broker = PositionBookBroker([])
    provider = EMA21SignalProvider()
    engine = BaseStrategyEngine(
        StrategyConfig(option_index_symbol="NIFTY"),
        RiskConfig(),
        broker,
        provider,
    )
    engine.state.ce = provider.create_side_state()
    state = engine.state.ce
    state.option_symbol = "NIFTY15SEP2623700CE"
    state.order_submission_uncertain = True
    state.setup_active = True

    # First poll resolves the stale uncertain entry (legitimate one-time cleanup).
    runner._restore_open_positions(engine, broker, datetime(2026, 9, 8).date())
    assert state.setup_active is False

    # A brand-new, unrelated setup forms on a later candle within the same day.
    state.setup_active = True
    state.confirmation_count = 1
    state.entry_ready = True
    state.first_red_high = 200.0

    # A later poll cycle must not wipe the new setup just because the symbol
    # matches an old, already-resolved UNCERTAIN_ENTRY alert.
    runner._restore_open_positions(engine, broker, datetime(2026, 9, 8).date())

    assert state.setup_active is True
    assert state.entry_ready is True
    assert state.first_red_high == 200.0


def test_restore_adopts_open_order_after_timeout_instead_of_cancelling(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    alert_path = logs / "trade_alerts_NIFTY_20260908.csv"
    alert_path.write_text(
        "timestamp,strategy,category,message\n"
        "2026-09-08 12:36:00,EMA21SignalProvider,UNCERTAIN_ENTRY,"
        "Uncertain CE NIFTY15SEP2623700CE qty=130 trigger=171.75 SL=156.30\n",
        encoding="utf-8",
    )

    broker = OpenOrderBroker(
        [{
            "symbol": "NIFTY15SEP2623700CE",
            "action": "BUY",
            "quantity": 130,
            "trigger_price": 171.75,
            "orderid": "broker-order-1",
        }]
    )
    provider = EMA21SignalProvider()
    engine = BaseStrategyEngine(
        StrategyConfig(option_index_symbol="NIFTY"),
        RiskConfig(),
        broker,
        provider,
    )
    engine.state.ce = provider.create_side_state()
    state = engine.state.ce
    state.option_symbol = "NIFTY15SEP2623700CE"
    state.order_submission_uncertain = True

    runner._restore_open_positions(engine, broker, datetime(2026, 9, 8).date())

    assert state.order_submission_uncertain is False
    assert state.pending_entry is not None
    assert state.pending_entry.order_id == "broker-order-1"
    assert state.pending_entry.quantity == 130
    assert broker.cancelled == []


def test_parse_option_symbol():
    root, exp, strike, opt_type = runner._parse_option_symbol("NIFTY11AUG2624600CE")
    assert root == "NIFTY"
    assert exp == "11AUG26"
    assert strike == 24600
    assert opt_type == "CE"


def test_resolve_option_pair_history_falls_back_to_nearby_strike(monkeypatch):
    expected_strike = 24550

    def fake_fetch(_broker, symbol, _exchange, _interval, _start, _end):
        if str(expected_strike) in symbol:
            return _sample_df()
        raise RuntimeError(f"missing {symbol}")

    monkeypatch.setattr(runner, "_fetch_history_df", fake_fetch)

    ce_df, pe_df, ce_sym, pe_sym, off = runner._resolve_option_pair_history(
        broker=object(),  # type: ignore[arg-type]
        ce_symbol="NIFTY11AUG2624600CE",
        pe_symbol="NIFTY11AUG2624600PE",
        exchange="NFO",
        interval="3m",
        start_date="2026-08-01",
        end_date="2026-08-07",
        strike_step=50,
        max_steps=4,
    )

    assert not ce_df.empty
    assert not pe_df.empty
    assert ce_sym == "NIFTY11AUG2624550CE"
    assert pe_sym == "NIFTY11AUG2624550PE"
    assert off == -1


def test_restore_open_position_without_alert_recreates_protection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class PositionBroker(ConsoleBroker):
        def get_position_book(self):
            return [{
                "symbol": "NIFTY01SEP2624250CE",
                "quantity": 130,
                "average_price": 93.6,
            }]

        def get_open_orders(self):
            return []

    broker = PositionBroker()
    engine = BaseStrategyEngine(
        StrategyConfig(), RiskConfig(), broker, EMA21SignalProvider()
    )
    engine.state.ce.option_symbol = "NIFTY01SEP2624250CE"
    engine.state.pe.option_symbol = "NIFTY01SEP2624250PE"

    runner._restore_open_positions(engine, broker, datetime(2026, 8, 27).date())

    position = engine.state.ce.position
    assert position is not None
    assert position.quantity == 130
    assert position.entry_price == 93.6
    assert position.option_stop_level == 73.6


def test_restore_open_position_does_not_rebind_new_stop_to_stale_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class PositionBroker(ConsoleBroker):
        def __init__(self):
            super().__init__()
            self.place_count = 0
            self.open_order_reads = 0

        def get_position_book(self):
            return [{
                "symbol": "NIFTY01SEP2624250CE",
                "quantity": 65,
                "average_price": 100.0,
            }]

        def get_open_orders(self):
            self.open_order_reads += 1
            if self.open_order_reads == 2:
                return []
            return [{
                "symbol": "NIFTY01SEP2624250CE",
                "action": "SELL",
                "quantity": 130,
                "trigger_price": 90.0,
                "orderid": "STALE-SL",
            }]

        def cancel_order(self, order_id):
            return True

        def place_stop_limit_order(self, *args, **kwargs):
            self.place_count += 1
            return "NEW-SL"

    broker = PositionBroker()
    engine = BaseStrategyEngine(StrategyConfig(), RiskConfig(), broker, EMA21SignalProvider())
    engine.state.ce.option_symbol = "NIFTY01SEP2624250CE"

    runner._restore_open_positions(engine, broker, datetime(2026, 8, 27).date())
    runner._restore_open_positions(engine, broker, datetime(2026, 8, 27).date())

    assert broker.place_count == 1
    assert engine.state.ce.position is not None
    assert engine.state.ce.position.protective_stop_order_id == "NEW-SL"


def test_restore_open_position_parses_comma_separated_entry_alert(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "trade_alerts_NIFTY_20260902.csv").write_text(
        "timestamp,strategy,category,message\n"
        "2026-09-02 14:06:00,EMA21SignalProvider,ENTRY,"
        '"Entered CE NIFTY08SEP2623850CE @ 180.65, qty=130, trigger=180.35, '
        'SL=170.30, option_risk=10.05"\n',
        encoding="utf-8",
    )

    class PositionBroker(ConsoleBroker):
        def get_position_book(self):
            return [{
                "symbol": "NIFTY08SEP2623850CE",
                "quantity": 130,
                "average_price": 120.0,
            }]

        def get_open_orders(self):
            return []

    broker = PositionBroker()
    engine = BaseStrategyEngine(
        StrategyConfig(), RiskConfig(), broker, EMA21SignalProvider()
    )
    engine.state.ce.option_symbol = "NIFTY08SEP2623850CE"
    engine.state.pe.option_symbol = "NIFTY08SEP2623850PE"

    runner._restore_open_positions(engine, broker, datetime(2026, 9, 2).date())

    position = engine.state.ce.position
    assert position is not None
    assert position.quantity == 130
    assert position.entry_price == 180.65
    assert position.option_entry_trigger == 180.35
    assert position.option_stop_level == 170.30


@pytest.mark.parametrize("broker_stop", [280.0, 293.65, 300.0])
def test_restore_preserves_trailing_and_never_replaces_existing_stop(tmp_path, monkeypatch, broker_stop):
    monkeypatch.chdir(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "trade_alerts_NIFTY_20261211.csv").write_text(
        "timestamp,strategy,category,message\n"
        '2026-12-11 11:54:13,EMA21SignalProvider,ENTRY,"Entered CE NIFTY15DEC2625650CE '
        '@ 186.95, qty=130, trigger=186.45, SL=167.05, option_risk=19.40"\n'
        "2026-12-11 12:57:01,EMA21SignalProvider,TSL,CE 7.0 RR (tick) — local TSL=293.65\n",
        encoding="utf-8",
    )

    class PositionBroker(ConsoleBroker):
        def __init__(self):
            super().__init__()
            self.actions = []

        def get_position_book(self):
            return [{"symbol": "NIFTY15DEC2625650CE", "quantity": 65, "average_price": 186.95}]

        def get_open_orders(self):
            return [{
                "symbol": "NIFTY15DEC2625650CE", "action": "SELL",
                "quantity": 65, "trigger_price": broker_stop, "orderid": "SL-1",
            }]

        def cancel_order(self, order_id):
            self.actions.append(("cancel", order_id))
            return True

        def place_stop_limit_order(self, *args, **kwargs):
            self.actions.append(("place", args, kwargs))
            return "NEW-SL"

    broker = PositionBroker()
    engine = BaseStrategyEngine(StrategyConfig(), RiskConfig(), broker, EMA21SignalProvider())
    engine.state.ce.option_symbol = "NIFTY15DEC2625650CE"

    runner._restore_open_positions(engine, broker, datetime(2026, 12, 11).date())

    position = engine.state.ce.position
    assert broker.actions == []
    assert position.protective_stop_order_id == "SL-1"
    assert position.option_stop_level == max(broker_stop, 293.65)
    assert position.trailing_sl_level == max(broker_stop, 293.65)
    assert position.breakeven_armed
    assert position.highest_rr_step == 7.0
    assert position.option_risk_points == pytest.approx(19.90)
    assert (position.protective_stop_retry_at is not None) == (broker_stop < 293.65)


def test_restore_pending_entry_waits_for_confirmed_fill_price(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class PositionBroker(ConsoleBroker):
        def get_position_book(self):
            return [{"symbol": "NIFTY01SEP2624250PE", "quantity": 65, "average_price": 40.0}]

        def get_open_orders(self):
            return []

        def get_order_status(self, order_id):
            return {"order_status": "complete", "average_price": 0}

    broker = PositionBroker()
    engine = BaseStrategyEngine(StrategyConfig(), RiskConfig(), broker, EMA21SignalProvider())
    engine.state.pe.option_symbol = "NIFTY01SEP2624250PE"
    engine.state.pe.pending_entry = PendingEntry(
        signal=Signal.BUY_PE,
        created_at=datetime(2026, 9, 1, 10, 0),
        option_symbol="NIFTY01SEP2624250PE",
        quantity=65,
        option_trigger_level=116.0,
        option_stop_level=106.0,
        trigger_candle_high=116.0,
        trigger_candle_low=110.0,
        order_id="ENTRY-1",
    )

    runner._restore_open_positions(engine, broker, datetime(2026, 9, 1).date())

    assert engine.state.pe.position is None
    assert engine.state.pe.pending_entry is not None


def test_restore_open_entry_order_after_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class EntryOrderBroker(ConsoleBroker):
        def get_position_book(self):
            return []

        def get_open_orders(self):
            return [{
                "symbol": "NIFTY01SEP2624050CE",
                "action": "BUY",
                "quantity": 130,
                "price": 78.80,
                "trigger_price": 78.30,
                "orderid": "26083140021566",
            }]

    broker = EntryOrderBroker()
    engine = BaseStrategyEngine(
        StrategyConfig(), RiskConfig(), broker, EMA21SignalProvider()
    )
    engine.state.ce.option_symbol = "NIFTY01SEP2624050CE"
    engine.state.pe.option_symbol = "NIFTY01SEP2624050PE"
    engine.state.ce.order_submission_uncertain = True

    runner._restore_open_positions(engine, broker, datetime(2026, 8, 31).date())

    pending = engine.state.ce.pending_entry
    assert pending is not None
    assert pending.order_id == "26083140021566"
    assert pending.quantity == 130
    assert pending.option_trigger_level == 78.30
    assert engine.state.ce.order_submission_uncertain is False


def test_restore_uncertain_entry_preserves_original_ema21_stop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class UncertainEntryBroker(ConsoleBroker):
        def __init__(self):
            super().__init__()
            self.cancelled = []

        def get_position_book(self):
            return [{
                "symbol": "NIFTY08SEP2624050PE",
                "quantity": 130,
                "average_price": 85.0,
            }]

        def get_open_orders(self):
            return [{
                "symbol": "NIFTY08SEP2624050PE",
                "action": "SELL",
                "quantity": 130,
                "price": 64.0,
                "trigger_price": 65.0,
                "orderid": "BAD-SL",
            }]

        def cancel_order(self, order_id):
            self.cancelled.append(order_id)
            return True

    broker = UncertainEntryBroker()
    engine = BaseStrategyEngine(
        StrategyConfig(), RiskConfig(), broker, EMA21SignalProvider()
    )
    side_state = engine.state.pe
    side_state.option_symbol = "NIFTY08SEP2624050PE"
    side_state.order_submission_uncertain = True
    side_state.first_red_high = 84.80  # type: ignore[attr-defined]
    side_state.setup_candle_low = 77.75  # type: ignore[attr-defined]

    runner._restore_open_positions(engine, broker, datetime(2026, 9, 1).date())

    assert side_state.position is not None
    assert side_state.position.entry_price == 85.0
    assert side_state.position.option_entry_trigger == 84.80
    assert side_state.position.option_stop_level == 77.75
    assert broker.cancelled == []
    assert side_state.position.protective_stop_order_id == "BAD-SL"
    assert side_state.position.protective_stop_retry_at is not None


@pytest.mark.parametrize("multi", [False, True])
def test_live_tick_poll_checks_active_prices_before_entry_reconciliation(monkeypatch, multi):
    events = []
    position = SimpleNamespace(option_symbol="NIFTY01SEP2624250PE")
    states = {
        "CE": SimpleNamespace(position=None, pending_entry=None),
        "PE": SimpleNamespace(position=position, pending_entry=None),
    }
    engine = SimpleNamespace(
        _side_state=lambda side: states[side],
        process_tick=lambda *args: events.append("risk_tick"),
    )
    runner_type = runner.MultiEngineLiveFeedRunner if multi else runner.LiveFeedRunner
    live_runner = runner_type.__new__(runner_type)
    if multi:
        live_runner.engines = [("ema21", engine)]
        live_runner.cfg = StrategyConfig()
    else:
        live_runner.engine = engine
    live_runner.broker = ConsoleBroker(ltp_fallback=116.5)
    monkeypatch.setattr(runner, "_persist_tick_monitoring", lambda *args: None)
    monkeypatch.setattr(runner, "_now_ist_naive", lambda: datetime(2026, 9, 1, 13, 28))
    monkeypatch.setattr(
        runner, "_reconcile_pending_entry_fills",
        lambda *args: events.append("entry_reconciliation"),
    )
    monkeypatch.setattr(
        runner, "_clear_positions_missing_from_broker",
        lambda *args: events.append("position_reconciliation"),
    )

    live_runner._poll_active_ticks()

    assert events.index("risk_tick") < events.index("entry_reconciliation")
    assert events.index("risk_tick") < events.index("position_reconciliation")


@pytest.mark.parametrize("runner_type", [runner.LiveFeedRunner, runner.MultiEngineLiveFeedRunner])
def test_tick_poll_wait_subtracts_broker_request_time(monkeypatch, runner_type):
    clock = [0.0]
    waits = []
    live_runner = runner_type.__new__(runner_type)

    def poll():
        clock[0] += 0.4

    def wait(seconds):
        waits.append(seconds)
        return True

    live_runner._poll_active_ticks = poll
    live_runner._stop = SimpleNamespace(is_set=lambda: False, wait=wait)
    monkeypatch.setattr(runner, "monotonic", lambda: clock[0])

    assert live_runner._wait_with_countdown(180) is True
    assert waits == [pytest.approx(0.6)]


def test_live_tick_poll_includes_pending_entry_symbol(monkeypatch):
    monkeypatch.setattr(runner, "_now_ist_naive", lambda: datetime(2026, 9, 1, 11, 0))
    class QuoteBroker(ConsoleBroker):
        def __init__(self):
            super().__init__(ltp_fallback=116.5)
            self.quoted = []

        def get_ltp(self, symbol):
            self.quoted.append(symbol)
            return super().get_ltp(symbol)

    side_state = SimpleNamespace(
        position=None,
        pending_entry=SimpleNamespace(option_symbol="NIFTY01SEP2624250PE"),
    )
    engine = SimpleNamespace(
        _side_state=lambda side: side_state,
        process_tick=lambda *args: (_ for _ in ()).throw(AssertionError("pending order cannot process risk ticks")),
    )
    live_runner = runner.LiveFeedRunner.__new__(runner.LiveFeedRunner)
    live_runner.engine = engine
    live_runner.broker = QuoteBroker()

    live_runner._poll_active_ticks()

    assert live_runner.broker.quoted == ["NIFTY01SEP2624250PE"]


@pytest.mark.parametrize("multi", [False, True])
def test_active_ema21_position_exits_from_live_candle_before_history(monkeypatch, multi):
    cfg = StrategyConfig()
    engine = BaseStrategyEngine(
        cfg, RiskConfig(), ConsoleBroker(ltp_fallback=90.0), EMA21SignalProvider()
    )
    symbol = "NIFTY01SEP2624250CE"
    engine.state.trading_day = datetime(2026, 9, 1).date()
    engine.state.atm_locked = True
    side_state = engine.signal_provider.create_side_state()
    engine.state.ce = side_state
    side_state.option_symbol = symbol
    side_state.last_ema21 = 100.0
    side_state.position = Position(
        option_symbol=symbol,
        option_type="CE",
        quantity=130,
        initial_quantity=130,
        entry_price=100.0,
        entry_time=datetime(2026, 9, 1, 12, 0),
        option_stop_level=70.0,
        option_entry_trigger=100.0,
        option_risk_points=30.0,
    )

    runner_type = runner.MultiEngineLiveFeedRunner if multi else runner.LiveFeedRunner
    live_runner = runner_type.__new__(runner_type)
    live_runner.cfg = cfg
    live_runner._init_live_position_candles()
    live_runner._last_bar_time = {
        "CE": datetime(2026, 9, 1, 12, 27),
        "PE": None,
    }
    live_runner._checkpoint_day = datetime(2026, 9, 1).date()
    live_runner._startup_baselined = {"CE"}
    if multi:
        live_runner.engines = [("ema21", engine)]
        live_runner._checkpoint_strategy = "ema21"
    else:
        live_runner.engine = engine

    monkeypatch.setattr(runner, "_persist_candle_monitoring", lambda *args: None)
    monkeypatch.setattr(runner, "_persist_setup_status_monitoring", lambda *args: None)
    monkeypatch.setattr(runner, "_save_runner_checkpoint", lambda *args: None)
    process_calls = 0
    original_process = engine.process_option_candle

    def counted_process(*args, **kwargs):
        nonlocal process_calls
        process_calls += 1
        return original_process(*args, **kwargs)

    engine.process_option_candle = counted_process
    live_runner._observe_position_tick(
        engine, "CE", symbol, 99.0, datetime(2026, 9, 1, 12, 30, 1)
    )
    live_runner._observe_position_tick(
        engine, "CE", symbol, 90.0, datetime(2026, 9, 1, 12, 32, 59)
    )
    live_runner._finalize_live_position_candles(datetime(2026, 9, 1, 12, 33, 5))

    assert side_state.position is None
    assert process_calls == 1
    assert any(
        alert.category == "EXIT" and "EMA-21 close exit" in alert.message
        for alert in engine.alerts
    )

    history_row = pd.DataFrame(
        [{
            "datetime": datetime(2026, 9, 1, 12, 30),
            "open": 99.0,
            "high": 99.0,
            "low": 90.0,
            "close": 90.0,
            "volume": 0.0,
            "ema21": 99.09,
        }]
    )
    live_runner._process_new_bars_for_side("CE", history_row)
    assert process_calls == 1


def test_live_tick_poll_processes_setup_ticks_without_position_monitoring(monkeypatch):
    monkeypatch.setattr(runner, "_now_ist_naive", lambda: datetime(2026, 9, 1, 11, 0))
    side_state = SimpleNamespace(
        position=None,
        pending_entry=None,
        setup_active=True,
        option_symbol="NIFTY01SEP2624250PE",
    )
    setup_ticks = []
    persisted_ticks = []
    engine = SimpleNamespace(
        _side_state=lambda side: side_state,
        process_setup_tick=lambda *args: setup_ticks.append(args),
    )
    live_runner = runner.LiveFeedRunner.__new__(runner.LiveFeedRunner)
    live_runner.engine = engine
    live_runner.broker = ConsoleBroker(ltp_fallback=116.5)
    monkeypatch.setattr(runner, "_persist_tick_monitoring", lambda *args: persisted_ticks.append(args))

    live_runner._poll_active_ticks()

    assert len(setup_ticks) == 2
    assert {args[0] for args in setup_ticks} == {"CE", "PE"}
    assert all(args[1] == 116.5 for args in setup_ticks)
    assert persisted_ticks == []


def test_live_setup_status_uses_candle_start_time(monkeypatch):
    from datetime import datetime

    captured = []
    engine = SimpleNamespace(
        cfg=SimpleNamespace(timeframe_minutes=3),
        signal_provider=SimpleNamespace(format_setup_status=lambda _state: "CONFIRMING candles=1/3 waiting-red"),
    )
    side_state = SimpleNamespace(option_symbol="NIFTY01SEP2624250PE")

    monkeypatch.setattr(
        runner,
        "_persist_setup_status_monitoring",
        lambda _engine, _side, _state, candle: captured.append(candle["datetime"]),
    )

    runner._persist_live_setup_status_monitoring(
        engine,
        "PE",
        side_state,
        datetime(2026, 9, 23, 13, 32, 3, 123456),
    )

    assert captured == [datetime(2026, 9, 23, 13, 30)]


def test_setup_status_monitoring_uses_the_signal_provider_strategy(monkeypatch, tmp_path):
    import csv
    from datetime import datetime

    monkeypatch.chdir(tmp_path)
    engine = SimpleNamespace(
        signal_provider=SimpleNamespace(
            strategy_key="hd",
            format_setup_status=lambda _state: "Waiting for RSI < 20",
        )
    )
    side_state = SimpleNamespace(option_symbol="NIFTY19OCT2623200PE")
    candle = pd.Series({"datetime": datetime(2026, 10, 16, 10, 15)})

    runner._persist_setup_status_monitoring(engine, "PE", side_state, candle)

    with open("logs/monitoring_20261016.csv", newline="", encoding="utf-8") as handle:
        row = next(csv.DictReader(handle))
    assert row["message"].startswith("PE HD setup | NIFTY19OCT2623200PE |")


def test_restore_hd_atm_lock_accepts_a_single_selected_side(monkeypatch, tmp_path):
    import json
    from datetime import date, time

    monkeypatch.chdir(tmp_path)
    lock_path = runner._atm_lock_path(date(2026, 10, 16), "NIFTY", "hd")
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(
        json.dumps({
            "trading_day": "2026-10-16",
            "spot_price": 23128.2,
            "ce_symbol": None,
            "pe_symbol": "NIFTY19OCT2623200PE",
        }),
        encoding="utf-8",
    )
    state = SimpleNamespace(
        ce_symbol=None,
        pe_symbol=None,
        ce=SimpleNamespace(option_symbol=None),
        pe=SimpleNamespace(option_symbol=None),
        atm_locked=False,
    )
    restored_alerts = []
    engine = SimpleNamespace(
        state=state,
        cfg=SimpleNamespace(option_index_symbol="NIFTY", atm_lock_time=time(9, 20)),
        _is_hd_strategy=lambda: True,
        on_day_transition_if_needed=lambda _timestamp: None,
        _record_alert=lambda *args: restored_alerts.append(args),
    )

    assert runner._restore_atm_lock(engine, date(2026, 10, 16)) is True
    assert state.atm_locked is True
    assert state.ce_symbol is None
    assert state.pe_symbol == "NIFTY19OCT2623200PE"
    assert state.ce.option_symbol is None
    assert state.pe.option_symbol == "NIFTY19OCT2623200PE"
    assert restored_alerts[0][1:] == (
        "ATM_LOCK",
        "Restored ATM lock for 2026-10-16: CE=- PE=NIFTY19OCT2623200PE",
    )


def test_live_tick_poll_keeps_pending_entry_ticks_out_of_active_monitoring(monkeypatch):
    monkeypatch.setattr(runner, "_now_ist_naive", lambda: datetime(2026, 9, 1, 11, 0))
    side_state = SimpleNamespace(
        position=None,
        pending_entry=SimpleNamespace(option_symbol="NIFTY01SEP2624250PE"),
    )
    persisted_ticks = []
    engine = SimpleNamespace(
        _side_state=lambda side: side_state,
        process_tick=lambda *args: (_ for _ in ()).throw(
            AssertionError("pending order cannot process risk ticks")
        ),
    )
    live_runner = runner.LiveFeedRunner.__new__(runner.LiveFeedRunner)
    live_runner.engine = engine
    live_runner.broker = ConsoleBroker(ltp_fallback=116.5)
    monkeypatch.setattr(runner, "_persist_tick_monitoring", lambda *args: persisted_ticks.append(args))

    live_runner._poll_active_ticks()

    assert persisted_ticks == []


@pytest.mark.parametrize("multi", [False, True])
def test_live_tick_poll_activates_monitoring_after_entry_fill(monkeypatch, tmp_path, multi):
    monkeypatch.chdir(tmp_path)

    class FilledEntryBroker(ConsoleBroker):
        requires_position_reconciliation = True

        def get_order_status(self, order_id):
            return {"order_status": "complete", "orderid": order_id, "average_price": 116.25}

        def get_position_book(self):
            return [{
                "symbol": "NIFTY01SEP2624250PE",
                "quantity": 130,
                "average_price": 40.0,
            }]

        def get_open_orders(self):
            return []

        def get_ltp(self, symbol):
            return 116.5

    broker = FilledEntryBroker()
    engine = BaseStrategyEngine(
        StrategyConfig(), RiskConfig(), broker, EMA21SignalProvider()
    )
    engine.state.pe.option_symbol = "NIFTY01SEP2624250PE"
    engine.state.pe.pending_entry = PendingEntry(
        signal=Signal.BUY_PE,
        created_at=datetime(2026, 9, 1, 10, 0),
        option_symbol="NIFTY01SEP2624250PE",
        quantity=130,
        option_trigger_level=116.0,
        option_stop_level=106.0,
        trigger_candle_high=116.0,
        trigger_candle_low=110.0,
        order_id="ENTRY-1",
    )
    runner_type = runner.MultiEngineLiveFeedRunner if multi else runner.LiveFeedRunner
    live_runner = runner_type.__new__(runner_type)
    if multi:
        live_runner.engines = [("ema21", engine)]
        live_runner.cfg = engine.cfg
    else:
        live_runner.engine = engine
    live_runner.broker = broker
    monkeypatch.setattr(runner, "_now_ist_naive", lambda: datetime(2026, 9, 1, 13, 28))

    live_runner._poll_active_ticks()

    assert engine.state.pe.position is not None
    assert engine.state.pe.position.entry_price == 116.25
    assert engine.state.pe.position.current_price == 116.5
    assert engine.state.pe.pending_entry is None
    assert any("tick monitoring activated" in alert.message for alert in engine.alerts)

ENTRY_SYMBOL = "NIFTY01SEP2624250PE"


class PartialEntryBroker(PositionBookBroker):
    def __init__(self, filled=65):
        super().__init__([{"symbol": ENTRY_SYMBOL, "quantity": filled}])
        self.filled = filled
        self.cancelled = []
        self.stops = []

    def get_order_status(self, order_id):
        state = "cancelled" if self.cancelled else "open"
        return {
            "order_status": state,
            "filled_quantity": self.filled,
            "average_price": 131.0,
        }

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return True

    def get_open_orders(self):
        return []

    def place_stop_limit_order(self, symbol, side, quantity, trigger_price, limit_price):
        self.stops.append((symbol, side, quantity, trigger_price))
        return "SL-1"


def _pending_entry_engine(broker, quantity=130):
    provider = EMA21SignalProvider()
    engine = BaseStrategyEngine(StrategyConfig(), RiskConfig(), broker, provider)
    engine.state.pe = provider.create_side_state()
    engine.state.pe.option_symbol = ENTRY_SYMBOL
    engine.state.pe.pending_entry = PendingEntry(
        signal=Signal.BUY_PE,
        created_at=datetime(2026, 9, 1, 10, 0),
        option_symbol=ENTRY_SYMBOL,
        quantity=quantity,
        option_trigger_level=130.0,
        option_stop_level=120.0,
        trigger_candle_high=130.0,
        trigger_candle_low=120.0,
        order_id="ENTRY-1",
    )
    return engine


def test_partial_entry_fill_cancels_remainder_and_protects_filled_units(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "_now_ist_naive", lambda: datetime(2026, 9, 1, 10, 3))
    broker = PartialEntryBroker()
    engine = _pending_entry_engine(broker)

    runner._reconcile_pending_entry_fills([engine], broker, date(2026, 9, 1))

    position = engine.state.pe.position
    assert broker.cancelled == ["ENTRY-1"]
    assert position is not None and position.quantity == 65
    assert engine.state.pe.pending_entry is None
    assert [stop[:3] for stop in broker.stops] == [(ENTRY_SYMBOL, "SELL", 65)]


def test_cancel_request_does_not_clear_entry_that_filled_meanwhile():
    class RaceBroker(PartialEntryBroker):
        def get_order_status(self, order_id):
            return {"order_status": "cancelled", "filled_quantity": 65}

    engine = _pending_entry_engine(RaceBroker())
    pending = engine.state.pe.pending_entry

    assert engine._cancel_pending_entry_order("PE", pending, datetime(2026, 9, 1, 10, 3)) is False
    assert any("filled unit" in alert.message for alert in engine.alerts)


def test_cancel_request_requires_broker_confirmation():
    class SlowCancelBroker(PartialEntryBroker):
        def get_order_status(self, order_id):
            return {"order_status": "open", "filled_quantity": 0}

    engine = _pending_entry_engine(SlowCancelBroker(filled=0))
    pending = engine.state.pe.pending_entry

    assert engine._cancel_pending_entry_order("PE", pending, datetime(2026, 9, 1, 10, 3)) is False

    class ConfirmedBroker(PartialEntryBroker):
        def get_order_status(self, order_id):
            return {"order_status": "cancelled", "filled_quantity": 0}

    engine = _pending_entry_engine(ConfirmedBroker(filled=0))
    assert engine._cancel_pending_entry_order(
        "PE", engine.state.pe.pending_entry, datetime(2026, 9, 1, 10, 3),
    ) is True


def test_risk_breach_exit_is_tracked_until_the_sell_fills(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    class BreachBroker(PositionBookBroker):
        def __init__(self):
            super().__init__([{"symbol": ENTRY_SYMBOL, "quantity": 130}])
            self.exit_state = "open"

        def get_order_status(self, order_id):
            if order_id == "ENTRY-1":
                return {"order_status": "complete", "average_price": 155.0}
            return {"order_status": self.exit_state, "average_price": 154.0}

        def get_open_orders(self):
            return []

        def place_market_order(self, symbol, side, quantity):
            return "EXIT-1"

    broker = BreachBroker()
    engine = _pending_entry_engine(broker)
    state = engine.state.pe
    ts = datetime(2026, 9, 1, 10, 3)
    row = pd.Series({"datetime": ts, "high": 132.0, "low": 128.0, "close": 131.0, "ema21": 120.0})

    engine.try_fill_pending_entry("PE", state, ts, row)

    assert state.pending_entry is None
    assert state.position is not None and state.position.pending_exit is not None
    assert state.position.pending_exit.order_id == "EXIT-1"

    broker.positions = []
    broker.exit_state = "complete"
    engine._reconcile_exit_order(state, ts)

    assert state.position is None
    assert any(alert.category == "EXIT" for alert in engine.alerts)


def test_reduced_broker_position_resizes_protective_stop():
    class ReducedBroker(PositionBookBroker):
        def __init__(self):
            super().__init__([{"symbol": "NIFTY08SEP2623950CE", "quantity": 65}])
            self.modified = []

        def get_order_status(self, order_id):
            return {"order_status": "open"}

        def modify_stop_limit_order(self, order_id, symbol, side, quantity, trigger_price, limit_price):
            self.modified.append((order_id, quantity))
            return True

    engine = _engine_with_position()
    engine.broker = broker = ReducedBroker()
    position = engine.state.ce.position
    position.protective_stop_order_id = "SL-OLD"

    runner._clear_positions_missing_from_broker([engine], broker)

    assert position.quantity == 65
    assert broker.modified == [("SL-OLD", 65)]


def test_dry_run_broker_cancel_is_not_blocked_by_missing_order_book_status():
    class DryRunBroker(PartialEntryBroker):
        dry_run = True

        def get_order_status(self, order_id):
            return {}

    engine = _pending_entry_engine(DryRunBroker(filled=0))

    assert engine._cancel_pending_entry_order(
        "PE", engine.state.pe.pending_entry, datetime(2026, 9, 1, 10, 3),
    ) is True
