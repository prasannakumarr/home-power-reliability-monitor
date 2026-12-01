#!/usr/bin/env python3
"""Discover Tapo/Kasa plugs on the LAN and (optionally) select the one to monitor.

    .venv/bin/python scripts/discover_devices.py              # list
    .venv/bin/python scripts/discover_devices.py --select 1   # pick #1
    .venv/bin/python scripts/discover_devices.py --clear      # forget selection

Read-only towards the plugs: it never switches a relay.
"""
import argparse
import asyncio
import time

import _bootstrap  # noqa: F401
import config as config_mod
import database as db
from discovery import discover_candidates, is_plug


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--select", type=int, metavar="N", help="select candidate N for monitoring")
    ap.add_argument("--clear", action="store_true", help="forget the current selection")
    ap.add_argument("--timeout", type=int, default=5, help="discovery timeout (s)")
    ap.add_argument("--all", action="store_true", help="show non-plug devices too")
    args = ap.parse_args()

    cfg = config_mod.load_config()
    conn = db.connect(cfg.db_path)
    if args.clear:
        conn.execute("DELETE FROM meta WHERE key IN ('device.selected','device.connection')")
        print("Selection cleared.")
        return

    creds = config_mod.get_credentials()
    if not creds:
        print("WARNING: TAPO_USERNAME/TAPO_PASSWORD not set (.env). Tapo plugs need them to report their identity.")
    from kasa import Credentials
    print(f"Discovering for {args.timeout}s ...")
    cands = asyncio.run(discover_candidates(Credentials(*creds) if creds else None, discovery_timeout=args.timeout))
    if not args.all:
        cands = [c for c in cands if is_plug(c)]
    if not cands:
        print("No plugs found. Is the plug powered, set up in the Tapo app, and on this LAN?")
        return
    selected = db.get_meta(conn, "device.selected") or {}
    for i, c in enumerate(cands, 1):
        mark = " <== selected" if c.device_id and c.device_id == selected.get("device_id") else ""
        print(f"  [{i}] {c.label()}{mark}")
        if c.error:
            print(f"       error: {c.error}")

    if args.select:
        if not 1 <= args.select <= len(cands):
            raise SystemExit("invalid number")
        c = cands[args.select - 1]
        if not c.device_id or not c.connection:
            raise SystemExit(f"Cannot select: identity unknown ({c.error}). Check credentials.")
        db.set_meta(conn, "device.selected", {"device_id": c.device_id, "mac": c.mac, "alias": c.alias,
                                               "model": c.model, "selected_utc": time.time()})
        db.set_meta(conn, "device.connection", c.connection)
        print(f"Selected: {c.label()}\nRestart the monitor to pick it up immediately (sudo systemctl restart power-monitor).")


if __name__ == "__main__":
    main()
