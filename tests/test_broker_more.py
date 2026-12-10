"""Edge-case tests for the broker layer (interface defaults, test trading ledger, discovery)."""

import json
from datetime import date, datetime, timedelta

import pytest

import core.broker as broker_module
from core.angel_client import AngelAPIError
from core.broker import AngelOneBroker, BrokerInterface, ConsoleBroker, TestTradingBroker
from core.models import OrderSide
from test_broker import FakeClient, SL_ORDER, _master

OPTION = "NIFTY15DEC2625950CE"


def test_interface_defaults_and_unsupported_operations():
    broker = BrokerInterface()
    for call in (
        lambda: broker.get_position_book(),
        lambda: broker.get_order_status("1"),
        lambda: broker.get_open_orders(),
        lambda: broker.cancel_order("1"),
        lambda: broker.modify_stop_limit_order("1", "S", OrderSide.BUY, 1, 1.0, 1.5),
        lambda: broker.search_symbols("NIFTY", "NFO"),
    ):
        with pytest.raises(NotImplementedError):
            call()
    assert broker.simulate_stop_limit_fill("S", 1.0, 1.5) is None
    assert broker.resolve_nearest_expiry("NIFTY", date(2026, 1, 1), 100, 50) is None
    assert broker.fetch_option_chain("NIFTY", "NFO", "2026-01-01") is None


def test_console_broker_covers_every_operation(capsys):
    broker = ConsoleBroker(ltp_fallback=10.0)

    assert broker.get_position_book() == []
    assert broker.get_open_orders() == []
    assert broker.get_order_status("7")["order_status"] == "complete"
    assert broker.cancel_order("7") is True
    assert broker.modify_stop_limit_order("7", "S", OrderSide.SELL, 1, 9.0, 8.5) is True
    assert "modify_stop_limit_order" in capsys.readouterr().out


def test_instrument_master_is_loaded_lazily(monkeypatch):
    loaded = []
    monkeypatch.setattr(broker_module.InstrumentMaster, "load", classmethod(lambda cls: loaded.append(1) or _master()))
    broker = AngelOneBroker(client=FakeClient())

    assert broker.instruments is broker.instruments
    assert loaded == [1]


def test_nearest_expiry_is_cached():
    broker = AngelOneBroker(client=FakeClient(), instruments=_master())
    first = broker.resolve_nearest_expiry("NIFTY", date(2026, 12, 8), 25950, 50)
    broker._instruments = None  # a second lookup must not touch the master again

    assert broker.resolve_nearest_expiry("NIFTY", date(2026, 12, 8), 25950, 50) == first


def test_modify_is_blocked_when_the_broker_trigger_is_unreadable_and_failures_are_reported():
    client = FakeClient()
    broker = AngelOneBroker(client=client, instruments=_master(), dry_run=False)

    client.orders = [{**SL_ORDER, "triggerprice": "not-a-number"}]
    assert not broker.modify_stop_limit_order("SL-1", "NIFTY15DEC2625950PE", OrderSide.SELL, 65, 161.8, 160.8)
    assert client.modified == []

    client.orders = [{**SL_ORDER, "triggerprice": "100", "price": "99"}]

    def reject(params):
        raise AngelAPIError("modification rejected")

    client.modify_order = reject
    assert not broker.modify_stop_limit_order("SL-1", "NIFTY15DEC2625950PE", OrderSide.SELL, 65, 161.8, 160.8)


def test_modify_confirmation_tolerates_unparseable_orderbook_rows():
    client = FakeClient()
    broker = AngelOneBroker(client=client, instruments=_master(), dry_run=False)
    client.orders = [{**SL_ORDER, "triggerprice": "161.8", "price": "160.8"}]
    original = broker.get_open_orders
    calls = []

    def flaky():
        calls.append(1)
        orders = original()
        if len(calls) > 1:
            orders[0]["quantity"] = "bad"
        return orders

    broker.get_open_orders = flaky

    assert not broker.modify_stop_limit_order("SL-1", "NIFTY15DEC2625950PE", OrderSide.BUY, 65, 161.8, 160.8)


