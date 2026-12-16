"""Fetch account data directly from Angel One for dashboard display."""

import json
import logging
import os
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from core import db_sync
from core.angel_client import (
    AngelOneClient,
    normalize_order_book,
    normalize_position,
)

logger = logging.getLogger("core.dashboard_data")

BROKER_NAME = "angel"
IST = ZoneInfo("Asia/Kolkata")


def _completed_order_on_date(order: object, trading_date: date) -> bool:
    if not isinstance(order, dict):
        return False
    status = str(order.get("order_status") or order.get("status") or "").lower()
    if status not in {"complete", "filled", "executed"}:
        return False
    timestamp = order.get("timestamp") or order.get("created_at") or order.get("order_timestamp")
    if not timestamp:
        return False
    try:
        if isinstance(timestamp, datetime):
            order_time = timestamp
        else:
            timestamp_text = str(timestamp).strip()
            try:
                order_time = datetime.fromisoformat(timestamp_text.replace("Z", "+00:00"))
            except ValueError:
                order_time = datetime.strptime(timestamp_text, "%d-%b-%Y %H:%M:%S")
        if order_time.tzinfo is not None:
            order_time = order_time.astimezone(IST)
        return order_time.date() == trading_date
    except (TypeError, ValueError):
        return False


def _extract_daily_pnl_snapshot_data(
    dashboard_data: dict,
    trading_date: date,
) -> tuple[float, int, bool]:
    sections = dashboard_data.get("broker_sections_ok") or {}
    if sections and not all(sections.get(section) is True for section in ("positions", "orders", "account")):
        return 0.0, 0, False
    positions = dashboard_data.get("positions") or []
    account = dashboard_data.get("account") or {}
    position_values = []
    for position in positions:
        if not isinstance(position, dict):
            continue
        value = next(
            (
                position[key]
                for key in ("pnl", "total_pnl_today", "today_realized_pnl")
                if position.get(key) is not None
            ),
            None,
        )
        if value is not None:
            position_values.append(float(value))

    if position_values:
        pnl = sum(position_values)
        has_pnl_data = True
    else:
        account_pnl = next(
            (
                account[key]
                for key in ("today_realized_pnl", "realized_pnl", "m2mrealized")
                if account.get(key) is not None
            ),
            None,
        )
        has_pnl_data = account_pnl is not None
        pnl = float(account_pnl or 0)

    orders_data = dashboard_data.get("orders") or {}
    orders = orders_data.get("orders", []) if isinstance(orders_data, dict) else orders_data
    completed_orders = [order for order in orders if _completed_order_on_date(order, trading_date)]
    completed_entries_today = 0
    for order in completed_orders:
        action = str(order.get("action") or order.get("side") or "").upper()
        if action == "BUY":
            completed_entries_today += 1

    if trading_date.weekday() >= 5 and not completed_orders:
        return pnl, completed_entries_today, False
    return pnl, completed_entries_today, has_pnl_data or completed_entries_today > 0


def _write_daily_pnl_snapshot(
    dashboard_data: dict,
    archive_path: Path,
    snapshot_time: Optional[datetime] = None,
) -> bool:
    """Persist the latest daily dashboard P&L without accumulating poll snapshots."""
    captured_at = snapshot_time or datetime.now()
    position_pnl, trade_count, has_daily_data = _extract_daily_pnl_snapshot_data(
        dashboard_data,
        captured_at.date(),
    )
    if not has_daily_data:
        return False

    month_key = captured_at.strftime("%Y-%m")
    day_key = str(captured_at.day)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with archive_path.open("r", encoding="utf-8") as handle:
            archive = json.load(handle)
        if not isinstance(archive, dict):
            raise ValueError("daily P&L archive must contain an object")
    except FileNotFoundError:
        archive = {}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        logger.error("Cannot read daily P&L archive %s; preserving existing file: %s", archive_path, exc)
        return False

    month_data = archive.setdefault(month_key, {})
    month_data[day_key] = {
        "pnl": round(position_pnl, 2),
        "trades": trade_count,
        "updated_at": captured_at.isoformat(),
    }
    if captured_at.weekday() >= 5:
        month_data[day_key]["confirmed_trading_activity"] = True
    temporary_path = archive_path.with_suffix(archive_path.suffix + ".tmp")
    temporary_path.write_text(json.dumps(archive, indent=2), encoding="utf-8")
    os.replace(temporary_path, archive_path)
    return True


