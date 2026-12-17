"""Direct Angel One SmartAPI client: session handling, account reads and live-feed helpers."""

from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import re
import struct
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

import requests

logger = logging.getLogger("core.angel_client")

ROOT_URL = "https://apiconnect.angelone.in"
LOGIN_PATH = "/rest/auth/angelbroking/user/v1/loginByPassword"
TOKEN_PATH = "/rest/auth/angelbroking/jwt/v1/generateTokens"
POSITION_PATH = "/rest/secure/angelbroking/order/v1/getPosition"
ORDER_BOOK_PATH = "/rest/secure/angelbroking/order/v1/getOrderBook"
FUNDS_PATH = "/rest/secure/angelbroking/user/v1/getRMS"
LTP_PATH = "/rest/secure/angelbroking/order/v1/getLtpData"
PLACE_ORDER_PATH = "/rest/secure/angelbroking/order/v1/placeOrder"
MODIFY_ORDER_PATH = "/rest/secure/angelbroking/order/v1/modifyOrder"
CANCEL_ORDER_PATH = "/rest/secure/angelbroking/order/v1/cancelOrder"
CANDLE_PATH = "/rest/secure/angelbroking/historical/v1/getCandleData"

MARKET_FEED_URL = "wss://smartapisocket.angelone.in/smart-stream"
ORDER_UPDATE_URL = "wss://tns.angelone.in/smart-order-update"

DEFAULT_SESSION_FILE = Path(__file__).resolve().parent.parent / "data" / ".angel_session.json"
# Angel One limits account reads to about one request per second; quotes,
# candles and order calls allow several per second.
MIN_REQUEST_SPACING_SECONDS = 1.1
REQUEST_SPACING_SECONDS = {
    LTP_PATH: 0.15,
    PLACE_ORDER_PATH: 0.15,
    MODIFY_ORDER_PATH: 0.15,
    CANCEL_ORDER_PATH: 0.15,
    CANDLE_PATH: 0.4,
}
LOGIN_RETRY_COOLDOWN_SECONDS = 60
SESSION_EXPIRY_MARGIN_SECONDS = 300
REQUEST_TIMEOUT_SECONDS = 15

AUTH_ERROR_CODES = {"AG8001", "AG8002", "AG8003", "AB8050", "AB8051"}
RATE_LIMIT_ERROR_CODES = {"AB1019", "AB2001"}
SHARED_ACCOUNT_READ_PATHS = {POSITION_PATH, ORDER_BOOK_PATH, FUNDS_PATH}

EXCHANGE_TYPES = {
    "NSE": 1,
    "NFO": 2,
    "BSE": 3,
    "BFO": 4,
    "MCX": 5,
    "NCDEX": 7,
    "CDS": 13,
}
_EXCHANGE_NAMES = {value: key for key, value in EXCHANGE_TYPES.items()}

PRODUCT_MAP = {
    "INTRADAY": "MIS",
    "DELIVERY": "CNC",
    "CARRYFORWARD": "NRML",
    "MARGIN": "NRML",
}
ANGEL_PRODUCTS = {"MIS": "INTRADAY", "CNC": "DELIVERY", "NRML": "CARRYFORWARD"}
ORDER_TYPE_MAP = {
    "MARKET": "MARKET",
    "LIMIT": "LIMIT",
    "STOPLOSS_LIMIT": "SL",
    "STOPLOSS_MARKET": "SL-M",
}
_OPEN_STATUSES = {
    "open",
    "open pending",
    "modified",
    "modify pending",
    "modify validation pending",
    "not modified",
    "not cancelled",
    "cancel pending",
    "put order req received",
    "validation pending",
    "after market order req received",
    "amo submitted",
}


class AngelError(Exception):
    """Base error for Angel One interactions."""


class AngelAuthError(AngelError):
    """Login failed or the session could not be established."""


class AngelAPIError(AngelError):
    def __init__(self, message: str, errorcode: str = "") -> None:
        super().__init__(f"{message} ({errorcode})" if errorcode else message)
        self.message = message
        self.errorcode = errorcode


