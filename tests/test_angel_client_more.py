import json
import struct
import sys

import pytest

import core.angel_client as angel
from core.angel_client import (
    AngelAPIError,
    AngelAuthError,
    AngelCredentials,
    AngelOneClient,
    AngelSession,
    SessionStore,
    exchange_name,
    map_order_status,
    normalize_order,
    normalize_position,
    parse_feed_tick,
)
from test_angel_client import NOW, FakeResponse, login_payload, make_jwt


@pytest.fixture
def credentials():
    return AngelCredentials("key", "A123", "1234", "SECRET")


@pytest.fixture
def make_client(credentials, tmp_path):
    clock = [NOW]
    sleeps = []

    def factory(**overrides):
        client = AngelOneClient(
            credentials,
            store=SessionStore(tmp_path / "session.json"),
            clock=lambda: clock[0],
            sleep=sleeps.append,
            totp=lambda secret: "123456",
            public_ip=lambda: "1.2.3.4",
            **overrides,
        )
        client.clock, client.sleeps = clock, sleeps
        return client

    return factory


def valid_session(client, token=None):
    session = AngelSession("A123", token or make_jwt(NOW + 7200), "refresh", "feed", NOW + 7200)
    client.store.save(session)
    return session


def test_credentials_are_read_from_the_environment(monkeypatch):
    for name, value in (("ANGEL_API_KEY", "k"), ("ANGEL_CLIENT_CODE", "c"), ("ANGEL_PIN", "p"), ("ANGEL_TOTP_SECRET", "AB CD")):
        monkeypatch.setenv(name, value)

    assert AngelCredentials.from_env() == AngelCredentials("k", "c", "p", "ABCD")
    assert isinstance(AngelOneClient.from_env(), AngelOneClient)


def test_invalid_session_payloads_are_ignored(tmp_path):
    assert AngelSession.from_dict("nope") is None
    assert AngelSession.from_dict({"client_code": "A"}) is None
    store = SessionStore(tmp_path / "missing.json")
    assert store.load() is None
    store.path.write_text("{not json")
    assert store.load() is None


def test_session_store_defaults_to_the_configured_file(monkeypatch, tmp_path):
    monkeypatch.setenv("ANGEL_SESSION_FILE", str(tmp_path / "custom.json"))
    assert SessionStore().path == tmp_path / "custom.json"


def test_unreadable_jwt_expiry_uses_the_fallback():
    assert angel._jwt_expiry("not-a-jwt", 42.0) == 42.0
    assert angel._jwt_expiry("a.b.c", 42.0) == 42.0


def test_totp_generation_and_missing_dependency(monkeypatch):
    assert len(angel._generate_totp("JBSWY3DPEHPK3PXP")) == 6
    monkeypatch.setitem(sys.modules, "pyotp", None)
    with pytest.raises(RuntimeError, match="pyotp is not installed"):
        angel._generate_totp("JBSWY3DPEHPK3PXP")


def test_public_ip_prefers_configuration_then_lookup_then_loopback(monkeypatch):
    monkeypatch.setattr(angel, "_public_ip_cache", None)
    monkeypatch.setenv("ANGEL_PUBLIC_IP", "9.9.9.9")
    assert angel._public_ip() == "9.9.9.9"

    monkeypatch.delenv("ANGEL_PUBLIC_IP")
    monkeypatch.setattr(angel.requests, "get", lambda url, timeout: type("R", (), {"text": " 5.6.7.8 "})())
    assert angel._public_ip() == "5.6.7.8"
    monkeypatch.setattr(angel.requests, "get", lambda *a, **k: 1 / 0)
    assert angel._public_ip() == "5.6.7.8"  # cached

    monkeypatch.setattr(angel, "_public_ip_cache", None)

    def offline(*args, **kwargs):
        raise angel.requests.ConnectionError("offline")

    monkeypatch.setattr(angel.requests, "get", offline)
    assert angel._public_ip() == "127.0.0.1"


