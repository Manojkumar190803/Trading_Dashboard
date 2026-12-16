import json
from datetime import datetime, timedelta

import api_server
from core.dashboard_data import _write_daily_pnl_snapshot


def test_daily_pnl_snapshot_replaces_same_day_and_retains_other_months(tmp_path):
    archive_path = tmp_path / "daily_pnl.json"

    assert _write_daily_pnl_snapshot(
        {
            "positions": [{"pnl": 100}, {"pnl": -25}],
            "orders": {"orders": [
                {"order_status": "complete", "action": "BUY", "timestamp": "2026-09-18 09:30:00"},
                {"order_status": "complete", "action": "SELL", "timestamp": "2026-09-18 10:00:00"},
                {"order_status": "rejected"},
            ]},
        },
        archive_path,
        datetime(2026, 9, 18, 10),
    )
    _write_daily_pnl_snapshot(
        {
            "positions": [{"pnl": 15}],
            "orders": {"orders": [{"order_status": "complete", "action": "BUY", "timestamp": "2026-09-18 10:30:00"}]},
        },
        archive_path,
        datetime(2026, 9, 18, 11),
    )
    _write_daily_pnl_snapshot(
        {
            "positions": [{"pnl": -5}],
            "orders": {"orders": [{"order_status": "complete", "action": "BUY", "timestamp": "2026-10-01 10:00:00"}]},
        },
        archive_path,
        datetime(2026, 10, 1, 10),
    )

    archive = json.loads(archive_path.read_text(encoding="utf-8"))
    assert archive["2026-09"]["18"]["pnl"] == 15
    assert archive["2026-09"]["18"]["trades"] == 1
    assert archive["2026-10"]["1"]["pnl"] == -5


def test_snapshot_does_not_overwrite_an_unreadable_archive(tmp_path, monkeypatch):
    from pathlib import Path

    archive_path = tmp_path / "daily_pnl.json"
    original = '{"2026-12":{"11":{"pnl":8026.2,"trades":3}}}'
    archive_path.write_text(original, encoding="utf-8")
    real_open = Path.open

    def failing_open(path, *args, **kwargs):
        if path == archive_path and (not args or args[0] == "r"):
            raise OSError("temporary storage failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    saved = _write_daily_pnl_snapshot(
        {"positions": [{"pnl": 50}]}, archive_path, datetime(2026, 12, 16, 10),
    )
    assert saved is False
    with real_open(archive_path, "r", encoding="utf-8") as handle:
        assert handle.read() == original


def test_daily_analytics_reports_unavailable_sources_instead_of_zeroes(tmp_path, monkeypatch):
    archive_path = tmp_path / "daily_pnl.json"
    archive_path.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(api_server, "DAILY_PNL_FILE", archive_path)
    monkeypatch.setattr(api_server, "DASHBOARD_DATA_FILE", tmp_path / "dashboard_data.json")
    monkeypatch.setattr(api_server, "_load_daily_pnl_from_database", lambda year, month: (_ for _ in ()).throw(RuntimeError("database unavailable")))

    response = api_server.app.test_client().get("/api/analytics/daily?year=2026&month=12")

    assert response.status_code == 503
    assert "unavailable" in response.get_json()["error"].lower()


def test_daily_analytics_warns_when_database_is_unavailable(tmp_path, monkeypatch):
    archive_path = tmp_path / "daily_pnl.json"
    archive_path.write_text('{"2026-12":{"16":{"pnl":50,"trades":1}}}', encoding="utf-8")
    monkeypatch.setattr(api_server, "DAILY_PNL_FILE", archive_path)
    monkeypatch.setattr(api_server, "DASHBOARD_DATA_FILE", tmp_path / "dashboard_data.json")
    monkeypatch.setattr(api_server, "_load_daily_pnl_from_database", lambda year, month: (_ for _ in ()).throw(RuntimeError("database unavailable")))

    response = api_server.app.test_client().get("/api/analytics/daily?year=2026&month=12")

    assert response.status_code == 200
    assert response.get_json()["days"]["16"]["pnl"] == 50
    assert "incomplete" in response.get_json()["history_warning"].lower()


def test_daily_analytics_recovers_database_history_after_startup_failure(tmp_path, monkeypatch):
    from core import db_sync
    from core.db_connection import DatabaseConnection, init_db_connection
    from core.db_models import DailyPnL

    database_path = tmp_path / "trading.db"
    monkeypatch.setenv("DB_URL", f"sqlite:///{database_path}")
    monkeypatch.setattr(api_server, "DAILY_PNL_FILE", tmp_path / "daily_pnl.json")
    monkeypatch.setattr(api_server, "DASHBOARD_DATA_FILE", tmp_path / "dashboard_data.json")
    DatabaseConnection.close_all()
    try:
        init_db_connection()
        with DatabaseConnection.get_session() as session:
            session.add(DailyPnL(strategy_name="ALL", trade_date=datetime(2026, 12, 11), net_pnl=8026.2, total_trades=3))
            session.commit()
        DatabaseConnection.close_all()
        monkeypatch.setattr(db_sync, "_next_init_attempt", 0.0)

        response = api_server.app.test_client().get("/api/analytics/daily?year=2026&month=12")

        assert response.status_code == 200
        assert response.get_json()["days"]["11"]["pnl"] == 8026.2
    finally:
        DatabaseConnection.close_all()


