"""Reachability probes.

``KasaProbe``      talks to the real Tapo P100 via python-kasa (read-only:
                   it only ever sends ``get_device_info``; it never calls
                   turn_on/turn_off).
``SimulatedProbe`` fakes a plug for development without hardware.  Its
                   power state is controlled by ``data/sim_power`` ("on"/"off"),
                   see ``scripts/sim_control.py``.

A ProbeResult with ``valid=False`` carries *no evidence* about mains power
(no credentials, no device chosen yet...).  Such periods are recorded as
monitoring gaps, never as up- or downtime.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import config as config_mod

log = logging.getLogger(__name__)


@dataclass
class ProbeResult:
    valid: bool                    # does this result say anything about mains power?
    reachable: bool                # plug answered (even with an error)
    ok: bool                       # full successful query
    latency_ms: float | None = None
    error: str | None = None       # category
    error_detail: str | None = None
    device_id: str | None = None
    host: str | None = None
    info: dict[str, Any] = field(default_factory=dict)


# ====================================================================== gateway
def default_gateway() -> str | None:
    try:
        with open("/proc/net/route") as fh:
            next(fh)
            best = None
            for line in fh:
                parts = line.split()
                if len(parts) > 7 and parts[1] == "00000000" and int(parts[3], 16) & 2:
                    metric = int(parts[6])
                    gw = ".".join(str(b) for b in bytes.fromhex(parts[2])[::-1])
                    if best is None or metric < best[0]:
                        best = (metric, gw)
            return best[1] if best else None
    except (OSError, ValueError, StopIteration):
        return None


async def ping(host: str, timeout_s: float = 1.0) -> bool:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping", "-c", "1", "-W", str(max(1, int(timeout_s))), host,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        return await asyncio.wait_for(proc.wait(), timeout_s + 2) == 0
    except (OSError, asyncio.TimeoutError):
        return False


# ====================================================================== kasa
class KasaProbe:
    """Keeps a connection to the selected plug; rediscovers when needed."""

    name = "kasa"

    def __init__(self, cfg: config_mod.Config, meta_get: Callable, meta_set: Callable):
        self.cfg = cfg
        self.meta_get = meta_get
        self.meta_set = meta_set
        self.device = None
        self.last_discovery = 0.0
        creds = config_mod.get_credentials()
        if creds:
            from kasa import Credentials
            self.credentials = Credentials(*creds)
        else:
            self.credentials = None

    # ------------------------------------------------------------ target
    def target(self) -> dict | None:
        d = self.cfg.device
        if d.device_id:
            return {"device_id": d.device_id}
        return self.meta_get("device.selected")

    async def _discover(self) -> None:
        """Broadcast discovery; select/refresh the target's connection params."""
        from discovery import discover_candidates, is_plug, matches

        self.last_discovery = time.monotonic()
        cands = [c for c in await discover_candidates(
            self.credentials, discovery_timeout=self.cfg.monitor.discovery_timeout_s)
            if is_plug(c)]
        self.meta_set("device.candidates", {"ts": time.time(), "items": [c.as_dict() for c in cands]})
        target = self.target()
        chosen = None
        if target:
            chosen = next((c for c in cands if matches(c, target)), None)
        elif self.cfg.device.alias:
            chosen = next((c for c in cands if c.alias == self.cfg.device.alias), None)
        elif len([c for c in cands if c.device_id]) == 1:
            chosen = next(c for c in cands if c.device_id)
            log.info("Auto-selected the only plug found: %s", chosen.label())
        elif len(cands) > 1:
            log.warning("Multiple plugs found; run scripts/discover_devices.py --select N")
        if chosen and chosen.device_id and chosen.connection:
            self.meta_set("device.selected", {
                "device_id": chosen.device_id, "mac": chosen.mac, "alias": chosen.alias,
                "model": chosen.model, "selected_utc": time.time(),
            })
            self.meta_set("device.connection", chosen.connection)
            log.info("Plug located at %s", chosen.host)

    async def _ensure_device(self) -> str | None:
        """Make sure self.device is connected. Returns an error category or None."""
        from discovery import connect_cached, safe_disconnect

        if self.device is not None:
            return None
        if self.credentials is None:
            return "not_configured"
        timeout = self.cfg.monitor.probe_timeout_s
        conn = self.meta_get("device.connection")
        target = self.target()
        last_err = "unreachable"
        if conn and target:
            try:
                self.device = await connect_cached(conn, self.credentials, timeout)
                if self.device.device_id != target.get("device_id", self.device.device_id):
                    log.warning("Device at cached host %s is not the selected plug", conn.get("host"))
                    await safe_disconnect(self.device)
                    self.device = None
                else:
                    return None
            except Exception as exc:  # noqa: BLE001
                self.device = None
                last_err = classify_exception(exc)
                if last_err == "auth_error":
                    return last_err
        # Cached connection failed or missing: rate-limited rediscovery.
        if time.monotonic() - self.last_discovery >= self.cfg.monitor.rediscovery_interval_s or not target:
            try:
                await self._discover()
            except Exception as exc:  # noqa: BLE001
                log.warning("Discovery failed: %s", exc)
            target = self.target()
            conn = self.meta_get("device.connection")
            if conn and target:
                try:
                    self.device = await connect_cached(conn, self.credentials, timeout)
                    return None
                except Exception as exc:  # noqa: BLE001
                    self.device = None
                    return classify_exception(exc)
        if not target:
            return "no_device_selected"
        return last_err

    async def probe(self) -> ProbeResult:
        from discovery import safe_disconnect

        if self.credentials is None:
            return ProbeResult(False, False, False, error="not_configured",
                               error_detail="TAPO_USERNAME/TAPO_PASSWORD not set")
        err = await self._ensure_device()
        target = self.target() or {}
        if err == "no_device_selected" or (err and not target):
            return ProbeResult(False, False, False, error=err or "no_device_selected",
                               error_detail="no plug selected yet")
        if err:
            reachable = err in ("auth_error", "device_error")
            host = (self.meta_get("device.connection") or {}).get("host")
            return ProbeResult(True, reachable, False, error=err,
                               device_id=target.get("device_id"), host=host)

        dev = self.device
        t0 = time.perf_counter()
        try:
            resp = await asyncio.wait_for(
                dev.protocol.query("get_device_info", retry_count=0),
                self.cfg.monitor.probe_timeout_s,
            )
            latency = (time.perf_counter() - t0) * 1000
            info = resp.get("get_device_info") or {}
            dev_id = info.get("device_id") or dev.device_id
            if target.get("device_id") and dev_id != target["device_id"]:
                await safe_disconnect(dev)
                self.device = None
                return ProbeResult(True, False, False, latency, "wrong_device",
                                   f"host answered as {dev_id}", target.get("device_id"), dev.host)
            return ProbeResult(True, True, True, latency, device_id=dev_id, host=dev.host,
                               info={k: info.get(k) for k in ("rssi", "signal_level", "on_time",
                                                             "device_on", "fw_ver") if k in info})
        except Exception as exc:  # noqa: BLE001
            latency = (time.perf_counter() - t0) * 1000
            cat = classify_exception(exc)
            host = dev.host
            await safe_disconnect(dev)
            self.device = None
            return ProbeResult(True, cat in ("auth_error", "device_error"), False,
                               latency if cat in ("auth_error", "device_error") else None,
                               cat, f"{type(exc).__name__}: {exc}"[:300],
                               target.get("device_id"), host)

    async def close(self) -> None:
        from discovery import safe_disconnect
        await safe_disconnect(self.device)
        self.device = None


