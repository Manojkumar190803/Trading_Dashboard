import json
from datetime import date

import api_server


def test_test_trading_endpoint_deduplicates_identical_alerts(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(api_server, "_today_ist", lambda: date(2026, 11, 23), raising=False)
    logs = tmp_path / "logs"
    logs.mkdir()
    duplicate = {
        "id": "23-first",
        "timestamp": "2026-11-23T09:20:00",
        "execution_mode": "TEST",
        "instrument_id": "23",
        "instrument_name": "nifty",
        "strategy": "HD",
        "category": "RISK",
        "message": "HD contracts not locked",
    }
    duplicate_copy = {**duplicate, "id": "23-second"}
    lock = {**duplicate, "id": "23-third", "category": "ATM_LOCK", "message": "Contracts locked"}
    repeated_lock = {**lock, "id": "23-fourth", "timestamp": "2026-11-23T13:42:00"}
    (logs / "test_trading_23.json").write_text(json.dumps({
        "instrument_id": "23",
        "instrument_name": "nifty",
        "strategy": "HD",
        "execution_mode": "TEST",
        "alerts": [duplicate, duplicate_copy, lock, repeated_lock],
    }))

    response = api_server.app.test_client().get("/api/test-trading")

    assert response.status_code == 200
    alerts = response.get_json()["alerts"]
    assert [alert["id"] for alert in alerts] == ["23-first", "23-third"]


def test_test_trading_endpoint_returns_only_today_alerts_in_ist(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(api_server, "_today_ist", lambda: date(2026, 11, 26), raising=False)
    logs = tmp_path / "logs"
    logs.mkdir()
    alerts = [
        {"id": "yesterday", "timestamp": "2026-11-25T23:59:59", "category": "SETUP"},
        {"id": "today", "timestamp": "2026-11-26T00:00:00", "category": "SETUP"},
        {"id": "utc-today", "timestamp": "2026-11-25T18:30:00Z", "category": "SIGNAL"},
        {"id": "utc-yesterday", "timestamp": "2026-11-25T18:29:59Z", "category": "SIGNAL"},
        {"id": "future", "timestamp": "2026-11-27T00:00:00", "category": "SETUP"},
        {"id": "invalid", "timestamp": "not-a-date", "category": "SETUP"},
    ]
    payload = {
        "execution_mode": "TEST",
        "positions": [
            {"symbol": "OPEN", "unrealized_pnl": 10, "opened_at": "2026-11-26T09:30:00"},
            {"symbol": "STALE", "unrealized_pnl": 99, "opened_at": "2026-11-25T09:30:00"},
        ],
        "trades": [
            {"pnl": 5, "exit_time": "2026-11-26T10:00:00"},
            {"pnl": 500, "exit_time": "2026-11-25T10:00:00"},
        ],
        "alerts": alerts,
    }
    state_file = logs / "test_trading_23.json"
    state_file.write_text(json.dumps(payload))

    response = api_server.app.test_client().get("/api/test-trading")

    assert response.status_code == 200
    result = response.get_json()
    assert {alert["id"] for alert in result["alerts"]} == {"today", "utc-today"}
    assert result["positions"] == payload["positions"][:1]
    assert result["trades"] == payload["trades"][:1]
    assert json.loads(state_file.read_text()) == payload
