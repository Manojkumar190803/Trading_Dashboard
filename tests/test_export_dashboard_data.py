import json
import struct
import threading
from types import SimpleNamespace

import pytest
import websocket

import export_dashboard_data as exporter
from core.angel_client import AngelAuthError


class FakeConnection:
    """Scripted websocket: items are replayed by recv(); callables run for side effects."""

    def __init__(self, stop_event, messages):
        self.stop_event, self.messages = stop_event, list(messages)
        self.sent, self.closed = [], False

    def settimeout(self, seconds):
        pass

    def send(self, data):
        self.sent.append(data)

    def recv(self):
        if not self.messages:
            self.stop_event.set()
            raise websocket.WebSocketTimeoutException()
        item = self.messages.pop(0)
        if callable(item):
            item = item()
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


class StoppingEvent(threading.Event):
    """An event whose wait() ends the worker loop instead of sleeping."""

    def wait(self, timeout=None):
        self.set()
        return True


class FakeProvider:
    def __init__(self):
        self.ticks, self.refreshes, self.fail_refresh = [], 0, False
        self.client = SimpleNamespace(feed_credentials=lambda: {"x-api-key": "k", "Authorization": "Bearer t"})

    def write_position_tick(self, symbol, price, exchange=None):
        self.ticks.append((symbol, price, exchange))

    def write_dashboard_json(self):
        self.refreshes += 1
        if self.fail_refresh:
            raise RuntimeError("refresh failed")


def packet(exchange_type, token, paise):
    data = bytearray(51)
    data[1] = exchange_type
    data[2:2 + len(token)] = token.encode()
    struct.pack_into("<q", data, 43, paise)
    return bytes(data)


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    path = tmp_path / "dashboard_data.json"
    monkeypatch.setattr(exporter, "SNAPSHOT_PATH", path)
    return path


def open_position(snapshot, **changes):
    position = {"symbol": "NIFTY15DEC2625950CE", "exchange": "NFO", "symboltoken": "555", "quantity": 65}
    position.update(changes)
    snapshot.write_text(json.dumps({"positions": [position]}))


def connect_with(monkeypatch, connection, urls=None):
    def create_connection(url, header, timeout):
        if urls is not None:
            urls.append((url, header))
        return connection

    monkeypatch.setattr(exporter.websocket, "create_connection", create_connection)


def test_subscriptions_come_from_open_positions_with_tokens(snapshot):
    assert exporter._active_position_subscriptions() == {}  # no snapshot yet
    snapshot.write_text("garbage")
    assert exporter._active_position_subscriptions() == {}

    snapshot.write_text(json.dumps({"positions": [
        "junk",
        {"symbol": "OPEN", "exchange": "nfo", "symboltoken": "1", "netqty": "-65"},
        {"symbol": "ALT", "exchange": "NFO", "symboltoken": "2", "qty": "bad", "quantity": "5"},
        {"symbol": "FLAT", "exchange": "NFO", "symboltoken": "3", "quantity": 0},
        {"symbol": "NOTOKEN", "exchange": "NFO", "quantity": 5},
        {"symbol": "", "exchange": "NFO", "symboltoken": "4", "quantity": 5},
    ]}))

    assert exporter._active_position_subscriptions() == {("OPEN", "NFO"): "1", ("ALT", "NFO"): "2"}


def test_feed_requests_group_tokens_by_exchange():
    request = json.loads(exporter._feed_request(1, {(2, "b"), (2, "a"), (1, "x")}))

    assert request["action"] == 1 and request["params"]["mode"] == 1
    assert request["params"]["tokenList"] == [
        {"exchangeType": 1, "tokens": ["x"]},
        {"exchangeType": 2, "tokens": ["a", "b"]},
    ]
    assert exporter._header_list({"a": "1", "b": "2"}) == ["a: 1", "b: 2"]


def test_market_feed_applies_ticks_for_subscribed_positions(snapshot, monkeypatch):
    open_position(snapshot)
    stop, provider, urls = threading.Event(), FakeProvider(), []
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(exporter.time, "monotonic", lambda: next(clock))

    def close_position():
        snapshot.write_text(json.dumps({"positions": []}))
        return packet(2, "555", 17195)

    connection = FakeConnection(stop, [
        packet(2, "555", 17195),
        "pong",
        b"short",
        packet(2, "999", 5000),
        packet(2, "555", 0),
        close_position,
        packet(2, "555", 17195),
    ])
    connect_with(monkeypatch, connection, urls)

    exporter._market_feed_worker(provider, provider.client, stop)

    # Two ticks arrive while subscribed; the one after the unsubscribe, the zero price and unknown token are ignored.
    assert provider.ticks == [("NIFTY15DEC2625950CE", 171.95, "NFO")] * 2
    assert urls[0][0] == exporter.MARKET_FEED_URL and "x-api-key: k" in urls[0][1]
    actions = [json.loads(item)["action"] for item in connection.sent if item != "ping"]
    assert actions[0] == 1 and 0 in actions  # subscribed, then unsubscribed once the position closed
    assert "ping" in connection.sent and connection.closed


def test_market_feed_skips_positions_on_unknown_exchanges(snapshot, monkeypatch):
    open_position(snapshot, exchange="XYZ")
    stop, provider = threading.Event(), FakeProvider()
    connection = FakeConnection(stop, [])
    connect_with(monkeypatch, connection)

    exporter._market_feed_worker(provider, provider.client, stop)

    assert [item for item in connection.sent if item != "ping"] == []


