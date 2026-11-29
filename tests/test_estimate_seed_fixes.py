"""Tests for the charge-to-target estimates (billing place, charging efficiency) and the drive factor seeded
from the car's range with the climate energy taken out."""

import pytest

from custom_components.ford_ev import range_model

from .conftest import async_setup_ford_ev
from .test_costs_trips import state
from .test_engine import advance, engine_of

AC = {"chargingType": "AC_BASIC"}
PRICES = {"price_fixed": 0.30, "public_price_fixed": 0.60, "ac_loss_pct": 10}


async def home_session(hass, fcq, freezer):
    await fcq.set("soc", "70")  # 18 kWh to 100 %
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 300)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})  # first energy, at home


async def test_cost_to_target_keeps_the_sessions_billing_place(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)
    await home_session(hass, fcq, freezer)
    assert float(state(hass, "charge_to_target_cost").state) == pytest.approx(18 * 1.1 * 0.30)
    await fcq.set("tracker", "not_home")  # the tracker drifts out of the zone
    sensor = state(hass, "charge_to_target_cost")
    assert float(sensor.state) == pytest.approx(18 * 1.1 * 0.30)
    assert sensor.attributes["location"] == "home"
    assert engine_of(entry).state.session.home


async def test_cost_to_target_where_the_car_is_without_a_session(hass, fcq, freezer):
    await async_setup_ford_ev(hass, fcq, options=PRICES)
    await fcq.set("soc", "70")
    await fcq.set("tracker", "not_home")
    sensor = state(hass, "charge_to_target_cost")
    assert float(sensor.state) == pytest.approx(18 * 1.05 * 0.60)  # public, DC
    assert sensor.attributes["location"] == "away"


async def test_estimates_to_target_count_the_charging_losses(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)
    await home_session(hass, fcq, freezer)
    engine = engine_of(entry)
    # Sessions measured so far: 20 kWh from the charger raised the battery by 18 kWh.
    engine.state.eff_charger_kwh, engine.state.eff_battery_kwh = 20.0, 18.0
    engine.charging_power_kw = 6.0
    engine.notify_listeners()
    await hass.async_block_till_done()
    cost = state(hass, "charge_to_target_cost")
    assert float(cost.state) == pytest.approx(20 * 1.1 * 0.30)
    assert (cost.attributes["kwh"], cost.attributes["battery_kwh"], cost.attributes["efficiency_pct"]) == (20.0, 18.0, 90.0)
    assert state(hass, "charging_power").attributes["to_target_min"] == 200


# ---------------------------------------------------------------------- the seeded drive factor


async def test_initial_winter_range_is_the_cars(hass, fcq, freezer):
    hass.states.async_set("sensor.outside", "0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    await fcq.set("soc", "50")
    await fcq.set("elveh", "150")
    await async_setup_ford_ev(hass, fcq)  # climate on at 21 °C, the default
    assert float(state(hass, "model_range").state) == pytest.approx(150, abs=0.5)


def test_seed_takes_the_climate_energy_out():
    # 0.2 kWh/km from the car; at 0 °C heating to 21 °C takes 2.52 kW, 0.056 kWh/km at 45 km/h.
    a = range_model.seed_drive_factor(50, 150, 60, 0, setpoint_c=21, climate_on=True, avg_speed=45)
    per_km = range_model.predicted_kwh_per_km(0, a, 1.0, 45, 21, True)
    assert per_km == pytest.approx(0.2)
    # Climate alone takes more than the car's consumption: the factor stays at its lower bound.
    low = range_model.seed_drive_factor(50, 150, 60, 0, setpoint_c=21, climate_on=True, avg_speed=10)
    assert low == range_model.A_BOUNDS[0]