def test_headers_carry_configuration_and_bearer_token(make_client, monkeypatch):
    monkeypatch.setenv("ANGEL_LOCAL_IP", "10.0.0.2")
    monkeypatch.setenv("ANGEL_MAC_ADDRESS", "aa:bb:cc:dd:ee:ff")
    client = make_client()

    headers = client._headers("tok")

    assert headers["Authorization"] == "Bearer tok"
    assert headers["X-ClientLocalIP"] == "10.0.0.2" and headers["X-MACAddress"] == "aa:bb:cc:dd:ee:ff"
    assert headers["X-ClientPublicIP"] == "1.2.3.4"
    assert "Authorization" not in client._headers(None)


def test_unparseable_responses_are_reported():
    class Bad:
        status_code = 502

        def json(self):
            raise ValueError("html")

    with pytest.raises(AngelAPIError, match="non-JSON.*502"):
        AngelOneClient._parse(Bad())
    with pytest.raises(AngelAPIError, match="unexpected"):
        AngelOneClient._parse(FakeResponse([1, 2]))


def test_auth_and_rate_limit_detection():
    assert AngelOneClient._is_auth_failure({"_http_status": 401})
    assert AngelOneClient._is_auth_failure({"errorcode": "AG8002"})
    assert AngelOneClient._is_auth_failure({"message": "Token has expired"})
    assert not AngelOneClient._is_auth_failure({"message": "ok", "_http_status": 200})
    assert AngelOneClient._is_rate_limited({"errorcode": "AB1019"})
    assert AngelOneClient._is_rate_limited({"message": "Too many requests"})
    assert not AngelOneClient._is_rate_limited({"message": "fine"})


def test_login_failures_are_wrapped(make_client, monkeypatch):
    def offline(*args, **kwargs):
        raise angel.requests.ConnectionError("down")

    monkeypatch.setattr(angel.requests, "post", offline)
    client = make_client()
    with pytest.raises(AngelAuthError, match="login request failed"):
        client.get_session()

    client = make_client()
    monkeypatch.setattr(angel.requests, "post", lambda *a, **k: FakeResponse({"status": True, "data": {"jwtToken": ""}}))
    with pytest.raises(AngelAuthError, match="did not return a session token"):
        client.get_session()


def test_missing_totp_dependency_pauses_login(make_client, monkeypatch):
    def broken(secret):
        raise RuntimeError("pyotp is not installed")

    client = make_client()
    client._totp = broken
    with pytest.raises(RuntimeError, match="pyotp"):
        client.get_session()
    with pytest.raises(AngelAuthError, match="paused"):
        client.get_session()


def test_refresh_failures_fall_back_to_login(make_client, monkeypatch):
    client = make_client()
    expired = AngelSession("A123", make_jwt(NOW - 10), "", "f", NOW - 10)
    assert client._refresh(expired) is None  # nothing to refresh with

    expired = AngelSession("A123", make_jwt(NOW - 10), "r", "f", NOW - 10)
    client.store.save(expired)
    new_token = make_jwt(NOW + 7200)
    calls = []

    def fake_post(url, json, headers, timeout):
        calls.append(url)
        if url.endswith(angel.TOKEN_PATH):
            return FakeResponse({"status": False, "message": "refresh expired"})
        return FakeResponse(login_payload(new_token))

    monkeypatch.setattr(angel.requests, "post", fake_post)
    assert client.get_session().jwt_token == new_token
    assert [url.rsplit("/", 1)[-1] for url in calls] == ["generateTokens", "loginByPassword"]

    def offline(*args, **kwargs):
        raise angel.requests.ConnectionError("down")

    monkeypatch.setattr(angel.requests, "post", offline)
    assert client._refresh(expired) is None


def test_a_session_renewed_by_another_process_is_used(make_client, monkeypatch):
    client = make_client()
    other = AngelSession("A123", make_jwt(NOW + 9000), "r2", "f2", NOW + 9000)
    original_exclusive = client.store.exclusive

    from contextlib import contextmanager

    @contextmanager
    def renewed_while_waiting():
        client.store.save(other)
        with original_exclusive():
            yield

    client.store.exclusive = renewed_while_waiting
    monkeypatch.setattr(angel.requests, "post", lambda *a, **k: pytest.fail("must not log in"))

    assert client.get_session().jwt_token == other.jwt_token