@dataclass(frozen=True)
class AngelCredentials:
    api_key: str
    client_code: str
    pin: str
    totp_secret: str

    @classmethod
    def from_env(cls, environ: Optional[dict[str, str]] = None) -> "AngelCredentials":
        source = os.environ if environ is None else environ
        values = {
            "ANGEL_API_KEY": source.get("ANGEL_API_KEY", "").strip(),
            "ANGEL_CLIENT_CODE": source.get("ANGEL_CLIENT_CODE", "").strip(),
            "ANGEL_PIN": source.get("ANGEL_PIN", "").strip(),
            "ANGEL_TOTP_SECRET": source.get("ANGEL_TOTP_SECRET", "").strip(),
        }
        missing = [name for name, value in values.items() if not value or "YOUR_" in value.upper()]
        if missing:
            raise RuntimeError(
                f"Angel One credentials are missing or still placeholders: {', '.join(missing)}."
            )
        return cls(
            api_key=values["ANGEL_API_KEY"],
            client_code=values["ANGEL_CLIENT_CODE"],
            pin=values["ANGEL_PIN"],
            totp_secret=values["ANGEL_TOTP_SECRET"].replace(" ", ""),
        )


@dataclass(frozen=True)
class AngelSession:
    client_code: str
    jwt_token: str
    refresh_token: str
    feed_token: str
    expires_at: float

    def is_valid(self, now: float) -> bool:
        return bool(self.jwt_token) and now < self.expires_at - SESSION_EXPIRY_MARGIN_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "client_code": self.client_code,
            "jwt_token": self.jwt_token,
            "refresh_token": self.refresh_token,
            "feed_token": self.feed_token,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> Optional["AngelSession"]:
        if not isinstance(payload, dict):
            return None
        try:
            return cls(
                client_code=str(payload["client_code"]),
                jwt_token=str(payload["jwt_token"]),
                refresh_token=str(payload.get("refresh_token") or ""),
                feed_token=str(payload.get("feed_token") or ""),
                expires_at=float(payload["expires_at"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


def _jwt_expiry(token: str, fallback: float) -> float:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, ValueError, KeyError, TypeError):
        return fallback


class SessionStore:
    """Shares one Angel One session between processes so they do not log each other out."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path or os.getenv("ANGEL_SESSION_FILE") or DEFAULT_SESSION_FILE)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    def load(self) -> Optional[AngelSession]:
        try:
            return AngelSession.from_dict(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            return None

    def save(self, session: AngelSession) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(session.to_dict(), handle)
        os.replace(temporary, self.path)

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _generate_totp(secret: str) -> str:
    try:
        import pyotp  # type: ignore
    except ImportError as exc:
        raise RuntimeError("pyotp is not installed. Install it with `pip install pyotp`.") from exc
    return pyotp.TOTP(secret).now()


_public_ip_cache: Optional[str] = None


def _public_ip() -> str:
    global _public_ip_cache
    configured = os.getenv("ANGEL_PUBLIC_IP", "").strip()
    if configured:
        return configured
    if _public_ip_cache is None:
        try:
            _public_ip_cache = requests.get("https://api.ipify.org", timeout=5).text.strip()
        except requests.RequestException:
            _public_ip_cache = "127.0.0.1"
    return _public_ip_cache


class AngelOneClient:
    """Thread- and process-safe Angel One REST client with automatic session renewal."""

    def __init__(
        self,
        credentials: AngelCredentials,
        store: Optional[SessionStore] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        totp: Callable[[str], str] = _generate_totp,
        public_ip: Callable[[], str] = _public_ip,
    ) -> None:
        self.credentials = credentials
        self.store = store or SessionStore()
        self._clock = clock
        self._sleep = sleep
        self._totp = totp
        self._public_ip = public_ip
        self._session: Optional[AngelSession] = None
        self._session_lock = threading.Lock()
        self._throttle_lock = threading.Lock()
        self._last_request: dict[str, float] = {}
        self._login_blocked_until = 0.0

    @classmethod
    def from_env(cls) -> "AngelOneClient":
        return cls(AngelCredentials.from_env())

    def _headers(self, token: Optional[str]) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": os.getenv("ANGEL_LOCAL_IP", "127.0.0.1"),
            "X-ClientPublicIP": self._public_ip(),
            "X-MACAddress": os.getenv(
                "ANGEL_MAC_ADDRESS", ":".join(re.findall("..", "%012x" % uuid.getnode()))
            ),
            "X-PrivateKey": self.credentials.api_key,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _post(self, path: str, payload: dict[str, Any], token: Optional[str] = None) -> dict[str, Any]:
        response = requests.post(
            ROOT_URL + path,
            json=payload,
            headers=self._headers(token),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        return self._parse(response)

    @staticmethod
    def _parse(response: requests.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise AngelAPIError(f"Angel One returned a non-JSON response (HTTP {response.status_code}).") from exc
        if not isinstance(payload, dict):
            raise AngelAPIError("Angel One returned an unexpected response.")
        payload.setdefault("_http_status", response.status_code)
        return payload

    @staticmethod
    def _is_auth_failure(payload: dict[str, Any]) -> bool:
        message = str(payload.get("message") or "").lower()
        return (
            payload.get("_http_status") in (401, 403)
            or str(payload.get("errorcode") or "") in AUTH_ERROR_CODES
            or "invalid token" in message
            or "token has expired" in message
        )

    @staticmethod
    def _is_rate_limited(payload: dict[str, Any]) -> bool:
        message = str(payload.get("message") or "").lower()
        return (
            str(payload.get("errorcode") or "") in RATE_LIMIT_ERROR_CODES
            or "exceeding access rate" in message
            or "too many requests" in message
        )

    def _session_from_login_data(self, data: dict[str, Any], previous_refresh: str = "") -> AngelSession:
        jwt_token = str(data.get("jwtToken") or "").removeprefix("Bearer ").strip()
        if not jwt_token:
            raise AngelAuthError("Angel One did not return a session token.")
        return AngelSession(
            client_code=self.credentials.client_code,
            jwt_token=jwt_token,
            refresh_token=str(data.get("refreshToken") or previous_refresh),
            feed_token=str(data.get("feedToken") or ""),
            expires_at=_jwt_expiry(jwt_token, self._clock() + 3600),
        )

    def _login(self) -> AngelSession:
        now = self._clock()
        if now < self._login_blocked_until:
            raise AngelAuthError("Angel One login is paused after a recent failure; retrying shortly.")
        try:
            payload = self._post(
                LOGIN_PATH,
                {
                    "clientcode": self.credentials.client_code,
                    "password": self.credentials.pin,
                    "totp": self._totp(self.credentials.totp_secret),
                },
            )
            if payload.get("status") is not True or not isinstance(payload.get("data"), dict):
                raise AngelAuthError(
                    f"Angel One login failed: {payload.get('message') or 'unknown error'}"
                    f" ({payload.get('errorcode') or 'no code'})"
                )
            session = self._session_from_login_data(payload["data"])
        except (requests.RequestException, AngelAuthError, RuntimeError) as exc:
            self._login_blocked_until = self._clock() + LOGIN_RETRY_COOLDOWN_SECONDS
            if isinstance(exc, (AngelAuthError, RuntimeError)):
                raise
            raise AngelAuthError(f"Angel One login request failed: {exc}") from exc
        logger.info("Angel One login succeeded for client %s", self.credentials.client_code)
        return session

    def _refresh(self, session: AngelSession) -> Optional[AngelSession]:
        if not session.refresh_token:
            return None
        try:
            payload = self._post(
                TOKEN_PATH, {"refreshToken": session.refresh_token}, token=session.jwt_token
            )
            if payload.get("status") is not True or not isinstance(payload.get("data"), dict):
                return None
            return self._session_from_login_data(payload["data"], session.refresh_token)
        except (requests.RequestException, AngelError):
            return None

    def get_session(self, rejected_token: Optional[str] = None) -> AngelSession:
        """Return a usable session, renewing it if it is near expiry or was rejected."""
        with self._session_lock:
            current = self._session or self.store.load()
            if self._usable(current, rejected_token):
                self._session = current
                return current

            with self.store.exclusive():
                stored = self.store.load()
                if self._usable(stored, rejected_token):
                    self._session = stored
                    return stored
                base = stored or current
                session = self._refresh(base) if base and base.client_code == self.credentials.client_code else None
                if session is None:
                    session = self._login()
                self.store.save(session)
                self._session = session
                return session

    def _usable(self, session: Optional[AngelSession], rejected_token: Optional[str]) -> bool:
        return (
            session is not None
            and session.client_code == self.credentials.client_code
            and session.is_valid(self._clock())
            and session.jwt_token != rejected_token
        )

    def _throttle(self, path: str) -> None:
        spacing = REQUEST_SPACING_SECONDS.get(path, MIN_REQUEST_SPACING_SECONDS)
        with self._throttle_lock:
            if path in SHARED_ACCOUNT_READ_PATHS:
                try:
                    self._throttle_shared_account_read(spacing)
                    self._last_request[path] = self._clock()
                    return
                except OSError as exc:
                    logger.warning("Shared broker-read throttle unavailable; using local throttle: %s", exc)

            wait = self._last_request.get(path, 0.0) + spacing - self._clock()
            if wait > 0:
                self._sleep(wait)
            self._last_request[path] = self._clock()

    def _throttle_shared_account_read(self, spacing: float) -> None:
        state_path = self.store.path.with_name(self.store.path.name + ".account-read-throttle.json")
        lock_path = self.store.path.with_name(self.store.path.name + ".account-read-throttle.lock")
        state_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    if not isinstance(state, dict):
                        state = {}
                except FileNotFoundError:
                    state = {}
                except json.JSONDecodeError:
                    state = {}

                now = self._clock()
                next_allowed = float(state.get("next_account_read", 0.0))
                if now < next_allowed:
                    self._sleep(next_allowed - now)
                    now = max(self._clock(), next_allowed)
                state["next_account_read"] = now + spacing
                temporary_path = state_path.with_name(state_path.name + ".tmp")
                temporary_path.write_text(json.dumps(state), encoding="utf-8")
                os.replace(temporary_path, state_path)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _secure_request(self, method: str, path: str, payload: Optional[dict[str, Any]] = None) -> Any:
        """Call an authenticated endpoint.

        Only rejected requests are retried (expired token, rate limit), so an
        order is never sent twice. Network failures are raised to the caller.
        """
        session = self.get_session()
        spacing = REQUEST_SPACING_SECONDS.get(path, MIN_REQUEST_SPACING_SECONDS)
        for attempt in range(3):
            self._throttle(path)
            try:
                response = requests.request(
                    method,
                    ROOT_URL + path,
                    json=payload if method == "POST" else None,
                    headers=self._headers(session.jwt_token),
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                raise AngelAPIError(f"Angel One request failed: {exc}") from exc
            result = self._parse(response)
            if result.get("status") is True:
                return result.get("data")
            if self._is_auth_failure(result) and attempt == 0:
                session = self.get_session(rejected_token=session.jwt_token)
                continue
            if self._is_rate_limited(result) and attempt < 2:
                self._sleep(max(spacing, MIN_REQUEST_SPACING_SECONDS))
                continue
            raise AngelAPIError(str(result.get("message") or "request failed"), str(result.get("errorcode") or ""))
        raise AngelAPIError("Angel One request did not succeed after retries.")

    def positions(self) -> list[dict[str, Any]]:
        data = self._secure_request("GET", POSITION_PATH)
        return data if isinstance(data, list) else []

    def order_book(self) -> list[dict[str, Any]]:
        data = self._secure_request("GET", ORDER_BOOK_PATH)
        return data if isinstance(data, list) else []

    def funds(self) -> dict[str, Any]:
        data = self._secure_request("GET", FUNDS_PATH)
        if not isinstance(data, dict):
            raise AngelAPIError("Angel One returned invalid funds data.")
        return data

    def ltp(self, exchange: str, trading_symbol: str, token: str) -> dict[str, Any]:
        data = self._secure_request(
            "POST",
            LTP_PATH,
            {"exchange": exchange, "tradingsymbol": trading_symbol, "symboltoken": token},
        )
        return data if isinstance(data, dict) else {}

    def candles(
        self, exchange: str, token: str, interval: str, from_date: str, to_date: str
    ) -> list[list[Any]]:
        data = self._secure_request(
            "POST",
            CANDLE_PATH,
            {
                "exchange": exchange,
                "symboltoken": token,
                "interval": interval,
                "fromdate": from_date,
                "todate": to_date,
            },
        )
        return data if isinstance(data, list) else []

    def place_order(self, params: dict[str, Any]) -> dict[str, Any]:
        data = self._secure_request("POST", PLACE_ORDER_PATH, params)
        return data if isinstance(data, dict) else {}

    def modify_order(self, params: dict[str, Any]) -> dict[str, Any]:
        data = self._secure_request("POST", MODIFY_ORDER_PATH, params)
        return data if isinstance(data, dict) else {}

    def cancel_order(self, order_id: str, variety: str) -> dict[str, Any]:
        data = self._secure_request("POST", CANCEL_ORDER_PATH, {"variety": variety, "orderid": order_id})
        return data if isinstance(data, dict) else {}

    def feed_credentials(self) -> dict[str, str]:
        """Headers needed to open the market-data and order-update websockets."""
        session = self.get_session()
        if not session.feed_token:
            raise AngelAuthError("Angel One session has no feed token.")
        return {
            "Authorization": f"Bearer {session.jwt_token}",
            "x-api-key": self.credentials.api_key,
            "x-client-code": self.credentials.client_code,
            "x-feed-token": session.feed_token,
        }


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalize_position(raw: dict[str, Any]) -> dict[str, Any]:
    pnl = raw.get("pnl")
    if pnl is None or pnl == "":
        pnl = _number(raw.get("realised")) + _number(raw.get("unrealised"))
    average_price = raw.get("avgnetprice")
    if average_price is None or average_price == "":
        average_price = raw.get("netprice")
    return {
        "symbol": str(raw.get("tradingsymbol") or ""),
        "exchange": str(raw.get("exchange") or ""),
        "product": PRODUCT_MAP.get(str(raw.get("producttype") or "").upper(), str(raw.get("producttype") or "")),
        "quantity": int(_number(raw.get("netqty"))),
        "average_price": _number(average_price),
        "ltp": _number(raw.get("ltp")),
        "pnl": _number(pnl),
        "symboltoken": str(raw.get("symboltoken") or ""),
    }


def map_order_status(raw: dict[str, Any]) -> str:
    status = str(raw.get("status") or raw.get("orderstatus") or "").strip().lower()
    if status in _OPEN_STATUSES:
        return "open"
    if status in ("canceled", "cancelled"):
        return "cancelled"
    return status


def normalize_order(raw: dict[str, Any]) -> dict[str, Any]:
    order_type = str(raw.get("ordertype") or "").upper()
    average_price = _number(raw.get("averageprice"))
    return {
        "action": str(raw.get("transactiontype") or "").upper(),
        "symbol": str(raw.get("tradingsymbol") or ""),
        "exchange": str(raw.get("exchange") or ""),
        "orderid": str(raw.get("orderid") or ""),
        "product": PRODUCT_MAP.get(str(raw.get("producttype") or "").upper(), str(raw.get("producttype") or "")),
        "quantity": int(_number(raw.get("quantity"))),
        "price": _number(raw.get("price")),
        "pricetype": ORDER_TYPE_MAP.get(order_type, order_type),
        "trigger_price": _number(raw.get("triggerprice")),
        "order_status": map_order_status(raw),
        "timestamp": str(raw.get("updatetime") or raw.get("exchtime") or ""),
        "average_price": average_price if average_price > 0 else None,
        "filled_quantity": int(_number(raw.get("filledshares"))),
    }


def normalize_order_book(raw_orders: list[dict[str, Any]]) -> dict[str, Any]:
    orders = [normalize_order(order) for order in raw_orders if isinstance(order, dict)]
    return {
        "orders": orders,
        "statistics": {
            "total_buy_orders": sum(1 for order in orders if order["action"] == "BUY"),
            "total_sell_orders": sum(1 for order in orders if order["action"] == "SELL"),
            "total_completed_orders": sum(1 for order in orders if order["order_status"] == "complete"),
            "total_open_orders": sum(
                1 for order in orders if order["order_status"] in ("open", "trigger pending")
            ),
            "total_rejected_orders": sum(1 for order in orders if order["order_status"] == "rejected"),
        },
    }


def parse_feed_tick(packet: bytes) -> Optional[tuple[int, str, float]]:
    """Decode an Angel One LTP packet into (exchange_type, token, price)."""
    if len(packet) < 51:
        return None
    exchange_type = packet[1]
    token = packet[2:27].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
    (price,) = struct.unpack_from("<q", packet, 43)
    divisor = 10_000_000 if exchange_type == EXCHANGE_TYPES["CDS"] else 100
    return exchange_type, token, price / divisor


def exchange_name(exchange_type: int) -> str:
    return _EXCHANGE_NAMES.get(exchange_type, "")
