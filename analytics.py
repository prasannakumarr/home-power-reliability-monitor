"""Reliability metrics and chart data, derived from stored events + coverage.

Time accounting for a selected range (clipped to "now", and to the first
monitored moment so time before the monitor existed is not counted):

    period        = selected range
    covered       = time inside coverage segments (monitor producing valid data)
    unknown       = period - covered            (monitor down / not configured)
                  + covered time inside unverified *network_issue* events
                    (plug unreachable but router also failing: power state unknown)
    valid         = covered - network-unknown
    downtime      = counted outage time inside coverage
    availability  = (valid - downtime) / valid       <- estimated ELECTRICITY availability
    coverage      = covered / period                 <- MONITORING availability

An event is *counted* as an outage when the user confirmed it, or when it is
classified suspected_power_outage and not marked false_positive.
"""
from __future__ import annotations

import math
import statistics
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import database as db
from outage_detector import NETWORK, POWER

DURATION_BUCKETS = [
    ("0–5 min", 0, 5 * 60), ("5–15 min", 5 * 60, 15 * 60), ("15–30 min", 15 * 60, 30 * 60),
    ("30–60 min", 30 * 60, 3600), ("1–2 h", 3600, 7200), ("2–4 h", 7200, 14400),
    (">4 h", 14400, math.inf),
]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

Interval = tuple[float, float]


# ---------------------------------------------------------------- interval math
def clip(iv: list[Interval], lo: float, hi: float) -> list[Interval]:
    return [(max(a, lo), min(b, hi)) for a, b in iv if b > lo and a < hi and min(b, hi) > max(a, lo)]


def merge(iv: list[Interval]) -> list[Interval]:
    out: list[list[float]] = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def intersect(x: list[Interval], y: list[Interval]) -> list[Interval]:
    x, y = merge(x), merge(y)
    i = j = 0
    out = []
    while i < len(x) and j < len(y):
        a, b = max(x[i][0], y[j][0]), min(x[i][1], y[j][1])
        if a < b:
            out.append((a, b))
        if x[i][1] < y[j][1]:
            i += 1
        else:
            j += 1
    return out


def measure(iv: list[Interval]) -> float:
    return sum(b - a for a, b in merge(iv))


def measure_in(iv: list[Interval], lo: float, hi: float) -> float:
    return measure(clip(iv, lo, hi))


# ---------------------------------------------------------------- classification
def is_counted(ev: dict) -> bool:
    if ev.get("verification") == "confirmed":
        return True
    return ev.get("classification") == POWER and ev.get("verification") != "false_positive"


def is_network_unknown(ev: dict) -> bool:
    return ev.get("classification") == NETWORK and ev.get("verification") is None


def event_interval(ev: dict, now: float) -> Interval | None:
    start = ev.get("start_utc")
    if start is None:
        return None
    end = ev.get("end_utc")
    if end is None:  # open event: known to be out at least until the last failed check
        end = max(ev.get("last_fail_utc") or start, start)
    return (start, end)


def percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


# ---------------------------------------------------------------- range helpers
def local_day_bounds(day: date, tz: ZoneInfo) -> tuple[float, float]:
    a = datetime(day.year, day.month, day.day, tzinfo=tz)
    b = a + timedelta(days=1)
    return a.timestamp(), b.timestamp()


def date_range_to_utc(start: date, end_inclusive: date, tz: ZoneInfo) -> tuple[float, float]:
    return local_day_bounds(start, tz)[0], local_day_bounds(end_inclusive, tz)[1]


