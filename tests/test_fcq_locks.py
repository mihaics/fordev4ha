"""Lock state read from FordConnect Query's coordinator data: FCQ 2026.12.1 creates no lock sensor."""

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.ford_ev.const import DOMAIN
from custom_components.ford_ev.fcq_locks import door_lock

from .conftest import FCQ_DOMAIN, VIN, async_setup_ford_ev
from .test_alerts import OPTS, PHONE, advance, at_local, titles

DOORS = ("INNER_TAILGATE", "FRONT_LEFT", "FRONT_RIGHT", "REAR_LEFT", "REAR_RIGHT")


def reading(door, value, **extra):
    return {"vehicleDoor": door, "value": value, "determinationMethod": "ACTUAL", **extra}


def data(readings):
    return {"metrics": {"doorLockStatus": readings}}


def doors(**values):
    """All doors locked, except those given as camelCase name=value."""
    out = []
    for door in DOORS:
        name = door.lower().split("_")
        name = name[0] + "".join(w.title() for w in name[1:])
        out.append(reading(door, values.get(name, "LOCKED")))
    return data(out)


class FakeCoordinator:
    """The parts of FCQ's DataUpdateCoordinator that Ford EV uses."""

    def __init__(self, coordinator_data):
        self.data = coordinator_data
        self.listeners = {}

    def async_add_listener(self, cb, context=None):
        def remove():
            self.listeners.pop(remove)

        self.listeners[remove] = cb
        return remove

    def update(self, coordinator_data):
        self.data = coordinator_data
        for cb in list(self.listeners.values()):
            cb()


def install(hass, fcq, coordinator):
    """Load FCQ's coordinator the way FCQ keeps it."""
    hass.data.setdefault(FCQ_DOMAIN, {"manifest_version": "2026.12.1"})[fcq.entry.entry_id] = {
        "coordinator": coordinator
    }


async def no_fcq_lock_sensor(fcq):
    """What FCQ 2026.12.1 leaves: the registry entry of its lock sensor, restored as unavailable."""
    await fcq.set("doorlock", "unavailable", {"restored": True, "supported_features": 0})


def lock(hass):
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_door_lock")
    assert entity_id is not None
    return hass.states.get(entity_id)


@pytest.fixture(autouse=True)
def _wednesday_noon(freezer):
    freezer.move_to(at_local(12, 0, weekday=2))


def test_live_readings_all_locked():
    state, attrs = door_lock(doors())
    assert state == "LOCKED"
    assert attrs == {
        "innerTailgate": "LOCKED",
        "frontLeft": "LOCKED",
        "frontRight": "LOCKED",
        "rearLeft": "LOCKED",
        "rearRight": "LOCKED",
    }


def test_some_doors_unlocked_is_partly_locked():
    assert door_lock(doors(frontLeft="UNLOCKED"))[0] == "PARTLY_LOCKED"


def test_no_door_locked_is_unlocked():
    assert door_lock(doors(**{d: "UNLOCKED" for d in ("innerTailgate", "frontLeft", "frontRight", "rearLeft", "rearRight")}))[0] == "UNLOCKED"


def test_all_doors_reading_settles_it():
    state, attrs = door_lock(
        data([reading("ALL_DOORS", "LOCKED"), reading("UNSPECIFIED_FRONT", "UNLOCKED", vehicleSide="DRIVER")])
    )
    assert state == "LOCKED"
    assert attrs == {"allDoors": "LOCKED", "driverFront": "UNLOCKED"}


def test_unknown_and_mechanical_doors_do_not_count():
    readings = [
        reading("FRONT_LEFT", "LOCKED"),
        reading("TAILGATE", "UNKNOWN"),
        reading("FRUNK", "UNLOCKED", tags={"DOOR_LATCH_TYPE": "MECHANICAL"}),
    ]
    assert door_lock(data(readings))[0] == "LOCKED"


def test_no_readings():
    assert door_lock(None) is None
    assert door_lock({}) is None
    assert door_lock({"metrics": {}}) is None
    assert door_lock(data([])) is None


async def test_lock_from_fcq_data_when_its_sensor_is_missing(hass, fcq, caplog):
    await no_fcq_lock_sensor(fcq)
    coordinator = FakeCoordinator(doors())
    install(hass, fcq, coordinator)
    await async_setup_ford_ev(hass, fcq)
    assert lock(hass).state == "locked"
    assert lock(hass).attributes["frontLeft"] == "LOCKED"
    coordinator.update(doors(frontLeft="UNLOCKED"))
    await hass.async_block_till_done()
    assert lock(hass).state == "partly_locked"
    assert lock(hass).attributes["frontLeft"] == "UNLOCKED"
    # Finding FCQ's config entry uses no deprecated device registry API.
    assert "DeviceEntry.config_entries" not in caplog.text


async def test_unlocked_alert_from_fcq_data(hass, fcq, freezer):
    calls = async_mock_service(hass, "notify", PHONE)
    await no_fcq_lock_sensor(fcq)
    coordinator = FakeCoordinator(doors())
    install(hass, fcq, coordinator)
    await async_setup_ford_ev(hass, fcq, options=OPTS)
    all_unlocked = {d: "UNLOCKED" for d in ("innerTailgate", "frontLeft", "frontRight", "rearLeft", "rearRight")}
    coordinator.update(doors(**all_unlocked))
    await hass.async_block_till_done()
    await advance(hass, freezer, 10 * 60 + 1)
    assert titles(calls) == ["Car unlocked"]
    assert "frontLeft" in calls[0].data["message"]


async def test_fcq_loaded_after_ford_ev(hass, fcq):
    await no_fcq_lock_sensor(fcq)
    await async_setup_ford_ev(hass, fcq)
    assert lock(hass).state == "unknown"
    install(hass, fcq, FakeCoordinator(doors()))
    # FCQ updates its entities once loaded.
    await fcq.set("soc", "51")
    assert lock(hass).state == "locked"


async def test_fcq_reloaded_moves_to_the_new_coordinator(hass, fcq):
    await no_fcq_lock_sensor(fcq)
    old = FakeCoordinator(doors())
    install(hass, fcq, old)
    await async_setup_ford_ev(hass, fcq)
    new = FakeCoordinator(doors(rearLeft="UNLOCKED"))
    install(hass, fcq, new)
    await fcq.set("soc", "51")
    assert lock(hass).state == "partly_locked"
    assert old.listeners == {}
    assert len(new.listeners) == 1


async def test_fcq_lock_sensor_used_without_fcq_data(hass, fcq):
    await async_setup_ford_ev(hass, fcq)
    assert lock(hass).state == "locked"
    assert lock(hass).attributes["rearRight"] == "LOCKED"
    await fcq.set("doorlock", "UNLOCKED", {"frontLeft": "UNLOCKED"})
    assert lock(hass).state == "unlocked"


async def test_fcq_lock_sensor_not_followed_once_data_found(hass, fcq):
    install(hass, fcq, FakeCoordinator(doors()))
    await async_setup_ford_ev(hass, fcq)
    await fcq.set("doorlock", "UNLOCKED", {"frontLeft": "UNLOCKED"})
    assert lock(hass).state == "locked"


async def test_listener_removed_on_unload(hass, fcq):
    coordinator = FakeCoordinator(doors())
    install(hass, fcq, coordinator)
    entry = await async_setup_ford_ev(hass, fcq)
    assert len(coordinator.listeners) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert coordinator.listeners == {}
