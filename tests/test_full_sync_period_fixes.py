"""Tests for a full charge too soon after a calibration to refit, and parked energy taken back from a
provisional trip after a period boundary."""

from dataclasses import replace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.periods import period_value

from .conftest import async_setup_ford_ev
from .test_alerts import at_local
from .test_engine import advance, engine_of
from .test_late_readings_fixes import drive_with_late_odometer

AC = {"chargingType": "AC_BASIC"}


async def charge_to_full(hass, freezer, fcq, kwh):
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 1800)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": kwh, **AC})
    await fcq.set("soc", "100")
    await advance(hass, freezer, 301)


# ---------------------------------------------------------------------- a second full charge


async def test_second_full_charge_within_six_hours_fills_the_model(hass, fcq, freezer):
    await fcq.set("soc", "100")
    entry = await async_setup_ford_ev(hass, fcq)
    engine = engine_of(entry)
    now = dt_util.utcnow().timestamp()
    engine.state.model = replace(engine.state.model, last_calibration=now, calibrations=1)  # calibrated just now
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 3600)
    await fcq.set("odometer", "1100")
    await fcq.set("soc", "75")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    assert engine.state.model.model_energy < 60.0
    await charge_to_full(hass, freezer, fcq, 15.0)
    model = engine.state.model
    assert model.model_energy == pytest.approx(60.0)  # the car confirms a full battery
    assert (model.calibrations, model.last_calibration) == (1, now)  # not refitted within six hours
    assert model.cycle_charged == pytest.approx(15.0)  # the cycle goes on to the next calibration


async def test_full_battery_without_a_charge_keeps_the_model(hass, fcq, freezer):
    await fcq.set("soc", "100")
    entry = await async_setup_ford_ev(hass, fcq)
    engine = engine_of(entry)
    engine.state.model = replace(
        engine.state.model, last_calibration=dt_util.utcnow().timestamp(), calibrations=1, cycle_charged=5.0,
        cycle_charged_synced=5.0,
    )
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 300)
    await fcq.set("odometer", "1002")  # a short drive; the car still shows 100 %
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    after_drive = engine.state.model.model_energy
    await fcq.set("soc", "99.6")
    await advance(hass, freezer, 301)
    assert engine.state.model.model_energy == pytest.approx(after_drive)


# ---------------------------------------------------------------------- parked energy across a boundary


async def test_parked_energy_taken_back_after_the_week_ended(hass, fcq, freezer):
    freezer.move_to(at_local(23, 20, weekday=6))  # Sunday night
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.30})
    engine = engine_of(entry)
    await drive_with_late_odometer(hass, freezer, fcq, 30, soc="44")  # 3.6 kWh, booked as parked
    st = engine.state
    assert st.parked_energy == pytest.approx(3.6)
    cost = st.parked_cost
    assert cost > 0
    await advance(hass, freezer, 3600)  # past midnight: a new week, day, maybe month
    await fcq.set("odometer", "1020")  # the drive's distance, late
    assert st.last_trip["km"] == 20.0
    totals = engine.totals()
    for period in ("day", "week"):
        assert period_value(st.periods, period, "parked_energy", totals) == pytest.approx(0)
        assert period_value(st.periods, period, "parked_cost", totals) == pytest.approx(0)
        previous = st.periods.previous[period]
        assert (previous["parked_energy"], previous["parked_cost"]) == (pytest.approx(0), pytest.approx(0))
    assert (st.parked_energy, st.parked_cost) == (pytest.approx(0), pytest.approx(0))