def test_weekend_snapshot_does_not_copy_previous_day_pnl_without_weekend_fills(tmp_path):
    archive_path = tmp_path / "daily_pnl.json"
    initial = {"2026-12": {"11": {"pnl": 8026.2, "trades": 3}}}
    archive_path.write_text(json.dumps(initial), encoding="utf-8")
    saved = _write_daily_pnl_snapshot(
        {"positions": [{"pnl": 8026.2}], "orders": {"orders": [
            {"order_status": "complete", "action": "BUY", "timestamp": "2026-12-11 13:00:00"},
        ]}}, archive_path, datetime(2026, 12, 12, 0, 43),
    )
    assert saved is False
    assert json.loads(archive_path.read_text()) == initial


def test_weekend_snapshot_keeps_actual_weekend_fills(tmp_path):
    archive_path = tmp_path / "daily_pnl.json"
    saved = _write_daily_pnl_snapshot(
        {"positions": [{"pnl": 200}], "orders": {"orders": [
            {"order_status": "complete", "action": "SELL", "timestamp": "2026-12-12 10:00:00"},
        ]}}, archive_path, datetime(2026, 12, 12, 10, 5),
    )
    assert saved is True
    assert json.loads(archive_path.read_text())["2026-12"]["12"]["pnl"] == 200


def test_daily_analytics_hides_weekend_carryover_without_erasing_archive(tmp_path, monkeypatch):
    archive_path = tmp_path / "daily_pnl.json"
    archive = {"2026-12": {
        "11": {"pnl": 8026.2, "trades": 3},
        "12": {"pnl": 8026.2, "trades": 0},
        "13": {"pnl": 8026.2, "trades": 0},
        "19": {"pnl": 200, "trades": 1},
    }}
    archive_path.write_text(json.dumps(archive), encoding="utf-8")
    monkeypatch.setattr(api_server, "DAILY_PNL_FILE", archive_path)
    monkeypatch.setattr(api_server, "DASHBOARD_DATA_FILE", tmp_path / "dashboard_data.json")
    monkeypatch.setattr(api_server, "_load_daily_pnl_from_database", lambda year, month: {})

    response = api_server.app.test_client().get("/api/analytics/daily?year=2026&month=12")

    assert response.status_code == 200
    data = response.get_json()
    assert data["days"]["11"]["pnl"] == 8026.2
    assert data["days"]["12"]["pnl"] == 0
    assert data["days"]["13"]["pnl"] == 0
    assert data["days"]["19"]["pnl"] == 200
    assert data["month_summary"]["total_pnl"] == 8226.2
    assert json.loads(archive_path.read_text()) == archive


def test_daily_analytics_keeps_confirmed_weekend_sell_only_session(tmp_path, monkeypatch):
    archive_path = tmp_path / "daily_pnl.json"
    archive_path.write_text(json.dumps({"2026-12": {
        "11": {"pnl": 200, "trades": 1},
        "12": {"pnl": 200, "trades": 0, "confirmed_trading_activity": True},
    }}), encoding="utf-8")
    monkeypatch.setattr(api_server, "DAILY_PNL_FILE", archive_path)
    monkeypatch.setattr(api_server, "DASHBOARD_DATA_FILE", tmp_path / "dashboard_data.json")
    monkeypatch.setattr(api_server, "_load_daily_pnl_from_database", lambda year, month: {})

    data = api_server.app.test_client().get("/api/analytics/daily?year=2026&month=12").get_json()

    assert data["days"]["12"]["pnl"] == 200
    assert data["month_summary"]["total_pnl"] == 400


def test_weekend_database_summary_requires_a_same_day_fill(monkeypatch):
    from datetime import date
    from core import db_sync, db_utils

    class Saturday(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 12)

    calls = []
    monkeypatch.setattr(db_sync, "date", Saturday)
    monkeypatch.setattr(db_utils, "record_daily_pnl", lambda **values: calls.append(values))
    data = {"positions": [{"pnl": 8026.2}], "orders": {"orders": [
        {"order_status": "complete", "action": "BUY", "timestamp": "2026-12-11 13:00:00"},
    ]}}
    db_sync._write_daily_total(data)
    assert calls == []

    data["orders"]["orders"].append({
        "order_status": "complete", "action": "SELL", "timestamp": "2026-12-12 10:00:00",
    })
    db_sync._write_daily_total(data)
    assert len(calls) == 1
    assert calls[0]["net_pnl"] == 8026.2


