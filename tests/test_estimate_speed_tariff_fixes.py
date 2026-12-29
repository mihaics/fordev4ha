"""Tests for the solar of an estimated charge at the car's power, the average speed after a late odometer,
the first valuation per battery kWh, a tariff that changes within a counter step, and the span of a
weekly summary."""

from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.ford_ev.state import EngineState

from .conftest import async_setup_ford_ev
from .test_alerts import OPTS, PHONE, at_local, titles
from .test_costs_trips import AC, _store
from .test_engine import advance, engine_of


async def pv(hass, watts):
    hass.states.async_set("sensor.pv", str(watts), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()


# ---------------------------------------------------------------------- estimated charge: solar at the car's power


async def test_an_estimated_charge_takes_solar_only_up_to_the_cars_power(hass, fcq, freezer):
    await pv(hass, 6300)  # 6 kW above the 300 W base load
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_fixed": 0.30, "solar_power_entity": "sensor.pv", "ac_loss_pct": 0}
    )
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 3600)
    await pv(hass, 300)  # no surplus in the second hour
    await advance(hass, freezer, 3600)
    await fcq.set("soc", "60")  # 6 kWh over two hours, no counter: 3 kW
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(6.0)
    # 3 kW for the first hour from the 6 kW surplus, the second hour from the grid.
    assert st.charger_energy_solar == pytest.approx(3.0)
    assert st.cost == pytest.approx(0.90)


# ---------------------------------------------------------------------- average speed after a late odometer


async def test_distance_reported_late_corrects_the_learned_speed(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    st = engine_of(entry).state
    assert st.model.avg_speed == pytest.approx(45.0)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 30 * 60)
    await fcq.set("odometer", "1005")  # 5 km at the close
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    assert st.model.avg_speed == pytest.approx(38.439, abs=1e-3)  # 5 km at 10 km/h, from 45
    await fcq.set("odometer", "1030")  # the rest of the 30 km, reported after the close
    # As if all 30 km in 30 min had been there at the close.
    assert st.model.avg_speed == pytest.approx(48.118, abs=1e-3)
    assert st.last_trip["km"] == pytest.approx(30.0)


# ---------------------------------------------------------------------- first valuation per battery kWh


async def test_first_valuation_prices_battery_energy_over_the_charging_efficiency(hass, fcq, hass_storage):
    st = EngineState.new()
    st.soc.last_soc = 50.0
    st.battery_value = None
    st.soc.energy_used = 9.0  # battery kWh
    st.cost = st.cost_home = 6.0
    st.charger_energy = st.charger_energy_home = 20.0
    st.eff_charger_kwh, st.eff_battery_kwh, st.eff_sessions = 20.0, 18.0, 1  # 90 %
    _store(hass_storage, "seed_eff", st.to_dict())
    entry = await async_setup_ford_ev(
        hass, fcq, entry_id="seed_eff", options={"price_fixed": 0.30, "ac_loss_pct": 0}
    )
    state = engine_of(entry).state
    # 6.00 for 18 battery kWh: 0.3333 per battery kWh.
    assert state.driving_cost == pytest.approx(9.0 * 6.0 / 18.0)
    assert state.battery_value == pytest.approx(30.0 * 6.0 / 18.0)


# ---------------------------------------------------------------------- a tariff change within a counter step


async def test_a_tariff_change_within_a_counter_step_splits_its_price(hass, fcq, freezer):
    hass.states.async_set("input_number.price", "0.40")
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    await fcq.set("evccstatus", "C")
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 1.0, **AC})  # first reading: a baseline
    await advance(hass, freezer, 600)
    hass.states.async_set("input_number.price", "0.10")  # the night tariff starts halfway
    await hass.async_block_till_done()
    await advance(hass, freezer, 600)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 5.0, **AC})  # 4 kWh over 20 min
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(4.0)
    assert st.cost == pytest.approx(2 * 0.40 + 2 * 0.10)


async def test_a_step_within_one_tariff_keeps_that_tariff(hass, fcq, freezer):
    hass.states.async_set("input_number.price", "0.40")
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    await fcq.set("evccstatus", "C")
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 1.0, **AC})
    await advance(hass, freezer, 1200)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 5.0, **AC})
    hass.states.async_set("input_number.price", "0.10")  # after the step: not its price
    await hass.async_block_till_done()
    assert engine_of(entry).state.cost == pytest.approx(4 * 0.40)


# ---------------------------------------------------------------------- the span of a weekly summary


async def test_a_summary_after_a_missed_one_says_how_many_days_it_covers(hass, fcq, freezer):
    calls = async_mock_service(hass, "notify", PHONE)
    freezer.move_to(at_local(19, 59, 50, weekday=6))
    await async_setup_ford_ev(hass, fcq, options=OPTS)
    await fcq.set("odometer", "1100")
    await advance(hass, freezer, 15)
    assert titles(calls) == ["Weekly summary"]
    first = calls[0].data["message"]
    # Home Assistant was stopped at the next one: the one after covers two weeks.
    freezer.move_to(dt_util.now() + timedelta(days=14) - timedelta(seconds=25))
    await fcq.set("odometer", "1300")
    await advance(hass, freezer, 15)
    summaries = [c.data["message"] for c in calls if c.data["title"] == "Weekly summary"]
    assert len(summaries) == 2
    message = summaries[1]
    assert "(14 days)" in message, message
    assert "200 km" in message
    assert "Before: 100 km in" in message
    assert "days)" in first


def test_late_distance_that_makes_the_trip_implausibly_fast_undoes_its_speed():
    from custom_components.ford_ev.range_model import RangeModelState, TripInput, account_trip, extend_trip  # noqa: PLC0415

    st = RangeModelState(avg_speed=45.0, odo_accounted=1000.0, model_energy=50.0)
    trip = TripInput(odometer_km=1050.0, start_ts=0.0, end_ts=1800.0, start_temp_c=20.0, end_temp_c=20.0,
                     setpoint_c=21.0, climate_on=False)
    st = account_trip(st, trip, 60.0)
    assert st.avg_speed == pytest.approx(57.428, abs=1e-3)  # 50 km at 100 km/h, from 45
    st = extend_trip(st, 1090.0, 20.0, 60.0)  # 90 km in 30 min: not a speed to learn
    assert st.avg_speed == pytest.approx(45.0)
    # A model stored before 0.6.20 has no record of the last trip: the distance only.
    old = RangeModelState(avg_speed=50.0, odo_accounted=1000.0)
    assert extend_trip(old, 1010.0, 20.0, 60.0).avg_speed == 50.0


async def test_an_estimated_charge_is_priced_over_the_session(hass, fcq, freezer):
    hass.states.async_set("input_number.price", "0.40")
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 3600)
    hass.states.async_set("input_number.price", "0.10")
    await hass.async_block_till_done()
    await advance(hass, freezer, 3600)
    await fcq.set("soc", "60")  # 6 kWh over two hours, no counter
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.cost == pytest.approx(3 * 0.40 + 3 * 0.10)


async def test_price_history_stays_short_while_not_charging(hass, fcq, freezer):
    hass.states.async_set("input_number.price", "0.40")
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    for hour in range(48):
        hass.states.async_set("input_number.price", str(0.10 + hour % 5 / 10))
        await hass.async_block_till_done()
        await advance(hass, freezer, 3600)
    history = engine_of(entry).state.price_history["home"]
    assert 1 <= len(history) <= 3
