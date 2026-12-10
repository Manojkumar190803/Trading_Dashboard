import json
from datetime import datetime, timedelta

import pytest

import api_server


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    return tmp_path / "logs"


def stamp(days_ago=0):
    return (datetime.now(api_server.IST) - timedelta(days=days_ago)).isoformat()


def write_ledger(logs, name="test_trading_1.json", **sections):
    payload = {"execution_mode": "TEST", "instrument_id": "1", "instrument_name": "NIFTY", "strategy": "HD"}
    payload.update(sections)
    (logs / name).write_text(json.dumps(payload))


def test_test_activity_only_counts_today(logs):
    write_ledger(
        logs,
        orders=[
            {"orderid": "today", "timestamp": stamp()},
            {"orderid": "old", "timestamp": stamp(8)},
            {"orderid": "undated"},
        ],
        trades=[
            {"id": "t-today", "exit_time": stamp(), "pnl": 100.5},
            {"id": "t-old", "exit_time": stamp(3), "pnl": 1219.0},
        ],
        positions=[
            {"symbol": "OPEN-TODAY", "opened_at": stamp(), "unrealized_pnl": 25},
            {"symbol": "OPEN-OLD", "opened_at": stamp(2), "unrealized_pnl": 999},
        ],
    )

    body = api_server.app.test_client().get("/api/test-trading").get_json()

    assert [order["orderid"] for order in body["orders"]] == ["today"]
    assert [trade["id"] for trade in body["trades"]] == ["t-today"]
    assert [position["symbol"] for position in body["positions"]] == ["OPEN-TODAY"]
    assert body["summary"] == {
        "open_positions": 1,
        "open_pnl": 25.0,
        "realized_pnl": 100.5,
        "net_pnl": 125.5,
        "completed_trades": 1,
        "updated_at": "",
    }


def test_test_activity_is_empty_when_nothing_happened_today(logs):
    write_ledger(logs, trades=[{"id": "old", "exit_time": stamp(5), "pnl": 500}])

    summary = api_server.app.test_client().get("/api/test-trading").get_json()["summary"]

    assert summary["completed_trades"] == 0 and summary["realized_pnl"] == 0


def test_analytics_summary_ignores_a_snapshot_from_a_previous_day(logs):
    snapshot = {
        "timestamp": stamp(1)[:19],
        "positions": [{"pnl": 2340}],
        "orders": {"orders": [{"order_status": "complete"}]},
    }
    (logs / "dashboard_data.json").write_text(json.dumps(snapshot))
    client = api_server.app.test_client()

    stale = client.get("/api/analytics/summary").get_json()

    assert stale["stale"] is True and stale["total_pnl"] == 0 and stale["trades_completed"] == 0
    assert "not today" in stale["message"]

    snapshot["timestamp"] = stamp()[:19]
    (logs / "dashboard_data.json").write_text(json.dumps(snapshot))
    fresh = client.get("/api/analytics/summary").get_json()

    assert fresh["total_pnl"] == 2340 and fresh["trades_completed"] == 1 and "stale" not in fresh


def test_analytics_summary_reports_missing_or_untimestamped_snapshots(logs):
    client = api_server.app.test_client()
    assert client.get("/api/analytics/summary").get_json()["message"] == "No data available yet"

    (logs / "dashboard_data.json").write_text(json.dumps({"positions": []}))
    body = client.get("/api/analytics/summary").get_json()

    assert body["stale"] is True and "unknown date" in body["message"]