def test_snapshot_does_not_copy_yesterdays_orders_and_persists_today_zero(tmp_path):
    archive_path = tmp_path / "daily_pnl.json"
    archive_path.write_text(json.dumps({
        "2026-10": {"13": {"pnl": 5057, "trades": 4}},
    }), encoding="utf-8")

    assert _write_daily_pnl_snapshot(
        {
            "positions": [],
            "orders": {"orders": [
                {"order_status": "complete", "action": "BUY", "timestamp": "2026-10-13 14:00:00"},
            ]},
            "account": {"today_realized_pnl": 0, "realized_pnl": 5057},
        },
        archive_path,
        datetime(2026, 10, 14, 10),
    )

    archive = json.loads(archive_path.read_text(encoding="utf-8"))
    assert archive["2026-10"]["13"]["pnl"] == 5057
    assert archive["2026-10"]["14"]["pnl"] == 0
    assert archive["2026-10"]["14"]["trades"] == 0


def test_snapshot_parses_broker_timestamps_and_counts_entries_not_exits(tmp_path):
    archive_path = tmp_path / "daily_pnl.json"

    assert _write_daily_pnl_snapshot(
        {
            "positions": [{"pnl": -2028}],
            "orders": {"orders": [
                {"order_status": "complete", "action": "BUY", "timestamp": "18-Nov-2026 12:01:54"},
                {"order_status": "complete", "action": "SELL", "timestamp": "18-Nov-2026 12:15:09"},
            ]},
        },
        archive_path,
        datetime(2026, 11, 18, 12, 20),
    )

    archive = json.loads(archive_path.read_text(encoding="utf-8"))
    assert archive["2026-11"]["18"]["trades"] == 1


def test_live_analytics_overrides_stale_archive_with_valid_zero_day(tmp_path, monkeypatch):
    today = datetime.now()
    month_key = today.strftime("%Y-%m")
    day_key = str(today.day)
    archive_path = tmp_path / "daily_pnl.json"
    archive_path.write_text(json.dumps({
        month_key: {day_key: {"pnl": 5057, "trades": 4}},
    }), encoding="utf-8")
    dashboard_path = tmp_path / "dashboard_data.json"
    dashboard_path.write_text(json.dumps({
        "timestamp": today.isoformat(),
        "positions": [],
        "orders": {"orders": [
            {"order_status": "complete", "timestamp": (today - timedelta(days=1)).isoformat()},
        ]},
        "account": {"today_realized_pnl": 0, "realized_pnl": 5057},
    }), encoding="utf-8")
    monkeypatch.setattr(api_server, "DAILY_PNL_FILE", archive_path)
    monkeypatch.setattr(api_server, "DASHBOARD_DATA_FILE", dashboard_path)
    monkeypatch.setattr(api_server, "_load_daily_pnl_from_database", lambda year, month: {})

    response = api_server.app.test_client().get(
        f"/api/analytics/daily?year={today.year}&month={today.month}"
    )

    assert response.status_code == 200
    day = response.get_json()["days"][day_key]
    assert day["pnl"] == 0
    assert day["trades"] == 0


def test_daily_analytics_returns_requested_month_and_month_summary(tmp_path, monkeypatch):
    archive_path = tmp_path / "daily_pnl.json"
    archive_path.write_text(json.dumps({
        "2020-02": {
            "3": {"pnl": 120, "trades": 2},
            "11": {"pnl": -80, "trades": 1},
            "12": {"pnl": 900, "trades": 0},
        },
        "2020-03": {"1": {"pnl": 400, "trades": 1}},
    }), encoding="utf-8")
    monkeypatch.setattr(api_server, "DAILY_PNL_FILE", archive_path)
    monkeypatch.setattr(api_server, "DASHBOARD_DATA_FILE", tmp_path / "dashboard_data.json")
    monkeypatch.setattr(api_server, "_load_daily_pnl_from_database", lambda year, month: {})

    response = api_server.app.test_client().get("/api/analytics/daily?year=2020&month=2")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["month"] == "February 2020"
    assert payload["days"]["3"]["pnl"] == 120
    assert payload["month_summary"] == {
        "total_pnl": 940,
        "best_day": {"day": 12, "pnl": 900},
        "worst_day": {"day": 11, "pnl": -80},
        "winning_days": 2,
        "losing_days": 1,
        "total_trading_days": 3,
    }


def test_daily_analytics_reset_only_clears_selected_month(tmp_path, monkeypatch):
    archive_path = tmp_path / "daily_pnl.json"
    archive_path.write_text(json.dumps({
        "2020-02": {"3": {"pnl": 120, "trades": 2}},
        "2020-03": {"1": {"pnl": 400, "trades": 1}},
    }), encoding="utf-8")
    monkeypatch.setattr(api_server, "DAILY_PNL_FILE", archive_path)

    response = api_server.app.test_client().post("/api/analytics/daily/reset?year=2020&month=2")

    assert response.status_code == 200
    archive = json.loads(archive_path.read_text(encoding="utf-8"))
    assert archive["2020-02"] == {}
    assert archive["2020-03"]["1"]["pnl"] == 400