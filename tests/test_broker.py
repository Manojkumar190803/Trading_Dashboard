"""Tests for core.broker implementations."""

import json
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from core.angel_client import AngelAPIError
from core.angel_instruments import Instrument, InstrumentMaster
from core.broker import (
    AngelOneBroker,
    BrokerInterface,
    ConsoleBroker,
    HistoricalReplayBroker,
    TestTradingBroker,
)
from core.engine import BaseStrategyEngine
from core.models import OrderSide, Position, RiskConfig, StrategyConfig
from core.option_contracts import select_option_contract
from strategies.ema21 import EMA21SignalProvider

SL_ORDER = {
    "orderid": "SL-1",
    "variety": "STOPLOSS",
    "tradingsymbol": "NIFTY15DEC2625950PE",
    "transactiontype": "SELL",
    "status": "trigger pending",
    "orderstatus": "open",
    "quantity": "65",
    "triggerprice": "132.85",
    "price": "131.85",
    "ordertype": "STOPLOSS_LIMIT",
    "producttype": "INTRADAY",
    "exchange": "NFO",
}


def _option(symbol, token, expiry, strike, root="NIFTY", exchange="NFO", lot=65):
    return Instrument(token, symbol, root, exchange, "OPTIDX", expiry, strike, lot)


def _master():
    instruments = [
        Instrument("99926000", "Nifty 50", "NIFTY", "NSE", "AMXIDX", None, None, 1),
        Instrument("99919000", "SENSEX", "SENSEX", "BSE", "AMXIDX", None, None, 1),
    ]
    for day, code in ((date(2026, 12, 15), "15DEC26"), (date(2026, 12, 22), "22DEC26"), (date(2026, 12, 29), "29DEC26")):
        for strike in (25900, 25950, 26000):
            for side in ("CE", "PE"):
                instruments.append(
                    _option(f"NIFTY{code}{strike}{side}", f"{day.day}{strike}{side}", day, float(strike))
                )
    instruments.append(_option("BANKNIFTY29DEC2655000CE", "B1", date(2026, 12, 29), 55000.0, "BANKNIFTY", lot=30))
    instruments.append(_option("BANKNIFTY29DEC2655100CE", "B2", date(2026, 12, 29), 55100.0, "BANKNIFTY", lot=30))
    return InstrumentMaster(instruments)


class FakeClient:
    def __init__(self):
        self.ltp_data = {"ltp": 123.45}
        self.candle_rows = [["2026-08-08T09:20:00+05:30", 1, 2, 0.5, 1.5, 100]]
        self.orders = []
        self.positions_data = []
        self.placed = []
        self.modified = []
        self.cancelled = []
        self.place_result = {"orderid": "OID-1"}
        self.ltp_calls = []
        self.candle_calls = []

    def ltp(self, exchange, trading_symbol, token):
        self.ltp_calls.append((exchange, trading_symbol, token))
        if isinstance(self.ltp_data, Exception):
            raise self.ltp_data
        return self.ltp_data

    def candles(self, exchange, token, interval, from_date, to_date):
        self.candle_calls.append((exchange, token, interval, from_date, to_date))
        if isinstance(self.candle_rows, Exception):
            raise self.candle_rows
        return self.candle_rows

    def place_order(self, params):
        self.placed.append(params)
        return self.place_result

    def modify_order(self, params):
        self.modified.append(params)
        return {"orderid": params["orderid"]}

    def cancel_order(self, order_id, variety):
        self.cancelled.append((order_id, variety))
        if variety == "NORMAL" and getattr(self, "reject_normal", False):
            raise AngelAPIError("order not found")
        return {"orderid": order_id}

    def order_book(self):
        if isinstance(self.orders, Exception):
            raise self.orders
        return self.orders

    def positions(self):
        if isinstance(self.positions_data, Exception):
            raise self.positions_data
        return self.positions_data


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def broker(client):
    return AngelOneBroker(client=client, instruments=_master(), dry_run=False)


def test_broker_interface_raises_not_implemented():
    broker = BrokerInterface()
    with pytest.raises(NotImplementedError):
        broker.get_ltp("ABC")
    with pytest.raises(NotImplementedError):
        broker.place_stop_limit_order("ABC", OrderSide.BUY, 1, 100.0, 100.5)
    with pytest.raises(NotImplementedError):
        broker.place_market_order("ABC", OrderSide.SELL, 1)