# ---------------------------------------------------------------- main
def compute(conn, start_day: date, end_day: date, tz: ZoneInfo, now: float,
            min_day_coverage: float = 0.9) -> dict:
    range_lo, range_hi = date_range_to_utc(start_day, end_day, tz)
    hi = min(range_hi, now)
    lo = min(range_lo, hi)
    # Time before the monitor ever ran is not "unknown"; it is outside the
    # monitored history. Start the period at the first coverage segment.
    epoch = db.monitoring_epoch(conn)
    clipped = epoch is not None and lo < epoch < hi
    if clipped:
        lo = epoch

    coverage = merge(db.coverage_overlapping(conn, lo, hi))
    coverage_c = clip(coverage, lo, hi)
    events = db.events_overlapping(conn, lo, hi)

    counted, netunk = [], []
    for ev in events:
        iv = event_interval(ev, now)
        ev["_iv"] = iv
        if iv is None:
            continue
        if is_counted(ev):
            counted.append(ev)
        elif is_network_unknown(ev):
            netunk.append(ev)

    out_iv = intersect([e["_iv"] for e in counted], coverage_c)
    net_iv = intersect([e["_iv"] for e in netunk], coverage_c)

    period_s = hi - lo
    covered_s = measure(coverage_c)
    net_s = measure(net_iv)
    downtime_s = measure(out_iv)
    valid_s = max(covered_s - net_s, 0.0)
    powered_s = max(valid_s - downtime_s, 0.0)

    starting = [e for e in counted if lo <= e["start_utc"] < hi]
    durations = sorted(e["duration_s"] for e in starting if e.get("duration_s") is not None)

    # ---------- per day
    days = []
    d = max(start_day, datetime.fromtimestamp(lo, tz).date())
    tz_now_day = datetime.fromtimestamp(now, tz).date()
    while d <= end_day and d <= tz_now_day:
        a, b = local_day_bounds(d, tz)
        a = max(a, lo)  # first monitored day: count from when monitoring began
        b_eff = min(b, now)
        cov = measure_in(coverage_c, a, b_eff)
        down = measure_in(out_iv, a, b_eff)
        net = measure_in(net_iv, a, b_eff)
        valid = cov - net
        n = sum(1 for e in counted if a <= e["start_utc"] < b)
        span = max(b_eff - a, 1.0)
        days.append({
            "date": d.isoformat(), "weekday": WEEKDAYS[d.weekday()],
            "outages": n, "downtime_min": round(down / 60, 2),
            "coverage_pct": round(100 * cov / span, 2),
            "availability_pct": round(100 * (valid - down) / valid, 3) if valid > 0 else None,
            "outage_free": n == 0 and down == 0 and cov / span >= min_day_coverage,
            # enough monitoring that this day's numbers are meaningful (used for averages)
            "well_covered": cov / span >= min_day_coverage,
        })
        d += timedelta(days=1)

    # ---------- per month
    months: dict[str, dict] = {}
    for row in days:
        a, b = local_day_bounds(date.fromisoformat(row["date"]), tz)
        a, b = max(a, lo), min(b, now)
        m = months.setdefault(row["date"][:7], {"month": row["date"][:7], "valid": 0.0, "down": 0.0,
                                                 "covered": 0.0, "span": 0.0, "outages": 0})
        cov = measure_in(coverage_c, a, b)
        m["covered"] += cov
        m["valid"] += cov - measure_in(net_iv, a, b)
        m["down"] += measure_in(out_iv, a, b)
        m["span"] += b - a
        m["outages"] += row["outages"]
    monthly = [{
        "month": m["month"], "outages": m["outages"],
        "downtime_min": round(m["down"] / 60, 1),
        "coverage_pct": round(100 * m["covered"] / m["span"], 2) if m["span"] else None,
        "availability_pct": round(100 * (m["valid"] - m["down"]) / m["valid"], 3) if m["valid"] > 0 else None,
    } for m in months.values()]

    # ---------- patterns (by local start time)
    hour_counts = [0] * 24
    weekday_counts = [0] * 7
    heat_counts = [[0] * 24 for _ in range(7)]
    heat_minutes = [[0.0] * 24 for _ in range(7)]
    for e in starting:
        t = datetime.fromtimestamp(e["start_utc"], tz)
        hour_counts[t.hour] += 1
        weekday_counts[t.weekday()] += 1
        heat_counts[t.weekday()][t.hour] += 1
    for a, b in out_iv:  # spread downtime across the hour cells it covers
        t = datetime.fromtimestamp(a, tz).replace(minute=0, second=0, microsecond=0)
        while t.timestamp() < b:
            cell_a, cell_b = t.timestamp(), (t + timedelta(hours=1)).timestamp()
            ov = min(b, cell_b) - max(a, cell_a)
            if ov > 0:
                heat_minutes[t.weekday()][t.hour] += ov / 60
            t += timedelta(hours=1)

    buckets = [{"label": lbl, "count": sum(1 for x in durations if lo_ <= x < hi_)}
               for lbl, lo_, hi_ in DURATION_BUCKETS]

    # weekday vs weekend: outages per covered day
    wk = {"weekday": [0, 0.0], "weekend": [0, 0.0]}
    for row in days:
        k = "weekend" if row["weekday"] in ("Sat", "Sun") else "weekday"
        wk[k][0] += row["outages"]
        wk[k][1] += row["coverage_pct"] / 100
    weekday_weekend = {k: {"outages": v[0], "covered_days": round(v[1], 2),
                           "outages_per_day": round(v[0] / v[1], 3) if v[1] else None}
                       for k, v in wk.items()}

    # ---------- timeline
    gaps = []
    cursor = lo
    for a, b in coverage_c:
        if a - cursor > 1:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    if hi - cursor > 1:
        gaps.append((cursor, hi))
    timeline = {
        "range": [lo, hi],
        "events": [{
            "id": e["id"], "start": e["_iv"][0], "end": e["_iv"][1],
            "status": e["status"], "classification": e["classification"],
            "confidence": e["confidence"], "verification": e.get("verification"),
            "counted": is_counted(e),
        } for e in events if e.get("_iv")],
        "monitor_gaps": [[a, b] for a, b in gaps],
    }

    n = len(starting)
    metrics = {
        "period_s": period_s,
        "covered_s": covered_s,
        "unknown_s": period_s - covered_s + net_s,
        "network_unknown_s": net_s,
        "valid_s": valid_s,
        "total_outages": n,
        "total_downtime_s": downtime_s,
        "availability_pct": round(100 * powered_s / valid_s, 4) if valid_s > 0 else None,
        "coverage_pct": round(100 * covered_s / period_s, 3) if period_s > 0 else None,
        "avg_duration_s": statistics.fmean(durations) if durations else None,
        "median_duration_s": statistics.median(durations) if durations else None,
        "p90_duration_s": percentile(durations, 0.9),
        "longest_s": durations[-1] if durations else None,
        "shortest_s": durations[0] if durations else None,
        "outage_free_days": sum(1 for r in days if r["outage_free"]),
        "days_in_range": len(days),
        "mtbf_s": powered_s / n if n else None,
        "mttr_s": statistics.fmean(durations) if durations else None,
        "unverified_events": sum(1 for e in events if e.get("verification") is None),
        "network_issue_events": sum(1 for e in events if e.get("classification") == NETWORK),
    }
    return {
        "range": {"start": start_day.isoformat(), "end": end_day.isoformat(), "start_utc": lo, "end_utc": hi,
                  "monitoring_since_utc": lo if clipped else None},
        "metrics": metrics,
        "daily": days,
        "monthly": monthly,
        "hour_of_day": hour_counts,
        "weekday": {"labels": WEEKDAYS, "counts": weekday_counts},
        "duration_buckets": buckets,
        "heatmap": {"counts": heat_counts, "downtime_min": [[round(x, 1) for x in r] for r in heat_minutes]},
        "weekday_vs_weekend": weekday_weekend,
        "timeline": timeline,
    }
