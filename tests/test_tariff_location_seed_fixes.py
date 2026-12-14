"""Tests for solar and a tariff change within one counter step, the place of a session that adopts a
step counted before the plug status, and a past charge entered before the battery is valued."""

from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.const import DOMAIN

from .conftest import async_setup_ford_ev
from .test_engine import advance, engine_of

AC = {"chargingType": "AC_BASIC"}
W = {"unit_of_measurement": "W"}


async def reading(fcq, value):
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": value, **AC})


# ---------------------------------------------------------------------- solar and a tariff change in one step


async def test_solar_and_a_tariff_change_within_one_counter_step(hass, fcq, freezer):
    hass.states.async_set("input_number.price", "0.10")
    hass.states.async_set("sensor.pv", "6300", W)  # 6 kW above the base load
    entry = await async_setup_ford_ev(
        hass,
        fcq,
        options={
            "price_entity": "input_number.price",
            "solar_price_fixed": 0.0,
            "ac_loss_pct": 0,
            "solar_power_entity": "sensor.pv",
        },
    )
    await fcq.set("evccstatus", "C")
    await reading(fcq, 1.0)  # first reading: a baseline
    await advance(hass, freezer, 600)
    # The sun goes as the day tariff starts.
    hass.states.async_set("sensor.pv", "0", W)
    hass.states.async_set("input_number.price", "0.40")
    await hass.async_block_till_done()
    await advance(hass, freezer, 600)
    await reading(fcq, 2.0)  # 1 kWh over 20 min: 3 kW
    st = engine_of(entry).state
    # The first 10 min from the surplus, while the grid cost 0.10; the second from the grid at 0.40.
    assert st.charger_energy_solar == pytest.approx(0.5)
    assert st.cost_home == pytest.approx(0.5 * 0.40)
    assert st.solar_savings == pytest.approx(0.5 * 0.10)


# ---------------------------------------------------------------------- the place of an adopted step


async def test_a_session_that_adopts_a_step_is_billed_where_the_step_was(hass, fcq):
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_fixed": 1.0, "public_price_fixed": 3.0, "ac_loss_pct": 0}
    )
    await reading(fcq, 5.0)
    await reading(fcq, 1.0)  # the new run's first kWh, at home, just before the plug status
    await fcq.set("evccstatus", "C")
    await fcq.set("tracker", "not_home")  # the position drifts out of the zone
    await reading(fcq, 3.0)
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(3.0)
    assert st.cost_home == pytest.approx(3.0)
    assert st.cost_public == 0


async def test_an_adopted_step_without_energy_does_not_place_the_session(hass, fcq):
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_fixed": 1.0, "public_price_fixed": 3.0, "ac_loss_pct": 0}
    )
    await reading(fcq, 5.0)
    await reading(fcq, 0.0)  # the new run starts from zero: nothing counted yet
    await fcq.set("evccstatus", "C")
    await fcq.set("tracker", "not_home")
    await reading(fcq, 2.0)  # the first energy, counted away from home
    st = engine_of(entry).state
    assert st.cost_home == 0
    assert st.cost_public == pytest.approx(6.0)


# ---------------------------------------------------------------------- a past charge before the first valuation


async def test_past_charge_before_the_first_valuation_does_not_price_the_battery(hass, fcq):
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_entity": "input_number.price", "public_price_fixed": 3.0, "ac_loss_pct": 0}
    )
    engine = engine_of(entry)
    assert engine.state.battery_value is None  # the home price has no value yet
    when = (dt_util.now() - timedelta(days=1)).replace(tzinfo=None).isoformat()
    await hass.services.async_call(
        DOMAIN,
        "add_charge",
        {"date": when, "energy_kwh": 10, "location": "public", "charging_type": "dc", "cost": 30},
        blocking=True,
    )
    hass.states.async_set("input_number.price", "1.0")
    await hass.async_block_till_done()
    st = engine.state
    assert st.cost == pytest.approx(30.0)
    # 50 % of 60 kWh at the home price, as without the past charge.
    assert st.battery_value == pytest.approx(30.0)
    await fcq.set("soc", "40")
    assert st.driving_cost == pytest.approx(6.0)
