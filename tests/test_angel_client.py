import base64
import json
import os
import struct
import threading

import pytest

import core.angel_client as angel
from core.angel_client import (
    AngelAPIError,
    AngelAuthError,
    AngelCredentials,
    AngelOneClient,
    SessionStore,
    normalize_order_book,
    normalize_position,
    parse_feed_tick,
)
from core.dashboard_data import DashboardDataProvider

NOW = 1_800_000_000.0


def make_jwt(expires_at):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expires_at}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def login_payload(token):
    return {
        "status": True,
        "data": {"jwtToken": f"Bearer {token}", "refreshToken": "refresh-1", "feedToken": "feed-1"},
    }


@pytest.fixture
def credentials():
    return AngelCredentials("key", "A123", "1234", "SECRET")


@pytest.fixture
def make_client(credentials, tmp_path):
    def factory(**overrides):
        return AngelOneClient(
            credentials,
            store=SessionStore(tmp_path / "session.json"),
            clock=lambda: NOW,
            sleep=lambda seconds: None,
            totp=lambda secret: "123456",
            public_ip=lambda: "1.2.3.4",
            **overrides,
        )

    return factory


def test_credentials_reject_missing_or_placeholder_values():
    with pytest.raises(RuntimeError, match="ANGEL_API_KEY.*ANGEL_PIN"):
        AngelCredentials.from_env({
            "ANGEL_API_KEY": "YOUR_ANGEL_API_KEY",
            "ANGEL_CLIENT_CODE": "A123",
            "ANGEL_PIN": "",
            "ANGEL_TOTP_SECRET": "abc def",
        })


def test_login_saves_private_session_and_other_clients_reuse_it(make_client, monkeypatch, tmp_path):
    token = make_jwt(NOW + 7200)
    logins = []

    def fake_post(url, json, headers, timeout):
        logins.append((url, json, headers))
        return FakeResponse(login_payload(token))

    monkeypatch.setattr(angel.requests, "post", fake_post)

    session = make_client().get_session()
    reused = make_client().get_session()

    assert len(logins) == 1
    url, body, headers = logins[0]
    assert url.endswith(angel.LOGIN_PATH)
    assert body == {"clientcode": "A123", "password": "1234", "totp": "123456"}
    assert headers["X-PrivateKey"] == "key"
    assert session.jwt_token == token and session.feed_token == "feed-1"
    assert reused.jwt_token == token
    assert os.stat(tmp_path / "session.json").st_mode & 0o777 == 0o600


def test_expired_session_is_refreshed_before_logging_in_again(make_client, monkeypatch):
    client = make_client()
    client.store.save(angel.AngelSession("A123", make_jwt(NOW - 10), "refresh-0", "feed-0", NOW - 10))
    new_token = make_jwt(NOW + 7200)
    calls = []

    def fake_post(url, json, headers, timeout):
        calls.append(url)
        return FakeResponse({"status": True, "data": {"jwtToken": new_token, "refreshToken": "refresh-2", "feedToken": "feed-2"}})

    monkeypatch.setattr(angel.requests, "post", fake_post)

    session = client.get_session()

    assert calls == [angel.ROOT_URL + angel.TOKEN_PATH]
    assert session.jwt_token == new_token and session.refresh_token == "refresh-2"


def test_rejected_token_triggers_one_renewal_and_retry(make_client, monkeypatch):
    old_token, new_token = make_jwt(NOW + 7200), make_jwt(NOW + 9000)
    tokens = iter([old_token, new_token])
    monkeypatch.setattr(angel.requests, "post", lambda *args, **kwargs: FakeResponse(login_payload(next(tokens))))
    used = []

    def fake_request(method, url, json, headers, timeout):
        used.append(headers["Authorization"])
        if headers["Authorization"] == f"Bearer {old_token}":
            return FakeResponse({"status": False, "message": "Invalid Token", "errorcode": "AG8001"}, 403)
        return FakeResponse({"status": True, "data": [{"tradingsymbol": "X"}]})

    monkeypatch.setattr(angel.requests, "request", fake_request)

    assert make_client().positions() == [{"tradingsymbol": "X"}]
    assert used == [f"Bearer {old_token}", f"Bearer {new_token}"]


def test_failed_login_raises_and_pauses_further_attempts(make_client, monkeypatch):
    attempts = []

    def fake_post(*args, **kwargs):
        attempts.append(1)
        return FakeResponse({"status": False, "message": "Invalid totp", "errorcode": "AB1050"})

    monkeypatch.setattr(angel.requests, "post", fake_post)
    client = make_client()

    with pytest.raises(AngelAuthError, match="Invalid totp"):
        client.get_session()
    with pytest.raises(AngelAuthError, match="paused"):
        client.get_session()
    assert len(attempts) == 1


def test_api_error_is_reported_and_empty_data_means_no_rows(make_client, monkeypatch):
    client = make_client()
    client.store.save(angel.AngelSession("A123", make_jwt(NOW + 7200), "r", "f", NOW + 7200))
    responses = iter([
        FakeResponse({"status": True, "data": None}),
        FakeResponse({"status": False, "message": "Something broke", "errorcode": "AB9999"}),
    ])
    monkeypatch.setattr(angel.requests, "request", lambda *args, **kwargs: next(responses))

    assert client.order_book() == []
    with pytest.raises(AngelAPIError, match="Something broke"):
        client.positions()