class DashboardDataProvider:
    """Fetches and caches real Angel One account data for the React dashboard."""

    def __init__(self, client: AngelOneClient, strategy_tag: str = "HD_Strategy"):
        self.client = client
        self.strategy_tag = strategy_tag
        self._snapshot_lock = threading.Lock()
        self._refresh_lock = threading.Lock()

    @classmethod
    def from_env(cls, strategy_tag: str = "HD_Strategy") -> "DashboardDataProvider":
        return cls(AngelOneClient.from_env(), strategy_tag)

    def get_account_summary(self) -> dict:
        """Fetch account summary with balance, P&L, positions, and orders."""
        try:
            positions = self._fetch_positions()
            captured_at = datetime.now().isoformat()
            data = {
                "timestamp": captured_at,
                # Only a full broker refresh updates this; websocket price ticks
                # rewrite "timestamp" but must not make positions/orders look fresh.
                "broker_snapshot_at": captured_at,
                "mode": "live",
                "positions": positions,
                "orders": self._fetch_orders(),
                "account": self._fetch_account_info(),
            }
            data["account"].update(self._pnl_from_positions(positions))
            data["account"]["broker_name"] = BROKER_NAME
            return data
        except Exception as e:
            logger.exception("Error fetching Angel One account data")
            raise RuntimeError("Could not fetch account data from Angel One.") from e

    @staticmethod
    def _pnl_from_positions(positions: list[dict]) -> dict:
        """Split P&L into booked (closed rows) and open (live rows) from the position book.

        Angel One's funds endpoint can report 0.00 for both while the position
        book already shows booked profit, so the position book is the source.
        """
        realized = unrealized = 0.0
        for position in positions:
            pnl = float(position.get("pnl") or 0)
            if position.get("quantity"):
                unrealized += pnl
            else:
                realized += pnl
        return {
            "m2mrealized": realized,
            "realized_pnl": realized,
            "m2munrealized": unrealized,
            "mtm": unrealized,
            "pnl": unrealized,
        }

    def _fetch_positions(self) -> list[dict]:
        try:
            return [normalize_position(position) for position in self.client.positions()]
        except Exception as e:
            logger.exception("Error fetching positions from Angel One")
            raise RuntimeError("Could not fetch positions from Angel One.") from e

    def _fetch_orders(self) -> dict:
        try:
            return normalize_order_book(self.client.order_book())
        except Exception as e:
            logger.exception("Error fetching orders from Angel One")
            raise RuntimeError("Could not fetch orders from Angel One.") from e

    def _fetch_account_info(self) -> dict:
        """Fetch account balance and margin info and normalize field names."""
        try:
            data = self.client.funds()
            if not isinstance(data, dict):
                raise RuntimeError("Angel One returned invalid funds data.")

            available_cash = self._first_value(
                data,
                "availableMargin",
                "available_margin",
                "availablecash",
                "availableCash",
                "available_cash",
                "margin",
                "cash",
            )
            if available_cash is None:
                raise RuntimeError("Angel One funds response contains no available balance.")
            cash = self._safe_float(available_cash)
            unrealized_pnl = self._safe_float(
                self._first_value(data, "m2munrealized", "m2mUnrealized", "mtm", "pnl")
            )
            realized_pnl = self._safe_float(
                self._first_value(data, "m2mrealized", "m2mRealized", "realized_pnl")
            )
            used_margin = self._safe_float(
                self._first_value(data, "utiliseddebits", "utilisedDebits", "used_margin")
            )

            net_balance = self._first_value(data, "net", "net_balance")
            normalized = dict(data)
            normalized.update({
                "net_balance": cash if net_balance is None else self._safe_float(net_balance),
                "available_balance": cash,
                "availableMargin": cash,
                "margin": cash,
                "available_margin": cash,
                "mtm": unrealized_pnl,
                "pnl": unrealized_pnl,
                "realized_pnl": realized_pnl,
                "m2mrealized": realized_pnl,
                "used_margin": used_margin,
                "utiliseddebits": used_margin,
                "source": "angelone",
            })
            return normalized
        except Exception as e:
            logger.exception("Error fetching funds from Angel One")
            raise RuntimeError("Could not fetch funds from Angel One.") from e

    def _safe_float(self, value) -> float:
        """Safely convert value to float, handling strings and None."""
        if value is None:
            return 0.0
        try:
            return float(value)
        except (ValueError, TypeError):
            return 0.0

    @staticmethod
    def _first_value(data: dict, *keys: str) -> object:
        return next(
            (data[key] for key in keys if data.get(key) is not None and data[key] != ""),
            None,
        )

    def write_dashboard_json(self, output_path: Optional[str] = None) -> str:
        """Write account data to JSON file for React dashboard to read."""
        with self._refresh_lock:
            return self._write_dashboard_json(output_path)

    def _write_dashboard_json(self, output_path: Optional[str] = None) -> str:
        if output_path is None:
            output_path = Path(__file__).parent.parent / "logs" / "dashboard_data.json"
        else:
            output_path = Path(output_path)

        results = {}
        section_times = {}
        for section, fetch in (
            ("positions", self._fetch_positions),
            ("orders", self._fetch_orders),
            ("account", self._fetch_account_info),
        ):
            try:
                results[section] = fetch()
                section_times[section] = datetime.now().isoformat()
            except Exception:
                logger.warning("Broker %s refresh failed; retaining last confirmed data", section)

        output_path.parent.mkdir(parents=True, exist_ok=True)

        with self._snapshot_lock:
            try:
                with output_path.open("r", encoding="utf-8") as handle:
                    previous = json.load(handle)
                if not isinstance(previous, dict):
                    raise ValueError("Invalid existing dashboard snapshot")
            except FileNotFoundError:
                previous = {}
            except (OSError, ValueError):
                logger.exception("Cannot read previous dashboard snapshot")
                raise

            sections_ok = {section: section in results for section in ("positions", "orders", "account")}
            if any(not sections_ok[section] and section not in previous for section in sections_ok):
                raise RuntimeError("Cannot publish incomplete broker data without a previous snapshot")
            captured_at = datetime.now().isoformat()
            data = dict(previous)
            data.update({"timestamp": captured_at, "mode": "live", "broker_sections_ok": sections_ok})
            for section in sections_ok:
                if sections_ok[section]:
                    data[section] = results[section]
                    data[f"{section}_snapshot_at"] = section_times[section]
                else:
                    data[f"{section}_snapshot_at"] = previous.get(f"{section}_snapshot_at") or previous.get("broker_snapshot_at") or previous.get("timestamp")
            data["account"] = dict(data["account"])
            if sections_ok["positions"]:
                data["account"].update(self._pnl_from_positions(data["positions"]))
            data["account"]["broker_name"] = BROKER_NAME
            if all(sections_ok.values()):
                data["broker_snapshot_at"] = captured_at

            temporary_path = output_path.with_suffix(output_path.suffix + ".tmp")
            with temporary_path.open("w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(temporary_path, output_path)
            if all(sections_ok.values()):
                _write_daily_pnl_snapshot(data, output_path.parent / "daily_pnl.json")

        if all(sections_ok.values()):
            db_sync.sync_dashboard_snapshot(data)

        logger.info(f"Dashboard data written to {output_path}")
        return str(output_path)

    def write_position_tick(
        self,
        symbol: str,
        ltp: float,
        output_path: Optional[str] = None,
        exchange: Optional[str] = None,
    ) -> bool:
        """Apply a websocket price update to an already-known open position."""
        path = Path(output_path) if output_path else Path(__file__).parent.parent / "logs" / "dashboard_data.json"
        changed = False
        with self._snapshot_lock:
            try:
                with path.open("r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, json.JSONDecodeError):
                return False

            positions = data.get("positions") or []
            for position in positions:
                if not isinstance(position, dict) or str(position.get("symbol") or "") != symbol:
                    continue
                if exchange and str(position.get("exchange") or "").upper() != exchange.upper():
                    continue
                quantity = self._safe_float(
                    self._first_value(position, "quantity", "qty", "netqty", "net_qty")
                )
                if quantity == 0:
                    continue
                previous_ltp = self._safe_float(position.get("ltp"))
                if previous_ltp > 0:
                    pnl_delta = (float(ltp) - previous_ltp) * quantity
                    position["pnl"] = self._safe_float(position.get("pnl")) + pnl_delta
                    account = data.setdefault("account", {})
                    for key in ("mtm", "m2munrealized", "pnl"):
                        if account.get(key) is not None:
                            account[key] = self._safe_float(account[key]) + pnl_delta
                position["ltp"] = float(ltp)
                changed = True

            if not changed:
                return False

            captured_at = datetime.now()
            data["timestamp"] = captured_at.isoformat()
            temporary_path = path.with_suffix(path.suffix + ".tmp")
            temporary_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(temporary_path, path)
            _write_daily_pnl_snapshot(data, path.parent / "daily_pnl.json", captured_at)

        return True


def export_dashboard_data() -> dict:
    """Write one dashboard snapshot from Angel One and return the written path."""
    load_dotenv(Path(__file__).parent.parent / ".env")
    dashboard_provider = DashboardDataProvider.from_env()
    return {"dashboard_data": dashboard_provider.write_dashboard_json()}


if __name__ == "__main__":  # pragma: no cover
    print(json.dumps(export_dashboard_data(), indent=2))
