"""Tests for an odometer reported after the trip closed, the charging type after unplugging, and the
charging power from frequent small counter steps."""

import pytest

from .conftest import async_setup_ford_ev
from .test_costs_trips import drive, state
from .test_engine import advance, engine_of

DC = {"chargingType": "DC_FAST"}
UNPLUGGED = {"chargingType": "UNKNOWN"}


async def drive_with_late_odometer(hass, freezer, fcq, minutes, soc=None):
    """A drive whose odometer has not moved when the trip closes."""
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, minutes * 60)
    if soc is not None:
        await fcq.set("soc", soc)
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)


# ---------------------------------------------------------------------- odometer after the trip closed


async def test_late_odometer_makes_the_closed_drive_a_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive_with_late_odometer(hass, freezer, fcq, 30, soc="44")  # 20 km, 3.6 kWh
    st = engine_of(entry).state
    assert st.parked_energy == pytest.approx(3.6)  # parked until the odometer says otherwise
    await fcq.set("odometer", "1020")
    await drive(hass, freezer, fcq, 15, "1030", soc="41")  # 10 km, 1.8 kWh
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(20.0, pytest.approx(3.6)), (10.0, pytest.approx(1.8))]
    assert st.last_trip["kwh100"] == pytest.approx(18.0)
    assert (st.parked_energy, st.idle_energy, st.model.cycle_parked) == (pytest.approx(0), pytest.approx(0), pytest.approx(0))
    assert st.model.cycle_km == pytest.approx(30.0)
    assert [r["km"] for r in engine_of(entry).trip_log.records] == [20.0, 10.0]


async def test_late_odometer_after_late_energy(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive_with_late_odometer(hass, freezer, fcq, 30)  # neither odometer nor energy yet
    await fcq.set("soc", "44")  # the energy arrives after the close
    await fcq.set("odometer", "1020")
    st = engine_of(entry).state
    assert (st.last_trip["km"], st.last_trip["kwh"]) == (20.0, pytest.approx(3.6))
    assert st.parked_energy == pytest.approx(0)


async def test_idle_before_a_drive_stays_idle(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive_with_late_odometer(hass, freezer, fcq, 10, soc="49")  # ignition on, not moving
    await drive(hass, freezer, fcq, 15, "1010", soc="46")
    st = engine_of(entry).state
    assert st.idle_energy == pytest.approx(0.6)
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(10.0, pytest.approx(1.8))]


async def test_late_odometer_across_a_restart(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive_with_late_odometer(hass, freezer, fcq, 30, soc="44")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await fcq.set("odometer", "1020")  # reported while Home Assistant was stopped
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    st = engine_of(entry).state
    assert (st.last_trip["km"], st.last_trip["kwh"]) == (20.0, pytest.approx(3.6))


# ---------------------------------------------------------------------- charging type after unplugging


async def test_estimate_of_a_dc_session_keeps_the_dc_losses_after_unplugging(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"public_price_fixed": 0.50})
    await fcq.set("tracker", "not_home")
    await fcq.set("elvehcharging", "CHARGING", DC)  # no counter on this car
    await fcq.set("evccstatus", "C")
    await fcq.set("soc", "90")  # 24 kWh
    await fcq.set("elvehcharging", "NOT_PLUGGED_IN", UNPLUGGED)
    await fcq.set("evccstatus", "A")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert st.cost_public == pytest.approx(24 * 1.05 * 0.50)
    assert st.sessions_dc_kwh == pytest.approx(24.0)


async def test_counter_step_with_the_unplug_row_keeps_the_dc_losses(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"public_price_fixed": 1.0})
    await fcq.set("tracker", "not_home")
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 2.0, **DC})
    await advance(hass, freezer, 600)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **DC})
    await fcq.set("evccstatus", "C")
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 20.0, **DC})
    await fcq.set("soc", "88")
    await fcq.set("elvehcharging", "NOT_PLUGGED_IN", {"chargerEnergyOutput": 23.0, **UNPLUGGED})
    await fcq.set("evccstatus", "A")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert st.cost_public == pytest.approx(23.0 * 1.05)
    assert st.sessions_dc_kwh == pytest.approx(23.0)


# ---------------------------------------------------------------------- charging power


async def test_charging_power_from_readings_every_minute(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, "chargingType": "AC_BASIC"})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    for n in range(1, 11):
        await advance(hass, freezer, 60)
        await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5 * n, "chargingType": "AC_BASIC"})
    assert engine_of(entry).charging_power_kw == pytest.approx(30.0)
    sensor = state(hass, "charging_power")
    assert float(sensor.state) == pytest.approx(30.0)
    assert sensor.attributes["to_target_min"] is not None
