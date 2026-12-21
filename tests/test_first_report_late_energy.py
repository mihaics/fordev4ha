"""Readings in the car's first update after a trip closed, however late that update comes.

The car can go to sleep with the trip's last readings unsent: its first update hours later then
carries them (12-20: the last km and one point of charge, six hours after the close).
The test battery holds 60 kWh: one percent is 0.6 kWh.
"""

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.periods import period_value

from .conftest import async_setup_ford_ev
from .test_alerts import at_local
from .test_costs_trips import drive, state
from .test_engine import advance, capture, engine_of
from .test_late_readings_fixes import drive_with_late_odometer

PRICED = {"price_fixed": 1.0, "ac_loss_pct": 0}
SIX_HOURS = 6 * 3600


async def car_update(fcq, **readings):
    """One update of the car: its refresh time first, then the readings, in FCQ's order."""
    await fcq.set("lastrefresh", dt_util.utcnow().isoformat())
    for key in ("soc", "odometer"):
        if key in readings:
            await fcq.set(key, readings[key])


async def test_first_update_after_a_long_sleep_is_the_trips(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")  # 10 km, 1.8 kWh at the close
    await advance(hass, freezer, SIX_HOURS)
    await car_update(fcq, soc="46", odometer="1011")
    st = engine_of(entry).state
    assert (st.last_trip["km"], st.last_trip["kwh"]) == (11.0, pytest.approx(2.4))
    assert st.last_trip["cost"] == pytest.approx(2.4)
    assert st.parked_energy == pytest.approx(0) and st.parked_cost == pytest.approx(0)
    assert st.trips[-1]["kwh"] == pytest.approx(2.4)
    logged = engine_of(entry).trip_log.records[-1]
    assert (logged["km"], logged["kwh"], logged["soc_end"]) == (11.0, pytest.approx(2.4), 46.0)


async def test_first_update_without_new_distance_is_the_trips_too(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, SIX_HOURS)
    await car_update(fcq, soc="46")
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(2.4)
    assert st.parked_energy == pytest.approx(0)


async def test_a_drop_after_the_car_reported_since_the_close_stays_parked(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, 600)
    await car_update(fcq)  # the car reports after the close, its charge unchanged
    await advance(hass, freezer, SIX_HOURS)
    await car_update(fcq, soc="46")
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(1.8)
    assert st.parked_energy == pytest.approx(0.6)


async def test_a_drop_without_an_update_of_the_car_stays_parked(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, SIX_HOURS)
    await fcq.set("soc", "46")  # the refresh time did not change
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(1.8)
    assert st.parked_energy == pytest.approx(0.6)


async def test_only_the_first_update_counts(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, SIX_HOURS)
    await car_update(fcq, soc="46")
    await advance(hass, freezer, 60)
    await car_update(fcq, soc="45")
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(2.4)
    assert st.parked_energy == pytest.approx(0.6)


async def test_first_update_after_a_restart_while_the_car_slept(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, 3600)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, SIX_HOURS)  # past the restart's own window
    await car_update(fcq, soc="46", odometer="1011")
    st = engine_of(entry).state
    assert (st.last_trip["km"], st.last_trip["kwh"]) == (11.0, pytest.approx(2.4))
    assert st.parked_energy == pytest.approx(0)


async def test_first_update_makes_the_drive_closed_without_distance_a_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive_with_late_odometer(hass, freezer, fcq, 30)  # neither odometer nor energy at the close
    await advance(hass, freezer, SIX_HOURS)
    await car_update(fcq, soc="44", odometer="1020")
    st = engine_of(entry).state
    assert (st.last_trip["km"], st.last_trip["kwh"]) == (20.0, pytest.approx(3.6))
    assert st.parked_energy == pytest.approx(0) and st.model.cycle_parked == pytest.approx(0)


async def test_a_rise_in_the_first_update_stays_out_of_the_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, SIX_HOURS)
    await car_update(fcq, soc="50")  # plugged in while asleep: the plug status comes after the rise
    await fcq.set("evccstatus", "C")
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(1.8)
    assert st.regen_kwh == pytest.approx(0)


async def test_a_charge_in_the_first_update_stays_out_of_the_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    await advance(hass, freezer, SIX_HOURS)
    await fcq.set("lastrefresh", dt_util.utcnow().isoformat())
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 2.0, "chargingType": "AC_BASIC"})
    await fcq.set("soc", "50")
    await fcq.set("elvehplug", "CONNECTED")
    await fcq.set("evccstatus", "C")
    assert engine_of(entry).state.last_trip["kwh"] == pytest.approx(1.8)


async def test_late_energy_of_a_drive_closed_without_distance_stays_in_the_day_it_was_booked(hass, fcq, freezer):
    freezer.move_to(at_local(21, 0))
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    engine = engine_of(entry)
    await drive_with_late_odometer(hass, freezer, fcq, 30)  # closed about 21:32, no km, no energy
    await advance(hass, freezer, 9 * 3600)  # the car's first update, the next morning
    await car_update(fcq, soc="44", odometer="1020")
    st = engine.state
    assert (st.last_trip["km"], st.last_trip["kwh"]) == (20.0, pytest.approx(3.6))
    totals = engine.totals()
    for counter in ("parked_energy", "parked_cost"):
        assert period_value(st.periods, "day", counter, totals) == pytest.approx(0)
        assert st.periods.previous["day"][counter] == pytest.approx(0)


async def test_the_cars_refresh_time_stays_out_of_the_sensor_and_the_event(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    got = capture(hass, entry.entry_id)
    await drive(hass, freezer, fcq, 15, "1010", soc="47")
    event = [g for g in got if g[1] == "trip_finished"][-1][2]
    assert "refresh" not in event
    assert "refresh" not in state(hass, "last_trip").attributes
