"""Tests for a price found at start after a period boundary, the first odometer reading after an install
without one, the ignition already on at a restart, an odometer that starts again, a negative charger
reading and a state of charge out of range."""

from datetime import datetime

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.periods import LIFETIME, period_value

from .conftest import async_setup_ford_ev
from .test_costs_trips import drive
from .test_engine import advance, engine_of
from .test_late_tariff_fixes import _unpriced_charge
from .test_restart_capacity_fixes import restart

AC = {"chargingType": "AC_BASIC"}


async def reading(fcq, value):
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": value, **AC})


def local(month, day, hour=12):
    return datetime(2026, month, day, hour, tzinfo=dt_util.get_default_time_zone())


# ---------------------------------------------------------------------- a price found at start, in a new month


async def test_a_price_found_at_start_after_a_month_boundary_lands_in_the_new_month(hass, fcq, hass_storage, freezer):
    freezer.move_to(local(11, 25))
    entry = await _unpriced_charge(hass, fcq, freezer, "month_restart", hass_storage)  # 20 kWh owed
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.move_to(local(12, 2))
    hass.states.async_set("input_number.price", "0.30")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine = engine_of(entry)
    st = engine.state
    assert st.cost == pytest.approx(6.0)
    # The cost lands in the period the price arrived in, as it does while running.
    assert st.periods.previous["month"]["cost"] == pytest.approx(0)
    assert period_value(st.periods, "month", "cost", engine.totals()) == pytest.approx(6.0)


# ---------------------------------------------------------------------- installed without an odometer


async def test_first_drive_after_an_install_without_an_odometer_is_a_trip(hass, fcq, freezer):
    await fcq.set("odometer", "unavailable")
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    await fcq.set("odometer", "1000")  # the first reading, while parked
    await drive(hass, freezer, fcq, 30, "1020", soc="45")  # 20 km, 3 kWh
    st = engine_of(entry).state
    assert st.last_trip is not None and st.last_trip["km"] == 20
    assert st.last_trip["kwh"] == pytest.approx(3.0)
    assert st.parked_energy == pytest.approx(0)


# ---------------------------------------------------------------------- ignition already on at a restart


async def test_ignition_already_on_at_a_restart_opens_the_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    await advance(hass, freezer, 300)
    await restart(hass, entry, fcq, ignitionstatus="ON")  # the drive began while stopped
    await advance(hass, freezer, 30 * 60)
    await fcq.set("odometer", "1020")
    await fcq.set("soc", "45")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    trip = engine_of(entry).state.last_trip
    assert trip["km"] == 20
    assert trip["kwh"] == pytest.approx(3.0)
    assert trip["cost"] == pytest.approx(3.0)


async def test_a_drive_begun_while_stopped_keeps_its_energy_with_its_distance(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    await advance(hass, freezer, 300)
    # 10 km and 1.8 kWh driven while stopped, the ignition still on at the start.
    await restart(hass, entry, fcq, ignitionstatus="ON", odometer="1010", soc="47")
    await advance(hass, freezer, 30 * 60)
    await fcq.set("odometer", "1020")
    await fcq.set("soc", "45")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    speed = st.model.avg_speed
    assert st.last_trip["km"] == 20
    assert st.last_trip["kwh"] == pytest.approx(3.0)
    assert st.parked_energy == pytest.approx(0)
    # Its start was not seen: no start, duration or speed, and the model learns no speed from it.
    assert engine_of(entry).trip_log.records[-1]["start"] is None
    assert st.last_trip["duration_min"] is None and st.last_trip["avg_speed"] is None
    assert st.model.avg_speed == speed


# ---------------------------------------------------------------------- an odometer that starts again


async def test_an_odometer_that_starts_again_keeps_the_distance_counting(hass, fcq, freezer):
    freezer.move_to(dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0))
    entry = await async_setup_ford_ev(hass, fcq)
    engine = engine_of(entry)
    await fcq.set("odometer", "1020")
    await fcq.set("odometer", "0")  # a new instrument cluster
    await fcq.set("odometer", "10")
    totals = engine.totals()
    assert period_value(engine.state.periods, "day", "distance", totals) == pytest.approx(30)
    assert period_value(engine.state.periods, LIFETIME, "odometer", totals) == pytest.approx(30)


@pytest.mark.parametrize(("readings", "km"), [(("1020", "0", "1020"), 20), (("1030", "1010", "1030"), 30)])
async def test_an_odometer_reading_that_comes_back_is_not_a_new_start(hass, fcq, freezer, readings, km):
    freezer.move_to(dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0))
    entry = await async_setup_ford_ev(hass, fcq)
    engine = engine_of(entry)
    for value in readings:
        await fcq.set("odometer", value)
    totals = engine.totals()
    assert period_value(engine.state.periods, "day", "distance", totals) == pytest.approx(km)
    assert period_value(engine.state.periods, LIFETIME, "odometer", totals) == pytest.approx(km)


# ---------------------------------------------------------------------- impossible readings


async def test_a_negative_charger_reading_is_ignored(hass, fcq):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    await fcq.set("evccstatus", "C")
    await reading(fcq, 0.0)  # a baseline
    await reading(fcq, 5.0)
    await reading(fcq, -1.0)  # no meter counts below zero
    await reading(fcq, 5.0)
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(5.0)
    assert st.cost == pytest.approx(5.0)


@pytest.mark.parametrize("bad", ["-1", "150"])
async def test_a_state_of_charge_out_of_range_is_ignored(hass, fcq, bad):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    st = engine_of(entry).state
    value = st.battery_value
    await fcq.set("soc", bad)
    await fcq.set("soc", "50")
    assert (st.soc.energy_used, st.soc.energy_added) == (0, 0)
    assert st.battery_value == pytest.approx(value)
