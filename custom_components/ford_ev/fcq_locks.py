"""The car's lock state, read from FordConnect Query's own data.

FCQ 2026.12.1 stopped creating its lock sensor: it counts the remote-lock feature as unsupported
until detected, and never detects it. The door lock readings are still in the data of its
coordinator, so the lock state is worked out here by the rules FCQ used for its sensor.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import FCQ_DOMAIN

LOCKED = "LOCKED"
PARTLY_LOCKED = "PARTLY_LOCKED"
UNLOCKED = "UNLOCKED"

# Where FCQ keeps the coordinator of a config entry: hass.data[FCQ_DOMAIN][entry_id][_COORDINATOR_KEY].
_COORDINATOR_KEY = "coordinator"


def _entry_ids(device: dr.DeviceEntry) -> list[str]:
    """The device's config entries."""
    # Newer Home Assistant gives a device one config entry, as config_entry_id; config_entries
    # is deprecated there and logs a warning.
    if hasattr(device, "config_entry_id"):
        return [device.config_entry_id] if device.config_entry_id else []
    return list(device.config_entries)


def fcq_coordinator(hass: HomeAssistant, device_id: str) -> Any | None:
    """FCQ's data coordinator for the vehicle on this device, while FCQ is loaded."""
    device = dr.async_get(hass).async_get(device_id)
    domain_data = hass.data.get(FCQ_DOMAIN)
    if device is None or not isinstance(domain_data, Mapping):
        return None
    for entry_id in _entry_ids(device):
        entry_data = domain_data.get(entry_id)
        if not isinstance(entry_data, Mapping):
            continue
        coordinator = entry_data.get(_COORDINATOR_KEY)
        if callable(getattr(coordinator, "async_add_listener", None)):
            return coordinator
    return None


def _camel(text: str) -> str:
    """FCQ's attribute names: "FRONT_LEFT" -> "frontLeft"."""
    words = re.sub(r"[_\-\s]+", " ", text).strip().title().replace(" ", "")
    return words[:1].lower() + words[1:]


def _door_name(door: Mapping[str, Any]) -> str:
    name = str(door.get("vehicleDoor") or "")
    side = door.get("vehicleSide")
    if side is not None and name.upper() == "UNSPECIFIED_FRONT":
        return _camel(f"{side} FRONT")
    if side is not None and name.upper() == "UNSPECIFIED_REAR":
        return _camel(f"{side} REAR")
    return _camel(name)


def _lock_state(doors: list[Mapping[str, Any]]) -> str:
    required = len(doors)
    locked = 0
    for door in doors:
        value = str(door.get("value", "")).upper()
        if value in (LOCKED, "DOUBLE_LOCKED"):
            # A reading for all doors settles it.
            if str(door.get("vehicleDoor", "")).upper() == "ALL_DOORS":
                return LOCKED
            locked += 1
        else:
            tags = door.get("tags")
            mechanical = isinstance(tags, Mapping) and tags.get("DOOR_LATCH_TYPE") == "MECHANICAL"
            # Doors that cannot report a lock do not count.
            if value == "UNKNOWN" or mechanical:
                required -= 1
    if locked == 0:
        return UNLOCKED
    return LOCKED if locked >= required else PARTLY_LOCKED


def door_lock(data: Any) -> tuple[str, dict[str, str]] | None:
    """Lock state and each door's lock, from FCQ coordinator data; None without door readings."""
    metrics = data.get("metrics") if isinstance(data, Mapping) else None
    readings = metrics.get("doorLockStatus") if isinstance(metrics, Mapping) else None
    if not isinstance(readings, list):
        return None
    doors = [door for door in readings if isinstance(door, Mapping)]
    if not doors:
        return None
    attrs = {}
    for door in doors:
        name = _door_name(door)
        if name:
            attrs[name] = str(door.get("value"))
    return _lock_state(doors), attrs