def test_console_broker_basic_paths(capsys):
    broker = ConsoleBroker(ltp_fallback=222.5)
    assert broker.get_ltp("SYM") == 222.5
    assert broker.place_stop_limit_order("SYM", OrderSide.BUY, 10, 100.0, 100.5) == "SL-L-SYM-OrderSide.BUY-10"
    assert broker.place_market_order("SYM", OrderSide.SELL, 5) == "MKT-SYM-OrderSide.SELL-5"
    out = capsys.readouterr().out
    assert "get_ltp" in out
    assert "place_stop_limit_order" in out
    assert "place_market_order" in out


def test_dry_run_orders_never_reach_the_broker(client):
    broker = AngelOneBroker(client=client, instruments=_master(), dry_run=True)
    assert broker.place_stop_limit_order("NIFTY15DEC2625950CE", OrderSide.BUY, 2, 10.0, 10.5).startswith("DRY-SL-L-")
    assert broker.place_market_order("NIFTY15DEC2625950CE", OrderSide.SELL, 2).startswith("DRY-MKT-")
    assert broker.cancel_order("X") is True
    assert broker.modify_stop_limit_order("X", "NIFTY15DEC2625950CE", OrderSide.BUY, 2, 10.0, 10.5) is True
    assert client.placed == [] and client.cancelled == [] and client.modified == []


def test_live_stop_limit_and_market_orders_use_angel_one_parameters(broker, client):
    order_id = broker.place_stop_limit_order("NIFTY15DEC2625950CE", OrderSide.BUY, 65, 120.0, 124.126)

    assert order_id == "OID-1"
    assert client.placed[0] == {
        "variety": "STOPLOSS",
        "tradingsymbol": "NIFTY15DEC2625950CE",
        "symboltoken": "1525950CE",
        "transactiontype": "BUY",
        "exchange": "NFO",
        "ordertype": "STOPLOSS_LIMIT",
        "producttype": "INTRADAY",
        "duration": "DAY",
        "price": "124.13",
        "triggerprice": "120.00",
        "squareoff": "0",
        "stoploss": "0",
        "quantity": "65",
    }

    broker.place_market_order("NIFTY15DEC2625950CE", OrderSide.SELL, 65)
    assert client.placed[1]["variety"] == "NORMAL"
    assert client.placed[1]["ordertype"] == "MARKET"
    assert client.placed[1]["price"] == "0.00"


def test_order_without_id_or_with_api_error_is_reported(broker, client):
    client.place_result = {}
    with pytest.raises(RuntimeError, match="Order rejected"):
        broker.place_market_order("NIFTY15DEC2625950CE", OrderSide.SELL, 1)

    def reject(params):
        raise AngelAPIError("RMS: insufficient funds", "AB1007")

    client.place_order = reject
    with pytest.raises(AngelAPIError, match="insufficient funds"):
        broker.place_stop_limit_order("NIFTY15DEC2625950CE", OrderSide.BUY, 1, 1.0, 1.5)


def test_unknown_symbol_cannot_be_ordered(broker, client):
    with pytest.raises(LookupError, match="instrument master"):
        broker.place_market_order("NIFTY15DEC2699999CE", OrderSide.SELL, 1)
    assert client.placed == []


def test_modify_does_not_confirm_unchanged_broker_order(broker, client):
    client.orders = [SL_ORDER]
    assert not broker.modify_stop_limit_order(
        "SL-1", "NIFTY15DEC2625950PE", OrderSide.SELL, 65, 161.80, 160.80
    )


def test_modify_confirms_matching_broker_order(broker, client):
    client.orders = [{**SL_ORDER, "triggerprice": "161.80", "price": "160.80"}]
    client.modify_order = lambda params: client.modified.append(params) or {"orderid": "SL-1"}

    assert broker.modify_stop_limit_order(
        "SL-1", "NIFTY15DEC2625950PE", OrderSide.SELL, 65, 161.80, 160.80
    )
    assert client.modified[0]["variety"] == "STOPLOSS"
    assert client.modified[0]["ordertype"] == "STOPLOSS_LIMIT"
    assert client.modified[0]["orderid"] == "SL-1"
    assert client.modified[0]["triggerprice"] == "161.80"


