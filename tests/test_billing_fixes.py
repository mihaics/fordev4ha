"""Tests for a counter reading after a session closed, invoice corrections, a tariff without a value,
solar across a restart, non-finite readings, the calibration error, the model SoC difference."""

from datetime import timedelta

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.const import DOMAIN
from custom_components.ford_ev.range_model import RangeModelState, calibrate
from custom_components.ford_ev.state import EngineState

from .conftest import async_setup_ford_ev
from .test_costs_trips import AC, _store, state
from .test_engine import advance, capture, engine_of


async def reading(fcq, value, attrs=None):
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": value, **(attrs or AC)})


async def estimated_session(hass, freezer, fcq, leftover, end_soc):
    """A session whose counter did not move: its energy is estimated from the state of charge when it closes."""
    await reading(fcq, leftover)
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await fcq.set("soc", end_soc)
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)


# ---------------------------------------------------------------------- counter reading after a session closed


async def test_late_counter_reading_after_the_session_closed_is_not_counted_again(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.30, "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await estimated_session(hass, freezer, fcq, 0.0, "70")  # 12 kWh estimated
    assert got[-1][2]["kwh"] == pytest.approx(12.0)
    await advance(hass, freezer, 300)
    await reading(fcq, 12.0)  # the counter reports the same 12 kWh after the close
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(12.0)
    assert st.cost == pytest.approx(3.6)


async def test_next_session_starting_from_zero_keeps_its_first_step(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await estimated_session(hass, freezer, fcq, 5.0, "70")  # 12 kWh estimated, the counter stayed at 5
    await advance(hass, freezer, 3600)
    await reading(fcq, 0.5)  # the next run, reported just before the plug status
    await fcq.set("evccstatus", "C")
    await reading(fcq, 3.0)
    await fcq.set("soc", "75")
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert got[-1][2]["kwh"] == pytest.approx(3.0)
    assert engine_of(entry).state.charger_energy == pytest.approx(15.0)


async def test_next_session_rising_from_the_old_value_keeps_its_first_step(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await estimated_session(hass, freezer, fcq, 5.0, "70")
    await advance(hass, freezer, 3600)
    await reading(fcq, 6.0)  # the next run, above the old value, just before the plug status
    await fcq.set("evccstatus", "C")
    await reading(fcq, 9.0)
    await fcq.set("soc", "77")  # 4.2 kWh by state of charge: 4 counted, rounding
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert got[-1][2]["kwh"] == pytest.approx(4.0)
    assert engine_of(entry).state.charger_energy == pytest.approx(16.0)


# ---------------------------------------------------------------------- invoice correction


async def test_invoice_lower_than_the_booked_cost_can_be_corrected(hass, fcq):
    entry = await async_setup_ford_ev(hass, fcq, options={"public_price_fixed": 2.0})
    when = (dt_util.now() - timedelta(hours=3)).replace(tzinfo=None).isoformat()
    await hass.services.async_call(DOMAIN, "add_charge", {"date": when, "energy_kwh": 0, "location": "public", "cost": -1.0},
                                   blocking=True)
    st = engine_of(entry).state
    assert st.cost_public == pytest.approx(-1.0)
    assert st.cost == pytest.approx(-1.0)


# ---------------------------------------------------------------------- tariff without a value


async def test_charge_while_the_tariff_has_no_value_is_priced_when_it_arrives(hass, fcq):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    await reading(fcq, 0.5)
    await reading(fcq, 10.5)  # 10 kWh, the tariff has never had a value
    st = engine_of(entry).state
    assert st.charger_energy_home == pytest.approx(10.0)
    assert st.cost == 0
    hass.states.async_set("input_number.price", "0.30")
    await hass.async_block_till_done()
    assert st.cost == pytest.approx(3.0)
    assert st.cost_home == pytest.approx(3.0)
    assert st.unpriced == []


async def test_solar_savings_wait_for_the_tariff(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "23000", {"unit_of_measurement": "W"})
    entry = await async_setup_ford_ev(
        hass, fcq,
        options={"price_entity": "input_number.price", "solar_price_fixed": 0.2, "ac_loss_pct": 0,
                 "solar_power_entity": "sensor.pv"},
    )
    await reading(fcq, 0.5)
    freezer.tick(timedelta(minutes=30))
    await reading(fcq, 10.5)  # 10 kWh, all solar
    st = engine_of(entry).state
    assert st.solar_savings == 0  # not a loss of the whole solar price
    hass.states.async_set("input_number.price", "0.30")
    await hass.async_block_till_done()
    assert st.solar_savings == pytest.approx(1.0)
    assert st.cost == pytest.approx(2.0)


async def test_past_charge_is_refused_while_its_tariff_has_no_value(hass, fcq):
    await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price"})
    when = (dt_util.now() - timedelta(hours=3)).replace(tzinfo=None).isoformat()
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "add_charge", {"date": when, "energy_kwh": 10, "location": "home"},
                                       blocking=True)


# ---------------------------------------------------------------------- solar across a restart


async def test_restart_keeps_the_solar_of_a_session_without_a_counter(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "2300", {"unit_of_measurement": "W"})  # 2 kW over the base load
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "solar_power_entity": "sensor.pv"})
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 2 * 3600)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 2 * 3600)
    await fcq.set("soc", "65")  # 9 kWh by state of charge, no counter
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.charger_energy_solar == pytest.approx(8.0, abs=0.01)


