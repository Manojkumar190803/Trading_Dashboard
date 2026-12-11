import json
from datetime import date, datetime

import pytest

import core.dashboard_data as dashboard
from core.dashboard_data import DashboardDataProvider
from test_angel_client import FakeAngelClient


@pytest.fixture
def synced(monkeypatch):
    calls = []
    monkeypatch.setattr(dashboard.db_sync, "sync_dashboard_snapshot", calls.append)
    return calls


def test_pnl_is_split_into_booked_and_open_from_the_position_book():
    positions = [
        {"symbol": "A", "quantity": 0, "pnl": 2340.0},
        {"symbol": "B", "quantity": 65, "pnl": -150.5},
        {"symbol": "C", "quantity": -65, "pnl": 50},
        {"symbol": "D", "quantity": 0, "pnl": None},
    ]

    assert DashboardDataProvider._pnl_from_positions(positions) == {
        "m2mrealized": 2340.0,
        "realized_pnl": 2340.0,
        "m2munrealized": -100.5,
        "mtm": -100.5,
        "pnl": -100.5,
    }


def test_summary_pnl_comes_from_positions_even_when_funds_report_zero():
    provider = DashboardDataProvider(FakeAngelClient(
        funds={"availablecash": "36986.26", "m2mrealized": "0.00", "m2munrealized": "0.00"},
        positions=[
            {"tradingsymbol": "S", "exchange": "NFO", "netqty": "0", "avgnetprice": "0", "ltp": "10", "pnl": "2340"},
            {"tradingsymbol": "T", "exchange": "NFO", "netqty": "65", "avgnetprice": "100", "ltp": "110", "pnl": "650"},
        ],
    ))

    account = provider.get_account_summary()["account"]

    assert account["m2mrealized"] == 2340.0 and account["realized_pnl"] == 2340.0
    assert account["mtm"] == 650.0 and account["m2munrealized"] == 650.0
    assert account["available_balance"] == 36986.26


def test_fetch_failures_are_reported_per_section():
    class Failing(FakeAngelClient):
        def positions(self):
            raise RuntimeError("positions down")

    with pytest.raises(RuntimeError, match="Could not fetch account data"):
        DashboardDataProvider(Failing(funds={"availablecash": "1"})).get_account_summary()
    with pytest.raises(RuntimeError, match="Could not fetch positions"):
        DashboardDataProvider(Failing())._fetch_positions()

    class NoOrders(FakeAngelClient):
        def order_book(self):
            raise RuntimeError("orders down")

    with pytest.raises(RuntimeError, match="Could not fetch orders"):
        DashboardDataProvider(NoOrders())._fetch_orders()

    with pytest.raises(RuntimeError, match="Could not fetch funds"):
        DashboardDataProvider(FakeAngelClient(funds="nope"))._fetch_account_info()


def test_provider_is_built_from_environment(monkeypatch):
    for name, value in (("ANGEL_API_KEY", "k"), ("ANGEL_CLIENT_CODE", "c"), ("ANGEL_PIN", "p"), ("ANGEL_TOTP_SECRET", "S")):
        monkeypatch.setenv(name, value)

    assert DashboardDataProvider.from_env("Tag").strategy_tag == "Tag"


def test_snapshot_is_written_atomically_with_pnl_archive(tmp_path, synced):
    provider = DashboardDataProvider(FakeAngelClient(
        funds={"availablecash": "100"},
        positions=[{"tradingsymbol": "S", "exchange": "NFO", "netqty": "0", "pnl": "5"}],
        orders=[{"transactiontype": "BUY", "orderid": "1", "status": "complete"}],
    ))
    target = tmp_path / "out" / "dashboard_data.json"

    assert provider.write_dashboard_json(str(target)) == str(target)

    written = json.loads(target.read_text())
    assert written["account"]["available_balance"] == 100
    assert json.loads((target.parent / "daily_pnl.json").read_text())
    assert len(synced) == 1


def test_default_snapshot_location_is_the_logs_folder(tmp_path, synced, monkeypatch):
    provider = DashboardDataProvider(FakeAngelClient(funds={"availablecash": "1"}))
    monkeypatch.setattr(dashboard, "__file__", str(tmp_path / "core" / "dashboard_data.py"))

    path = provider.write_dashboard_json()

    assert path == str(tmp_path / "logs" / "dashboard_data.json")


def test_ticks_for_unknown_or_flat_positions_leave_the_snapshot_untouched(tmp_path):
    provider = DashboardDataProvider(FakeAngelClient())
    path = tmp_path / "snapshot.json"
    assert provider.write_position_tick("S", 1.0, str(path)) is False  # no snapshot yet
    path.write_text("not json")
    assert provider.write_position_tick("S", 1.0, str(path)) is False

    path.write_text(json.dumps({"positions": [
        "junk",
        {"symbol": "OTHER", "exchange": "NFO", "quantity": 5, "ltp": 1, "pnl": 0},
        {"symbol": "S", "exchange": "BFO", "quantity": 5, "ltp": 1, "pnl": 0},
        {"symbol": "S", "exchange": "NFO", "quantity": 0, "ltp": 1, "pnl": 0},
    ]}))
    before = path.read_text()

    assert provider.write_position_tick("S", 9.0, str(path), exchange="NFO") is False
    assert path.read_text() == before