def test_sessions_for_another_client_are_not_reused(make_client, monkeypatch):
    client = make_client()
    client.store.save(AngelSession("OTHER", make_jwt(NOW + 7200), "r", "f", NOW + 7200))
    token = make_jwt(NOW + 7200)
    monkeypatch.setattr(angel.requests, "post", lambda *a, **k: FakeResponse(login_payload(token)))

    assert client.get_session().client_code == "A123"


def test_throttle_waits_between_calls_to_the_same_endpoint(make_client):
    client = make_client()
    client._throttle(angel.POSITION_PATH)
    client._throttle(angel.POSITION_PATH)
    client._throttle(angel.LTP_PATH)
    client._throttle(angel.LTP_PATH)

    assert client.sleeps == pytest.approx([angel.MIN_REQUEST_SPACING_SECONDS, angel.REQUEST_SPACING_SECONDS[angel.LTP_PATH]], abs=1e-3)


def test_account_read_throttle_is_shared_across_client_instances(make_client):
    first = make_client()
    second = make_client()

    first._throttle(angel.POSITION_PATH)
    second._throttle(angel.ORDER_BOOK_PATH)

    assert second.sleeps == pytest.approx([angel.MIN_REQUEST_SPACING_SECONDS], abs=1e-3)
    gate_path = first.store.path.with_name(first.store.path.name + ".account-read-throttle.json")
    assert json.loads(gate_path.read_text())["next_account_read"] == pytest.approx(
        NOW + 2 * angel.MIN_REQUEST_SPACING_SECONDS, abs=1e-3
    )


def test_requests_retry_only_when_the_broker_rejected_them(make_client, monkeypatch):
    client = make_client()
    valid_session(client)
    responses = iter([
        FakeResponse({"status": False, "message": "exceeding access rate"}),
        FakeResponse({"status": True, "data": [{"x": 1}]}),
    ])
    monkeypatch.setattr(angel.requests, "request", lambda *a, **k: next(responses))
    assert client.positions() == [{"x": 1}]
    assert client.sleeps[-1] == pytest.approx(angel.MIN_REQUEST_SPACING_SECONDS, abs=1e-3)

    monkeypatch.setattr(
        angel.requests, "request",
        lambda *a, **k: FakeResponse({"status": False, "message": "exceeding access rate", "errorcode": "AB1019"}),
    )
    with pytest.raises(AngelAPIError, match="exceeding access rate"):
        client.positions()

    def offline(*args, **kwargs):
        raise angel.requests.ConnectionError("down")

    monkeypatch.setattr(angel.requests, "request", offline)
    with pytest.raises(AngelAPIError, match="request failed"):
        client.positions()

    monkeypatch.setattr(
        angel.requests, "request",
        lambda *a, **k: FakeResponse({"status": False, "message": "Invalid Token", "errorcode": "AG8001"}, 403),
    )
    monkeypatch.setattr(angel.requests, "post", lambda *a, **k: FakeResponse(login_payload(make_jwt(NOW + 9999))))
    with pytest.raises(AngelAPIError, match="Invalid Token"):
        client.positions()


