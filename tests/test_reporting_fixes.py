"""Tests for cost and trip reporting: battery seed, driving-only cost, solar share, short drives,
consumption of trips without a temperature, the seven-day count and the model error."""

from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.accounting import seed_price
from custom_components.ford_ev.periods import period_start, period_value
from custom_components.ford_ev.range_model import RangeModelState, TripInput, account_trip, drive_kwh
from custom_components.ford_ev.state import EngineState
from custom_components.ford_ev.trips import trip_statistics

from .conftest import async_setup_ford_ev
from .test_costs_trips import AC, _store, drive, state
from .test_engine import engine_of

# ---------------------------------------------------------------------- battery seed


def test_seed_price_uses_a_free_or_negative_charging_history():
    assert seed_price(0.0, 10.0, [0.0, 0.30], 0.30) == 0.0
    assert seed_price(-2.0, 10.0, [-0.5, 0.30], 0.30) == pytest.approx(-0.2)


# ---------------------------------------------------------------------- driving-only cost


async def test_driving_only_cost_can_be_negative(hass, fcq, freezer):
    hass.states.async_set("input_number.price", "-0.2")
    await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    await drive(hass, freezer, fcq, 60, "1100", soc="25")  # 100 km on half the battery, worth -3
    attrs = state(hass, "cost_per_100km_week").attributes
    assert float(state(hass, "cost_per_100km_week").state) == pytest.approx(-3.0)
    assert attrs["driving_only"] == pytest.approx(-3.0)


# ---------------------------------------------------------------------- solar share


async def test_solar_share_keeps_the_losses_of_when_it_was_charged(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "23000", {"unit_of_measurement": "W"})
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0, "solar_power_entity": "sensor.pv"}
    )
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})
    freezer.tick(timedelta(minutes=30))
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 10.5, **AC})  # 10 kWh, all solar
    assert state(hass, "cost_per_100km_week").attributes["solar_share_pct"] == 100.0
    hass.config_entries.async_update_entry(entry, options={**entry.options, "ac_loss_pct": 10})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, "cost_per_100km_week").attributes["solar_share_pct"] == 100.0
    assert engine_of(entry).state.billed_energy_home == pytest.approx(10.0)


async def test_home_dc_charge_is_billed_with_the_dc_losses(hass, fcq):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "dc_loss_pct": 5})
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, "chargingType": "DC_FAST"})
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 10.5, "chargingType": "DC_FAST"})
    assert engine_of(entry).state.billed_energy_home == pytest.approx(10.5)


def test_old_state_has_no_billed_energy_until_it_is_derived():
    assert EngineState.from_dict({"charger_energy_home": 10.0}).billed_energy_home is None
    assert EngineState.from_dict({}).billed_energy_home == 0.0


async def test_upgrade_derives_the_billed_energy_with_todays_losses(hass, fcq, hass_storage):
    week_start = period_start("week", dt_util.now()).isoformat()
    _store(
        hass_storage,
        "billed_upgrade",
        {
            "charger_energy_home": 10.0,
            "charger_energy_solar": 2.2,
            "periods": {
                "snapshots": {"week": {"start": week_start, "values": {"charger_energy_home": 4.0, "charger_energy_solar": 0.0}}},
                "previous": {"week": {"charger_energy_home": 3.0}},
            },
        },
    )
    entry = await async_setup_ford_ev(hass, fcq, entry_id="billed_upgrade", options={"price_fixed": 1.0})
    engine = engine_of(entry)
    st = engine.state
    assert st.billed_energy_home == pytest.approx(11.0)
    assert period_value(st.periods, "week", "billed_energy_home", engine.totals()) == pytest.approx(6.6)
    assert st.periods.previous["week"]["billed_energy_home"] == pytest.approx(3.3)
    assert state(hass, "cost_per_100km_week").attributes["solar_share_pct"] == pytest.approx(33.3)


# ---------------------------------------------------------------------- short drives


def test_short_drive_is_accounted_in_the_model_without_carrying_its_distance():
    st = RangeModelState(odo_accounted=1000.0, model_energy=30.0)
    trip = TripInput(odometer_km=1000.4, start_ts=0.0, end_ts=60.0, start_temp_c=10.0, end_temp_c=10.0,
                     setpoint_c=21.0, climate_on=True)
    out = account_trip(st, trip, 60.0)
    assert out.odo_accounted == pytest.approx(1000.4)
    assert out.cycle_km == pytest.approx(0.4)
    assert out.cycle_x_drive == pytest.approx(drive_kwh(0.4, 10.0))
    assert out.cycle_x_hvac == 0
    assert out.model_energy == pytest.approx(30.0 - drive_kwh(0.4, 10.0))


async def test_trip_after_a_short_drive_has_only_its_own_distance(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 5, "1000.4", soc="49")  # 0.4 km: not a trip, its energy is idle
    await drive(hass, freezer, fcq, 20, "1010.4", soc="46")
    st = engine_of(entry).state
    assert st.last_trip["km"] == pytest.approx(10.0)
    assert st.last_trip["kwh"] == pytest.approx(1.8)
    assert st.trips[-1]["km"] == pytest.approx(10.0)
    assert engine_of(entry).trip_log.records[-1]["km"] == pytest.approx(10.0)
    assert st.idle_energy == pytest.approx(0.6)
    assert st.model.cycle_km == pytest.approx(10.4)


# ---------------------------------------------------------------------- consumption of every trip


async def test_measured_consumption_includes_trips_without_a_temperature(hass, fcq, freezer):
    await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 30, "1020", soc="44")  # 20 km, 3.6 kWh
    hass.states.async_set("sensor.outside", "unavailable")
    await drive(hass, freezer, fcq, 30, "1040", soc="32")  # 20 km, 7.2 kWh, no temperature
    assert float(state(hass, "consumption_by_temperature").state) == pytest.approx(27.0)


# ---------------------------------------------------------------------- seven days of trips


async def test_seven_day_count_is_not_limited_to_the_short_list(hass, fcq, freezer):
    await async_setup_ford_ev(hass, fcq)
    for n in range(55):
        await drive(hass, freezer, fcq, 10, str(1001 + n))
    sensor = state(hass, "trips")
    assert sensor.state == "55"
    assert sensor.attributes["km_7d"] == 55.0
    assert sensor.attributes["trips"] == 50


# ---------------------------------------------------------------------- model error


def test_model_error_counts_a_trip_that_used_no_measured_energy():
    now = 10 * 86400.0
    trips = [
        {"end_ts": now - 60, "km": 20.0, "kwh": 0.0, "pred": 2.0},
        {"end_ts": now - 30, "km": 20.0, "kwh": 4.0, "pred": 4.0},
    ]
    stats = trip_statistics(trips)
    assert (stats["model_error_pct"], stats["model_error_trips"]) == (50.0, 2)
