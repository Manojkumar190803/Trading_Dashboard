#!/usr/bin/env python3
"""
Export Angel One account data for the React dashboard.

Runs as a daemon that keeps logs/dashboard_data.json current from Angel One's
REST API, applies live price ticks to open positions, and refreshes the
snapshot when an order changes state.
"""

import json
import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import websocket

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent))

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

from core.angel_client import (
    EXCHANGE_TYPES,
    MARKET_FEED_URL,
    ORDER_UPDATE_URL,
    AngelError,
    AngelOneClient,
    parse_feed_tick,
)
from core.dashboard_data import DashboardDataProvider

(Path(__file__).parent / "logs").mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        RotatingFileHandler(
            Path(__file__).parent / 'logs' / 'dashboard_export.log',
            maxBytes=10 * 1024 * 1024,
            backupCount=3,
        ),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("dashboard_export")
SNAPSHOT_PATH = Path(__file__).parent / "logs" / "dashboard_data.json"
HEARTBEAT_SECONDS = 10
CREDENTIAL_RETRY_SECONDS = 60
ORDER_REFRESH_MIN_SECONDS = 2
SETTLED_ORDER_STATUSES = {"complete", "cancelled", "canceled", "rejected"}


def _active_position_subscriptions() -> dict[tuple[str, str], str]:
    """Map (symbol, exchange) to the feed token of each open position."""
    try:
        data = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    subscriptions = {}
    for position in data.get("positions") or []:
        if not isinstance(position, dict):
            continue
        symbol = str(position.get("symbol") or "").strip()
        exchange = str(position.get("exchange") or "").strip().upper()
        token = str(position.get("symboltoken") or "").strip()
        quantity = 0.0
        for key in ("netqty", "net_qty", "quantity", "qty"):
            try:
                quantity = float(position.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if quantity != 0:
                break
        if symbol and exchange and token and quantity != 0:
            subscriptions[(symbol, exchange)] = token
    return subscriptions


def _header_list(headers: dict[str, str]) -> list[str]:
    return [f"{name}: {value}" for name, value in headers.items()]


def _feed_request(action: int, tokens: set[tuple[int, str]]) -> str:
    by_exchange: dict[int, list[str]] = {}
    for exchange_type, token in sorted(tokens):
        by_exchange.setdefault(exchange_type, []).append(token)
    return json.dumps({
        "correlationID": "dashboard",
        "action": action,
        "params": {
            "mode": 1,
            "tokenList": [
                {"exchangeType": exchange_type, "tokens": exchange_tokens}
                for exchange_type, exchange_tokens in by_exchange.items()
            ],
        },
    })


def _log_feed_failure(name: str, exc: Exception) -> None:
    if isinstance(exc, AngelError):
        logger.error("%s unavailable: %s", name, exc)
    else:
        logger.exception("%s disconnected; reconnecting", name)


def _market_feed_worker(
    provider: DashboardDataProvider,
    client: AngelOneClient,
    stop_event: threading.Event,
) -> None:
    """Stream last-traded prices for open positions into the snapshot."""
    while not stop_event.is_set():
        connection = None
        try:
            connection = websocket.create_connection(
                MARKET_FEED_URL, header=_header_list(client.feed_credentials()), timeout=10
            )
            connection.settimeout(1)
            logger.info("Connected to Angel One market feed for active-position ticks")
            subscribed: dict[tuple[int, str], tuple[str, str]] = {}
            next_reconcile = 0.0
            next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS

            while not stop_event.is_set():
                now = time.monotonic()
                if now >= next_reconcile:
                    wanted = {}
                    for (symbol, exchange), token in _active_position_subscriptions().items():
                        exchange_type = EXCHANGE_TYPES.get(exchange)
                        if exchange_type:
                            wanted[(exchange_type, token)] = (symbol, exchange)
                    added = set(wanted) - set(subscribed)
                    removed = set(subscribed) - set(wanted)
                    if added:
                        connection.send(_feed_request(1, added))
                    if removed:
                        connection.send(_feed_request(0, removed))
                    subscribed = wanted
                    next_reconcile = now + 5

                if now >= next_heartbeat:
                    connection.send("ping")
                    next_heartbeat = now + HEARTBEAT_SECONDS

                try:
                    message = connection.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not isinstance(message, (bytes, bytearray)):
                    continue
                tick = parse_feed_tick(bytes(message))
                if tick is None:
                    continue
                exchange_type, token, price = tick
                target = subscribed.get((exchange_type, token))
                if target is not None and price > 0:
                    provider.write_position_tick(target[0], price, exchange=target[1])
        except Exception as exc:
            if not stop_event.is_set():
                _log_feed_failure("Angel One market feed", exc)
        finally:
            if connection is not None:
                connection.close()
        stop_event.wait(5)


def _order_update_worker(
    provider: DashboardDataProvider,
    client: AngelOneClient,
    stop_event: threading.Event,
) -> None:
    """Refresh the snapshot whenever Angel One reports an order change."""
    while not stop_event.is_set():
        connection = None
        try:
            connection = websocket.create_connection(
                ORDER_UPDATE_URL, header=_header_list(client.feed_credentials()), timeout=10
            )
            connection.settimeout(1)
            logger.info("Connected to Angel One order-update feed")
            last_refresh = 0.0
            next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS

            while not stop_event.is_set():
                now = time.monotonic()
                if now >= next_heartbeat:
                    connection.send("ping")
                    next_heartbeat = now + HEARTBEAT_SECONDS
                try:
                    message = connection.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                try:
                    payload = json.loads(message)
                except (TypeError, ValueError):
                    continue
                order = payload.get("orderData") if isinstance(payload, dict) else None
                if not isinstance(order, dict):
                    continue
                fields = {str(key).lower(): value for key, value in order.items()}
                status = str(fields.get("orderstatus") or fields.get("status") or "").lower()
                try:
                    filled = float(fields.get("filledshares") or 0)
                except (TypeError, ValueError):
                    filled = 0.0
                if (status in SETTLED_ORDER_STATUSES or filled > 0) and now - last_refresh >= ORDER_REFRESH_MIN_SECONDS:
                    try:
                        provider.write_dashboard_json()
                        last_refresh = now
                    except Exception:
                        logger.exception("Could not refresh dashboard after an order update")
        except Exception as exc:
            if not stop_event.is_set():
                _log_feed_failure("Angel One order feed", exc)
        finally:
            if connection is not None:
                connection.close()
        stop_event.wait(5)


def _create_provider(stop_event: threading.Event) -> Optional[DashboardDataProvider]:
    """Wait for valid Angel One credentials instead of crashing the container."""
    while not stop_event.is_set():
        try:
            return DashboardDataProvider.from_env()
        except RuntimeError as exc:
            logger.error("%s Retrying in %ss.", exc, CREDENTIAL_RETRY_SECONDS)
            stop_event.wait(CREDENTIAL_RETRY_SECONDS)
            load_dotenv(Path(__file__).parent / ".env", override=True)
    return None


def main(interval: int = 120):
    """
    Continuously export dashboard data.

    Args:
        interval: Snapshot interval in seconds while no position is active
    """
    active_interval = max(5, int(os.getenv("ACTIVE_EXPORT_INTERVAL", "30")))
    logger.info(
        "Starting dashboard export daemon - flat_interval=%ss active_interval=%ss",
        interval,
        active_interval,
    )

    stop_event = threading.Event()
    provider = _create_provider(stop_event)
    if provider is None:
        return
    for worker in (_market_feed_worker, _order_update_worker):
        threading.Thread(
            target=worker, args=(provider, provider.client, stop_event), daemon=True
        ).start()

    try:
        while True:
            try:
                provider.write_dashboard_json()
            except Exception:
                logger.exception("Could not export Angel One dashboard data")
            active = bool(_active_position_subscriptions())
            time.sleep(active_interval if active else interval)
    except KeyboardInterrupt:
        logger.info("Dashboard export daemon stopped")
        stop_event.set()
    except Exception as e:
        logger.error(f"Dashboard export daemon error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    interval = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.getenv("EXPORT_INTERVAL", "120"))
    main(interval)
