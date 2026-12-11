import api_server


def test_health_reports_whether_angel_one_credentials_are_configured(monkeypatch):
    client = api_server.app.test_client()
    for name in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"):
        monkeypatch.delenv(name, raising=False)

    assert client.get("/api/health").get_json()["broker"] == "not_configured"

    for name, value in (("ANGEL_API_KEY", "k"), ("ANGEL_CLIENT_CODE", "c"), ("ANGEL_PIN", "p"), ("ANGEL_TOTP_SECRET", "S")):
        monkeypatch.setenv(name, value)
    body = client.get("/api/health").get_json()

    assert body["broker"] == "configured" and body["status"] == "healthy"


def test_state_changing_requests_require_the_configured_token(monkeypatch):
    client = api_server.app.test_client()
    monkeypatch.setenv("DASHBOARD_API_TOKEN", "secret-token")

    assert client.delete("/api/instruments/999").status_code == 401
    assert client.delete(
        "/api/instruments/999", headers={"X-API-Token": "wrong"},
    ).status_code == 401
    assert client.get("/api/health").status_code == 200

    # A correct token reaches the endpoint itself rather than being rejected.
    assert client.delete(
        "/api/instruments/999", headers={"X-API-Token": "secret-token"},
    ).status_code != 401


def test_cross_origin_browser_calls_are_limited_to_the_dashboard():
    client = api_server.app.test_client()

    allowed = client.get("/api/health", headers={"Origin": "http://localhost:3005"})
    other = client.get("/api/health", headers={"Origin": "http://evil.example"})

    assert allowed.headers.get("Access-Control-Allow-Origin") == "http://localhost:3005"
    assert other.headers.get("Access-Control-Allow-Origin") is None
