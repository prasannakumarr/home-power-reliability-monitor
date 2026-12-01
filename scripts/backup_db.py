#!/usr/bin/env python3
"""Online SQLite backup (safe while the monitor is running), gzip, rotation.

    .venv/bin/python scripts/backup_db.py          # run by power-monitor-backup.timer

Writes data/backups/power_monitor-YYYYmmdd-HHMMSS.db.gz and keeps the newest
`storage.backup_keep`. Restore: gunzip -k <file>.db.gz, stop the services,
copy the .db over data/power_monitor.db, start the services.
"""
import gzip
import os
import shutil
import sqlite3
import time

import _bootstrap  # noqa: F401
import config as config_mod
import database as db


def main() -> None:
    cfg = config_mod.load_config()
    cfg.backup_dir.mkdir(parents=True, exist_ok=True)
    stem = f"power_monitor-{time.strftime('%Y%m%d-%H%M%S')}"
    raw = cfg.backup_dir / f"{stem}.db"
    dest = cfg.backup_dir / f"{stem}.db.gz"
    tmp = cfg.backup_dir / f"{stem}.db.gz.tmp"

    conn = db.connect(cfg.db_path)
    db.backup(conn, raw)
    conn.close()
    try:
        chk = sqlite3.connect(f"file:{raw}?mode=ro", uri=True)
        ok = chk.execute("PRAGMA integrity_check").fetchone()[0]
        chk.close()
        if ok != "ok":
            raise SystemExit(f"backup failed integrity check: {ok}")
        with open(raw, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as out:
            shutil.copyfileobj(src, out, 1 << 20)
        os.replace(tmp, dest)
    finally:
        for p in (raw, tmp, raw.with_name(raw.name + "-wal"), raw.with_name(raw.name + "-shm")):
            p.unlink(missing_ok=True)

    # rotate: plain .db (older format) and .db.gz count together, newest kept
    backups = sorted(
        list(cfg.backup_dir.glob("power_monitor-*.db")) + list(cfg.backup_dir.glob("power_monitor-*.db.gz")),
        key=lambda p: p.name,
    )
    keep = cfg.storage.backup_keep
    for old in backups[: max(0, len(backups) - keep)]:
        old.unlink()
    print(f"Backup written: {dest} ({dest.stat().st_size // 1024} KiB gz); kept {min(len(backups), keep)}")


if __name__ == "__main__":
    main()
