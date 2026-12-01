"""Tapo/Kasa device discovery and connection helpers (python-kasa 0.12).

The plug is identified by its stable ``device_id`` (falling back to MAC).
Its last known connection parameters (host, encryption type...) are cached
in the database *without* credentials so we can reconnect directly
(``Device.connect``) and only fall back to UDP broadcast discovery when the
cached address stops working (e.g. DHCP gave it a new IP).
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from dataclasses import dataclass

from kasa import Credentials, Device, DeviceConfig, DeviceType, Discover, KasaException

log = logging.getLogger(__name__)

PLUG_TYPES = {DeviceType.Plug, DeviceType.WallSwitch}


@dataclass
class Candidate:
    host: str
    device_id: str | None
    mac: str | None
    alias: str | None
    model: str | None
    device_type: str | None
    connection: dict | None      # DeviceConfig dict, credentials stripped
    error: str | None = None

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)

    def label(self) -> str:
        return f"{self.alias or '?'} [{self.model or '?'}] {self.host} id={self.device_id} mac={self.mac}"


def strip_credentials(dev: Device) -> dict:
    return dev.config.to_dict_control_credentials(exclude_credentials=True)


async def safe_disconnect(dev: Device | None) -> None:
    if dev is None:
        return
    try:
        await dev.disconnect()
    except Exception:  # noqa: BLE001 - closing must never raise
        pass


async def discover_candidates(
    credentials: Credentials | None, *, discovery_timeout: int = 5, update_timeout: float = 8.0
) -> list[Candidate]:
    """Broadcast discovery, then authenticate to each plug to read its identity."""
    found = await Discover.discover(
        credentials=credentials, discovery_timeout=discovery_timeout
    )
    out: list[Candidate] = []
    for host, dev in found.items():
        cand = Candidate(host=host, device_id=None, mac=None, alias=None, model=None,
                         device_type=None, connection=None)
        try:
            await asyncio.wait_for(dev.update(), update_timeout)
            cand.device_id = dev.device_id
            cand.mac = dev.mac
            cand.alias = dev.alias
            cand.model = dev.model
            cand.device_type = dev.device_type.value
            cand.connection = strip_credentials(dev)
        except Exception as exc:  # noqa: BLE001
            cand.error = f"{type(exc).__name__}: {exc}"
            try:
                cand.model = dev.model
                cand.device_type = dev.device_type.value
            except Exception:  # noqa: BLE001
                pass
        finally:
            await safe_disconnect(dev)
        out.append(cand)
    return out


def is_plug(c: Candidate) -> bool:
    if c.device_type:
        try:
            return DeviceType.from_value(c.device_type) in PLUG_TYPES
        except Exception:  # noqa: BLE001
            pass
    return bool(c.model and c.model.upper().startswith("P1"))


def matches(c: Candidate, target: dict) -> bool:
    if target.get("device_id") and c.device_id:
        return c.device_id == target["device_id"]
    if target.get("mac") and c.mac:
        return c.mac.replace("-", ":").upper() == target["mac"].replace("-", ":").upper()
    return False


async def connect_cached(connection: dict, credentials: Credentials | None, timeout: float) -> Device:
    """Reconnect directly using cached connection params (raises on failure)."""
    config = DeviceConfig.from_dict(connection)
    config = dataclasses.replace(config, credentials=credentials, timeout=max(1, int(timeout)))
    return await asyncio.wait_for(Device.connect(config=config), timeout)


__all__ = [
    "Candidate", "discover_candidates", "is_plug", "matches", "connect_cached",
    "safe_disconnect", "strip_credentials", "KasaException",
]
