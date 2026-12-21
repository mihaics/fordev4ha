"""Trips whose energy is below one step of the car's whole-percent state of charge.

The test battery holds 60 kWh: one percent is 0.6 kWh.
"""

import math

import pytest

from custom_components.ford_ev.trips import below_soc_step, step_bound

from .conftest import async_setup_ford_ev
from .test_costs_trips import drive, state
from .test_engine import advance, engine_of
from .test_trip_log import device_id, setup_at

PRICED = {"price_fixed": 1.0, "ac_loss_pct": 0}


def test_below_soc_step_rule():
    assert below_soc_step(0.0, 0.58)
    assert below_soc_step(1e-12, 0.58)
    assert below_soc_step(-0.0, 0.58)
    assert not below_soc_step(0.58, 0.58)
    assert not below_soc_step(-0.58, 0.58)  # downhill: a measured value
    assert not below_soc_step(None, 0.58)
    assert step_bound(0.58) == 0.6
    assert step_bound(0.6) == 0.6
    assert step_bound(0.77) == 0.8


async def test_short_trip_without_soc_change_shows_the_bound(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 5, "1001")  # the SoC stays at 50 %
    price = engine_of(entry).battery_price()
    sensor = state(hass, "last_trip")
    assert "1 km, < 0.6 kWh" in sensor.state and "0.0 kWh" not in sensor.state
    assert f"< {0.6 * price:.2f} {hass.config.currency}" in sensor.state
    assert sensor.attributes["kwh"] == 0.0
    assert sensor.attributes["kwh_max"] == 0.6
    assert sensor.attributes["cost_max"] == pytest.approx(0.6 * price, abs=0.005)


async def test_bound_attribute_is_the_exact_point_and_the_text_rounds_up(hass, fcq, freezer):
    await async_setup_ford_ev(hass, fcq, options=PRICED, data={"battery_kwh": 58.0})
    await drive(hass, freezer, fcq, 5, "1001")
    sensor = state(hass, "last_trip")
    assert sensor.attributes["kwh_max"] == 0.58
    assert "< 0.6 kWh" in sensor.state


async def test_late_energy_restores_the_measured_text(hass, fcq, freezer):
    await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 5, "1001")
    await advance(hass, freezer, 600)
    await fcq.set("soc", "49")  # within the trip's 30 minutes
    sensor = state(hass, "last_trip")
    assert "1 km, 0.6 kWh" in sensor.state and "<" not in sensor.state
    assert "kwh_max" not in sensor.attributes and "cost_max" not in sensor.attributes


async def test_bound_without_battery_value(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    await drive(hass, freezer, fcq, 5, "1001")
    assert engine_of(entry).state.battery_value is None
    sensor = state(hass, "last_trip")
    assert "< 0.6 kWh" in sensor.state and hass.config.currency not in sensor.state
    assert sensor.attributes["cost_max"] is None


async def test_long_trip_netting_to_zero_has_no_consumption(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 10, "1006")
    assert engine_of(entry).state.last_trip["kwh100"] is None
    assert "/100 km" not in state(hass, "last_trip").state


async def test_websocket_trips_carry_the_soc_step(hass, fcq, hass_ws_client):
    entry = await setup_at(hass, fcq, options=PRICED)
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "ford_ev/trips", "device_id": device_id(hass)})
    result = (await ws.receive_json())["result"]
    assert result["kwh_step"] == pytest.approx(0.6)
    assert result["kwh_step_cost"] == pytest.approx(0.6 * engine_of(entry).battery_price())


async def test_a_last_trip_from_before_the_upgrade_shows_the_bound_after_a_restart(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICED)
    await drive(hass, freezer, fcq, 5, "1001")
    last = engine_of(entry).state.last_trip
    # As an older version left it.
    del last["kwh_max"], last["cost_max"]
    last["summary"] = last["summary"].replace("< 0.6 kWh", "0.0 kWh")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    sensor = state(hass, "last_trip")
    assert "< 0.6 kWh" in sensor.state and sensor.attributes["kwh_max"] == 0.6


async def test_free_energy_shows_the_measured_cost_not_a_bound(hass, fcq, freezer):
    await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.0, "ac_loss_pct": 0})
    await drive(hass, freezer, fcq, 5, "1001")
    sensor = state(hass, "last_trip")
    assert "< 0.6 kWh" in sensor.state
    assert f"0.00 {hass.config.currency}" in sensor.state and "< 0.00" not in sensor.state
    assert sensor.attributes["cost_max"] is None


async def test_cost_bound_rounds_up_to_the_cent(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.234, "ac_loss_pct": 0})
    await drive(hass, freezer, fcq, 5, "1001")
    bound = math.ceil(round(0.6 * engine_of(entry).battery_price() * 100, 6)) / 100
    assert state(hass, "last_trip").attributes["cost_max"] == bound
    assert f"< {bound:.2f} {hass.config.currency}" in state(hass, "last_trip").state
