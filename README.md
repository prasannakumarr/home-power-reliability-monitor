# Home Power Reliability Monitor

> **How often does the electricity fail at home, for how long, at what time of day,
> and is it getting better or worse?** A Raspberry Pi and a ~$10 smart plug answer
> this automatically, 24/7.

[![ci](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

![Reliability metrics: power availability, outage count, downtime, MTBF/MTTR and monitoring coverage](images/dashboard-metrics.webp)

![Outage timeline, daily outage duration and count with 7-day averages, start-hour and day-of-week charts](images/dashboard-charts.webp)

![Nightly Bayesian outlook: how long outages last, and when during the day they start](images/dashboard-bayesian.webp)

<sub>Real data from the first weeks of monitoring.</sub>

---

## TL;DR: the whole idea in one picture

The Pi **and the Wi-Fi router** are on a **UPS**, so they keep running in a power cut.
The Tapo plug is deliberately on a **plain mains socket with no UPS**, so it dies with the mains.
Every 10 seconds the Pi asks the plug *"are you there?"*. If the plug stops answering
while the Wi-Fi router still answers, the electricity is out.

```text
  ① POWER WIRING: who is on the UPS

                 ┌──────────────────────────────────────────────────────────┐
   mains ────────┼──► UPS ──┬──► Raspberry Pi   stays ON in a power cut     │
                 │          └──► Wi-Fi router   stays ON in a power cut     │
                 │                                                          │
   mains ────────┼─────────────► Tapo P100      NOT on the UPS → goes OFF   │
                 └──────────────────────────────────────────────────────────┘

   The plug MUST be on a normal (non-UPS) socket. It is the "canary": if it
   were on the UPS too, it would never go silent and no outage would be seen.


  ② MONITORING: the Pi asks the plug "are you there?" every 10 s

                    ┌──────────────────── your home LAN (Wi-Fi) ──────────────────┐
                    │                                                             │
   ┌────────────┐   │   "are you there?"  (get_device_info, every 10 s)           │
   │    UPS     │   │  ┌──────────────────────┐  ──────────────►  ┌────────────┐  │
   │ (battery)  ├───┼─►│   Raspberry Pi       │                   │ Tapo P100  │  │
   │            │   │  │  monitor.py          │  ◄──────────────  │ smart plug │◄─┼── mains (NO UPS)
   │            │   │  │  SQLite + dashboard  │  "yes, I'm here"  └────────────┘  │
   │            │   │  └──────────┬───────────┘                                   │
   │            │   │             │ plug silent? → ping the router                │
   │            │   │             ▼                                               │
   │            │   │      ┌──────────────┐  router also silent → network_issue   │
   │            ├───┼─────►│ Wi-Fi router │  router answers     → POWER OUTAGE    │
   └────────────┘   │      └──────────────┘                                       │
                    └─────────────────────────────────────────────────────────────┘

   plug answers  ✔ ✔ ✔ ✔ ✘ ✘ ✘ ✘ ✘ ✘ ✘ ✘ ✘ ✘ ✔ ✔ ✔ ✔     (one ✔/✘ every 10 s)
                             ▲                 ▲
                       3rd ✘ in a row    2nd ✔ in a row
                       = outage opens    = outage closes

   start ≈ midpoint(last ✔, first ✘)     end ≈ midpoint(last ✘, first ✔) − plug boot time (~3 s)
```

| Raspberry Pi (on UPS, does the asking) | Tapo P100 (on mains, the "canary") |
|:---:|:---:|
| <img src="images/raspberry-pi.jpg" alt="Raspberry Pi 4 Model B" width="320"> | <img src="images/tapo-p100.jpg" alt="TP-Link Tapo P100 smart plug in a wall socket" width="320"> |

* Nothing needs to be plugged **into** the smart plug, and its relay can stay OFF. The plug
  being **alive on Wi-Fi** is the signal.
* The monitor is **read-only**: it never switches the plug on or off.
* All history goes to SQLite. A local dashboard shows uptime, outage counts and durations,
  8 charts, and a nightly Bayesian "long-run outlook".

---

## Hardware

| Part | Role |
|---|---|
| Raspberry Pi (tested: Pi 4 Model B, 4 GB) | runs the monitor and the dashboard; **must be on a UPS** |
| TP-Link **Tapo P100** (or a similar python-kasa plug) | plugged into ordinary mains, **never on the UPS** (otherwise outages are invisible) |
| Wi-Fi router / modem | **on the UPS** too; if it isn't, every power cut looks like a `network_issue` |

> **Limitation:** "the plug is unreachable" is a *proxy* for a power cut, not an
> electrical measurement. Wi-Fi glitches and plug reboots are possible too, which is why
> the router check, confidence levels and manual verification exist.

## Layout

| Path | Role |
|---|---|
| `monitor.py` | background service: probe → observation → state machine → events / coverage |
| `probe.py` | `KasaProbe` (real plug, read-only `get_device_info`), `SimulatedProbe`, gateway ping |
| `discovery.py` | python-kasa discovery, device identity (device_id / MAC), cached reconnect |
| `outage_detector.py` | pure state machine `UNKNOWN / ONLINE / SUSPECTED_OUTAGE / RECOVERING` |
| `database.py` | SQLite (WAL) schema + migrations; timestamps are UTC epoch seconds |
| `analytics.py` | metrics, daily/monthly series, histograms, heatmap, timeline |
| `app.py` | read-only Flask dashboard + JSON API (served with waitress) |
| `config.py` / `config.toml` | settings; **secrets only from env / `.env`** |
| `scripts/` | discover/select plug, backup, verify events, simulator, demo data, Bayesian report, service install |
| `systemd/` | unit **templates** (`@APP_USER@` / `@APP_DIR@` are filled in by `install_services.sh`) |
| `docs/SPEC.md` | the original requirements specification |
| `tests/` | pytest suite (no hardware needed) |

## Setup on the Pi

```bash
git clone <this-repo> ~/smartplug && cd ~/smartplug
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

cp .env.example .env && chmod 600 .env && nano .env      # Tapo account e-mail + password
.venv/bin/python scripts/discover_devices.py              # list plugs on the LAN
.venv/bin/python scripts/discover_devices.py --select 1   # pick one if there are several
.venv/bin/python monitor.py --steps 6                     # quick foreground test

./scripts/install_services.sh                             # systemd: start at boot
```

Dashboard: `http://<pi-ip>:8080/`. It is meant for the LAN only, so **do not port-forward it**.

Optional: a DHCP reservation for the plug. It isn't needed, because the plug is re-found by device ID if its IP changes.

## Development without a plug

```bash
.venv/bin/python -m pytest -q                                   # unit tests
.venv/bin/python monitor.py --backend simulated --interval 2    # fake plug
.venv/bin/python scripts/sim_control.py off                     # simulate a power cut, then `on`
.venv/bin/python scripts/seed_demo_data.py --days 120           # synthetic history -> data/demo.db
POWER_MONITOR_DB=data/demo.db .venv/bin/waitress-serve --port 8080 app:app
```

## How classification works

* **Failure** = the plug did not answer. An auth/protocol error still proves the plug is powered, so it counts as reachable.
* 3 consecutive failures open an event. 2 consecutive successes close it.
* While the plug is silent, the router is pinged. If the router is also failing, the event is a
  **network_issue**: the power state is unknown, so it is excluded from both uptime and downtime.
* Start = midpoint(last OK, first fail). End = midpoint(last fail, first OK) − `device_boot_delay_s`.
  The ± half-gap uncertainty is stored with each event.
* Confidence `high` = router OK throughout and ≥ 60 s. `low` = short, start unknown, or the monitor was interrupted.
* Monitor down (crash, reboot, no credentials) = **unknown**, never counted as uptime or downtime. An event
  that was open across a long monitor gap is closed as `incomplete` (end = lower bound).
* Manual verification (`scripts/verify_event.py`; the dashboard is read-only): *confirmed*
  events always count, and *false_positive* events never count.

### Calibration

`device_boot_delay_s` is the time from mains coming back to the plug answering on Wi-Fi.
To measure it, switch the plug's socket off and on at known times (use an accurate clock),
run the monitor with `--interval 2`, and compare. For a P100 it measured **2.6–3.8 s**
(`device_boot_delay_s = 3`). After calibration, estimated start/end times were within about 1 s.

## Long-run outlook (Bayesian, nightly, optional)

Four estimates computed over **all** history: outage rate, "have outages become more frequent?"
(change-point), "how long do outages last?" (log-normal duration curve), and "when during the day
do outages start?" (hierarchical 4-hour windows).

```bash
python3 -m venv .venv-bayes && .venv-bayes/bin/pip install -r requirements-bayes.txt
.venv-bayes/bin/python scripts/bayes_report.py     # -> data/bayes_results.json + reports/bayes_report.html
```

`install_services.sh` adds the `power-bayes.timer` (daily at about 04:00, Nice 19, `MemoryMax=2.5G`)
when `.venv-bayes` exists. PyMC never loads into the dashboard, which only reads the JSON
through `GET /api/bayes`. On a Pi 4 a run takes about 95 s and peaks at about 1.3 GB.

## Public access (optional)

The dashboard is LAN-only by default. To share it, put it behind a tunnel rather than
opening a port. With Cloudflare Tunnel:

1. Create a tunnel and use [`systemd/cloudflared-config.example.yml`](systemd/cloudflared-config.example.yml)
   as `/etc/cloudflared/config.yml`. Keep the credentials JSON in `/etc/cloudflared`, **never in the repo**.
2. Put your hostname in `.env`: `POWER_MONITOR_PUBLIC_HOSTNAMES=power.example.org`.
3. Consider Cloudflare Access if the page should not be world-readable.

Requests that arrive through the tunnel (`Cf-Connecting-Ip` header, or a listed hostname) get
LAN IPs, MAC, device ID, firmware and session ID **stripped** from `/api/status` and `/api/events`.
LAN visitors still see everything.

## Maintenance

* Logs: `journalctl -u power-monitor -f`, plus `logs/monitor.log` (rotated).
* Backups: `data/backups/` daily at 03:30, gzip-compressed (`.db.gz`), keeping 5.
  Run one manually with `.venv/bin/python scripts/backup_db.py`.
* Restore: `gunzip -k` the backup, stop the services, copy the `.db` over `data/power_monitor.db`, then start the services.
* Upgrades: `git pull`, then restart the services. Schema migrations run automatically (`PRAGMA user_version`).
  If unit files changed, re-run `./scripts/install_services.sh`.
* Storage: raw observations take about 300 MB/year at 10 s (`observation_retention_days` can prune them).

## Privacy & security

* **Secrets live only in `.env`** (git-ignored, `chmod 600`). They are never logged and are only sent to the plug on your LAN.
* **Personal data is never committed.** `data/`, `logs/`, `reports/`, databases and backups contain your
  LAN layout, the plug's MAC/device ID and your home's outage history, so they are all git-ignored.
* Photos in `images/` have their EXIF/GPS data stripped. Do the same for any photo you add.
* Read-only towards the plug, read-only dashboard (enforced by a test), strict CSP, Chart.js
  vendored (no CDN), hardened systemd units.
* To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Contributing & license

See [CONTRIBUTING.md](CONTRIBUTING.md). Released under the [MIT License](LICENSE).
Third-party code: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
