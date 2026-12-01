#!/usr/bin/env python3
"""Mark an outage event as confirmed / false positive (the dashboard is read-only).

    .venv/bin/python scripts/verify_event.py 21 confirmed --notes "saw it"
    .venv/bin/python scripts/verify_event.py 21 false_positive
    .venv/bin/python scripts/verify_event.py 21 clear          # back to unverified
    .venv/bin/python scripts/verify_event.py --list            # recent events
"""
import argparse
import sys
from datetime import datetime

import _bootstrap  # noqa: F401
import config as config_mod
import database as db

CHOICES = {"confirmed": "confirmed", "false_positive": "false_positive", "clear": None}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("event_id", type=int, nargs="?")
    ap.add_argument("verification", choices=CHOICES, nargs="?")
    ap.add_argument("--notes", default=None, help="replace the event's notes (default: keep them)")
    ap.add_argument("--list", action="store_true", help="show the 15 most recent events")
    a = ap.parse_args()
    conn = db.connect(config_mod.load_config().db_path)

    if a.list:
        for r in conn.execute("SELECT id, start_utc, duration_s, confidence, verification, notes"
                              " FROM outage_events ORDER BY id DESC LIMIT 15"):
            start = datetime.fromtimestamp(r["start_utc"]).strftime("%d %b %H:%M") if r["start_utc"] else "?"
            dur = f"{(r['duration_s'] or 0) / 60:.1f} min"
            print(f"#{r['id']:<4} {start}  {dur:>9}  {r['confidence']:<6}  {r['verification'] or 'unverified':<14} {r['notes'] or ''}")
        return
    if a.event_id is None or a.verification is None:
        ap.error("give EVENT_ID and confirmed|false_positive|clear (or --list)")

    ev = db.get_event(conn, a.event_id)
    if ev is None:
        sys.exit(f"No event #{a.event_id}")
    notes = ev.get("notes") if a.notes is None else (a.notes.strip()[:2000] or None)
    with db.transaction(conn):
        db.set_verification(conn, a.event_id, CHOICES[a.verification], notes)
    ev = db.get_event(conn, a.event_id)
    print(f"Event #{ev['id']}: verification={ev['verification'] or 'unverified'}, notes={ev['notes'] or '-'}")


if __name__ == "__main__":
    main()
