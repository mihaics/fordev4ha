"""Ford EV for Home Assistant."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

import voluptuous as vol
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .alerts import AlertManager
from .const import CONF_DEVICE_ID, CONF_VIN, DOMAIN, VERSION, merged_config
from .discovery import async_discover_vehicles, async_get_vehicle
from .engine import FordEvConfigEntry, FordEvEngine, FordEvRuntime
from .periods import PERIODS
from .state import STORAGE_VERSION
from .places import async_remove_places
from .trip_log import async_remove_trip_log
from .units import to_km
from .websocket import async_register_websocket

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.EVENT, Platform.NUMBER, Platform.SENSOR, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_RESET_RANGE_MODEL = "reset_range_model"
SERVICE_ADD_CHARGE = "add_charge"
SERVICE_SET_CHARGE_COST = "set_charge_cost"
SERVICE_SET_PERIOD_ODOMETER = "set_period_odometer"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_DATE = "date"
ATTR_ENERGY_KWH = "energy_kwh"
ATTR_LOCATION = "location"
ATTR_CHARGING_TYPE = "charging_type"
ATTR_SOLAR_SHARE = "solar_share"
ATTR_COST = "cost"
ATTR_TOTAL = "total"
ATTR_CHARGE_ID = "charge_id"
ATTR_START = "start"
ATTR_PERIOD = "period"
ATTR_ODOMETER = "odometer"
FRONTEND_DIR = Path(__file__).parent / "frontend"
STRATEGY_URL = f"/{DOMAIN}/ford-ev-strategy.js"
STRATEGY_FILE = FRONTEND_DIR / "ford-ev-strategy.js"
CARD_URL = f"/{DOMAIN}/ford-ev-trip-log.js"
CARD_FILE = FRONTEND_DIR / "ford-ev-trip-log.js"
# The map library, loaded by the trip log card only when it is shown.
VENDOR_URL = f"/{DOMAIN}/vendor"
VENDOR_DIR = FRONTEND_DIR / "vendor"


def _digest(path: Path) -> str:
    """Short content hash of a file, so browsers fetch a changed file instead of a cached one."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the dashboard strategy and the trip log card, and register the integration-wide services."""
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(STRATEGY_URL, str(STRATEGY_FILE), False),
            StaticPathConfig(CARD_URL, str(CARD_FILE), False),
            StaticPathConfig(VENDOR_URL, str(VENDOR_DIR), True),
        ]
    )
    if "frontend" in hass.config.components:
        for url, path in ((STRATEGY_URL, STRATEGY_FILE), (CARD_URL, CARD_FILE)):
            digest = await hass.async_add_executor_job(_digest, path)
            add_extra_js_url(hass, f"{url}?v={VERSION}-{digest}")
    async_register_websocket(hass)

    def engine_for(call: ServiceCall) -> FordEvEngine:
        loaded = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
        entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
        if entry_id:
            entry = next((e for e in loaded if e.entry_id == entry_id), None)
            if entry is None:
                raise ServiceValidationError(f"No loaded Ford EV entry {entry_id}")
        elif len(loaded) == 1:
            entry = loaded[0]
        else:
            raise ServiceValidationError("Several vehicles are set up: choose one with config_entry_id")
        return entry.runtime_data.engine

    async def reset_range_model(call: ServiceCall) -> None:
        engine_for(call).reset_range_model()

    async def add_charge(call: ServiceCall) -> None:
        engine = engine_for(call)
        when: datetime = call.data[ATTR_DATE]
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt_util.get_default_time_zone())
        if when > dt_util.now():
            raise ServiceValidationError("The charge date is in the future")
        home = call.data[ATTR_LOCATION] == "home"
        charging_type = call.data.get(ATTR_CHARGING_TYPE, "ac" if home else "dc")
        try:
            engine.add_past_charge(
                when,
                call.data[ATTR_ENERGY_KWH],
                home=home,
                dc=charging_type == "dc",
                solar_share=call.data.get(ATTR_SOLAR_SHARE, 0.0) if home else 0.0,
                cost=call.data.get(ATTR_COST),
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def set_charge_cost(call: ServiceCall) -> None:
        engine = engine_for(call)
        try:
            await engine.async_set_charge_cost(
                call.data[ATTR_TOTAL], charge_id=call.data.get(ATTR_CHARGE_ID), start=call.data.get(ATTR_START)
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def set_period_odometer(call: ServiceCall) -> None:
        engine = engine_for(call)
        # In the instance's unit system, like the odometer FordConnect Query shows.
        km = to_km(call.data[ATTR_ODOMETER], hass.config.units.length_unit)
        try:
            engine.set_period_odometer(call.data[ATTR_PERIOD], km)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    hass.services.async_register(
        DOMAIN,
        SERVICE_RESET_RANGE_MODEL,
        reset_range_model,
        schema=vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ADD_CHARGE,
        add_charge,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
                vol.Required(ATTR_DATE): cv.datetime,
                vol.Required(ATTR_ENERGY_KWH): vol.All(vol.Coerce(float), vol.Range(min=0, max=500)),
                vol.Required(ATTR_LOCATION): vol.In(["home", "public"]),
                vol.Optional(ATTR_CHARGING_TYPE): vol.In(["ac", "dc"]),
                vol.Optional(ATTR_SOLAR_SHARE): vol.All(vol.Coerce(float), vol.Range(min=0, max=1)),
                vol.Optional(ATTR_COST): vol.All(vol.Coerce(float), vol.Range(min=-10000, max=10000)),
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_CHARGE_COST,
        set_charge_cost,
        schema=vol.All(
            vol.Schema(
                {
                    vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
                    vol.Required(ATTR_TOTAL): vol.All(vol.Coerce(float), vol.Range(min=0, max=10000)),
                    vol.Exclusive(ATTR_CHARGE_ID, "charge"): cv.string,
                    vol.Exclusive(ATTR_START, "charge"): cv.datetime,
                }
            ),
            cv.has_at_least_one_key(ATTR_CHARGE_ID, ATTR_START),
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_PERIOD_ODOMETER,
        set_period_odometer,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
                vol.Required(ATTR_PERIOD): vol.In(PERIODS),
                vol.Required(ATTR_ODOMETER): vol.All(vol.Coerce(float), vol.Range(min=0)),
            }
        ),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: FordEvConfigEntry) -> bool:
    """Set up one vehicle.

    Order matters: state is loaded before entities are added (so totals never flash to zero),
    and entities and the notifier subscribe before the engine starts (so events raised while
    reconciling a restart are not lost).
    """
    vehicle = await async_get_vehicle(hass, entry.data[CONF_DEVICE_ID])
    if vehicle is None:
        vehicle = next((v for v in await async_discover_vehicles(hass) if v.vin == entry.data[CONF_VIN]), None)
    if vehicle is None:
        raise ConfigEntryNotReady("FordConnect Query vehicle not found")

    # "EV" keeps entity names short; with several vehicles the car's name tells them apart.
    several = any(e.entry_id != entry.entry_id for e in hass.config_entries.async_entries(DOMAIN))
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, vehicle.vin)},
        name=f"EV {vehicle.name}" if several else "EV",
        model="Ford EV",
        via_device_id=vehicle.device_id,
    )
    engine = FordEvEngine(hass, entry, vehicle)
    await engine.async_load()
    alerts = AlertManager(hass, engine, merged_config(entry))
    entry.runtime_data = FordEvRuntime(engine=engine, alerts=alerts)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await alerts.async_start()
    await engine.async_start()
    alerts.async_evaluate()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: FordEvConfigEntry) -> None:
    """Delete what was stored for the vehicle, the trip log with its positions and addresses included."""
    await async_remove_trip_log(hass, entry.entry_id)
    await async_remove_places(hass, entry.entry_id)
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: FordEvConfigEntry) -> bool:
    """Unload one vehicle."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.alerts.async_stop()
        await entry.runtime_data.engine.async_stop()
    return unloaded