def test_endpoint_helpers_send_the_expected_payloads(make_client, monkeypatch):
    client = make_client()
    valid_session(client)
    sent = []
    data = {"value": {"ltp": 1}}

    def fake_request(method, url, json, headers, timeout):
        sent.append((method, url.rsplit("/", 1)[-1], json))
        return FakeResponse({"status": True, "data": data["value"]})

    monkeypatch.setattr(angel.requests, "request", fake_request)

    assert client.ltp("NFO", "SYM", "1") == {"ltp": 1}
    data["value"] = [["t", 1, 2, 0.5, 1.5, 9]]
    assert client.candles("NFO", "1", "ONE_MINUTE", "a", "b") == data["value"]
    data["value"] = {"orderid": "9"}
    assert client.place_order({"variety": "NORMAL"}) == {"orderid": "9"}
    assert client.modify_order({"orderid": "9"}) == {"orderid": "9"}
    assert client.cancel_order("9", "NORMAL") == {"orderid": "9"}

    assert [(method, name) for method, name, _ in sent] == [
        ("POST", "getLtpData"), ("POST", "getCandleData"), ("POST", "placeOrder"),
        ("POST", "modifyOrder"), ("POST", "cancelOrder"),
    ]
    assert sent[0][2] == {"exchange": "NFO", "tradingsymbol": "SYM", "symboltoken": "1"}
    assert sent[1][2]["interval"] == "ONE_MINUTE"
    assert sent[4][2] == {"variety": "NORMAL", "orderid": "9"}


def test_unexpected_data_shapes_become_empty_results(make_client, monkeypatch):
    client = make_client()
    valid_session(client)
    monkeypatch.setattr(angel.requests, "request", lambda *a, **k: FakeResponse({"status": True, "data": "weird"}))

    assert client.positions() == [] and client.order_book() == []
    assert client.ltp("NFO", "S", "1") == {} and client.candles("NFO", "1", "I", "a", "b") == []
    assert client.place_order({}) == {} and client.modify_order({}) == {} and client.cancel_order("1", "N") == {}
    with pytest.raises(AngelAPIError, match="invalid funds"):
        client.funds()


def test_funds_returns_the_raw_margin_fields(make_client, monkeypatch):
    client = make_client()
    valid_session(client)
    monkeypatch.setattr(
        angel.requests, "request", lambda *a, **k: FakeResponse({"status": True, "data": {"net": "1", "availablecash": "2"}})
    )
    assert client.funds() == {"net": "1", "availablecash": "2"}


def test_feed_credentials_need_a_feed_token(make_client):
    client = make_client()
    valid_session(client)
    assert client.feed_credentials() == {
        "Authorization": f"Bearer {client.get_session().jwt_token}",
        "x-api-key": "key",
        "x-client-code": "A123",
        "x-feed-token": "feed",
    }

    client.store.save(AngelSession("A123", make_jwt(NOW + 7200), "r", "", NOW + 7200))
    client._session = None
    with pytest.raises(AngelAuthError, match="feed token"):
        client.feed_credentials()


def test_normalizers_handle_sparse_rows():
    sparse = normalize_position({"tradingsymbol": "X", "realised": "5", "unrealised": "2.5", "netprice": "11", "producttype": "WEIRD"})
    assert sparse["pnl"] == 7.5 and sparse["average_price"] == 11.0 and sparse["product"] == "WEIRD"
    assert normalize_position({"pnl": ""})["pnl"] == 0.0

    assert map_order_status({"status": "canceled"}) == "cancelled"
    assert map_order_status({"orderstatus": "Complete"}) == "complete"
    assert map_order_status({"status": "put order req received"}) == "open"
    order = normalize_order({"exchtime": "10:00", "ordertype": "STOPLOSS_MARKET", "quantity": "bad", "averageprice": "x"})
    assert order["timestamp"] == "10:00" and order["pricetype"] == "SL-M" and order["quantity"] == 0
    assert order["average_price"] is None


def test_feed_ticks_use_the_exchange_specific_price_scale():
    packet = bytearray(51)
    packet[1] = 13
    packet[2:6] = b"7777"
    struct.pack_into("<q", packet, 43, 85_1234_000)

    assert parse_feed_tick(bytes(packet)) == (13, "7777", 85.1234)
    assert exchange_name(2) == "NFO" and exchange_name(99) == ""


def test_session_store_writes_a_private_file_and_survives_corruption(tmp_path):
    store = SessionStore(tmp_path / "nested" / "session.json")
    store.save(AngelSession("A", "j", "r", "f", 1.0))
    assert json.loads(store.path.read_text())["jwt_token"] == "j"
    with store.exclusive():
        assert store.lock_path.exists()