# ---------------------------------------------------------------------- non-finite readings


async def test_soc_that_is_not_a_number_keeps_the_last_one(hass, fcq):
    entry = await async_setup_ford_ev(hass, fcq)
    await fcq.set("soc", "60")
    await fcq.set("soc", "nan")
    await fcq.set("soc", "50")
    assert engine_of(entry).state.soc.energy_used == pytest.approx(6.0)


async def test_counter_that_is_not_a_number_keeps_the_last_one(hass, fcq):
    entry = await async_setup_ford_ev(hass, fcq)
    await reading(fcq, 5.0)
    await reading(fcq, float("nan"))
    await reading(fcq, 8.0)
    assert engine_of(entry).state.charger_energy == pytest.approx(3.0)


# ---------------------------------------------------------------------- calibration error


def test_calibration_error_is_not_capped_and_undefined_without_driving_energy():
    st = RangeModelState(cycle_x_drive=10, cycle_x_hvac=0, cycle_charged=2, cycle_km=60, cycle_deficit=0, model_energy=0)
    _, r = calibrate(st, 60, 1_000_000, None, None, None)
    assert r.error_pct == pytest.approx(400.0)
    st = RangeModelState(cycle_x_drive=10, cycle_x_hvac=0, cycle_charged=5, cycle_km=60, cycle_deficit=5, model_energy=0)
    _, r = calibrate(st, 60, 1_000_000, None, None, None)
    assert r.error_pct is None


async def test_calibration_report_without_driving_energy(hass, fcq, freezer, hass_storage):
    st = EngineState.new()
    st.soc.last_soc = 100.0
    st.model = RangeModelState(cycle_x_drive=10, cycle_charged=5, cycle_km=60, cycle_deficit=5, model_energy=50,
                               odo_accounted=1000)
    _store(hass_storage, "no_driving", st.to_dict())
    await fcq.set("soc", "100")
    got = capture(hass, "no_driving")
    await async_setup_ford_ev(hass, fcq, entry_id="no_driving")
    await advance(hass, freezer, 301)
    data = next(e[2] for e in got if e[1] == "calibration")
    assert data["error_pct"] is None
    assert "%" not in data["summary"].split("model")[1].split(")")[0]


# ---------------------------------------------------------------------- model SoC against the car


async def test_model_soc_difference_is_between_the_shown_values(hass, fcq, hass_storage):
    st = EngineState.new()
    st.soc.last_soc = 5.0
    # Below empty, and near enough to the car not to be corrected to it.
    st.model = RangeModelState(model_energy=-2.0, odo_accounted=1000)
    _store(hass_storage, "below_zero", st.to_dict())
    await fcq.set("soc", "5")
    await async_setup_ford_ev(hass, fcq, entry_id="below_zero")
    sensor = state(hass, "model_soc")
    assert float(sensor.state) == 0
    assert sensor.attributes["difference_vs_car"] == pytest.approx(-5.0)