def test_first_tick_without_a_previous_price_only_sets_the_price(tmp_path):
    provider = DashboardDataProvider(FakeAngelClient())
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps({"positions": [{"symbol": "S", "exchange": "NFO", "quantity": 5, "pnl": 0}]}))

    assert provider.write_position_tick("S", 9.0, str(path), exchange="NFO") is True
    snapshot = json.loads(path.read_text())
    assert snapshot["positions"][0]["ltp"] == 9.0 and snapshot["positions"][0]["pnl"] == 0


def test_tick_uses_the_default_snapshot_path(tmp_path, monkeypatch):
    provider = DashboardDataProvider(FakeAngelClient())
    monkeypatch.setattr(dashboard, "__file__", str(tmp_path / "core" / "dashboard_data.py"))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "dashboard_data.json").write_text(json.dumps({"positions": [{"symbol": "S", "quantity": 1, "ltp": 1, "pnl": 0}]}))

    assert provider.write_position_tick("S", 2.0) is True


def test_daily_snapshot_data_prefers_position_then_account_pnl():
    today = date(2026, 12, 10)
    orders = [
        {"status": "complete", "action": "BUY", "timestamp": "10-Dec-2026 10:00:00"},
        {"status": "complete", "action": "BUY", "timestamp": "2026-12-10T10:30:00"},
        {"status": "complete", "action": "BUY", "timestamp": "2026-12-10T05:00:00+00:00"},
        {"status": "complete", "action": "BUY", "timestamp": "09-Dec-2026 10:00:00"},
        {"status": "open", "action": "BUY", "timestamp": "10-Dec-2026 10:00:00"},
        {"status": "complete", "action": "SELL", "timestamp": "10-Dec-2026 10:00:00"},
        {"status": "complete", "action": "BUY"},
        {"status": "complete", "action": "BUY", "timestamp": "garbage"},
        {"status": "complete", "action": "BUY", "timestamp": datetime(2026, 12, 10, 11, 0)},
        "junk",
    ]
    data = {"positions": [{"pnl": 10}, {"total_pnl_today": 5}, {"today_realized_pnl": 1}, {"pnl": None}, "junk"], "orders": orders}

    pnl, trades, has_data = dashboard._extract_daily_pnl_snapshot_data(data, today)
    assert (pnl, has_data) == (16.0, True)
    assert trades >= 3

    pnl, trades, has_data = dashboard._extract_daily_pnl_snapshot_data(
        {"positions": [], "account": {"realized_pnl": 12.5}, "orders": {"orders": []}}, today
    )
    assert (pnl, trades, has_data) == (12.5, 0, True)

    assert dashboard._extract_daily_pnl_snapshot_data({}, today) == (0.0, 0, False)
    _, trades, has_data = dashboard._extract_daily_pnl_snapshot_data(
        {"orders": [{"status": "filled", "action": "BUY", "timestamp": "10-Dec-2026 10:00:00"}]}, today
    )
    assert trades == 1 and has_data


def test_daily_archive_is_updated_in_place(tmp_path):
    archive = tmp_path / "daily_pnl.json"
    now = datetime(2026, 12, 10, 15, 0)

    assert dashboard._write_daily_pnl_snapshot({}, archive, now) is False
    assert not archive.exists()

    assert dashboard._write_daily_pnl_snapshot({"positions": [{"pnl": 10.456}]}, archive, now)
    assert dashboard._write_daily_pnl_snapshot({"positions": [{"pnl": 20}]}, archive, now)
    archive.write_text("{broken")
    assert dashboard._write_daily_pnl_snapshot({"positions": [{"pnl": 30}]}, archive, now)

    assert json.loads(archive.read_text())["2026-12"]["10"]["pnl"] == 30


def test_one_off_export_writes_a_snapshot(monkeypatch, tmp_path, synced):
    for name, value in (("ANGEL_API_KEY", "k"), ("ANGEL_CLIENT_CODE", "c"), ("ANGEL_PIN", "p"), ("ANGEL_TOTP_SECRET", "S")):
        monkeypatch.setenv(name, value)
    target = tmp_path / "snapshot.json"

    class Provider(DashboardDataProvider):
        @classmethod
        def from_env(cls, strategy_tag="HD_Strategy"):
            return cls(FakeAngelClient(funds={"availablecash": "7"}))

        def write_dashboard_json(self, output_path=None):
            return super().write_dashboard_json(str(target))

    monkeypatch.setattr(dashboard, "DashboardDataProvider", Provider)

    assert dashboard.export_dashboard_data() == {"dashboard_data": str(target)}
    assert json.loads(target.read_text())["account"]["available_balance"] == 7


def test_price_tick_does_not_refresh_the_broker_snapshot_time(tmp_path):
    provider = DashboardDataProvider(FakeAngelClient())
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps({
        "timestamp": "2026-11-20T09:00:00",
        "broker_snapshot_at": "2026-11-20T09:00:00",
        "positions": [{"symbol": "S", "exchange": "NFO", "quantity": 5, "ltp": 1, "pnl": 0}],
    }))

    assert provider.write_position_tick("S", 9.0, str(path), exchange="NFO") is True

    snapshot = json.loads(path.read_text())
    assert snapshot["broker_snapshot_at"] == "2026-11-20T09:00:00"
    assert snapshot["timestamp"] != "2026-11-20T09:00:00"


def test_full_refresh_records_the_broker_snapshot_time(tmp_path, synced):
    provider = DashboardDataProvider(FakeAngelClient(funds={"availablecash": "1"}))
    path = tmp_path / "snapshot.json"

    provider.write_dashboard_json(str(path))

    snapshot = json.loads(path.read_text())
    assert snapshot["broker_snapshot_at"] == snapshot["timestamp"]
