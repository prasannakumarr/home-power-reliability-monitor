# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Use GitHub's
[private vulnerability reporting](../../security/advisories/new) on this repository
(Security tab → "Report a vulnerability"). You can expect an answer within a week.

## Security model (what this project assumes)

- **Read-only towards the plug.** The monitor only calls `get_device_info`. It never
  calls `turn_on()` / `turn_off()` and changes nothing on the plug.
- **Read-only dashboard.** Every route is `GET`/`HEAD`/`OPTIONS`, and a test enforces this.
  Events are verified offline with `scripts/verify_event.py`.
- **Secrets only in `.env`** (`chmod 600`, git-ignored): the Tapo account e-mail and
  password. They are never logged and never sent anywhere except to the plug on your LAN.
- **LAN-only by default.** Do not port-forward 8080. If you publish the dashboard, use
  a tunnel (for example Cloudflare Tunnel, ideally with Cloudflare Access) and set
  `POWER_MONITOR_PUBLIC_HOSTNAMES`. Public requests (`Cf-Connecting-Ip` header or a
  listed host) get LAN IPs, MAC, device id, firmware and session id stripped.
- **Security headers:** `nosniff`, a restrictive CSP and `Referrer-Policy` are set on every
  response. Chart.js is vendored, so no third-party CDN is loaded.
- **systemd hardening:** `NoNewPrivileges`, `PrivateTmp` and `MemoryMax` on all units. Services
  run as an unprivileged user.

## Before you contribute or fork

Your own `data/`, `logs/`, `reports/`, `.env` and photos can contain your LAN layout,
plug MAC/device id, home outage history and image GPS. All of them are git-ignored. Strip
EXIF data from any photo before adding it to `images/`.
