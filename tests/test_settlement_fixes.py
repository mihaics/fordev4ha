"""Tests for pricing that waits for a tariff (known parts, solar-only charges, which session it belongs
to), the first valuation of parked energy, parked energy in the model battery, and the solar of an
estimate after the session ended."""

from datetime import timedelta

import pytest

from custom_components.ford_ev.range_model import RangeModelState, first_cycle_deficit
from custom_components.ford_ev.state import EngineState

from .conftest import async_setup_ford_ev
from .test_costs_trips import AC, _store
from .test_engine import advance, capture, engine_of


async def reading(fcq, value):
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": value, **AC})


async def price(hass, entity_id, value):
    hass.states.async_set(entity_id, value)
    await hass.async_block_till_done()


# ---------------------------------------------------------------------- known parts are priced when charged


async def test_grid_part_keeps_its_price_while_the_solar_price_is_unknown(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "8300", {"unit_of_measurement": "W"})  # 8 kW over the base load
    hass.states.async_set("input_number.price", "0.20")
    entry = await async_setup_ford_ev(
        hass, fcq,
        options={"price_entity": "input_number.price", "solar_price_entity": "sensor.solar_price", "ac_loss_pct": 0,
                 "solar_power_entity": "sensor.pv"},
    )
    await reading(fcq, 0.5)
    freezer.tick(timedelta(minutes=30))
    await reading(fcq, 10.5)  # 10 kWh: 4 from solar, 6 from the grid at 0.20
    st = engine_of(entry).state
    assert st.cost == pytest.approx(1.2)
    await price(hass, "input_number.price", "0.40")  # the tariff is revised
    await price(hass, "sensor.solar_price", "0.10")
    assert st.cost == pytest.approx(1.6)
    assert st.solar_savings == pytest.approx(0.4)  # against the 0.20 paid then
    assert st.unpriced == []


async def test_solar_only_charge_without_a_grid_price_is_priced_by_the_solar_price(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "23000", {"unit_of_measurement": "W"})
    entry = await async_setup_ford_ev(
        hass, fcq,
        options={"solar_price_entity": "sensor.solar_price", "ac_loss_pct": 0, "solar_power_entity": "sensor.pv"},
    )
    await reading(fcq, 0.5)
    freezer.tick(timedelta(minutes=30))
    await reading(fcq, 10.5)  # 10 kWh, all solar
    st = engine_of(entry).state
    assert st.cost == 0
    await price(hass, "sensor.solar_price", "0.20")
    assert st.cost == pytest.approx(2.0)
    assert st.unpriced == []
    assert st.solar_savings == 0  # nothing to compare with


# ---------------------------------------------------------------------- the session a late price belongs to


async def test_late_price_of_earlier_charging_stays_out_of_the_open_session(hass, fcq, freezer):
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_fixed": 1.0, "public_price_entity": "input_number.public", "ac_loss_pct": 0}
    )
    got = capture(hass, entry.entry_id)
    await fcq.set("tracker", "not_home")
    await reading(fcq, 0.5)
    await reading(fcq, 3.5)  # 3 kWh away from home, the public price has no value
    await fcq.set("tracker", "home")
    await advance(hass, freezer, 3600)
    await fcq.set("evccstatus", "C")
    await price(hass, "input_number.public", "1.0")  # the earlier 3 kWh are priced now
    await reading(fcq, 0.5)
    await reading(fcq, 2.5)  # 2.5 kWh at home
    await fcq.set("soc", "54")
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert got[-1][2]["cost"] == pytest.approx(2.5)
    assert engine_of(entry).state.cost == pytest.approx(5.5)


async def test_first_step_before_the_plug_status_keeps_its_late_price_in_the_session(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await reading(fcq, 5.0)
    await advance(hass, freezer, 600)
    await reading(fcq, 0.5)  # the run starts just before the plug status; the tariff has no value
    await fcq.set("evccstatus", "C")
    await price(hass, "input_number.price", "1.0")
    await reading(fcq, 2.5)
    await fcq.set("soc", "54")
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert got[-1][2]["kwh"] == pytest.approx(2.5)
    assert got[-1][2]["cost"] == pytest.approx(2.5)


async def test_last_session_gets_its_cost_when_its_price_arrives(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await reading(fcq, 5.0)
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await reading(fcq, 0.5)
    await reading(fcq, 4.5)
    await fcq.set("soc", "57")
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert got[-1][2]["unpriced_kwh"] == pytest.approx(4.5)
    await price(hass, "input_number.price", "0.5")
    last = engine_of(entry).state.last_session
    assert last["cost"] == pytest.approx(2.25)
    assert last["unpriced_kwh"] == 0


def test_waiting_amounts_stored_by_0_6_5_are_kept():
    st = EngineState.from_dict({"unpriced": {"home_billed": 10.0, "home_solar": 2.0, "public_billed": 3.0}})
    home = next(e for e in st.unpriced if e["kind"] == "home")
    public = next(e for e in st.unpriced if e["kind"] == "public")
    assert (home["grid_kwh"], home["solar_kwh"]) == (8.0, 2.0)
    assert public["public_kwh"] == 3.0


# ---------------------------------------------------------------------- parked energy


async def test_first_valuation_prices_the_parked_energy_too(hass, fcq, hass_storage):
    st = EngineState.new()
    st.soc.last_soc = 50.0
    st.soc.energy_used = 5.0
    st.parked_energy = 5.0
    st.battery_value = None
    _store(hass_storage, "parked_seed", st.to_dict())
    entry = await async_setup_ford_ev(hass, fcq, entry_id="parked_seed", options={"price_fixed": 0.30, "ac_loss_pct": 0})
    st = engine_of(entry).state
    assert st.driving_cost == pytest.approx(1.5)
    assert st.parked_cost == pytest.approx(1.5)


async def test_parked_energy_leaves_the_model_battery(hass, fcq):
    entry = await async_setup_ford_ev(hass, fcq)
    st = engine_of(entry).state
    assert st.model.model_energy == pytest.approx(30.0)
    await fcq.set("soc", "40")  # 6 kWh used while parked
    assert st.model.model_energy == pytest.approx(24.0)


def test_first_cycle_deficit_counts_the_parked_energy_taken_out():
    # Began at 30 of 60 kWh: 6 kWh used parked, 10 charged, nothing driven.
    st = RangeModelState(model_energy=34.0, cycle_charged=10.0, cycle_parked=6.0)
    assert first_cycle_deficit(st, 60.0) == pytest.approx(30.0)


# ---------------------------------------------------------------------- solar after the session ended


async def test_estimate_gets_no_solar_produced_after_the_session_ended(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "300", {"unit_of_measurement": "W"})  # just the base load: no surplus
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "solar_power_entity": "sensor.pv"})
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 3600)
    await fcq.set("soc", "60")  # 6 kWh, no counter
    await fcq.set("evccstatus", "B")
    hass.states.async_set("sensor.pv", "6300", {"unit_of_measurement": "W"})  # 6 kW from the end on
    await hass.async_block_till_done()
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.charger_energy == pytest.approx(6.0)
    assert engine_of(entry).state.charger_energy_solar == 0