def test_history_does_not_retry_other_errors():
    client = FakeClient()
    client.candle_rows = AngelAPIError("Invalid symbol token")
    broker = AngelOneBroker(client=client, instruments=_master())

    with pytest.raises(AngelAPIError, match="Invalid symbol token"):
        broker.fetch_history("NIFTY", "NSE_INDEX", "3m", "2026-08-01", "2026-08-08")
    assert len(client.candle_calls) == 1


def test_profile_falls_back_when_the_instrument_master_cannot_be_read(monkeypatch, caplog):
    class Broken:
        def options(self, *args):
            raise OSError("cache unreadable")

    broker = AngelOneBroker(client=FakeClient(), instruments=Broken())
    for name in ("STRIKE_STEP", "OPTION_LOT_SIZE", "EXPIRY_WEEKDAY"):
        monkeypatch.delenv(f"NIFTY_{name}", raising=False)

    with caplog.at_level("WARNING"):
        profile = broker.discover_index_profile("NIFTY")

    assert (profile["strike_step"], profile["option_lot_size"], profile["weekly_expiry_weekday"]) == (50, 65, 1)
    assert "instrument master unavailable" in caplog.text


@pytest.fixture
def test_broker(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    client = FakeClient()
    broker = TestTradingBroker(
        client=client, instruments=_master(), instrument_id="t-1", instrument_name="Test", strategy_tag="HD"
    )
    broker.client = client
    return broker


def test_ledger_ignores_corrupt_or_foreign_state(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    state = tmp_path / "test_trading_t-1.json"
    kwargs = dict(client=FakeClient(), instruments=_master(), instrument_id="t-1", instrument_name="Test")

    state.write_text("{broken")
    assert TestTradingBroker(**kwargs).get_position_book() == []
    state.write_text(json.dumps({"instrument_id": "someone-else", "orders": [{"orderid": "x"}]}))
    assert TestTradingBroker(**kwargs).get_open_orders() == []
    state.write_text(json.dumps([1, 2]))
    assert TestTradingBroker(**kwargs).get_open_orders() == []


def test_buys_average_into_the_position_and_exits_can_be_partial(test_broker):
    client = test_broker.client
    client.ltp_data = {"ltp": 100.0}
    test_broker.place_market_order(OPTION, OrderSide.BUY, 2)
    client.ltp_data = {"ltp": 110.0}
    test_broker.place_market_order(OPTION, OrderSide.BUY, 2)

    position = test_broker.get_position_book()[0]
    assert position["quantity"] == 4 and position["average_price"] == 105.0

    client.ltp_data = {"ltp": 120.0}
    test_broker.place_market_order(OPTION, OrderSide.SELL, 1)
    position = test_broker.get_position_book()[0]
    assert position["quantity"] == 3 and position["pnl"] == 45.0
    assert test_broker._trades[-1]["status"] == "PARTIAL_EXIT"

    test_broker.place_market_order(OPTION, OrderSide.SELL, 3)
    assert test_broker.get_position_book() == []
    assert test_broker._trades[-1]["status"] == "CLOSED"


def test_selling_without_a_position_is_rejected(test_broker):
    test_broker.client.ltp_data = {"ltp": 100.0}
    order_id = test_broker.place_market_order(OPTION, OrderSide.SELL, 1)

    assert test_broker.get_order_status(order_id)["order_status"] == "rejected"


def test_market_orders_need_a_live_quote(test_broker):
    test_broker.client.ltp_data = {}

    with pytest.raises(RuntimeError, match="live quote unavailable"):
        test_broker.place_market_order(OPTION, OrderSide.BUY, 1)


def test_pending_stop_orders_fill_when_the_price_reaches_them(test_broker):
    client = test_broker.client
    client.ltp_data = {"ltp": 90.0}
    entry = test_broker.place_stop_limit_order(OPTION, OrderSide.BUY, 2, 100.0, 105.0)
    assert test_broker.get_open_orders()[0]["orderid"] == entry

    client.ltp_data = {"ltp": 102.0}
    assert test_broker.get_order_status(entry)["order_status"] == "complete"
    assert test_broker.get_position_book()[0]["average_price"] == 102.0

    stop = test_broker.place_stop_limit_order(OPTION, OrderSide.SELL, 2, 95.0, 94.0)
    assert test_broker.get_position_book()[0]["protective_sl"] == 95.0
    assert test_broker.modify_stop_limit_order(stop, OPTION, OrderSide.SELL, 2, 98.0, 97.0) is True
    assert test_broker.get_position_book()[0]["protective_sl"] == 98.0

    client.ltp_data = {"ltp": 97.5}
    assert test_broker.get_order_status(stop)["order_status"] == "complete"
    assert test_broker.get_position_book() == []


def test_orders_can_be_cancelled_once_and_unknown_ids_are_handled(test_broker):
    test_broker.client.ltp_data = {"ltp": 50.0}
    order_id = test_broker.place_stop_limit_order(OPTION, OrderSide.BUY, 1, 100.0, 105.0)

    assert test_broker.cancel_order(order_id) is True
    assert test_broker.cancel_order(order_id) is False
    assert test_broker.cancel_order("missing") is False
    assert test_broker.get_order_status("missing") == {}
    assert test_broker.modify_stop_limit_order(order_id, OPTION, OrderSide.BUY, 1, 100.0, 105.0) is False
    assert test_broker.modify_stop_limit_order("missing", OPTION, OrderSide.BUY, 1, 100.0, 105.0) is False


def test_unquoted_symbols_do_not_touch_the_ledger(test_broker):
    test_broker.client.ltp_data = {}
    assert test_broker.get_ltp(OPTION) == 0.0


def test_timestamp_helpers_round_trip(test_broker):
    stamp = datetime(2026, 12, 10, 10, 0)
    test_broker.record_alert(stamp, "RISK", "once")
    test_broker.record_alert(stamp, "RISK", "once")

    assert len(test_broker._alerts) == 1


def test_previous_day_virtual_activity_is_expired_on_load(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGS_DIR", str(tmp_path))
    yesterday = (datetime.now().astimezone() - timedelta(days=1)).isoformat()
    now = datetime.now().astimezone().isoformat()
    base = {"symbol": OPTION, "action": "BUY", "quantity": 1, "price": 100, "trigger_price": 99}
    (tmp_path / "test_trading_t-1.json").write_text(json.dumps({
        "instrument_id": "t-1",
        "orders": [
            {**base, "orderid": "old-open", "order_status": "open", "timestamp": yesterday},
            {**base, "orderid": "old-done", "order_status": "complete", "timestamp": yesterday},
            {**base, "orderid": "new-open", "order_status": "open", "timestamp": now},
            {**base, "orderid": "undated-open", "order_status": "open"},
        ],
        "positions": [
            {"symbol": "OLD", "quantity": 1, "average_price": 10, "opened_at": yesterday},
            {"symbol": "NEW", "quantity": 1, "average_price": 10, "opened_at": now},
            {"symbol": "UNDATED", "quantity": 1, "average_price": 10},
        ],
    }))

    broker = TestTradingBroker(
        client=FakeClient(), instruments=_master(), instrument_id="t-1", instrument_name="Test"
    )

    assert sorted(order["orderid"] for order in broker.get_open_orders()) == ["new-open", "undated-open"]
    assert broker.get_order_status("old-open")["order_status"] == "cancelled"
    assert sorted(position["symbol"] for position in broker.get_position_book()) == ["NEW", "UNDATED"]
    saved = json.loads((tmp_path / "test_trading_t-1.json").read_text())
    assert {position["symbol"] for position in saved["positions"]} == {"NEW", "UNDATED"}
