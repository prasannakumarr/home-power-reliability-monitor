#!/usr/bin/env python3
"""Flip the simulated plug's mains power (backend = "simulated").

    .venv/bin/python scripts/sim_control.py off   # simulate a power cut
    .venv/bin/python scripts/sim_control.py on    # restore
"""
import sys

import _bootstrap  # noqa: F401
import config as config_mod

path = config_mod.BASE_DIR / "data" / "sim_power"
if len(sys.argv) != 2 or sys.argv[1] not in ("on", "off"):
    raise SystemExit(__doc__)
path.parent.mkdir(exist_ok=True)
path.write_text(sys.argv[1])
print(f"simulated mains power: {sys.argv[1].upper()}")
