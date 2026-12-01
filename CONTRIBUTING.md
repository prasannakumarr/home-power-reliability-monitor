# Contributing

Thanks for your interest! Issues and pull requests are welcome.

## Dev setup (no plug needed)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q
.venv/bin/python monitor.py --backend simulated --interval 2   # fake plug
.venv/bin/python scripts/sim_control.py off                    # simulate a power cut (then `on`)
```

## Ground rules

- Keep the monitor **read-only** towards the plug and the dashboard **read-only** (GET only).
- Add or adjust tests in `tests/` for behaviour changes. CI runs `pytest`.
- **Never commit personal data:** no `.env`, databases, logs, real IPs/MACs/device ids,
  tunnel ids or hostnames, and no photos with EXIF data. Use `192.168.0.x` / `example.org` /
  `AA:BB:CC:DD:EE:FF` style placeholders in tests and docs.
- Optional but recommended: `pip install pre-commit && pre-commit install` runs a
  secret scan (gitleaks) before each commit.
