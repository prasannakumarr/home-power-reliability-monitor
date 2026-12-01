from datetime import date, datetime
from zoneinfo import ZoneInfo

import analytics
import database as db
from outage_detector import DetectorSettings, estimate_event

TZ = ZoneInfo("Asia/Kolkata")


def ts(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp()


def add_event(conn, start, end, network=False, verification=None):
    ev = {"status": "closed", "last_ok_utc": start - 5, "first_fail_utc": start + 5,
          "last_fail_utc": end - 5, "first_ok_utc": end + 5, "gateway_checks": 10,
          "gateway_failures": 10 if network else 0, "flaps": 0, "monitor_gap": 0}
    estimate_event(ev, DetectorSettings())
    eid = db.save_event(conn, ev)
    if verification:
        db.set_verification(conn, eid, verification, None)
    return eid


def test_interval_math():
    assert analytics.merge([(0, 2), (1, 3), (5, 6)]) == [(0, 3), (5, 6)]
    assert analytics.intersect([(0, 10)], [(2, 3), (5, 20)]) == [(2, 3), (5, 10)]
    assert analytics.measure([(0, 2), (1, 3)]) == 3


def test_metrics_basic(conn):
    day = date(2026, 1, 5)  # Monday
    a, b = ts(2026, 1, 5), ts(2026, 1, 6)
    conn.execute("INSERT INTO coverage_segments(start_utc,end_utc) VALUES (?,?)", (a, b - 6 * 3600))  # 18h covered
    add_event(conn, ts(2026, 1, 5, 10), ts(2026, 1, 5, 11))            # 1 h counted
    add_event(conn, ts(2026, 1, 5, 14), ts(2026, 1, 5, 14, 30))        # 30 min counted
    add_event(conn, ts(2026, 1, 5, 15), ts(2026, 1, 5, 16), network=True)  # unknown
    add_event(conn, ts(2026, 1, 5, 17), ts(2026, 1, 5, 17, 10), verification="false_positive")
    s = analytics.compute(conn, day, day, TZ, now=b + 10)
    m = s["metrics"]
    assert m["total_outages"] == 2
    assert round(m["total_downtime_s"]) == 5400
    assert round(m["coverage_pct"]) == 75
    assert round(m["network_unknown_s"]) == 3600
    valid = 18 * 3600 - 3600
    assert abs(m["availability_pct"] - 100 * (valid - 5400) / valid) < 1e-3
    assert m["longest_s"] == 3600 and m["shortest_s"] == 1800
    assert s["hour_of_day"][10] == 1 and s["hour_of_day"][14] == 1
    assert s["weekday"]["counts"][0] == 2
    assert s["daily"][0]["outage_free"] is False
    assert s["heatmap"]["downtime_min"][0][10] == 60


def test_unknown_time_not_counted_as_downtime(conn):
    day = date(2026, 2, 1)
    a, b = ts(2026, 2, 1), ts(2026, 2, 2)
    conn.execute("INSERT INTO coverage_segments(start_utc,end_utc) VALUES (?,?)", (a, a + 3600))
    s = analytics.compute(conn, day, day, TZ, now=b)
    m = s["metrics"]
    assert m["availability_pct"] == 100
    assert m["total_downtime_s"] == 0
    assert round(m["unknown_s"]) == 23 * 3600
    assert s["daily"][0]["outage_free"] is False  # insufficient coverage


def test_confirmed_network_event_counts(conn):
    day = date(2026, 3, 1)
    a, b = ts(2026, 3, 1), ts(2026, 3, 2)
    conn.execute("INSERT INTO coverage_segments(start_utc,end_utc) VALUES (?,?)", (a, b))
    add_event(conn, ts(2026, 3, 1, 9), ts(2026, 3, 1, 10), network=True, verification="confirmed")
    m = analytics.compute(conn, day, day, TZ, now=b)["metrics"]
    assert m["total_outages"] == 1 and round(m["total_downtime_s"]) == 3600


def test_well_covered_flag(conn):
    """A day with too little monitoring (Pi down most of the day) is flagged for the averages."""
    a = ts(2026, 3, 2)
    for lo, hi in [(a, a + 86400 + 3600), (a + 2 * 86400, a + 3 * 86400)]:  # day 2: only 1 h
        conn.execute("INSERT INTO coverage_segments(start_utc,end_utc) VALUES (?,?)", (lo, hi))
    s = analytics.compute(conn, date(2026, 3, 2), date(2026, 3, 4), TZ, now=a + 3 * 86400)
    assert [d["well_covered"] for d in s["daily"]] == [True, False, True]


def test_period_starts_when_monitoring_began(conn):
    """Days before the monitor existed are not counted as unknown time."""
    start = ts(2026, 4, 3, 9, 30)  # monitoring began mid-day on day 3
    end = ts(2026, 4, 6)
    conn.execute("INSERT INTO coverage_segments(start_utc,end_utc) VALUES (?,?)", (start, end))
    s = analytics.compute(conn, date(2026, 4, 1), date(2026, 4, 5), TZ, now=end)
    assert s["metrics"]["coverage_pct"] == 100
    assert round(s["metrics"]["unknown_s"]) == 0
    assert s["range"]["monitoring_since_utc"] == start
    assert [d["date"] for d in s["daily"]] == ["2026-04-03", "2026-04-04", "2026-04-05"]
    assert s["daily"][0]["coverage_pct"] == 100 and s["daily"][0]["well_covered"]
    assert s["timeline"]["monitor_gaps"] == []
