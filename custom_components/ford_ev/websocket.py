"""WebSocket commands for the trip log card.

A user gets a vehicle's trips only if allowed to read its FordConnect Query tracker: the log is
that tracker's history.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .engine import FordEvEngine
from .trip_log import async_subscribe_trip_log


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    """Register the trip log commands."""
    websocket_api.async_register_command(hass, ws_trips)
    websocket_api.async_register_command(hass, ws_trip_index)
    websocket_api.async_register_command(hass, ws_subscribe)


def _engine(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> FordEvEngine | None:
    """The engine of the Ford EV device in msg, if the user may read its tracker; else sends an error."""
    device = dr.async_get(hass).async_get(msg["device_id"])
    engine = None
    if device is not None:
        # The Ford EV device is identified by the VIN; this works on every supported Home Assistant version.
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            if (DOMAIN, entry.runtime_data.engine.vehicle.vin) in device.identifiers:
                engine = entry.runtime_data.engine
                break
    if engine is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "No loaded Ford EV vehicle on this device")
        return None
    tracker = engine.vehicle.entities.get("tracker")
    if tracker is None or not connection.user.permissions.check_entity(tracker, POLICY_READ):
        connection.send_error(msg["id"], websocket_api.ERR_UNAUTHORIZED, "Not allowed to read this vehicle's location")
        return None
    return engine


@websocket_api.websocket_command(
    {
        vol.Required("type"): "ford_ev/trips",
        vol.Required("device_id"): str,
        vol.Optional("start"): vol.Coerce(float),
        vol.Optional("end"): vol.Coerce(float),
    }
)
@callback
def ws_trips(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Trips that ended in [start, end), oldest first (epoch seconds), with the addresses known."""
    engine = _engine(hass, connection, msg)
    if engine is None:
        return
    log, places = engine.trip_log, engine.places
    trips = [places.annotate(r) for r in log.query(msg.get("start"), msg.get("end"))]
    # One point of state of charge: a trip below it shows the point as an upper bound.
    step = {"kwh_step": engine.soc_step_kwh, "kwh_step_cost": engine.soc_step_cost()}
    connection.send_result(msg["id"], {"trips": trips, "revision": log.revision, **step})


@websocket_api.websocket_command({vol.Required("type"): "ford_ev/trip_index", vol.Required("device_id"): str})
@callback
def ws_trip_index(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """[end, km] of every logged trip."""
    engine = _engine(hass, connection, msg)
    if engine is None:
        return
    connection.send_result(msg["id"], {"trips": engine.trip_log.index(), "revision": engine.trip_log.revision})


@websocket_api.websocket_command({vol.Required("type"): "ford_ev/trip_log/subscribe", vol.Required("device_id"): str})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Send {"revision": r} now and whenever the log changes, also across a reload of the entry."""
    engine = _engine(hass, connection, msg)
    if engine is None:
        return

    @callback
    def forward(revision: float) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {"revision": revision}))

    connection.subscriptions[msg["id"]] = async_subscribe_trip_log(hass, engine.entry.entry_id, forward)
    connection.send_result(msg["id"])
    forward(engine.trip_log.revision)
