from __future__ import annotations

import logging
import fcntl
import hashlib
import json
import os
import re
import threading
import time as time_module
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional

import pandas as pd

from core.angel_client import (
    ANGEL_PRODUCTS,
    AngelOneClient,
    normalize_order_book,
    normalize_position,
)
from core.angel_instruments import Instrument, InstrumentMaster
from core.models import OrderSide

logger = logging.getLogger("core.broker")

# Angel One allows about 3 candle requests per second across the account.
HISTORY_REQUEST_SPACING_SECONDS = 0.5
HISTORY_INTERVALS = {
    "1m": "ONE_MINUTE",
    "3m": "THREE_MINUTE",
    "5m": "FIVE_MINUTE",
    "10m": "TEN_MINUTE",
    "15m": "FIFTEEN_MINUTE",
    "30m": "THIRTY_MINUTE",
    "1h": "ONE_HOUR",
    "d": "ONE_DAY",
    "1d": "ONE_DAY",
}


def _is_rate_limit_error(value: object) -> bool:
    text = str(value).lower().replace("-", " ")
    return any(
        marker in text
        for marker in (
            "429",
            "too many requests",
            "rate limit",
            "rate exceeded",
            "exceeding access rate",
            "throttl",
        )
    )


class BrokerInterface:
    """Abstract broker — subclass and implement for your broker API."""

    is_replay = False
    requires_position_reconciliation = False

    def get_ltp(self, symbol: str) -> float:
        raise NotImplementedError

    def get_position_book(self) -> list[dict[str, object]]:
        raise NotImplementedError

    def get_order_status(self, order_id: str) -> dict[str, object]:
        raise NotImplementedError

    def get_open_orders(self) -> Optional[list[dict[str, object]]]:
        raise NotImplementedError

    def cancel_order(self, order_id: str) -> bool:
        raise NotImplementedError

    def place_stop_limit_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> str:
        raise NotImplementedError

    def modify_stop_limit_order(
        self,
        order_id: str,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> bool:
        raise NotImplementedError

    def place_market_order(self, symbol: str, side: OrderSide, quantity: int) -> str:
        raise NotImplementedError

    def simulate_stop_limit_fill(
        self,
        symbol: str,
        trigger_price: float,
        limit_price: float,
    ) -> Optional[float]:
        """Return a simulated fill price for replay, or None when unfilled."""
        return None

    def resolve_nearest_expiry(
        self,
        index_symbol: str,
        trade_day: date,
        atm_strike: int,
        strike_step: int,
        preferred_weekday: Optional[int] = None,
        expiry_policy: str = "weekly",
    ) -> Optional[date]:
        """Return nearest tradable expiry date for an option root, if available."""
        return None

    def fetch_option_chain(
        self,
        underlying: str,
        exchange: str,
        expiry_date: str,
    ) -> Optional[dict[str, object]]:
        """Return an option chain when the broker supports contract discovery."""
        return None

    def search_symbols(
        self,
        query: str,
        exchange: str,
    ) -> list[dict[str, object]]:
        """Return symbol-master matches when the broker supports symbol search."""
        raise NotImplementedError("Broker does not support symbol search")


class ConsoleBroker(BrokerInterface):
    """Prints orders to stdout; useful for dry-run verification."""

    def __init__(self, ltp_fallback: float = 100.0) -> None:
        self.ltp_fallback = ltp_fallback

    def get_ltp(self, symbol: str) -> float:
        print(f"[BROKER] get_ltp {symbol} -> {self.ltp_fallback}")
        return self.ltp_fallback

    def get_position_book(self) -> list[dict[str, object]]:
        return []

    def get_order_status(self, order_id: str) -> dict[str, object]:
        return {
            "order_status": "complete",
            "orderid": order_id,
            "price": self.ltp_fallback,
            "average_price": self.ltp_fallback,
        }

    def get_open_orders(self) -> Optional[list[dict[str, object]]]:
        return []

    def cancel_order(self, order_id: str) -> bool:
        return True

    def place_stop_limit_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> str:
        oid = f"SL-L-{symbol}-{side}-{quantity}"
        print(
            f"[BROKER] place_stop_limit_order "
            f"symbol={symbol} side={side} qty={quantity} "
            f"trigger={trigger_price:.2f} limit={limit_price:.2f} id={oid}"
        )
        return oid

    def place_market_order(self, symbol: str, side: OrderSide, quantity: int) -> str:
        oid = f"MKT-{symbol}-{side}-{quantity}"
        print(f"[BROKER] place_market_order symbol={symbol} side={side} qty={quantity} id={oid}")
        return oid

    def modify_stop_limit_order(
        self,
        order_id: str,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> bool:
        print(
            f"[BROKER] modify_stop_limit_order id={order_id} symbol={symbol} "
            f"side={side} qty={quantity} trigger={trigger_price:.2f} limit={limit_price:.2f}"
        )
        return True


class AngelOneBroker(BrokerInterface):
    """BrokerInterface backed directly by Angel One's SmartAPI."""

    requires_position_reconciliation = True

    def __init__(
        self,
        client: Optional[AngelOneClient] = None,
        instruments: Optional[InstrumentMaster] = None,
        strategy_tag: str = "HD_Strategy",
        product: str = "MIS",
        exchange_options: str = "NFO",
        dry_run: bool = True,
    ) -> None:
        self.client = client if client is not None else AngelOneClient.from_env()
        self._instruments = instruments
        client_code = getattr(getattr(self.client, "credentials", None), "client_code", "angel")
        self._history_gate_key = hashlib.sha256(f"angel|{client_code}".encode()).hexdigest()[:20]
        self.strategy_tag = strategy_tag
        self.product = product
        self.exchange_options = exchange_options
        self.dry_run = dry_run
        self.position_book_available = False
        self._quote_rate_limit_streak = 0
        self._quote_retry_after = 0.0
        self._history_rate_limit_streak = 0
        self._history_retry_after = 0.0
        self._nearest_expiry_cache: dict[tuple[str, str, int, int, str, str], Optional[date]] = {}
        logger.info(
            "AngelOneBroker initialized product=%s dry_run=%s",
            product, dry_run,
        )

    @property
    def instruments(self) -> InstrumentMaster:
        if self._instruments is None:
            self._instruments = InstrumentMaster.load()
        return self._instruments

    def _infer_exchange(self, symbol: str) -> str:
        if symbol.endswith("CE") or symbol.endswith("PE"):
            return self.exchange_options
        upper = symbol.upper()
        if "SENSEX" in upper:
            return "BSE_INDEX"
        return "NSE_INDEX"

    def _resolve(self, symbol: str, exchange: Optional[str] = None) -> Instrument:
        name = symbol.split(":", 1)[-1].removesuffix("-INDEX")
        instrument = self.instruments.resolve(name, exchange or self._infer_exchange(name))
        if instrument is None:
            raise LookupError(f"{symbol} is not in the Angel One instrument master")
        return instrument

    def resolve_nearest_expiry(
        self,
        index_symbol: str,
        trade_day: date,
        atm_strike: int,
        strike_step: int,
        preferred_weekday: Optional[int] = None,
        expiry_policy: str = "weekly",
    ) -> Optional[date]:
        """Pick the nearest listed expiry after the trade day.

        The trade day itself is excluded because these strategies carry the
        selected contract into the session and must not select an expiry that
        expires today. Monthly policy only considers each month's last expiry.
        """
        root = (index_symbol or "").upper().strip()
        policy = (expiry_policy or "weekly").strip().lower()
        key = (
            root,
            trade_day.isoformat(),
            int(atm_strike),
            int(strike_step),
            self.exchange_options,
            policy,
        )
        if key in self._nearest_expiry_cache:
            return self._nearest_expiry_cache[key]

        expiries = [
            expiry for expiry in self.instruments.option_expiries(root, self.exchange_options)
            if expiry > trade_day
        ]
        if policy == "monthly":
            month_ends: dict[tuple[int, int], date] = {}
            for expiry in expiries:
                month_ends[(expiry.year, expiry.month)] = expiry
            expiries = sorted(month_ends.values())

        strikes = {atm_strike - strike_step, atm_strike, atm_strike + strike_step}
        for expiry in expiries:
            listed = {
                option.strike for option in self.instruments.options(root, self.exchange_options)
                if option.expiry == expiry
            }
            if listed & strikes:
                self._nearest_expiry_cache[key] = expiry
                logger.info("nearest expiry resolved for %s: %s", root, expiry)
                return expiry

        logger.warning(
            "Could not resolve nearest expiry for %s around strike=%s; using fallback expiry logic",
            root,
            atm_strike,
        )
        self._nearest_expiry_cache[key] = None
        return None

    def _record_quote_rate_limit(self, symbol: str, message: str) -> None:
        self._quote_rate_limit_streak += 1
        delay = min(5.0 * (2 ** (self._quote_rate_limit_streak - 1)), 60.0)
        self._quote_retry_after = time_module.monotonic() + delay
        logger.warning(
            "quotes(%s) rate-limited; suppressing quote requests for %.1fs: %s",
            symbol,
            delay,
            message,
        )

    def _clear_quote_rate_limit(self) -> None:
        self._quote_rate_limit_streak = 0
        self._quote_retry_after = 0.0

    def get_ltp(self, symbol: str) -> float:
        quote_symbol = symbol.split(":", 1)[-1].removesuffix("-INDEX")
        if time_module.monotonic() < self._quote_retry_after:
            return 0.0
        try:
            instrument = self._resolve(symbol)
        except LookupError as exc:
            logger.warning("quotes(%s) error: %s", quote_symbol, exc)
            return 0.0

        try:
            data = self.client.ltp(instrument.exchange, instrument.symbol, instrument.token)
        except Exception as exc:
            if _is_rate_limit_error(exc):
                self._record_quote_rate_limit(quote_symbol, str(exc))
                return 0.0
            logger.warning("quotes(%s) error: %s", quote_symbol, exc)
            return 0.0

        ltp = data.get("ltp") if isinstance(data, dict) else None
        if ltp is not None:
            self._clear_quote_rate_limit()
            return round(float(ltp), 2)
        logger.warning("quotes(%s) unexpected response: %s", quote_symbol, data)
        return 0.0

    def search_symbols(
        self,
        query: str,
        exchange: str,
    ) -> list[dict[str, object]]:
        """Return option contracts matching '<ROOT> [STRIKE] [CE|PE]' from the instrument master."""
        words = (query or "").upper().split()
        side = next((word for word in words if word in ("CE", "PE")), None)
        strike = next((float(word) for word in words if re.fullmatch(r"\d+(\.\d+)?", word)), None)
        roots = [word for word in words if word not in ("CE", "PE") and word != str(strike)]
        if not roots:
            return []
        rows = []
        for option in self.instruments.options(roots[0], exchange):
            if side and option.option_type != side:
                continue
            if strike is not None and option.strike != strike:
                continue
            rows.append({
                "symbol": option.symbol,
                "name": option.name,
                "exchange": option.exchange,
                "token": option.token,
                "expiry": option.expiry.strftime("%d-%b-%y").upper(),
                "strike": option.strike,
                "lotsize": option.lot_size,
                "instrumenttype": option.option_type,
            })
        return rows

    def get_position_book(self) -> list[dict[str, object]]:
        try:
            positions = self.client.positions()
        except Exception as exc:
            self.position_book_available = False
            logger.warning("positionbook error: %s", exc)
            return []
        self.position_book_available = True
        return [normalize_position(row) for row in positions if isinstance(row, dict)]

    def _order_book(self) -> Optional[list[dict[str, object]]]:
        try:
            return [row for row in self.client.order_book() if isinstance(row, dict)]
        except Exception as exc:
            logger.warning("orderbook error: %s", exc)
            return None

    def get_order_status(self, order_id: str) -> dict[str, object]:
        raw_orders = self._order_book()
        if raw_orders is None:
            return {}
        for order in normalize_order_book(raw_orders)["orders"]:
            if order["orderid"] == str(order_id):
                return order
        logger.warning("orderstatus(%s): order not found in the order book", order_id)
        return {}

    def get_open_orders(self) -> Optional[list[dict[str, object]]]:
        raw_orders = self._order_book()
        if raw_orders is None:
            return None
        closed = {"complete", "filled", "executed", "cancelled", "rejected", "failed"}
        return [
            order for order in normalize_order_book(raw_orders)["orders"]
            if str(order["order_status"]).lower() not in closed
        ]

    def cancel_order(self, order_id: str) -> bool:
        if self.dry_run:
            logger.info("[DRY_RUN] cancel_order id=%s", order_id)
            return True
        raw_orders = self._order_book() or []
        known = next(
            (str(row.get("variety") or "") for row in raw_orders if str(row.get("orderid") or "") == str(order_id)),
            "",
        )
        for variety in ([known] if known else ["STOPLOSS", "NORMAL"]):
            try:
                self.client.cancel_order(order_id, variety)
                return True
            except Exception as exc:
                logger.warning("cancel order %s (%s) error: %s", order_id, variety, exc)
        return False

    def _order_params(
        self,
        instrument: Instrument,
        side: OrderSide,
        quantity: int,
        order_type: str,
        variety: str,
        price: float = 0.0,
        trigger_price: float = 0.0,
    ) -> dict[str, str]:
        return {
            "variety": variety,
            "tradingsymbol": instrument.symbol,
            "symboltoken": instrument.token,
            "transactiontype": side.value,
            "exchange": instrument.exchange,
            "ordertype": order_type,
            "producttype": ANGEL_PRODUCTS.get(self.product, self.product),
            "duration": "DAY",
            "price": f"{price:.2f}",
            "triggerprice": f"{trigger_price:.2f}",
            "squareoff": "0",
            "stoploss": "0",
            "quantity": str(int(quantity)),
        }

    def modify_stop_limit_order(
        self,
        order_id: str,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> bool:
        if self.dry_run:
            logger.info(
                "[DRY_RUN] modify_stop_limit_order id=%s %s %s qty=%s trigger=%.2f limit=%.2f",
                order_id, symbol, side.value, quantity, trigger_price, limit_price,
            )
            return True
        if side == OrderSide.SELL:
            orders = self.get_open_orders()
            matching_order = next(
                (order for order in orders or []
                 if str(order.get("orderid") or order.get("order_id") or "") == str(order_id)
                 and str(order.get("symbol") or "") == symbol
                 and str(order.get("action") or "").upper() == side.value),
                None,
            )
            try:
                current_trigger = float(matching_order.get("trigger_price", 0)) if matching_order else 0
            except (TypeError, ValueError, OverflowError):
                current_trigger = 0
            if not (0 < current_trigger <= float(trigger_price)):
                logger.warning(
                    "protective SL modify blocked for %s (%s): broker trigger unavailable or higher than %.2f",
                    symbol, order_id, trigger_price,
                )
                return False
        try:
            instrument = self._resolve(symbol, self._infer_exchange(symbol))
            params = self._order_params(
                instrument, side, quantity, "STOPLOSS_LIMIT", "STOPLOSS",
                round(float(limit_price), 2), round(float(trigger_price), 2),
            )
            params["orderid"] = str(order_id)
            self.client.modify_order(params)
        except Exception as exc:
            logger.error("modifyorder SL error for %s (%s): %s", symbol, order_id, exc)
            return False

        orders = self.get_open_orders()
        if orders is not None:
            for order in orders:
                if str(order.get("orderid") or order.get("order_id") or "") != str(order_id):
                    continue
                try:
                    if (
                        str(order.get("symbol") or "") == symbol
                        and str(order.get("action") or "").upper() == side.value
                        and float(order.get("quantity", 0)) == quantity
                        and abs(float(order.get("trigger_price", 0)) - trigger_price) < 0.001
                        and abs(float(order.get("price", 0)) - limit_price) < 0.001
                    ):
                        return True
                except (TypeError, ValueError, OverflowError):
                    pass
                break
        logger.warning(
            "modifyorder SL acknowledged but not confirmed by orderbook for %s (%s); "
            "requested qty=%s trigger=%.2f limit=%.2f",
            symbol, order_id, quantity, trigger_price, limit_price,
        )
        return False

    def place_stop_limit_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> str:
        if self.dry_run:
            oid = f"DRY-SL-L-{symbol}-{side.value}-{quantity}"
            logger.info(
                "[DRY_RUN] place_stop_limit_order %s %s qty=%s trigger=%.2f limit=%.2f -> %s",
                symbol, side.value, quantity, trigger_price, limit_price, oid,
            )
            return oid
        try:
            instrument = self._resolve(symbol, self._infer_exchange(symbol))
            response = self.client.place_order(self._order_params(
                instrument, side, quantity, "STOPLOSS_LIMIT", "STOPLOSS",
                round(float(limit_price), 2), round(float(trigger_price), 2),
            ))
        except Exception as exc:
            logger.error("placeorder SL error for %s: %s", symbol, exc)
            raise
        return self._extract_order_id(response)

    def place_market_order(self, symbol: str, side: OrderSide, quantity: int) -> str:
        if self.dry_run:
            oid = f"DRY-MKT-{symbol}-{side.value}-{quantity}"
            logger.info(
                "[DRY_RUN] place_market_order %s %s qty=%s -> %s",
                symbol, side.value, quantity, oid,
            )
            return oid
        try:
            instrument = self._resolve(symbol, self._infer_exchange(symbol))
            response = self.client.place_order(
                self._order_params(instrument, side, quantity, "MARKET", "NORMAL")
            )
        except Exception as exc:
            logger.error("placeorder MARKET error for %s: %s", symbol, exc)
            raise
        return self._extract_order_id(response)

    @staticmethod
    def _extract_order_id(response) -> str:
        order_id = str((response or {}).get("orderid") or "") if isinstance(response, dict) else ""
        if not order_id:
            raise RuntimeError(f"Order rejected: {response}")
        return order_id

    def _history_request_gate(self, cooldown: float = 0.0) -> None:
        directory = Path(os.getenv("LOGS_DIR", "logs"))
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f".history_gate_{self._history_gate_key}.json"
        with path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.seek(0)
            try:
                state = json.load(handle)
            except json.JSONDecodeError:
                state = {}
            now = time_module.time()
            if cooldown:
                state["cooldown_until"] = max(state.get("cooldown_until", 0), now + cooldown)
            else:
                if state.get("cooldown_until", 0) > now:
                    raise RuntimeError("history rate-limit cooldown active across strategy processes")
                delay = max(0.0, state.get("next_request_at", 0) - now)
                if delay:
                    time_module.sleep(delay)
                state["next_request_at"] = time_module.time() + HISTORY_REQUEST_SPACING_SECONDS
            handle.seek(0)
            handle.truncate()
            json.dump(state, handle)
            handle.flush()

    @staticmethod
    def _history_window(start_date: str, end_date: str) -> tuple[str, str]:
        start = start_date if len(start_date) > 10 else f"{start_date} 09:00"
        end = end_date if len(end_date) > 10 else f"{end_date} 15:30"
        return start, end

    def fetch_history(
        self,
        symbol: str,
        exchange: str,
        interval: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        retry_in = self._history_retry_after - time_module.monotonic()
        if retry_in > 0:
            raise RuntimeError(f"history rate-limit cooldown active for {retry_in:.1f}s")
        angel_interval = HISTORY_INTERVALS.get(str(interval).strip().lower())
        if angel_interval is None:
            raise RuntimeError(f"Unsupported history interval for Angel One: {interval}")
        instrument = self._resolve(symbol, exchange)
        from_date, to_date = self._history_window(start_date, end_date)

        rows = None
        for attempt in range(2):
            self._history_request_gate()
            try:
                rows = self.client.candles(
                    instrument.exchange, instrument.token, angel_interval, from_date, to_date
                )
                break
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self._record_history_rate_limit(str(exc))
                    raise
                if attempt == 0 and "request failed" in str(exc).lower():
                    logger.warning("history request failed for %s; retrying once: %s", symbol, exc)
                    time_module.sleep(0.5)
                    continue
                raise
        if not rows:
            raise RuntimeError(f"No history data for {symbol}")
        df = pd.DataFrame(rows, columns=["datetime", "open", "high", "low", "close", "volume"])
        df["datetime"] = pd.to_datetime(df["datetime"])
        self._history_rate_limit_streak = 0
        self._history_retry_after = 0.0
        return df

    def _record_history_rate_limit(self, message: str) -> None:
        self._history_rate_limit_streak += 1
        delay = min(10.0 * (2 ** min(self._history_rate_limit_streak - 1, 4)), 120.0)
        self._history_retry_after = time_module.monotonic() + delay
        self._history_request_gate(cooldown=delay)
        logger.warning(
            "history rate-limited; pausing history requests for %.1fs: %s",
            delay,
            message,
        )

    def discover_index_profile(self, script: str) -> dict[str, object]:
        """Read strike step, lot size and expiry weekday for an index from the instrument master.

        Returns keys used by StrategyConfig:
        - spot_symbol
        - option_index_symbol
        - exchange_spot
        - exchange_options
        - strike_step
        - option_lot_size
        - weekly_expiry_weekday
        """
        canonical = self._normalize_script_name(script)
        default_exchanges = {
            "NIFTY": ("NSE_INDEX", "NFO"),
            "BANKNIFTY": ("NSE_INDEX", "NFO"),
            "SENSEX": ("BSE_INDEX", "BFO"),
        }
        fallback_metadata = {
            "NIFTY": {"strike_step": 50, "option_lot_size": 65, "weekly_expiry_weekday": 1},
            "BANKNIFTY": {"strike_step": 100, "option_lot_size": 30, "weekly_expiry_weekday": 3},
            "SENSEX": {"strike_step": 100, "option_lot_size": 20, "weekly_expiry_weekday": 3},
        }
        spot_exch, opt_exch = default_exchanges.get(canonical, ("NSE_INDEX", self.exchange_options))
        spot_exch = os.getenv(f"{canonical}_EXCHANGE_SPOT", spot_exch).strip() or spot_exch
        opt_exch = os.getenv(f"{canonical}_EXCHANGE_OPTIONS", opt_exch).strip() or opt_exch

        strike_step = lot_size = expiry_weekday = None
        try:
            options = self.instruments.options(canonical, opt_exch)
        except Exception as exc:
            logger.warning("Angel One instrument master unavailable for %s: %s", canonical, exc)
            options = []
        if options:
            first_expiry = min(option.expiry for option in options)
            strikes = sorted({option.strike for option in options if option.expiry == first_expiry})
            gaps = [round(later - earlier) for earlier, later in zip(strikes, strikes[1:]) if later > earlier]
            strike_step = min(gaps) if gaps else None
            lot_size = next(option.lot_size for option in options if option.expiry == first_expiry)
            expiry_weekday = first_expiry.weekday()

        fallback = fallback_metadata.get(canonical)
        if fallback is None and (strike_step is None or lot_size is None):
            raise RuntimeError(
                f"Could not discover instrument metadata for '{script}' from the Angel One instrument master"
            )
        if fallback is not None:
            if strike_step is None or lot_size is None or expiry_weekday is None:
                logger.warning(
                    "Angel One instrument master lacks metadata for %s; using configured index defaults", canonical
                )
            strike_step = strike_step if strike_step is not None else fallback["strike_step"]
            lot_size = lot_size if lot_size is not None else fallback["option_lot_size"]
            expiry_weekday = expiry_weekday if expiry_weekday is not None else fallback["weekly_expiry_weekday"]

        return {
            "spot_symbol": canonical,
            "option_index_symbol": canonical,
            "exchange_spot": spot_exch,
            "exchange_options": opt_exch,
            "strike_step": int(os.getenv(f"{canonical}_STRIKE_STEP") or strike_step),
            "option_lot_size": int(os.getenv(f"{canonical}_OPTION_LOT_SIZE") or lot_size),
            "weekly_expiry_weekday": int(os.getenv(f"{canonical}_EXPIRY_WEEKDAY") or expiry_weekday),
        }

    @staticmethod
    def _normalize_script_name(script: str) -> str:
        key = re.sub(r"[^A-Za-z0-9]", "", script or "").upper()
        alias_map = {
            "NIFTY": "NIFTY",
            "NIFTY50": "NIFTY",
            "BANKNIFTY": "BANKNIFTY",
            "NIFTYBANK": "BANKNIFTY",
            "SENSEX": "SENSEX",
            "BSESENSEX": "SENSEX",
        }
        return alias_map.get(key, key)


class TestTradingBroker(AngelOneBroker):
    """Use Angel One for market data and keep all order activity virtual."""

    __test__ = False
    execution_mode = "TEST"
    requires_position_reconciliation = True

    def __init__(
        self,
        instrument_id: str,
        instrument_name: str,
        client: Optional[AngelOneClient] = None,
        instruments: Optional[InstrumentMaster] = None,
        strategy_tag: str = "Strategy",
        product: str = "MIS",
        exchange_options: str = "NFO",
    ) -> None:
        super().__init__(
            client=client,
            instruments=instruments,
            strategy_tag=strategy_tag,
            product=product,
            exchange_options=exchange_options,
            dry_run=True,
        )
        self.instrument_id = str(instrument_id)
        self.instrument_name = instrument_name
        self.position_book_available = True
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", self.instrument_id)
        logs_dir = Path(os.getenv("LOGS_DIR", "logs"))
        self.state_path = logs_dir / f"test_trading_{safe_id}.json"
        self._state_lock = threading.RLock()
        self._orders: list[dict[str, object]] = []
        self._positions: dict[str, dict[str, object]] = {}
        self._trades: list[dict[str, object]] = []
        self._alerts: list[dict[str, object]] = []
        self._load_state()
        self._expire_previous_day_activity()

    @staticmethod
    def _local_date(value: object) -> Optional[date]:
        try:
            parsed = datetime.fromisoformat(str(value or ""))
        except ValueError:
            return None
        return parsed.astimezone().date() if parsed.tzinfo else parsed.date()

    def _expire_previous_day_activity(self) -> None:
        """Intraday virtual orders and positions do not carry into the next day.

        Without this, an old pending stop order could fill on today's prices and
        an old position would be treated as open by the strategy.
        """
        today = datetime.now().astimezone().date()
        changed = False
        for order in self._orders:
            placed = self._local_date(order.get("timestamp"))
            if order.get("order_status") == "open" and placed is not None and placed < today:
                order["order_status"] = "cancelled"
                order["cancelled_at"] = datetime.now().astimezone().isoformat()
                changed = True
        for symbol, position in list(self._positions.items()):
            opened = self._local_date(position.get("opened_at"))
            if opened is not None and opened < today:
                logger.warning("Dropping virtual position %s left open since %s", symbol, opened)
                del self._positions[symbol]
                changed = True
        if changed:
            self._persist_state()

    @staticmethod
    def _alert_dedupe_key(timestamp: str, category: str, message: str) -> tuple[str, str, str]:
        if category == "ATM_LOCK":
            timestamp = timestamp[:10]
        return timestamp, category, message

    def _load_state(self) -> None:
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict) or payload.get("instrument_id") != self.instrument_id:
            return
        self._orders = [row for row in payload.get("orders", []) if isinstance(row, dict)]
        self._positions = {
            str(row["symbol"]): row
            for row in payload.get("positions", [])
            if isinstance(row, dict) and row.get("symbol")
        }
        self._trades = [row for row in payload.get("trades", []) if isinstance(row, dict)]
        stored_alerts = [row for row in payload.get("alerts", []) if isinstance(row, dict)]
        seen_alerts = set()
        self._alerts = []
        for alert in stored_alerts:
            key = self._alert_dedupe_key(
                str(alert.get("timestamp") or ""),
                str(alert.get("category") or ""),
                str(alert.get("message") or ""),
            )
            if key in seen_alerts:
                continue
            seen_alerts.add(key)
            self._alerts.append(alert)
        if len(self._alerts) < len(stored_alerts):
            self._persist_state()

    def _state_payload(self) -> dict[str, object]:
        positions = list(self._positions.values())
        open_pnl = sum(float(position.get("unrealized_pnl", 0) or 0) for position in positions)
        realized_pnl = sum(float(trade.get("pnl", 0) or 0) for trade in self._trades)
        return {
            "instrument_id": self.instrument_id,
            "instrument_name": self.instrument_name,
            "strategy": self.strategy_tag,
            "execution_mode": "TEST",
            "updated_at": datetime.now().astimezone().isoformat(),
            "positions": positions,
            "orders": self._orders[-1000:],
            "trades": self._trades[-1000:],
            "alerts": self._alerts[-500:],
            "summary": {
                "open_positions": len(positions),
                "open_pnl": round(open_pnl, 2),
                "realized_pnl": round(realized_pnl, 2),
                "net_pnl": round(open_pnl + realized_pnl, 2),
                "completed_trades": len(self._trades),
            },
        }

    def _persist_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.state_path.with_suffix(".json.tmp")
        temporary_path.write_text(
            json.dumps(self._state_payload(), indent=2),
            encoding="utf-8",
        )
        os.replace(temporary_path, self.state_path)

    def record_alert(self, timestamp: datetime, category: str, message: str) -> None:
        with self._state_lock:
            timestamp_value = timestamp.isoformat()
            alert_key = self._alert_dedupe_key(timestamp_value, category, message)
            if any(
                self._alert_dedupe_key(
                    str(alert.get("timestamp") or ""),
                    str(alert.get("category") or ""),
                    str(alert.get("message") or ""),
                ) == alert_key
                for alert in self._alerts
            ):
                return
            self._alerts.append({
                "id": f"{self.instrument_id}-{uuid.uuid4().hex[:12]}",
                "timestamp": timestamp_value,
                "execution_mode": "TEST",
                "instrument_id": self.instrument_id,
                "instrument_name": self.instrument_name,
                "strategy": self.strategy_tag,
                "category": category,
                "message": message,
            })
            self._alerts = self._alerts[-500:]
            self._persist_state()

    def _new_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        order_type: str,
        price: float,
        trigger_price: float = 0.0,
    ) -> dict[str, object]:
        order = {
            "orderid": f"TEST-{uuid.uuid4().hex}",
            "order_id": "",
            "symbol": symbol,
            "action": side.value,
            "quantity": int(quantity),
            "pricetype": order_type,
            "price": round(float(price), 2),
            "trigger_price": round(float(trigger_price), 2),
            "order_status": "open",
            "filled_quantity": 0,
            "average_price": None,
            "timestamp": datetime.now().astimezone().isoformat(),
            "execution_mode": "TEST",
            "instrument_id": self.instrument_id,
            "instrument_name": self.instrument_name,
        }
        order["order_id"] = order["orderid"]
        self._orders.append(order)
        return order

    def _apply_fill(self, order: dict[str, object], fill_price: float) -> None:
        symbol = str(order["symbol"])
        action = str(order["action"]).upper()
        quantity = int(order["quantity"])
        position = self._positions.get(symbol)

        if action == "BUY":
            if position is None:
                position = {
                    "symbol": symbol,
                    "quantity": quantity,
                    "average_price": round(fill_price, 2),
                    "ltp": round(fill_price, 2),
                    "unrealized_pnl": 0.0,
                    "realized_pnl": 0.0,
                    "opened_at": datetime.now().astimezone().isoformat(),
                    "strategy": self.strategy_tag,
                    "instrument_id": self.instrument_id,
                    "instrument_name": self.instrument_name,
                    "execution_mode": "TEST",
                    "protective_sl": None,
                }
                self._positions[symbol] = position
            else:
                old_quantity = int(position["quantity"])
                total_quantity = old_quantity + quantity
                position["average_price"] = round(
                    (float(position["average_price"]) * old_quantity + fill_price * quantity)
                    / total_quantity,
                    2,
                )
                position["quantity"] = total_quantity
                position["ltp"] = round(fill_price, 2)
            order["filled_quantity"] = quantity
            order["average_price"] = round(fill_price, 2)
            return

        if position is None:
            order["order_status"] = "rejected"
            return

        filled_quantity = min(quantity, int(position["quantity"]))
        entry_price = float(position["average_price"])
        pnl = round((fill_price - entry_price) * filled_quantity, 2)
        position["realized_pnl"] = round(float(position.get("realized_pnl", 0)) + pnl, 2)
        self._trades.append({
            "id": f"{self.instrument_id}-{uuid.uuid4().hex[:12]}",
            "instrument_id": self.instrument_id,
            "instrument_name": self.instrument_name,
            "strategy": self.strategy_tag,
            "execution_mode": "TEST",
            "symbol": symbol,
            "entry_time": position["opened_at"],
            "exit_time": datetime.now().astimezone().isoformat(),
            "entry_price": entry_price,
            "exit_price": round(fill_price, 2),
            "quantity": filled_quantity,
            "pnl": pnl,
            "status": "CLOSED" if filled_quantity == int(position["quantity"]) else "PARTIAL_EXIT",
        })
        remaining_quantity = int(position["quantity"]) - filled_quantity
        if remaining_quantity:
            position["quantity"] = remaining_quantity
            position["ltp"] = round(fill_price, 2)
            position["unrealized_pnl"] = round(
                (fill_price - entry_price) * remaining_quantity,
                2,
            )
        else:
            del self._positions[symbol]
        order["filled_quantity"] = filled_quantity
        order["average_price"] = round(fill_price, 2)

    def _match_open_orders(self, symbol: str, ltp: float) -> bool:
        changed = False
        for order in self._orders:
            if order.get("symbol") != symbol or order.get("order_status") != "open":
                continue
            trigger = float(order.get("trigger_price", 0) or 0)
            limit_price = float(order.get("price", 0) or 0)
            action = str(order.get("action", "")).upper()
            is_buy_fill = action == "BUY" and ltp >= trigger and ltp <= limit_price
            is_sell_fill = action == "SELL" and ltp <= trigger and ltp >= limit_price
            if not (is_buy_fill or is_sell_fill):
                continue
            fill_price = min(limit_price, ltp) if is_buy_fill else max(limit_price, ltp)
            order["order_status"] = "complete"
            order["fill_time"] = datetime.now().astimezone().isoformat()
            self._apply_fill(order, fill_price)
            if action == "SELL" and symbol in self._positions:
                self._positions[symbol]["protective_sl"] = None
            changed = True
        return changed

    def get_ltp(self, symbol: str) -> float:
        ltp = super().get_ltp(symbol)
        if ltp <= 0:
            return ltp
        with self._state_lock:
            changed = self._match_open_orders(symbol, ltp)
            position = self._positions.get(symbol)
            if position is not None:
                position["ltp"] = round(ltp, 2)
                position["unrealized_pnl"] = round(
                    (ltp - float(position["average_price"])) * int(position["quantity"]),
                    2,
                )
                changed = True
            if changed:
                self._persist_state()
        return ltp

    def get_position_book(self) -> list[dict[str, object]]:
        with self._state_lock:
            return [
                {
                    **position,
                    "quantity": int(position["quantity"]),
                    "pnl": float(position.get("unrealized_pnl", 0) or 0),
                    "pnlpercent": (
                        float(position.get("unrealized_pnl", 0) or 0)
                        / (float(position["average_price"]) * int(position["quantity"]))
                        * 100
                    ),
                }
                for position in self._positions.values()
            ]

    def get_order_status(self, order_id: str) -> dict[str, object]:
        with self._state_lock:
            order = next((row for row in self._orders if row.get("orderid") == order_id), None)
        if order is None:
            return {}
        self.get_ltp(str(order["symbol"]))
        with self._state_lock:
            return dict(next(row for row in self._orders if row.get("orderid") == order_id))

    def get_open_orders(self) -> Optional[list[dict[str, object]]]:
        with self._state_lock:
            return [dict(order) for order in self._orders if order.get("order_status") == "open"]

    def cancel_order(self, order_id: str) -> bool:
        with self._state_lock:
            order = next((row for row in self._orders if row.get("orderid") == order_id), None)
            if order is None or order.get("order_status") != "open":
                return False
            order["order_status"] = "cancelled"
            order["cancelled_at"] = datetime.now().astimezone().isoformat()
            self._persist_state()
            return True

    def modify_stop_limit_order(
        self,
        order_id: str,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> bool:
        with self._state_lock:
            order = next((row for row in self._orders if row.get("orderid") == order_id), None)
            if order is None or order.get("order_status") != "open":
                return False
            order.update({
                "symbol": symbol,
                "action": side.value,
                "quantity": int(quantity),
                "trigger_price": round(float(trigger_price), 2),
                "price": round(float(limit_price), 2),
            })
            position = self._positions.get(symbol)
            if position is not None and side == OrderSide.SELL:
                position["protective_sl"] = round(float(trigger_price), 2)
            self._persist_state()
            return True

    def place_stop_limit_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> str:
        with self._state_lock:
            order = self._new_order(
                symbol,
                side,
                quantity,
                "SL",
                limit_price,
                trigger_price,
            )
            if side == OrderSide.SELL and symbol in self._positions:
                self._positions[symbol]["protective_sl"] = round(float(trigger_price), 2)
            order_id = str(order["orderid"])
            self._persist_state()
        self.get_ltp(symbol)
        return order_id

    def place_market_order(self, symbol: str, side: OrderSide, quantity: int) -> str:
        ltp = super().get_ltp(symbol)
        if ltp <= 0:
            raise RuntimeError(f"Cannot simulate market order for {symbol}: live quote unavailable")
        with self._state_lock:
            order = self._new_order(symbol, side, quantity, "MARKET", ltp)
            order["order_status"] = "complete"
            order["fill_time"] = datetime.now().astimezone().isoformat()
            self._apply_fill(order, ltp)
            order_id = str(order["orderid"])
            self._persist_state()
            return order_id


class HistoricalReplayBroker(BrokerInterface):
    """Backtest broker driven by pre-loaded per-symbol bars."""

    is_replay = True

    def __init__(self) -> None:
        self._bars: dict[str, pd.Series] = {}

    def set_current_bar(self, symbol: str, row: pd.Series) -> None:
        self._bars[symbol] = row

    def get_ltp(self, symbol: str) -> float:
        row = self._bars.get(symbol)
        if row is None:
            return 0.0
        return float(row["close"])

    def simulate_stop_limit_fill(
        self,
        symbol: str,
        trigger_price: float,
        limit_price: float,
    ) -> Optional[float]:
        row = self._bars.get(symbol)
        if row is None or float(row["high"]) < trigger_price:
            return None
        bar_open = float(row.get("open", row["close"]))
        bar_low = float(row.get("low", bar_open))
        if float(row["high"]) > limit_price and min(bar_open, bar_low) > limit_price:
            return None
        return float(trigger_price)

    def place_market_order(self, symbol: str, side: OrderSide, quantity: int) -> str:
        return f"BT-MKT-{symbol}-{side.value}-{quantity}"

    def place_stop_limit_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        trigger_price: float,
        limit_price: float,
    ) -> str:
        return f"BT-SL-L-{symbol}-{side.value}-{quantity}"
