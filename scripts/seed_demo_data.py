#!/usr/bin/env python3
"""Fill a SEPARATE demo database with synthetic history so the dashboard
can be developed/previewed before real data exists.

    .venv/bin/python scripts/seed_demo_data.py --days 120          # -> data/demo.db
    POWER_MONITOR_DB=data/demo.db .venv/bin/python app.py          # view it

Never point this at the real database.
"""
import argparse
import random
import time
from pathlib import Path

import _bootstrap  # noqa: F401
import config as config_mod
import database as db
from outage_detector import DetectorSettings, estimate_event


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--db", default=str(config_mod.BASE_DIR / "data" / "demo.db"))
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()
    real = config_mod.Config().db_path.resolve()
    target = Path(a.db).resolve()
    if target == real:
        raise SystemExit("Refusing to write synthetic data into the real database.")
    if target.exists():
        target.unlink()
        for ext in ("-wal", "-shm"):
            Path(str(target) + ext).unlink(missing_ok=True)

    rng = random.Random(a.seed)
    conn = db.connect(target)
    now = time.time()
    t0 = now - a.days * 86400
    s = DetectorSettings()
    interval = 10.0

    with db.transaction(conn):
        sid = db.start_session(conn, now=t0, pid=0, hostname="demo", version="demo", backend="demo")
        # Coverage with a few monitor gaps (Pi maintenance / crash)
        gaps = sorted(rng.uniform(t0, now - 3600) for _ in range(3))
        cursor = t0
        for g in gaps:
            conn.execute("INSERT INTO coverage_segments(start_utc,end_utc,session_id) VALUES (?,?,?)", (cursor, g, sid))
            cursor = g + rng.uniform(1800, 4 * 3600)
        conn.execute("INSERT INTO coverage_segments(start_utc,end_utc,session_id) VALUES (?,?,?)", (cursor, now, sid))
        cov = [(r[0], r[1]) for r in conn.execute("SELECT start_utc,end_utc FROM coverage_segments")]

        def covered(t):
            return any(a_ <= t <= b_ for a_, b_ in cov)

        t = t0
        while True:
            hour = time.localtime(t).tm_hour
            rate = 1.2 if 14 <= hour < 17 or 19 <= hour < 22 else 0.35   # outages per day-equivalent
            t += rng.expovariate(rate / 86400)
            if t > now - 600:
                break
            dur = min(rng.lognormvariate(6.3, 1.1), 6 * 3600)
            if not (covered(t) and covered(t + dur)):
                continue
            last_ok = t - rng.uniform(0, interval)
            first_fail = last_ok + interval
            last_fail = first_fail + max(dur, 3 * interval)
            first_ok = last_fail + interval
            network = rng.random() < 0.07
            checks = int((last_fail - first_fail) / interval) + 1
            ev = {"device_id": "DEMO", "status": "closed", "last_ok_utc": last_ok, "first_fail_utc": first_fail,
                  "detected_utc": first_fail + 2 * interval, "last_fail_utc": last_fail, "first_ok_utc": first_ok,
                  "recovered_utc": first_ok + interval, "fail_count": checks, "gateway_checks": checks,
                  "gateway_failures": checks if network else 0, "flaps": 0, "monitor_gap": 0}
            estimate_event(ev, s)
            eid = db.save_event(conn, ev)
            r = rng.random()
            if r < 0.15:
                db.set_verification(conn, eid, "confirmed", "demo: noticed the lights go out")
            elif r < 0.18:
                db.set_verification(conn, eid, "false_positive", "demo: router reboot")
            t = last_fail
        db.set_meta(conn, "monitor.status", {"ts": now, "state": "ONLINE", "valid": True, "reachable": True, "ok": True,
                                             "backend": "demo", "latency_ms": 42.0, "host": "192.168.0.50",
                                             "device_id": "DEMO", "poll_interval_s": interval})
    n = conn.execute("SELECT COUNT(*) FROM outage_events").fetchone()[0]
    print(f"Demo DB {target}: {n} synthetic events over {a.days} days")


if __name__ == "__main__":
    main()
