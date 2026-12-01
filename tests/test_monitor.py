import asyncio

import config as config_mod
import database as db
from monitor import Monitor
from probe import ProbeResult


class Clock:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class ScriptProbe:
    name = "script"

    def __init__(self):
        self.up = True
        self.valid = True

    async def probe(self):
        if not self.valid:
            return ProbeResult(False, False, False, error="not_configured")
        if self.up:
            return ProbeResult(True, True, True, 12.0, device_id="DEV", host="10.0.0.2")
        return ProbeResult(True, False, False, error="timeout", device_id="DEV", host="10.0.0.2")

    async def close(self):
        pass


def make(conn, clock, probe):
    cfg = config_mod.Config()
    cfg.monitor.check_gateway = False
    m = Monitor(cfg, conn, probe=probe, clock=clock)
    return m


def steps(m, clock, n, dt=10.0):
    for _ in range(n):
        asyncio.run(m.step())
        clock.t += dt


def test_outage_cycle_persisted(conn):
    clock, probe = Clock(), ScriptProbe()
    m = make(conn, clock, probe)
    m.startup()
    steps(m, clock, 3)
    probe.up = False
    steps(m, clock, 10)
    assert db.get_open_event(conn) is not None
    probe.up = True
    steps(m, clock, 3)
    evs = conn.execute("SELECT * FROM outage_events").fetchall()
    assert len(evs) == 1 and evs[0]["status"] == "closed"
    assert evs[0]["duration_s"] > 90
    seg = conn.execute("SELECT * FROM coverage_segments").fetchall()
    assert len(seg) == 1
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 16


def test_invalid_probe_does_not_extend_coverage(conn):
    clock, probe = Clock(), ScriptProbe()
    m = make(conn, clock, probe)
    m.startup()
    probe.valid = False
    steps(m, clock, 5)
    assert conn.execute("SELECT COUNT(*) FROM coverage_segments").fetchone()[0] == 0
    assert db.get_open_event(conn) is None


def test_short_restart_resumes_open_event(conn):
    clock, probe = Clock(), ScriptProbe()
    m = make(conn, clock, probe)
    m.startup()
    steps(m, clock, 2)
    probe.up = False
    steps(m, clock, 5)
    m.shutdown("test")
    ev_id = db.get_open_event(conn)["id"]
    clock.t += 15
    m2 = make(conn, clock, probe)
    m2.startup()
    assert m2.detector.event and m2.detector.event["id"] == ev_id
    probe.up = True
    steps(m2, clock, 3)
    assert db.get_event(conn, ev_id)["status"] == "closed"


def test_long_gap_marks_event_incomplete(conn):
    clock, probe = Clock(), ScriptProbe()
    m = make(conn, clock, probe)
    m.startup()
    steps(m, clock, 2)
    probe.up = False
    steps(m, clock, 5)
    ev_id = db.get_open_event(conn)["id"]
    clock.t += 3600  # monitor dead for an hour (crash, no clean shutdown)
    m2 = make(conn, clock, probe)
    m2.startup()
    ev = db.get_event(conn, ev_id)
    assert ev["status"] == "incomplete" and ev["monitor_gap"] == 1 and ev["confidence"] == "low"
    assert db.get_open_event(conn) is None
    assert m2.detector.state == "UNKNOWN"
    crashed = conn.execute("SELECT end_reason FROM monitor_sessions WHERE id=?", (m.session_id,)).fetchone()
    assert crashed["end_reason"] == "crash_or_power_loss"


def test_simulated_backend_runs(tmp_path, monkeypatch):
    from probe import SimulatedProbe
    cfg = config_mod.Config()
    cfg.monitor.poll_interval_s = 0.01
    cfg.monitor.check_gateway = False
    conn = db.connect(tmp_path / "s.db")
    ctl = tmp_path / "sim_power"
    ctl.write_text("on")
    m = Monitor(cfg, conn, probe=SimulatedProbe(cfg, ctl))
    asyncio.run(m.run(max_steps=3))
    assert conn.execute("SELECT COUNT(*) FROM observations WHERE ok=1").fetchone()[0] == 3
    assert conn.execute("SELECT end_reason FROM monitor_sessions").fetchone()[0] == "stopped"


def test_gateway_redetected_when_missing_at_startup(conn, monkeypatch):
    """Boot race: no default route at startup -> gateway must be re-detected later."""
    import monitor as monitor_mod
    route = {"gw": None}
    pings = []

    async def fake_ping(host, timeout_s=1.0):
        pings.append(host)
        return True

    monkeypatch.setattr(monitor_mod, "default_gateway", lambda: route["gw"])
    monkeypatch.setattr(monitor_mod, "ping", fake_ping)
    clock, probe = Clock(), ScriptProbe()
    cfg = config_mod.Config()
    cfg.monitor.check_gateway = True
    m = Monitor(cfg, conn, probe=probe, clock=clock)
    assert m.gateway is None
    m.startup()
    probe.up = False
    steps(m, clock, 2)              # network not up yet: no ping possible
    assert pings == []
    route["gw"] = "192.168.0.1"     # Wi-Fi comes up
    steps(m, clock, 2)
    assert m.gateway == "192.168.0.1" and pings == ["192.168.0.1"] * 2
    gw = conn.execute("SELECT gateway_ok FROM observations WHERE reachable=0 ORDER BY ts").fetchall()
    assert [r[0] for r in gw] == [None, None, 1, 1]