def test_market_feed_failures_are_logged_and_retried(monkeypatch, caplog):
    stop, provider = StoppingEvent(), FakeProvider()

    def broken(url, header, timeout):
        raise OSError("network down")

    monkeypatch.setattr(exporter.websocket, "create_connection", broken)
    with caplog.at_level("ERROR"):
        exporter._market_feed_worker(provider, provider.client, stop)
    assert "market feed disconnected" in caplog.text

    stop = StoppingEvent()
    provider.client = SimpleNamespace(feed_credentials=lambda: (_ for _ in ()).throw(AngelAuthError("login blocked")))
    caplog.clear()
    with caplog.at_level("ERROR"):
        exporter._market_feed_worker(provider, provider.client, stop)
    assert "market feed unavailable: login blocked" in caplog.text


def test_order_feed_refreshes_the_snapshot_when_orders_settle(monkeypatch):
    stop, provider, urls = threading.Event(), FakeProvider(), []
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(exporter.time, "monotonic", lambda: next(clock))
    updates = [
        json.dumps({"orderData": {"orderstatus": "complete", "filledshares": "65"}}),
        "not json",
        json.dumps({"status": "ok"}),
        json.dumps({"orderData": {"orderstatus": "open", "filledshares": "oops"}}),
        json.dumps({"orderData": {"Status": "open", "FilledShares": "10"}}),
        json.dumps({"orderData": {"orderstatus": "rejected"}}),
    ]
    connection = FakeConnection(stop, updates)
    connect_with(monkeypatch, connection, urls)

    exporter._order_update_worker(provider, provider.client, stop)

    assert provider.refreshes == 3  # complete, partial fill, rejected
    assert urls[0][0] == exporter.ORDER_UPDATE_URL
    assert "ping" in connection.sent and connection.closed


def test_order_feed_survives_a_failed_refresh_and_connection_errors(monkeypatch, caplog):
    stop, provider = threading.Event(), FakeProvider()
    provider.fail_refresh = True
    connection = FakeConnection(stop, [json.dumps({"orderData": {"orderstatus": "complete"}})])
    connect_with(monkeypatch, connection)

    with caplog.at_level("ERROR"):
        exporter._order_update_worker(provider, provider.client, stop)
    assert "Could not refresh dashboard after an order update" in caplog.text

    stop = StoppingEvent()
    monkeypatch.setattr(exporter.websocket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    caplog.clear()
    with caplog.at_level("ERROR"):
        exporter._order_update_worker(provider, provider.client, stop)
    assert "order feed disconnected" in caplog.text


def test_workers_stay_quiet_when_stopped_during_a_failure(monkeypatch, caplog):
    stop, provider = threading.Event(), FakeProvider()
    stop.set()
    monkeypatch.setattr(exporter.websocket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError("late")))

    exporter._market_feed_worker(provider, provider.client, stop)
    exporter._order_update_worker(provider, provider.client, stop)

    assert "disconnected" not in caplog.text


def test_provider_creation_waits_for_valid_credentials(monkeypatch, caplog):
    attempts = []
    provider = object()

    def from_env():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("Angel One credentials are missing")
        return provider

    reloaded = []
    monkeypatch.setattr(exporter.DashboardDataProvider, "from_env", staticmethod(from_env))
    monkeypatch.setattr(exporter, "load_dotenv", lambda *a, **k: reloaded.append(k))

    class QuickEvent(threading.Event):
        def wait(self, timeout=None):
            return False

    with caplog.at_level("ERROR"):
        assert exporter._create_provider(QuickEvent()) is provider
    assert "Retrying in 60s" in caplog.text and reloaded == [{"override": True}]

    stopped = threading.Event()
    stopped.set()
    assert exporter._create_provider(stopped) is None


def run_main(monkeypatch, provider, snapshot_positions, sleeps, failure=None):
    monkeypatch.setattr(exporter, "_create_provider", lambda stop: provider)
    monkeypatch.setattr(exporter, "_market_feed_worker", lambda *args: None)
    monkeypatch.setattr(exporter, "_order_update_worker", lambda *args: None)
    monkeypatch.setattr(exporter, "_active_position_subscriptions", lambda: snapshot_positions)

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise failure or KeyboardInterrupt()

    monkeypatch.setattr(exporter.time, "sleep", sleep)
    exporter.main(120)


def test_main_exports_on_the_flat_or_active_interval(monkeypatch, caplog):
    provider, sleeps = FakeProvider(), []
    provider.fail_refresh = True

    with caplog.at_level("ERROR"):
        run_main(monkeypatch, provider, {}, sleeps)
    assert sleeps == [120, 120] and provider.refreshes == 2
    assert "Could not export Angel One dashboard data" in caplog.text

    provider, sleeps = FakeProvider(), []
    monkeypatch.setenv("ACTIVE_EXPORT_INTERVAL", "1")
    run_main(monkeypatch, provider, {("S", "NFO"): "1"}, sleeps)
    assert sleeps == [5, 5]  # never faster than 5 seconds while a position is open


def test_main_exits_when_credentials_never_arrive(monkeypatch):
    monkeypatch.setattr(exporter, "_create_provider", lambda stop: None)

    assert exporter.main(30) is None


def test_main_reports_unexpected_failures(monkeypatch, caplog):
    with caplog.at_level("ERROR"), pytest.raises(SystemExit) as raised:
        run_main(monkeypatch, FakeProvider(), {}, [], failure=RuntimeError("boom"))

    assert raised.value.code == 1 and "export daemon error" in caplog.text