def classify_exception(exc: BaseException) -> str:
    from kasa import AuthenticationError, DeviceError, KasaException
    from kasa.exceptions import _ConnectionError

    if isinstance(exc, AuthenticationError):
        return "auth_error"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    if isinstance(exc, DeviceError):
        return "device_error"
    if isinstance(exc, (_ConnectionError, ConnectionError, OSError)):
        return "connection_error"
    if isinstance(exc, KasaException):
        # kasa wraps socket errors; inspect the cause
        cause = exc.__cause__ or exc.__context__
        if cause is not None and cause is not exc:
            return classify_exception(cause)
        return "kasa_error"
    return "unexpected_error"


# ====================================================================== simulated
class SimulatedProbe:
    """Fake plug. Power state read from a control file each poll."""

    name = "simulated"

    def __init__(self, cfg: config_mod.Config, control_file: Path | None = None):
        self.cfg = cfg
        self.control_file = control_file or (config_mod.BASE_DIR / "data" / "sim_power")

    def _power_on(self) -> bool:
        try:
            return self.control_file.read_text().strip().lower() != "off"
        except FileNotFoundError:
            return True

    async def probe(self) -> ProbeResult:
        if self._power_on():
            await asyncio.sleep(0.02)
            return ProbeResult(True, True, True, 20.0, device_id="SIMULATED-P100", host="127.0.0.1")
        await asyncio.sleep(min(0.2, self.cfg.monitor.probe_timeout_s))
        return ProbeResult(True, False, False, error="timeout", error_detail="simulated power cut",
                           device_id="SIMULATED-P100", host="127.0.0.1")

    async def close(self) -> None:
        pass


def make_probe(cfg: config_mod.Config, meta_get: Callable, meta_set: Callable):
    if cfg.monitor.backend == "simulated":
        return SimulatedProbe(cfg)
    if cfg.monitor.backend == "kasa":
        return KasaProbe(cfg, meta_get, meta_set)
    raise ValueError(f"unknown backend {cfg.monitor.backend!r}")
