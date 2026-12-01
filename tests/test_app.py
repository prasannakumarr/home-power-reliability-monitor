import importlib

import pytest


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("POWER_MONITOR_DB", str(tmp_path / "app.db"))
    import app as webapp
    importlib.reload(webapp)
    return webapp.app.test_client()


def test_pages_and_api(client):
    assert client.get("/").status_code == 200
    assert client.get("/healthz").get_json()["ok"]
    st = client.get("/api/status").get_json()
    assert st["headline"] == "MONITOR_DOWN"
    s = client.get("/api/summary?start=2026-01-01&end=2026-01-31").get_json()
    assert len(s["daily"]) == 31 and s["metrics"]["total_outages"] == 0
    assert client.get("/api/summary?start=bad").status_code == 400
    assert client.get("/export/events.csv").status_code == 404


def test_dashboard_is_read_only(client):
    """No route may change data: only GET/HEAD/OPTIONS are allowed."""
    import app as webapp
    for rule in webapp.app.url_map.iter_rules():
        assert rule.methods <= {"GET", "HEAD", "OPTIONS"}, f"{rule} accepts {rule.methods}"
    assert client.post("/api/events/1/verify", json={"verification": "confirmed"}).status_code in (404, 405)


def test_set_verification(tmp_path):
    import database as db
    conn = db.connect(tmp_path / "app.db")
    eid = db.save_event(conn, {"status": "closed", "classification": "suspected_power_outage",
                               "confidence": "high", "start_utc": 1.0, "end_utc": 2.0})
    assert db.set_verification(conn, eid, "confirmed", "saw it")
    assert db.get_event(conn, eid)["verification"] == "confirmed"
    with pytest.raises(ValueError):
        db.set_verification(conn, eid, "maybe", None)
    assert not db.set_verification(conn, 999, None, None)


def _seed_status(client):
    import app as webapp
    import database as db
    conn = db.connect(webapp.cfg.db_path)
    db.set_meta(conn, "monitor.status", {
        "valid": True, "state": "ONLINE", "ok": True, "reachable": True, "host": "192.168.0.50",
        "device_id": "DEV123", "gateway": "192.168.0.1", "session_id": 7, "error_detail": "x 192.168.0.50",
        "info": {"rssi": -60, "fw_ver": "1.4.3"}})
    db.set_meta(conn, "device.selected", {"device_id": "DEV123", "mac": "AA:BB:CC:DD:EE:FF",
                                          "alias": "TapoP110", "model": "P110"})
    conn.commit()
    conn.close()


def test_public_requests_hide_lan_details(client, monkeypatch):
    import app as webapp
    monkeypatch.setattr(webapp, "PUBLIC_HOSTNAMES", {"power.example.org"})
    _seed_status(client)
    local = client.get("/api/status").get_json()
    assert local["plug"]["host"] == "192.168.0.50" and local["plug"]["selected"]["mac"]
    for headers in ({"Cf-Connecting-Ip": "203.0.113.5"}, {"Host": "power.example.org"}):
        r = client.get("/api/status", headers=headers)
        body = r.get_data(as_text=True)
        for secret in ("192.168.", "DEV123", "AA:BB:CC", "1.4.3"):
            assert secret not in body, (headers, secret)
        st = r.get_json()
        assert st["plug"]["info"] == {"rssi": -60}
        assert st["plug"]["selected"] == {"alias": "TapoP110", "model": "P110"}


def test_security_headers_and_bad_limit(client):
    r = client.get("/")
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]
    assert client.get("/api/observations?limit=abc").status_code == 400


def test_bayes_endpoint(client):
    import json
    import app as webapp
    st = client.get("/api/bayes").get_json()
    assert st["available"] is False
    path = webapp.cfg.db_path.parent / "bayes_results.json"
    path.write_text(json.dumps({"version": 1, "generated_utc": 123.0, "rate": {"per_day": {"median": 0.9}}}))
    st = client.get("/api/bayes").get_json()
    assert st["available"] is True and st["rate"]["per_day"]["median"] == 0.9 and st["now"] > 123
    path.write_text("{not json")
    assert client.get("/api/bayes").get_json()["available"] is False