def test_position_and_order_book_are_normalized_for_the_dashboard():
    position = normalize_position({
        "tradingsymbol": "NIFTY15DEC2625950PE",
        "symboltoken": "12345",
        "exchange": "NFO",
        "producttype": "INTRADAY",
        "netqty": "-130",
        "avgnetprice": "165.5",
        "ltp": "171.95",
        "realised": "100",
        "unrealised": "50",
    })
    assert position == {
        "symbol": "NIFTY15DEC2625950PE",
        "exchange": "NFO",
        "product": "MIS",
        "quantity": -130,
        "average_price": 165.5,
        "ltp": 171.95,
        "pnl": 150.0,
        "symboltoken": "12345",
    }

    book = normalize_order_book([
        {"transactiontype": "BUY", "tradingsymbol": "S", "exchange": "NFO", "orderid": "1", "producttype": "INTRADAY",
         "quantity": "130", "price": "165.7", "ordertype": "STOPLOSS_LIMIT", "triggerprice": "165.2",
         "status": "trigger pending", "orderstatus": "open", "updatetime": "09-Dec-2026 10:27:28", "averageprice": "0"},
        {"transactiontype": "SELL", "orderid": "2", "ordertype": "LIMIT", "status": "complete", "averageprice": "170.5", "filledshares": "130"},
        {"transactiontype": "SELL", "orderid": "3", "status": "rejected"},
        {"transactiontype": "BUY", "orderid": "4", "status": "cancelled"},
        {"transactiontype": "BUY", "orderid": "5", "status": "open pending"},
    ])
    first = book["orders"][0]
    assert first["pricetype"] == "SL" and first["order_status"] == "trigger pending"
    assert first["trigger_price"] == 165.2 and first["average_price"] is None
    assert book["orders"][1]["average_price"] == 170.5
    assert [order["order_status"] for order in book["orders"][2:]] == ["rejected", "cancelled", "open"]
    assert book["statistics"] == {
        "total_buy_orders": 3,
        "total_sell_orders": 2,
        "total_completed_orders": 1,
        "total_open_orders": 2,
        "total_rejected_orders": 1,
    }


def test_feed_tick_price_is_decoded_from_paise():
    packet = bytearray(51)
    packet[0], packet[1] = 1, 2
    packet[2:7] = b"12345"
    struct.pack_into("<q", packet, 43, 17195)

    assert parse_feed_tick(bytes(packet)) == (2, "12345", 171.95)
    assert parse_feed_tick(b"short") is None


class FakeAngelClient:
    def __init__(self, funds=None, positions=None, orders=None):
        self._funds, self._positions, self._orders = funds, positions or [], orders or []

    def funds(self):
        return self._funds

    def positions(self):
        return self._positions

    def order_book(self):
        return self._orders


def make_provider(client):
    return DashboardDataProvider(client)


def test_account_summary_combines_angel_one_data():
    provider = make_provider(FakeAngelClient(
        funds={"availablecash": "36986.26", "m2mrealized": "2340.00", "m2munrealized": "0.00", "utiliseddebits": "-2128.43"},
        positions=[{"tradingsymbol": "S", "exchange": "NFO", "netqty": "0", "avgnetprice": "0", "ltp": "10", "pnl": "5"}],
        orders=[{"transactiontype": "BUY", "orderid": "1", "status": "complete"}],
    ))

    summary = provider.get_account_summary()

    assert summary["mode"] == "live"
    assert summary["positions"][0]["pnl"] == 5.0
    assert summary["orders"]["statistics"]["total_completed_orders"] == 1
    assert summary["account"]["available_balance"] == 36986.26
    assert summary["account"]["realized_pnl"] == 5
    assert summary["account"]["mtm"] == 0
    assert summary["account"]["used_margin"] == -2128.43
    assert summary["account"]["source"] == "angelone"
    assert summary["account"]["broker_name"] == "angel"


def test_funds_accept_zero_balance_and_failures_are_not_mocked():
    zero = make_provider(FakeAngelClient(funds={"availablecash": "0"}))
    assert zero._fetch_account_info()["availableMargin"] == 0

    missing = make_provider(FakeAngelClient(funds={"net": "5"}))
    with pytest.raises(RuntimeError, match="Could not fetch funds from Angel One"):
        missing._fetch_account_info()


def test_net_balance_matches_the_broker_net_field():
    funds = {"availablecash": "41225.73", "net": "48933.5258", "utiliseddebits": "-7707.7958"}
    account = make_provider(FakeAngelClient(funds=funds))._fetch_account_info()
    assert account["net_balance"] == pytest.approx(48933.5258)
    assert account["availableMargin"] == pytest.approx(41225.73)

    no_net = make_provider(FakeAngelClient(funds={"availablecash": "10"}))._fetch_account_info()
    assert no_net["net_balance"] == 10


def test_position_tick_updates_active_position_and_account_pnl(tmp_path):
    provider = make_provider(FakeAngelClient())
    snapshot_path = tmp_path / "dashboard_data.json"
    snapshot_path.write_text(json.dumps({
        "timestamp": "2026-11-20T10:00:00",
        "positions": [
            {"symbol": "NIFTY26NOV25000CE", "exchange": "NFO", "quantity": "50", "ltp": 100, "pnl": 250},
            {"symbol": "FLAT", "exchange": "NSE", "quantity": "0", "ltp": 20, "pnl": 0},
        ],
        "account": {"mtm": 500, "pnl": 500},
    }))

    assert provider.write_position_tick("NIFTY26NOV25000CE", 103, str(snapshot_path))

    snapshot = json.loads(snapshot_path.read_text())
    assert snapshot["positions"][0]["ltp"] == 103
    assert snapshot["positions"][0]["pnl"] == 400
    assert snapshot["positions"][1]["ltp"] == 20
    assert snapshot["account"]["mtm"] == 650
    assert snapshot["account"]["pnl"] == 650
