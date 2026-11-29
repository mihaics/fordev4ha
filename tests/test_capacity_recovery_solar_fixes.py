"""Tests for the capacity sample of a full battery reached after the session ended, a session that ended
while Home Assistant was stopped, and the solar window of a charging run's first counter step."""

import pytest
from homeassistant.util import dt as dt_util

from .conftest import async_setup_ford_ev
from .test_engine import advance, engine_of

AC = {"chargingType": "AC_BASIC"}


async def charge(hass, freezer, fcq, kwh, soc, hours=1.0):
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, int(hours * 3600))
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": kwh, **AC})
    await fcq.set("soc", soc)


# ---------------------------------------------------------------------- capacity sample


async def test_full_after_a_descent_gives_no_capacity_sample(hass, fcq, freezer):
    await fcq.set("soc", "60")
    entry = await async_setup_ford_ev(hass, fcq)
    await charge(hass, freezer, fcq, 21.0, "95")  # 35 points from 21 kWh: 60 kWh a full battery
    await fcq.set("elvehcharging", "NOT_PLUGGED_IN")
    await fcq.set("evccstatus", "A")
    await advance(hass, freezer, 121)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 900)
    await fcq.set("soc", "100")  # downhill to full
    await fcq.set("odometer", "1010")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 301)
    st = engine_of(entry).state
    result = st.model.last_result
    assert result is not None  # the full battery still closes the cycle
    assert result["capacity_estimate_kwh"] is None and result["soc_start_charger"] is None
    assert st.capacity_estimates == []


async def test_session_that_ended_full_gives_a_capacity_sample(hass, fcq, freezer):
    await fcq.set("soc", "60")
    entry = await async_setup_ford_ev(hass, fcq)
    await charge(hass, freezer, fcq, 24.0, "100")
    await fcq.set("elvehcharging", "COMPLETED", {"chargerEnergyOutput": 24.0, **AC})
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 301)
    assert engine_of(entry).state.capacity_estimates == [pytest.approx(60.0)]


# ---------------------------------------------------------------------- session ended while stopped


async def test_session_that_ended_while_stopped_has_no_duration(hass, fcq, freezer):
    await fcq.set("soc", "50")
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.30})
    await charge(hass, freezer, fcq, 18.0, "80", hours=3)  # 6 kW for 3 hours
    assert await hass.config_entries.async_unload(entry.entry_id)
    await fcq.set("elvehcharging", "COMPLETED", {"chargerEnergyOutput": 18.0, **AC})
    await fcq.set("evccstatus", "B")  # finished while Home Assistant was stopped
    await advance(hass, freezer, 5 * 3600)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    last = engine_of(entry).state.last_session
    assert last["kwh"] == pytest.approx(18.0)
    assert (last["end_seen"], last["duration_min"], last["avg_kw"]) == (False, None, None)
    assert "ended while Home Assistant was stopped" in last["summary"]


async def test_session_seen_to_end_has_its_duration(hass, fcq, freezer):
    await fcq.set("soc", "50")
    entry = await async_setup_ford_ev(hass, fcq)
    await charge(hass, freezer, fcq, 18.0, "80", hours=3)
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    last = engine_of(entry).state.last_session
    assert (last["end_seen"], last["duration_min"], last["avg_kw"]) == (True, 180, 6.0)  # from the plug status


# ---------------------------------------------------------------------- solar before the charge began


async def refresh(fcq):
    await fcq.set("lastrefresh", dt_util.utcnow().isoformat())


async def test_first_step_takes_no_solar_from_before_the_charge(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "1300", {"unit_of_measurement": "W"})  # 1 kW above the base load
    entry = await async_setup_ford_ev(
        hass,
        fcq,
        options={"price_fixed": 0.30, "solar_price_fixed": 0.0, "ac_loss_pct": 0, "solar_power_entity": "sensor.pv"},
    )
    await fcq.set("elvehcharging", "NOT_PLUGGED_IN", {"chargerEnergyOutput": 10.0})  # an earlier run's value
    await advance(hass, freezer, 3600)  # an hour of surplus, parked
    hass.states.async_set("sensor.pv", "300", {"unit_of_measurement": "W"})  # none from here on
    for _ in range(5):
        await advance(hass, freezer, 60)
        await refresh(fcq)  # the car reports every minute, not charging
    await advance(hass, freezer, 60)
    # One update: its refresh, the counter of the new run, then the plug status.
    await refresh(fcq)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})
    await fcq.set("evccstatus", "C")
    st = engine_of(entry).state
    assert st.charger_energy_solar == pytest.approx(0.0, abs=1e-6)
    assert st.cost_home == pytest.approx(0.5 * 0.30)


async def test_first_step_takes_the_solar_since_the_last_update(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "2300", {"unit_of_measurement": "W"})  # 2 kW above the base load
    entry = await async_setup_ford_ev(
        hass,
        fcq,
        options={"price_fixed": 0.30, "solar_price_fixed": 0.0, "ac_loss_pct": 0, "solar_power_entity": "sensor.pv"},
    )
    await fcq.set("elvehcharging", "NOT_PLUGGED_IN", {"chargerEnergyOutput": 10.0})
    for _ in range(60):
        await advance(hass, freezer, 60)
        await refresh(fcq)
    await advance(hass, freezer, 60)
    await refresh(fcq)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})
    await fcq.set("evccstatus", "C")
    # The surplus of the minute since the car's previous update, not of the hour before.
    assert engine_of(entry).state.charger_energy_solar == pytest.approx(2.0 * 60 / 3600)
