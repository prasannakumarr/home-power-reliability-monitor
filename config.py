"""Configuration loading.

Non-secret settings live in ``config.toml`` (project root, optional).
Secrets (Tapo account credentials) come from environment variables, which
may be provided by a ``.env`` file (chmod 600, never committed) or by the
systemd ``EnvironmentFile=`` directive.

Environment overrides:
    POWER_MONITOR_CONFIG   path to an alternative config.toml
    POWER_MONITOR_DB       path to an alternative SQLite database
    TAPO_USERNAME          TP-Link / Tapo account e-mail
    TAPO_PASSWORD          TP-Link / Tapo account password
    POWER_MONITOR_PUBLIC_HOSTNAMES  comma-separated public hostnames (see app.py)
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

APP_VERSION = "0.1.0"
BASE_DIR = Path(__file__).resolve().parent


@dataclass
class MonitorConfig:
    backend: str = "kasa"              # "kasa" (real P100) or "simulated"
    poll_interval_s: float = 10.0
    probe_timeout_s: float = 5.0
    failure_threshold: int = 3         # consecutive failures -> SUSPECTED_OUTAGE
    recovery_threshold: int = 2        # consecutive successes -> back ONLINE
    rediscovery_interval_s: float = 60.0
    discovery_timeout_s: int = 5
    check_gateway: bool = True         # ping router when the plug fails
    gateway: str = ""                  # "" = auto-detect default route
    # A gap between observations longer than this is treated as monitoring
    # downtime (UNKNOWN), never as electricity up- or downtime.
    max_observation_gap_s: float = 45.0
    # Estimated seconds between mains returning and the P100 answering on
    # Wi-Fi. Subtracted from the restoration estimate. Calibrate with the
    # controlled unplug/replug test (see README "Calibration").
    device_boot_delay_s: float = 0.0
    # Failed periods shorter than this are recorded with low confidence.
    min_confident_outage_s: float = 60.0


@dataclass
class DeviceSelection:
    device_id: str = ""                # pin a device; "" = use DB selection / auto
    alias: str = ""                    # optional: select by alias instead


@dataclass
class DashboardConfig:
    host: str = "0.0.0.0"
    port: int = 8080
    timezone: str = "Asia/Kolkata"


@dataclass
class StorageConfig:
    db_path: str = "data/power_monitor.db"
    observation_retention_days: int = 0   # 0 = keep raw observations forever
    backup_dir: str = "data/backups"
    backup_keep: int = 5


@dataclass
class AnalyticsConfig:
    min_day_coverage: float = 0.9      # coverage needed for an "outage-free day"


@dataclass
class Config:
    monitor: MonitorConfig = field(default_factory=MonitorConfig)
    device: DeviceSelection = field(default_factory=DeviceSelection)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    analytics: AnalyticsConfig = field(default_factory=AnalyticsConfig)

    @property
    def db_path(self) -> Path:
        override = os.environ.get("POWER_MONITOR_DB")
        p = Path(override or self.storage.db_path)
        return p if p.is_absolute() else BASE_DIR / p

    @property
    def backup_dir(self) -> Path:
        p = Path(self.storage.backup_dir)
        return p if p.is_absolute() else BASE_DIR / p


def _apply(section_obj, values: dict) -> None:
    known = {f.name: f for f in fields(section_obj)}
    for key, value in values.items():
        if key not in known:
            raise ValueError(f"Unknown config key: {key}")
        current = getattr(section_obj, key)
        if isinstance(current, bool):
            value = bool(value)
        elif isinstance(current, float):
            value = float(value)
        elif isinstance(current, int):
            value = int(value)
        setattr(section_obj, key, value)


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader (KEY=VALUE lines). Existing env vars win."""
    path = path or BASE_DIR / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def load_config(path: str | Path | None = None) -> Config:
    load_dotenv()
    cfg = Config()
    path = Path(path or os.environ.get("POWER_MONITOR_CONFIG") or BASE_DIR / "config.toml")
    if path.exists():
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        for section, values in data.items():
            if not hasattr(cfg, section):
                raise ValueError(f"Unknown config section: [{section}]")
            _apply(getattr(cfg, section), values)
    return cfg


def get_credentials() -> tuple[str, str] | None:
    """Return (username, password) or None. Never log the result."""
    user = os.environ.get("TAPO_USERNAME", "").strip()
    pwd = os.environ.get("TAPO_PASSWORD", "")
    if user and pwd:
        return user, pwd
    return None
