"""SQLite storage layer.

All timestamps are stored as REAL Unix epoch seconds (UTC by definition).
Conversion to Asia/Kolkata happens only at presentation/export time.

Schema changes are applied through numbered migrations so the database
survives application upgrades.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

MIGRATIONS: list[str] = [
    # 1 — initial schema
    """
    CREATE TABLE meta (
        key         TEXT PRIMARY KEY,
        value       TEXT,
        updated_utc REAL
    );

    -- One row per poll of the plug.
    CREATE TABLE observations (
        id           INTEGER PRIMARY KEY,
        ts           REAL NOT NULL UNIQUE,     -- UTC epoch seconds
        device_id    TEXT,
        host         TEXT,
        reachable    INTEGER NOT NULL,          -- device answered at all (incl. auth error)
        ok           INTEGER NOT NULL,          -- full successful query
        latency_ms   REAL,
        error        TEXT,                      -- error category, NULL on success
        error_detail TEXT,
        gateway_ok   INTEGER,                   -- NULL = not checked
        state        TEXT,                      -- detector state after this observation
        session_id   INTEGER
    );
    CREATE INDEX idx_obs_device_ts ON observations(device_id, ts);

    -- Contiguous periods in which the monitor was producing observations.
    -- Anything outside these is UNKNOWN (monitor down), never up/downtime.
    CREATE TABLE coverage_segments (
        id         INTEGER PRIMARY KEY,
        start_utc  REAL NOT NULL,
        end_utc    REAL NOT NULL,
        session_id INTEGER
    );
    CREATE INDEX idx_cov_start ON coverage_segments(start_utc);

    -- One row per monitor process run.
    CREATE TABLE monitor_sessions (
        id                 INTEGER PRIMARY KEY,
        started_utc        REAL NOT NULL,
        last_heartbeat_utc REAL,
        ended_utc          REAL,
        end_reason         TEXT,
        pid                INTEGER,
        hostname           TEXT,
        version            TEXT,
        backend            TEXT
    );

    -- Derived outage events.
    CREATE TABLE outage_events (
        id                  INTEGER PRIMARY KEY,
        device_id           TEXT,
        status              TEXT NOT NULL,   -- open | closed | incomplete
        classification      TEXT NOT NULL,   -- suspected_power_outage | network_issue
        confidence          TEXT NOT NULL,   -- high | medium | low
        last_ok_utc         REAL,            -- last success before failures (NULL = unknown)
        first_fail_utc      REAL,
        detected_utc        REAL,            -- failure threshold reached
        last_fail_utc       REAL,
        first_ok_utc        REAL,            -- first success after failures
        recovered_utc       REAL,            -- recovery threshold reached
        start_utc           REAL,            -- best estimate
        end_utc             REAL,            -- best estimate (NULL while open)
        duration_s          REAL,
        start_uncertainty_s REAL,
        end_uncertainty_s   REAL,
        fail_count          INTEGER DEFAULT 0,
        gateway_checks      INTEGER DEFAULT 0,
        gateway_failures    INTEGER DEFAULT 0,
        flaps               INTEGER DEFAULT 0,
        monitor_gap         INTEGER DEFAULT 0,
        evidence            TEXT,            -- JSON
        verification        TEXT,            -- NULL | confirmed | false_positive
        notes               TEXT,
        created_utc         REAL,
        updated_utc         REAL
    );
    CREATE INDEX idx_events_start ON outage_events(start_utc);
    """,
]

EVENT_COLUMNS = (
    "device_id", "status", "classification", "confidence", "last_ok_utc",
    "first_fail_utc", "detected_utc", "last_fail_utc", "first_ok_utc",
    "recovered_utc", "start_utc", "end_utc", "duration_s",
    "start_uncertainty_s", "end_uncertainty_s", "fail_count",
    "gateway_checks", "gateway_failures", "flaps", "monitor_gap", "evidence",
)


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, sql in enumerate(MIGRATIONS, start=1):
        if version <= current:
            continue
        with transaction(conn):
            for stmt in _split_sql(sql):
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version={version}")


def _split_sql(sql: str) -> list[str]:
    # Strip comments, split on ';' (schema contains no string literals with ';').
    lines = [ln.split("--", 1)[0] for ln in sql.splitlines()]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# ---------------------------------------------------------------- meta
def set_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO meta(key, value, updated_utc) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_utc=excluded.updated_utc",
        (key, json.dumps(value), time.time()),
    )


def get_meta(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def get_meta_with_time(conn: sqlite3.Connection, key: str) -> tuple[Any, float | None]:
    row = conn.execute("SELECT value, updated_utc FROM meta WHERE key=?", (key,)).fetchone()
    return (json.loads(row["value"]), row["updated_utc"]) if row else (None, None)


# ---------------------------------------------------------------- sessions
def start_session(conn, *, now: float, pid: int, hostname: str, version: str, backend: str) -> int:
    cur = conn.execute(
        "INSERT INTO monitor_sessions(started_utc, last_heartbeat_utc, pid, hostname, version, backend) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (now, now, pid, hostname, version, backend),
    )
    return cur.lastrowid


def end_session(conn, session_id: int, *, now: float, reason: str) -> None:
    conn.execute(
        "UPDATE monitor_sessions SET ended_utc=?, end_reason=? WHERE id=?",
        (now, reason, session_id),
    )


def last_heartbeat(conn) -> float | None:
    """Most recent evidence that the monitor was alive."""
    row = conn.execute(
        "SELECT MAX(x) AS hb FROM ("
        " SELECT MAX(last_heartbeat_utc) AS x FROM monitor_sessions"
        " UNION ALL SELECT MAX(end_utc) FROM coverage_segments)"
    ).fetchone()
    return row["hb"]


# ---------------------------------------------------------------- observations
def insert_observation(conn, obs: dict) -> bool:
    cur = conn.execute(
        "INSERT OR IGNORE INTO observations(ts, device_id, host, reachable, ok, latency_ms, error,"
        " error_detail, gateway_ok, state, session_id)"
        " VALUES (:ts, :device_id, :host, :reachable, :ok, :latency_ms, :error, :error_detail,"
        " :gateway_ok, :state, :session_id)",
        obs,
    )
    return cur.rowcount == 1


def extend_coverage(conn, *, ts: float, session_id: int, max_gap_s: float) -> None:
    """Extend the latest coverage segment to ``ts`` or start a new one."""
    row = conn.execute(
        "SELECT id, end_utc, session_id FROM coverage_segments ORDER BY end_utc DESC LIMIT 1"
    ).fetchone()
    if row and row["session_id"] == session_id and 0 <= ts - row["end_utc"] <= max_gap_s:
        conn.execute("UPDATE coverage_segments SET end_utc=? WHERE id=?", (ts, row["id"]))
    else:
        conn.execute(
            "INSERT INTO coverage_segments(start_utc, end_utc, session_id) VALUES (?, ?, ?)",
            (ts, ts, session_id),
        )
    conn.execute("UPDATE monitor_sessions SET last_heartbeat_utc=? WHERE id=?", (ts, session_id))


def prune_observations(conn, *, older_than_utc: float) -> int:
    return conn.execute("DELETE FROM observations WHERE ts < ?", (older_than_utc,)).rowcount


# ---------------------------------------------------------------- events
def save_event(conn, event: dict) -> int:
    """Insert (no ``id``) or update (with ``id``) an outage event."""
    now = time.time()
    values = {c: event.get(c) for c in EVENT_COLUMNS}
    if isinstance(values["evidence"], (dict, list)):
        values["evidence"] = json.dumps(values["evidence"])
    if event.get("id"):
        sets = ", ".join(f"{c}=:{c}" for c in EVENT_COLUMNS)
        conn.execute(
            f"UPDATE outage_events SET {sets}, updated_utc=:now WHERE id=:id",
            {**values, "now": now, "id": event["id"]},
        )
        return event["id"]
    cols = ", ".join(EVENT_COLUMNS)
    params = ", ".join(f":{c}" for c in EVENT_COLUMNS)
    cur = conn.execute(
        f"INSERT INTO outage_events({cols}, created_utc, updated_utc) VALUES ({params}, :now, :now)",
        {**values, "now": now},
    )
    return cur.lastrowid


def event_from_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    if d.get("evidence"):
        try:
            d["evidence"] = json.loads(d["evidence"])
        except json.JSONDecodeError:
            pass
    return d


def get_open_event(conn) -> dict | None:
    row = conn.execute(
        "SELECT * FROM outage_events WHERE status='open' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return event_from_row(row) if row else None


def get_event(conn, event_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM outage_events WHERE id=?", (event_id,)).fetchone()
    return event_from_row(row) if row else None


def events_overlapping(conn, start_utc: float, end_utc: float) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM outage_events WHERE start_utc < ? AND COALESCE(end_utc, ?) > ?"
        " ORDER BY start_utc",
        (end_utc, end_utc, start_utc),
    ).fetchall()
    return [event_from_row(r) for r in rows]


def set_verification(conn, event_id: int, verification: str | None, notes: str | None) -> bool:
    if verification not in (None, "confirmed", "false_positive"):
        raise ValueError("verification must be null, 'confirmed' or 'false_positive'")
    cur = conn.execute(
        "UPDATE outage_events SET verification=?, notes=?, updated_utc=? WHERE id=?",
        (verification, notes, time.time(), event_id),
    )
    return cur.rowcount == 1


def monitoring_epoch(conn) -> float | None:
    """Start of the very first coverage segment: when monitoring began."""
    return conn.execute("SELECT MIN(start_utc) FROM coverage_segments").fetchone()[0]


def coverage_overlapping(conn, start_utc: float, end_utc: float) -> list[tuple[float, float]]:
    rows = conn.execute(
        "SELECT start_utc, end_utc FROM coverage_segments WHERE start_utc < ? AND end_utc > ?"
        " ORDER BY start_utc",
        (end_utc, start_utc),
    ).fetchall()
    return [(r["start_utc"], r["end_utc"]) for r in rows]


def backup(conn: sqlite3.Connection, dest: str | Path) -> None:
    dest_conn = sqlite3.connect(str(dest))
    try:
        conn.backup(dest_conn)
    finally:
        dest_conn.close()
