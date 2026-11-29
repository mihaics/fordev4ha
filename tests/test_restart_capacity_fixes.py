"""Tests for a drive while Home Assistant was stopped, a large state-of-charge rise while driving, and a
corrected usable capacity."""

from dataclasses import replace

import pytest

from custom_components.ford_ev import range_model

from .conftest import async_setup_ford_ev
from .test_costs_trips import drive, state
from .test_engine import advance, engine_of

AC = {"chargingType": "AC_BASIC"}


async def restart(hass, entry, fcq, **while_stopped):
    """Stop the integration, let the car report `while_stopped`, start it again."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    for key, value in while_stopped.items():
        await fcq.set(key, *value) if isinstance(value, tuple) else await fcq.set(key, value)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def model_after_offline_trip(engine, before, odometer):
    """The model battery after one accounting of a trip of unknown time to `odometer`."""
    settings = engine.state.settings
    trip = range_model.TripInput(
        odometer_km=odometer, start_ts=None, end_ts=0.0, start_temp_c=None, end_temp_c=20.0,
        setpoint_c=settings.climate_setpoint, climate_on=settings.climate_on,
    )
    return range_model.account_trip(before, trip, engine.capacity_kwh).model_energy


# ---------------------------------------------------------------------- a drive while stopped


async def test_drive_while_stopped_is_a_trip_of_its_own(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")  # 10 km, 1.8 kWh
    await advance(hass, freezer, 4 * 3600)
    engine = engine_of(entry)
    model_before = replace(engine.state.model)
    await restart(hass, entry, fcq, soc="37", odometer="1040")  # 30 km and 6 kWh while stopped
    engine = engine_of(entry)
    st = engine.state
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(10.0, pytest.approx(1.8)), (30.0, pytest.approx(6.0))]
    assert st.trips[0]["km"] == 10.0 and engine.trip_log.records[0]["kwh"] == pytest.approx(1.8)
    assert engine.trip_log.records[-1]["start"] is None
    assert (st.parked_energy, st.model.cycle_parked) == (pytest.approx(0), pytest.approx(0))
    # The model battery loses the drive once.
    assert st.model.model_energy == pytest.approx(model_after_offline_trip(engine, model_before, 1040.0))
    assert st.provisional_trip is None


async def test_drive_while_stopped_reported_after_the_start(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, 4 * 3600)
    # FordConnect Query has no values yet when the integration starts; they arrive as changes.
    await restart(hass, entry, fcq, soc="unavailable", odometer="unavailable", ignitionstatus="unavailable")
    await fcq.set("soc", "37")
    await fcq.set("odometer", "1040")
    await fcq.set("ignitionstatus", "OFF")
    st = engine_of(entry).state
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(10.0, pytest.approx(1.8)), (30.0, pytest.approx(6.0))]
    assert st.parked_energy == pytest.approx(0)


async def test_drive_while_stopped_across_two_restarts(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, 4 * 3600)
    await restart(hass, entry, fcq, soc="42")
    await advance(hass, freezer, 600)
    await restart(hass, entry, fcq, soc="37", odometer="1040")
    st = engine_of(entry).state
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(10.0, pytest.approx(1.8)), (30.0, pytest.approx(6.0))]
    assert st.parked_energy == pytest.approx(0)


async def test_drive_and_charge_while_stopped(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await fcq.set("elvehcharging", "NOT_PLUGGED_IN", {"chargerEnergyOutput": 5.0})
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, 4 * 3600)
    await restart(
        hass, entry, fcq, elvehcharging=("NOT_PLUGGED_IN", {"chargerEnergyOutput": 12.0}), soc="60", odometer="1040"
    )
    st = engine_of(entry).state
    # The drive's energy is hidden by the charge: a trip of its own, energy not known.
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(10.0, pytest.approx(1.8)), (30.0, None)]


async def test_late_readings_of_the_last_trip_after_a_quick_restart(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await restart(hass, entry, fcq, soc="46")  # the trip's last energy, reported after the restart
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(2.4)
    await fcq.set("odometer", "1012")  # and its last km
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(12.0, pytest.approx(2.4))]
    assert st.parked_energy == pytest.approx(0)


async def test_parked_while_stopped_stays_parked(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, 4 * 3600)
    await restart(hass, entry, fcq, soc="46")
    st = engine_of(entry).state
    assert st.parked_energy == pytest.approx(0.6)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 900)
    await fcq.set("odometer", "1020")
    await fcq.set("soc", "43")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(10.0, pytest.approx(1.8)), (10.0, pytest.approx(1.8))]
    assert st.parked_energy == pytest.approx(0.6)


# ---------------------------------------------------------------------- a large rise while driving


async def test_large_rise_while_driving_is_regeneration(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await fcq.set("soc", "45")
    st = engine_of(entry).state
    added, used = st.soc.energy_added, st.soc.energy_used
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 900)
    await fcq.set("soc", "50")  # a descent, in one reading
    await fcq.set("soc", "45")  # and the climb back
    await fcq.set("odometer", "1020")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    assert (st.soc.energy_added - added, st.soc.energy_used - used) == (0, 0)
    assert st.last_trip["kwh"] == pytest.approx(0)


async def test_charge_starting_while_the_trip_closes_is_charging(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    st = engine_of(entry).state
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 900)
    await fcq.set("odometer", "1010")
    await fcq.set("ignitionstatus", "OFF")
    added = st.soc.energy_added
    # Plugged in at once; the car reports counter, state of charge and plug status in that order.
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})
    await fcq.set("soc", "56")
    await fcq.set("evccstatus", "C")
    assert st.soc.energy_added - added == pytest.approx(3.6)
    assert st.soc.regen_credit == 0


# ---------------------------------------------------------------------- a corrected capacity


async def set_capacity(hass, entry, kwh):
    hass.config_entries.async_update_entry(entry, data={**entry.data, "battery_kwh": kwh})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_full_battery_after_a_smaller_capacity(hass, fcq, freezer):
    await fcq.set("soc", "100")
    entry = await async_setup_ford_ev(hass, fcq, data={"battery_kwh": 70.0})
    assert engine_of(entry).state.model.model_energy == pytest.approx(70.0)
    await set_capacity(hass, entry, 60.0)
    assert engine_of(entry).state.model.model_energy == pytest.approx(60.0)
    assert float(state(hass, "model_range").state) <= float(state(hass, "model_range_full").state)


async def test_half_full_battery_after_a_smaller_capacity(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, data={"battery_kwh": 70.0})  # 50 %
    model = engine_of(entry).state.model
    assert (model.model_energy, model.cycle_deficit) == (pytest.approx(35.0), pytest.approx(35.0))
    await set_capacity(hass, entry, 60.0)
    model = engine_of(entry).state.model
    assert (model.model_energy, model.cycle_deficit) == (pytest.approx(30.0), pytest.approx(30.0))


async def test_capacity_not_stored_before(hass, fcq, freezer):
    await fcq.set("soc", "100")
    entry = await async_setup_ford_ev(hass, fcq, data={"battery_kwh": 70.0})
    engine_of(entry).state.model_capacity_kwh = None  # state written by an earlier version
    await set_capacity(hass, entry, 60.0)
    # Which capacity the kWh were stored at is not known: the model battery is kept within the new one.
    assert engine_of(entry).state.model.model_energy == pytest.approx(60.0)
