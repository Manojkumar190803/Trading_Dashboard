"""Angel One instrument master: maps trading symbols to the tokens the API needs."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

import requests

logger = logging.getLogger("core.angel_instruments")

MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
DEFAULT_CACHE_DIR = Path(__file__).resolve().parent.parent / "data"
KEPT_EXCHANGES = {"NSE", "BSE", "NFO", "BFO"}
KEPT_TYPES = {"AMXIDX", "OPTIDX"}

# Spot index trading symbols in Angel One's master, keyed by the script name.
INDEX_SYMBOLS = {
    "NIFTY": ("NSE", "Nifty 50"),
    "BANKNIFTY": ("NSE", "Nifty Bank"),
    "FINNIFTY": ("NSE", "Nifty Fin Service"),
    "MIDCPNIFTY": ("NSE", "NIFTY MID SELECT"),
    "SENSEX": ("BSE", "SENSEX"),
}
# Used only when the downloaded master does not list a main index.
INDEX_FALLBACK_TOKENS = {"NIFTY": "99926000", "BANKNIFTY": "99926009", "SENSEX": "99919000"}

_INDEX_EXCHANGE_ALIASES = {"NSE_INDEX": "NSE", "BSE_INDEX": "BSE"}
_OPTION_SUFFIX = re.compile(r"(CE|PE)$")


@dataclass(frozen=True)
class Instrument:
    token: str
    symbol: str
    name: str
    exchange: str
    instrument_type: str
    expiry: Optional[date]
    strike: Optional[float]
    lot_size: int

    @property
    def option_type(self) -> Optional[str]:
        match = _OPTION_SUFFIX.search(self.symbol) if self.instrument_type == "OPTIDX" else None
        return match.group(1) if match else None

    def to_cache(self) -> dict[str, object]:
        return {
            "token": self.token,
            "symbol": self.symbol,
            "name": self.name,
            "exchange": self.exchange,
            "type": self.instrument_type,
            "expiry": self.expiry.isoformat() if self.expiry else None,
            "strike": self.strike,
            "lot": self.lot_size,
        }

    @classmethod
    def from_cache(cls, row: dict[str, object]) -> "Instrument":
        expiry = row.get("expiry")
        return cls(
            token=str(row["token"]),
            symbol=str(row["symbol"]),
            name=str(row.get("name") or ""),
            exchange=str(row["exchange"]),
            instrument_type=str(row.get("type") or ""),
            expiry=date.fromisoformat(str(expiry)) if expiry else None,
            strike=float(row["strike"]) if row.get("strike") is not None else None,
            lot_size=int(row.get("lot") or 1),
        )

    @classmethod
    def from_master_row(cls, row: dict[str, object]) -> Optional["Instrument"]:
        exchange = str(row.get("exch_seg") or "")
        instrument_type = str(row.get("instrumenttype") or "")
        if exchange not in KEPT_EXCHANGES or instrument_type not in KEPT_TYPES:
            return None
        expiry = None
        expiry_text = str(row.get("expiry") or "").strip()
        if expiry_text:
            try:
                expiry = datetime.strptime(expiry_text, "%d%b%Y").date()
            except ValueError:
                return None
        strike = None
        try:
            raw_strike = float(row.get("strike"))
            if raw_strike > 0:
                strike = raw_strike / 100
        except (TypeError, ValueError):
            pass
        try:
            lot_size = int(float(row.get("lotsize") or 1))
        except (TypeError, ValueError):
            lot_size = 1
        return cls(
            token=str(row.get("token") or ""),
            symbol=str(row.get("symbol") or ""),
            name=str(row.get("name") or ""),
            exchange=exchange,
            instrument_type=instrument_type,
            expiry=expiry,
            strike=strike,
            lot_size=lot_size,
        )


def _download_master() -> list[dict[str, object]]:
    response = requests.get(MASTER_URL, timeout=120)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list) or not payload:
        raise RuntimeError("Angel One instrument master download returned no data.")
    return payload


class InstrumentMaster:
    """In-memory lookup over the index and index-option rows of Angel One's master."""

    def __init__(self, instruments: Iterable[Instrument]) -> None:
        self._by_symbol: dict[tuple[str, str], Instrument] = {}
        self._indices: dict[str, Instrument] = {}
        self._options: dict[tuple[str, str], list[Instrument]] = {}
        for instrument in instruments:
            if not instrument.token or not instrument.symbol:
                continue
            self._by_symbol[(instrument.exchange, instrument.symbol.upper())] = instrument
            if instrument.instrument_type == "AMXIDX":
                self._indices[f"{instrument.exchange}:{instrument.symbol.upper()}"] = instrument
            elif instrument.instrument_type == "OPTIDX" and instrument.expiry and instrument.strike:
                self._options.setdefault((instrument.exchange, instrument.name.upper()), []).append(instrument)

    @classmethod
    def load(
        cls,
        cache_dir: Optional[Path] = None,
        download: Callable[[], list[dict[str, object]]] = _download_master,
        today: Optional[date] = None,
        cleanup_stale: bool = True,
    ) -> "InstrumentMaster":
        """Load today's cached master, downloading it once per day."""
        directory = Path(cache_dir or os.getenv("ANGEL_INSTRUMENT_CACHE_DIR") or DEFAULT_CACHE_DIR)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = (today or date.today()).strftime("%Y%m%d")
        cache_path = directory / f"angel_instruments_{stamp}.json"
        with (directory / ".angel_instruments.lock").open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    rows = json.loads(cache_path.read_text(encoding="utf-8"))
                    instruments = [Instrument.from_cache(row) for row in rows]
                except (OSError, ValueError, KeyError, TypeError):
                    logger.info("Downloading the Angel One instrument master")
                    instruments = [
                        instrument
                        for instrument in map(Instrument.from_master_row, download())
                        if instrument is not None
                    ]
                    if not instruments:
                        raise RuntimeError("Angel One instrument master contained no usable rows.")
                    temporary = cache_path.with_suffix(".tmp")
                    temporary.write_text(
                        json.dumps([instrument.to_cache() for instrument in instruments]),
                        encoding="utf-8",
                    )
                    os.replace(temporary, cache_path)
                    if cleanup_stale:
                        for stale in directory.glob("angel_instruments_*.json"):
                            if stale != cache_path:
                                stale.unlink(missing_ok=True)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        return cls(instruments)

    def index(self, name: str) -> Optional[Instrument]:
        exchange, symbol = INDEX_SYMBOLS.get(name.upper(), (None, None))
        if symbol is None:
            return None
        found = self._indices.get(f"{exchange}:{symbol.upper()}")
        if found is None and name.upper() in INDEX_FALLBACK_TOKENS:
            return Instrument(
                token=INDEX_FALLBACK_TOKENS[name.upper()],
                symbol=symbol,
                name=name.upper(),
                exchange=exchange,
                instrument_type="AMXIDX",
                expiry=None,
                strike=None,
                lot_size=1,
            )
        return found

    def resolve(self, symbol: str, exchange: str) -> Optional[Instrument]:
        """Find an instrument by trading symbol (or index script name) and exchange."""
        exchange = _INDEX_EXCHANGE_ALIASES.get(exchange.upper(), exchange.upper())
        if exchange in {"NSE", "BSE"} or exchange in _INDEX_EXCHANGE_ALIASES:
            return self.index(symbol) or self._by_symbol.get((exchange, symbol.upper()))
        return self._by_symbol.get((exchange, symbol.upper()))

    def options(self, root: str, exchange: str) -> list[Instrument]:
        return self._options.get((exchange.upper(), root.upper()), [])

    def option_lot_size(self, root: str, today: Optional[date] = None) -> tuple[int, date, str]:
        trading_date = today or date.today()
        candidates = [
            option
            for exchange in ("NFO", "BFO")
            for option in self.options(root.strip().upper(), exchange)
            if option.expiry and option.expiry >= trading_date
        ]
        if not candidates:
            raise ValueError(f"No current option contracts found for {root}")
        nearest_expiry = min(option.expiry for option in candidates)
        nearest = [option for option in candidates if option.expiry == nearest_expiry]
        lot_sizes = {option.lot_size for option in nearest}
        exchanges = {option.exchange for option in nearest}
        if len(lot_sizes) != 1 or len(exchanges) != 1 or next(iter(lot_sizes)) <= 1:
            raise ValueError(f"Option lot size is unavailable or inconsistent for {root}")
        return next(iter(lot_sizes)), nearest_expiry, next(iter(exchanges))

    def option_expiries(self, root: str, exchange: str) -> list[date]:
        return sorted({option.expiry for option in self.options(root, exchange) if option.expiry})
