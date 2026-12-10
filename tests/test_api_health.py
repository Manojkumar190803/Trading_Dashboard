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