def test_modify_does_not_confirm_unavailable_orderbook(broker, client):
    client.orders = AngelAPIError("down")

    assert not broker.modify_stop_limit_order(
        "SL-1", "NIFTY15DEC2625950PE", OrderSide.SELL, 65, 161.80, 160.80
    )
    assert client.modified == []


def test_modify_does_not_confirm_mismatched_quantity(broker, client):
    client.orders = [{**SL_ORDER, "triggerprice": "161.80", "price": "160.80", "quantity": "130"}]

    assert not broker.modify_stop_limit_order(
        "SL-1", "NIFTY15DEC2625950PE", OrderSide.SELL, 65, 161.80, 160.80
    )


def test_modify_does_not_lower_manually_raised_sell_stop(broker, client):
    client.orders = [{**SL_ORDER, "triggerprice": "230", "price": "229"}]

    broker.modify_stop_limit_order("SL-1", "NIFTY15DEC2625950PE", OrderSide.SELL, 65, 228.10, 227.10)

    assert client.modified == []


def test_tick_retries_failed_broker_trailing_until_confirmed(broker, client, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client.orders = [dict(SL_ORDER)]
    attempts = []

    def modify(params):
        attempts.append(params)
        if len(attempts) <= 2:
            raise AngelAPIError("not a registered IP")
        client.orders[0].update({
            "triggerprice": params["triggerprice"],
            "price": params["price"],
            "quantity": params["quantity"],
        })
        return {"orderid": "SL-1"}

    client.modify_order = modify
    engine = BaseStrategyEngine(
        StrategyConfig(option_lot_size=65, stop_buffer_points=1.0, partial_booking_enabled=False),
        RiskConfig(), broker, EMA21SignalProvider(),
    )
    engine.state.pe.position = Position(
        option_symbol="NIFTY15DEC2625950PE", option_type="PE",
        quantity=65, initial_quantity=65, entry_price=140.0,
        entry_time=datetime(2026, 12, 11, 10), option_stop_level=130.0,
        option_entry_trigger=140.0, option_risk_points=10.0,
        protective_stop_order_id="SL-1",
    )
    now = datetime(2026, 12, 11, 10, 5)

    engine.process_tick("PE", 155.0, now)
    assert engine.state.pe.position.option_stop_level == 145.0
    assert client.orders[0]["triggerprice"] == "132.85"
    assert any("update unconfirmed" in alert.message for alert in engine.alerts)
    engine.process_tick("PE", 155.0, now + timedelta(seconds=15))

    assert client.orders[0]["triggerprice"] == "145.00"
    assert client.orders[0]["price"] == "144.00"
    assert engine.state.pe.position.protective_stop_retry_at is None


def test_cancel_uses_the_known_variety_or_tries_both(broker, client):
    client.orders = [SL_ORDER]
    assert broker.cancel_order("SL-1") is True
    assert client.cancelled == [("SL-1", "STOPLOSS")]

    client.cancelled.clear()
    client.orders = []
    client.reject_normal = False
    assert broker.cancel_order("UNKNOWN") is True
    assert client.cancelled == [("UNKNOWN", "STOPLOSS")]

    def always_reject(order_id, variety):
        client.cancelled.append((order_id, variety))
        raise AngelAPIError("order not found")

    client.cancelled.clear()
    client.cancel_order = always_reject
    assert broker.cancel_order("UNKNOWN") is False
    assert client.cancelled == [("UNKNOWN", "STOPLOSS"), ("UNKNOWN", "NORMAL")]


def test_order_status_open_orders_and_positions_use_dashboard_field_names(broker, client):
    client.orders = [
        SL_ORDER,
        {**SL_ORDER, "orderid": "DONE-1", "status": "complete", "orderstatus": "complete", "averageprice": "150.5"},
    ]
    client.positions_data = [{
        "tradingsymbol": "NIFTY15DEC2625950PE", "exchange": "NFO", "producttype": "INTRADAY",
        "netqty": "65", "avgnetprice": "150", "ltp": "160", "pnl": "650", "symboltoken": "t",
    }]

    status = broker.get_order_status("DONE-1")
    assert status["order_status"] == "complete" and status["average_price"] == 150.5
    assert broker.get_order_status("MISSING") == {}
    assert [order["orderid"] for order in broker.get_open_orders()] == ["SL-1"]

    book = broker.get_position_book()
    assert broker.position_book_available is True
    assert book[0]["quantity"] == 65 and book[0]["average_price"] == 150.0 and book[0]["pnl"] == 650.0

    client.orders = AngelAPIError("down")
    client.positions_data = AngelAPIError("down")
    assert broker.get_open_orders() is None
    assert broker.get_order_status("DONE-1") == {}
    assert broker.get_position_book() == []
    assert broker.position_book_available is False


def test_get_ltp_resolves_symbols_and_handles_failures(broker, client):
    assert broker.get_ltp("NIFTY15DEC2625950CE") == 123.45
    assert client.ltp_calls[-1] == ("NFO", "NIFTY15DEC2625950CE", "1525950CE")

    client.ltp_data = {"ltp": 99.991}
    assert broker.get_ltp("NIFTY") == 99.99
    assert client.ltp_calls[-1] == ("NSE", "Nifty 50", "99926000")
    assert broker.get_ltp("SENSEX") == 99.99
    assert client.ltp_calls[-1] == ("BSE", "SENSEX", "99919000")

    client.ltp_data = {}
    assert broker.get_ltp("NIFTY") == 0.0
    client.ltp_data = RuntimeError("oops")
    assert broker.get_ltp("NIFTY") == 0.0
    assert broker.get_ltp("NIFTY15DEC2699999CE") == 0.0


def test_quote_rate_limit_backs_off_across_symbols(broker, client, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("core.broker.time_module.monotonic", lambda: clock[0])
    client.ltp_data = AngelAPIError("Access denied because of exceeding access rate")

    assert broker.get_ltp("NIFTY15DEC2625950CE") == 0.0
    assert broker.get_ltp("NIFTY15DEC2626000CE") == 0.0
    assert len(client.ltp_calls) == 1

    clock[0] += 5.0
    client.ltp_data = {"ltp": 123.45}
    assert broker.get_ltp("NIFTY15DEC2626000CE") == 123.45


def test_history_maps_interval_and_dates_and_returns_candles(broker, client):
    df = broker.fetch_history("NIFTY", "NSE_INDEX", "3m", "2026-08-01", "2026-08-08")

    assert client.candle_calls == [("NSE", "99926000", "THREE_MINUTE", "2026-08-01 09:00", "2026-08-08 15:30")]
    assert list(df.columns) == ["datetime", "open", "high", "low", "close", "volume"]
    assert len(df) == 1 and df["close"].iloc[0] == 1.5

    broker.fetch_history("NIFTY15DEC2625950CE", "NFO", "1m", "2026-08-10 09:15", "2026-08-10 10:00")
    assert client.candle_calls[-1][1:] == ("1525950CE", "ONE_MINUTE", "2026-08-10 09:15", "2026-08-10 10:00")


def test_history_rejects_empty_and_unsupported_requests(broker, client):
    client.candle_rows = []
    with pytest.raises(RuntimeError, match="No history data"):
        broker.fetch_history("NIFTY", "NSE_INDEX", "3m", "2026-08-01", "2026-08-08")
    with pytest.raises(RuntimeError, match="Unsupported history interval"):
        broker.fetch_history("NIFTY", "NSE_INDEX", "7m", "2026-08-01", "2026-08-08")


def test_history_retries_a_failed_request_once(broker, client, monkeypatch, tmp_path):
    rows = client.candle_rows
    attempts = []

    def flaky(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise AngelAPIError("Angel One request failed: timed out")
        return rows

    client.candles = flaky
    monkeypatch.setattr("core.broker.time_module.sleep", lambda _delay: None)
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))

    assert not broker.fetch_history("NIFTY", "NSE_INDEX", "3m", "2026-08-01", "2026-08-08").empty
    assert len(attempts) == 2


def test_history_gate_spaces_requests_and_shares_cooldown(monkeypatch, tmp_path, client):
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    clock = [1000.0]
    waits = []
    monkeypatch.setattr("core.broker.time_module.time", lambda: clock[0])

    def advance(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("core.broker.time_module.sleep", advance)
    first = AngelOneBroker(client=client, instruments=_master())
    second = AngelOneBroker(client=client, instruments=_master())
    first._history_request_gate()
    second._history_request_gate()
    assert waits == [0.5]
    first._history_request_gate(cooldown=30)
    with pytest.raises(RuntimeError, match="cooldown active across"):
        second._history_request_gate()
    clock[0] += 31
    second._history_request_gate()


def test_history_backs_off_after_rate_limit(monkeypatch, tmp_path, broker, client):
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    now = [100.0]
    monkeypatch.setattr("core.broker.time_module.monotonic", lambda: now[0])
    monkeypatch.setattr("core.broker.time_module.time", lambda: now[0])
    monkeypatch.setattr("core.broker.time_module.sleep", lambda _delay: None)
    rows = client.candle_rows
    client.candle_rows = AngelAPIError("Access denied because of exceeding access rate")

    with pytest.raises(AngelAPIError):
        broker.fetch_history("NIFTY", "NSE_INDEX", "3m", "2026-08-10", "2026-08-10")
    with pytest.raises(RuntimeError, match="cooldown active"):
        broker.fetch_history("NIFTY", "NSE_INDEX", "3m", "2026-08-10", "2026-08-10")
    assert len(client.candle_calls) == 1

    now[0] += 10.0
    client.candle_rows = rows
    assert not broker.fetch_history("NIFTY", "NSE_INDEX", "3m", "2026-08-10", "2026-08-10").empty
    assert broker._history_rate_limit_streak == 0


def test_exchange_inference():
    broker = AngelOneBroker(client=FakeClient(), instruments=_master(), exchange_options="OPTX")
    assert broker._infer_exchange("ANYCE") == "OPTX"
    assert broker._infer_exchange("ANYPE") == "OPTX"
    assert broker._infer_exchange("NIFTY") == "NSE_INDEX"
    assert broker._infer_exchange("SENSEX") == "BSE_INDEX"


def test_nearest_expiry_skips_the_trade_day_and_honours_monthly_policy(broker):
    assert broker.resolve_nearest_expiry("NIFTY", date(2026, 12, 8), 25950, 50) == date(2026, 12, 15)
    assert broker.resolve_nearest_expiry("NIFTY", date(2026, 12, 15), 25950, 50) == date(2026, 12, 22)
    assert broker.resolve_nearest_expiry(
        "NIFTY", date(2026, 12, 8), 25950, 50, expiry_policy="monthly"
    ) == date(2026, 12, 29)
    assert broker.resolve_nearest_expiry("NIFTY", date(2026, 12, 29), 25950, 50) is None
    assert broker.resolve_nearest_expiry("NIFTY", date(2026, 12, 8), 40000, 50) is None


def test_search_symbols_returns_rows_the_contract_selector_understands(broker):
    rows = broker.search_symbols("NIFTY 25950 CE", "NFO")

    assert {row["symbol"] for row in rows} == {
        "NIFTY15DEC2625950CE", "NIFTY22DEC2625950CE", "NIFTY29DEC2625950CE",
    }
    expiry, contract = select_option_contract(rows, "NIFTY", 25950, "CE", date(2026, 12, 8))
    assert expiry == date(2026, 12, 15)
    assert contract["symbol"] == "NIFTY15DEC2625950CE"
    assert broker.search_symbols("", "NFO") == []
    assert len(broker.search_symbols("NIFTY", "NFO")) == 18


def test_index_profile_comes_from_the_instrument_master(broker, monkeypatch):
    for name in ("STRIKE_STEP", "OPTION_LOT_SIZE", "EXPIRY_WEEKDAY"):
        monkeypatch.delenv(f"NIFTY_{name}", raising=False)

    assert broker.discover_index_profile("Nifty 50") == {
        "spot_symbol": "NIFTY",
        "option_index_symbol": "NIFTY",
        "exchange_spot": "NSE_INDEX",
        "exchange_options": "NFO",
        "strike_step": 50,
        "option_lot_size": 65,
        "weekly_expiry_weekday": 1,
    }
    monkeypatch.setenv("NIFTY_OPTION_LOT_SIZE", "75")
    assert broker.discover_index_profile("NIFTY")["option_lot_size"] == 75


def test_index_profile_falls_back_for_known_scripts_and_rejects_unknown_ones(broker, monkeypatch, caplog):
    for name in ("STRIKE_STEP", "OPTION_LOT_SIZE", "EXPIRY_WEEKDAY"):
        monkeypatch.delenv(f"SENSEX_{name}", raising=False)

    with caplog.at_level("WARNING"):
        profile = broker.discover_index_profile("SENSEX")
    assert (profile["strike_step"], profile["option_lot_size"], profile["exchange_options"]) == (100, 20, "BFO")
    assert "using configured index defaults" in caplog.text

    with pytest.raises(RuntimeError, match="Could not discover instrument metadata"):
        broker.discover_index_profile("MYSTERY")


def test_test_trading_broker_simulates_and_persists_without_real_orders(client, monkeypatch, tmp_path):
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    kwargs = dict(
        client=client,
        instruments=_master(),
        instrument_id="instrument-7",
        instrument_name="NIFTY Test",
    )
    broker = TestTradingBroker(**kwargs)

    entry_id = broker.place_stop_limit_order("NIFTY15DEC2625950CE", OrderSide.BUY, 2, 120.0, 124.0)
    assert broker.get_order_status(entry_id)["order_status"] == "complete"
    assert broker.get_position_book()[0]["quantity"] == 2
    assert client.placed == []

    client.ltp_data = {"ltp": 130.0}
    broker.get_ltp("NIFTY15DEC2625950CE")
    assert broker.get_position_book()[0]["pnl"] == 13.1

    exit_id = broker.place_market_order("NIFTY15DEC2625950CE", OrderSide.SELL, 2)
    assert broker.get_order_status(exit_id)["order_status"] == "complete"
    assert broker.get_position_book() == []
    assert client.placed == []

    payload = json.loads((tmp_path / "test_trading_instrument-7.json").read_text())
    assert payload["execution_mode"] == "TEST"
    assert payload["positions"] == []
    assert payload["trades"][0]["pnl"] == 13.1
    assert all(order["execution_mode"] == "TEST" for order in payload["orders"])

    restored = TestTradingBroker(**kwargs)
    assert restored.get_position_book() == []
    assert len(restored._trades) == 1


def test_test_trading_broker_deduplicates_repeated_alerts_across_restarts(client, monkeypatch, tmp_path):
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    kwargs = dict(
        client=client,
        instruments=_master(),
        instrument_id="instrument-7",
        instrument_name="NIFTY Test",
    )
    broker = TestTradingBroker(**kwargs)
    timestamp = pd.Timestamp("2026-11-23 09:20:00").to_pydatetime()

    broker.record_alert(timestamp, "RISK", "HD contracts not locked")
    broker.record_alert(timestamp, "RISK", "HD contracts not locked")
    broker.record_alert(timestamp, "ATM_LOCK", "Contracts locked")
    broker.record_alert(timestamp.replace(hour=13, minute=42), "ATM_LOCK", "Contracts locked")
    broker.record_alert(
        timestamp.replace(hour=13, minute=42),
        "ATM_LOCK",
        "Contracts locked | checked at 13:42",
    )

    state_path = tmp_path / "test_trading_instrument-7.json"
    payload = json.loads(state_path.read_text())
    payload["alerts"].append({**payload["alerts"][0], "id": "instrument-7-duplicate"})
    state_path.write_text(json.dumps(payload))

    restored = TestTradingBroker(**kwargs)
    restored.record_alert(timestamp, "RISK", "HD contracts not locked")

    payload = json.loads(state_path.read_text())
    assert len(payload["alerts"]) == 3


def test_historical_replay_broker_paths():
    broker = HistoricalReplayBroker()
    assert broker.get_ltp("UNKNOWN") == 0.0

    bar = pd.Series({"close": 123.4})
    broker.set_current_bar("SYM", bar)
    assert broker.get_ltp("SYM") == 123.4
    assert broker.place_market_order("SYM", OrderSide.BUY, 2) == "BT-MKT-SYM-BUY-2"
    assert broker.place_stop_limit_order("SYM", OrderSide.SELL, 3, 10.0, 9.5) == "BT-SL-L-SYM-SELL-3"

    broker.set_current_bar(
        "SYM",
        pd.Series({"open": 145.8, "high": 153.0, "low": 145.8, "close": 151.95}),
    )
    assert broker.simulate_stop_limit_fill("SYM", 148.35, 148.85) == 148.35

    broker.set_current_bar(
        "SYM",
        pd.Series({"open": 149.0, "high": 153.0, "low": 149.0, "close": 151.95}),
    )
    assert broker.simulate_stop_limit_fill("SYM", 148.35, 148.85) is None


