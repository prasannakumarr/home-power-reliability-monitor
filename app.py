"""Web dashboard (Flask).

Dev:        .venv/bin/python app.py
Production: .venv/bin/waitress-serve --host 0.0.0.0 --port 8080 --threads 4 app:app
            (systemd: power-dashboard.service)
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, abort, g, jsonify, render_template, request

import analytics
import config as config_mod
import database as db

cfg = config_mod.load_config()
TZ = ZoneInfo(cfg.dashboard.timezone)

app = Flask(__name__)
app.json.sort_keys = False

# Public hostname(s) served through a Cloudflare tunnel (see README "Public access").
# Set POWER_MONITOR_PUBLIC_HOSTNAMES in .env (comma-separated), so a deployment's
# domain never has to be committed. The Cf-Connecting-Ip check below works without it.
PUBLIC_HOSTNAMES = {
    h.strip().lower()
    for h in os.environ.get("POWER_MONITOR_PUBLIC_HOSTNAMES", "").split(",")
    if h.strip()
}


def is_public() -> bool:
    """True when the request came in from the internet (through cloudflared).

    cloudflared adds a Cf-Connecting-Ip header to every request it forwards; LAN and
    tailnet visitors don't send it. Spoofing the header only hides more data, so
    trusting it is safe.
    """
    host = request.host.split(":")[0].lower()
    return bool(request.headers.get("Cf-Connecting-Ip")) or host in PUBLIC_HOSTNAMES


@app.after_request
def _security_headers(resp):
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Content-Security-Policy",
                 "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                 "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
    if request.path.startswith("/api/"):
        h.setdefault("Cache-Control", "no-store")
    return resp


def get_conn():
    if "conn" not in g:
        g.conn = db.connect(cfg.db_path)
    return g.conn


@app.teardown_appcontext
def _close(_exc):
    conn = g.pop("conn", None)
    if conn is not None:
        conn.close()


def parse_range() -> tuple[date, date]:
    today = datetime.now(TZ).date()
    try:
        end = date.fromisoformat(request.args["end"]) if request.args.get("end") else today
        start = date.fromisoformat(request.args["start"]) if request.args.get("start") else end - timedelta(days=29)
    except ValueError:
        abort(400, "dates must be YYYY-MM-DD")
    if start > end:
        start, end = end, start
    if (end - start).days > 3660:
        abort(400, "range too long")
    return start, end


# Cache-busting for /static: Cloudflare tells browsers to cache static files for hours, so the
# links carry ?v=<newest file mtime>. A restart after editing a file gives browsers the new copy.
ASSET_VERSION = str(int(max(p.stat().st_mtime for p in Path(app.static_folder).rglob("*") if p.is_file())))


@app.context_processor
def _asset_version():
    return {"asset_v": ASSET_VERSION}


# ====================================================================== pages
@app.get("/")
def dashboard():
    return render_template("dashboard.html", tz=cfg.dashboard.timezone, version=config_mod.APP_VERSION)


@app.get("/healthz")
def healthz():
    get_conn().execute("SELECT 1")
    return {"ok": True}


# ====================================================================== API
@app.get("/api/status")
def api_status():
    conn = get_conn()
    now = time.time()
    status, updated = db.get_meta_with_time(conn, "monitor.status")
    status = status or {}
    interval = status.get("poll_interval_s", cfg.monitor.poll_interval_s)
    age = now - updated if updated else None
    monitor_ok = age is not None and age <= max(3 * interval, cfg.monitor.max_observation_gap_s)
    open_ev = db.get_open_event(conn)
    selected = db.get_meta(conn, "device.selected")
    candidates = db.get_meta(conn, "device.candidates")
    if not monitor_ok:
        headline = "MONITOR_DOWN"
    elif not status.get("valid"):
        headline = "NOT_CONFIGURED"
    else:
        headline = status.get("state", "UNKNOWN")
    payload = {
        "now": now,
        "headline": headline,
        "monitor": {"running": monitor_ok, "last_update": updated, "age_s": age,
                    "backend": status.get("backend"), "version": status.get("version"),
                    "session_id": status.get("session_id"), "poll_interval_s": interval},
        "plug": {"state": status.get("state"), "reachable": status.get("reachable"),
                 "ok": status.get("ok"), "latency_ms": status.get("latency_ms"),
                 "error": status.get("error"), "error_detail": status.get("error_detail"),
                 "host": status.get("host"), "device_id": status.get("device_id"),
                 "info": status.get("info") or {},
                 "selected": selected,
                 "candidates": (candidates or {}).get("items", []) if not selected else []},
        "gateway": {"host": status.get("gateway"), "ok": status.get("gateway_ok")},
        "open_event": open_ev,
    }
    if is_public():
        redact_status(payload)
    return jsonify(payload)


def redact_status(payload: dict) -> None:
    """Strip LAN/device identifiers (IPs, MAC, device_id, firmware) for public visitors."""
    plug = payload["plug"]
    plug["host"] = plug["device_id"] = plug["error_detail"] = None
    plug["info"] = {k: v for k, v in plug["info"].items()
                    if k in ("rssi", "signal_level", "on_time", "device_on")}
    if plug["selected"]:
        plug["selected"] = {k: plug["selected"].get(k) for k in ("alias", "model")}
    plug["candidates"] = []
    payload["gateway"]["host"] = None
    payload["monitor"]["session_id"] = None
    if payload["open_event"]:
        payload["open_event"]["device_id"] = None


@app.get("/api/summary")
def api_summary():
    start, end = parse_range()
    return jsonify(analytics.compute(get_conn(), start, end, TZ, time.time(),
                                     cfg.analytics.min_day_coverage))


@app.get("/api/events")
def api_events():
    start, end = parse_range()
    lo, hi = analytics.date_range_to_utc(start, end, TZ)
    events = db.events_overlapping(get_conn(), lo, hi)
    events.reverse()  # newest first
    if is_public():
        for e in events:
            e["device_id"] = None
    return jsonify(events)


@app.get("/api/observations")
def api_observations():
    try:
        limit = max(1, min(int(request.args.get("limit", 360)), 5000))
    except ValueError:
        abort(400, "limit must be an integer")
    rows = get_conn().execute(
        "SELECT ts, reachable, ok, latency_ms, error, gateway_ok, state FROM observations"
        " ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    return jsonify([dict(r) for r in reversed(rows)])


@app.get("/api/bayes")
def api_bayes():
    """Bayesian long-run analysis, precomputed nightly by scripts/bayes_report.py
    (power-bayes.timer). The dashboard only reads the file; it never runs PyMC."""
    path = cfg.db_path.parent / "bayes_results.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return jsonify({"available": False, "now": time.time()})
    except (OSError, ValueError):
        app.logger.exception("unreadable %s", path)
        return jsonify({"available": False, "now": time.time(), "error": "results file unreadable"})
    data.update({"available": True, "now": time.time()})
    return jsonify(data)


if __name__ == "__main__":
    # Development server only — use waitress in production (see systemd/).
    app.run(host="127.0.0.1", port=cfg.dashboard.port, debug=False)
