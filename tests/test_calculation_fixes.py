"""Tests for calculation errors: session baselines, missed counter restarts, the calibration report,
solar savings, period rollover after downtime and negative prices."""

from datetime import datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.accounting import consume_value
from custom_components.ford_ev.const import DOMAIN
from custom_components.ford_ev.periods import PeriodState, period_start, period_value, roll_periods
from custom_components.ford_ev.range_model import RangeModelState, calibrate
from custom_components.ford_ev.state import EngineState

from .conftest import async_setup_ford_ev
from .test_costs_trips import _store, state
from .test_engine import advance, capture, engine_of

AC = {"chargingType": "AC_BASIC"}


async def reading(fcq, value):
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": value, **AC})


# ---------------------------------------------------------------------- past charge during a session


async def test_past_charge_entered_during_a_session_stays_out_of_it(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.2, "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await fcq.set("evccstatus", "C")
    await reading(fcq, 0.5)
    await advance(hass, freezer, 3600)
    await reading(fcq, 5.5)  # 5 kWh, 1.00 at 0.2
    when = (dt_util.now() - timedelta(days=1)).replace(tzinfo=None).isoformat()
    await hass.services.async_call(DOMAIN, "add_charge", {"date": when, "energy_kwh": 20, "location": "home"}, blocking=True)
    await fcq.set("soc", "58")
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    data = got[-1][2]
    assert data["kwh"] == pytest.approx(5.0)
    assert data["cost"] == pytest.approx(1.0)
    assert data["avg_kw"] == pytest.approx(5.0, abs=0.2)
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(25.0)
    assert st.cost == pytest.approx(5.0)


# ---------------------------------------------------------------------- charger counter restart not seen


async def test_restart_missed_at_the_start_of_a_session_is_reconciled(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await reading(fcq, 5.0)  # left by the previous session
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await reading(fcq, 5.0)  # still the old value when the new session starts
    await reading(fcq, 9.0)  # the new run started from zero, the reading below 5 was never seen
    await fcq.set("soc", "65")  # 9 kWh by state of charge
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(9.0)
    assert st.cost == pytest.approx(9.0)
    data = got[-1][2]
    assert data["kwh"] == pytest.approx(9.0)
    assert data["estimated_kwh"] == pytest.approx(5.0)


async def test_counter_that_went_on_from_the_previous_value_and_matches_is_not_changed(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await reading(fcq, 5.0)
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    for value in (5.0, 6.0, 9.0):
        await reading(fcq, value)
    await fcq.set("soc", "57")  # 4.2 kWh by state of charge, 4 counted: rounding
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.charger_energy == pytest.approx(4.0)


async def test_restart_seen_at_the_start_of_a_session_is_exact(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await reading(fcq, 5.0)
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    for value in (5.0, 0.5, 4.5):
        await reading(fcq, value)
    await fcq.set("soc", "65")  # a jump of the state of charge, not an undercount
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.charger_energy == pytest.approx(4.5)


async def test_missed_start_reported_before_the_plug_status_is_reconciled(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await reading(fcq, 5.0)  # left by the previous session
    # The car reports the counter before the plug status in the same update.
    await reading(fcq, 9.0)
    await fcq.set("evccstatus", "C")
    await reading(fcq, 12.0)
    await fcq.set("soc", "70")  # 12 kWh by state of charge
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(12.0)
    assert st.cost == pytest.approx(12.0)
    data = got[-1][2]
    assert data["kwh"] == pytest.approx(12.0)
    assert data["estimated_kwh"] == pytest.approx(5.0)


async def test_first_step_reported_before_the_plug_status_belongs_to_the_session(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await reading(fcq, 5.0)
    await reading(fcq, 1.0)  # the new run, from zero, before the plug status
    await fcq.set("evccstatus", "C")
    await reading(fcq, 3.0)
    await fcq.set("soc", "55")  # 3 kWh by state of charge
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(3.0)
    data = got[-1][2]
    assert data["kwh"] == pytest.approx(3.0)
    assert data["cost"] == pytest.approx(3.0)
    assert data["estimated_kwh"] == 0


async def test_counter_step_well_before_the_plug_status_is_not_the_sessions(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    got = capture(hass, entry.entry_id)
    await reading(fcq, 5.0)
    await reading(fcq, 1.0)
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await reading(fcq, 3.0)
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.charger_energy == pytest.approx(3.0)
    assert got[-1][2]["kwh"] == pytest.approx(2.0)


async def test_value_left_below_the_rounding_is_not_reconciled(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await reading(fcq, 0.5)  # at most 0.5 kWh can be missing: less than the rounding of the state of charge
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    for value in (0.5, 1.5, 4.5):
        await reading(fcq, value)
    await fcq.set("soc", "65")
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.charger_energy == pytest.approx(4.0)


async def test_missed_start_adds_at_most_the_value_left(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    got = capture(hass, entry.entry_id)
    await reading(fcq, 2.0)
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await reading(fcq, 6.0)  # 4 counted; a missed start hid 2 kWh
    await fcq.set("soc", "65")  # 9 kWh by state of charge: the rest is a jump
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.charger_energy == pytest.approx(6.0)
    assert got[-1][2]["estimated_kwh"] == pytest.approx(2.0)


# ---------------------------------------------------------------------- calibration report


def test_charger_start_soc_of_a_calibration_below_full():
    st = RangeModelState(cycle_x_drive=10, cycle_x_hvac=0, cycle_charged=12, cycle_km=60, model_energy=36, cycle_deficit=0)
    # 60 kWh battery, 12 kWh charged, finished at 80 %: the charge began at 60 %.
    _, r = calibrate(st, 60, 1_000_000, 12, 60, None, estimate_capacity=False, end_deficit=12)
    assert r.soc_start_charger == pytest.approx(60.0)


# ---------------------------------------------------------------------- solar savings


async def test_solar_savings_keep_the_price_of_when_the_energy_was_charged(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "2300", {"unit_of_measurement": "W"})
    hass.states.async_set("input_number.price", "1.0")
    entry = await async_setup_ford_ev(
        hass, fcq,
        options={"price_entity": "input_number.price", "ac_loss_pct": 0,
                 "solar_power_entity": "sensor.pv", "solar_price_fixed": 0.4},
    )
    await reading(fcq, 0.5)
    freezer.tick(timedelta(minutes=30))
    await reading(fcq, 2.5)  # 2 kWh, 1 kWh of it solar, saving 0.6
    assert float(state(hass, "solar_savings").state) == pytest.approx(0.6)
    hass.states.async_set("input_number.price", "2.0")
    await hass.async_block_till_done()
    assert float(state(hass, "solar_savings").state) == pytest.approx(0.6)
    freezer.tick(timedelta(minutes=30))
    await reading(fcq, 4.5)  # 1 kWh solar more, saving 1.6
    assert float(state(hass, "solar_savings").state) == pytest.approx(2.2)
    assert state(hass, "solar_savings").attributes["week"] == pytest.approx(2.2)
    assert engine_of(entry).state.solar_savings == pytest.approx(2.2)


async def test_past_charge_adds_its_solar_savings(hass, fcq):
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_fixed": 1.5, "solar_price_fixed": 1.0, "solar_power_entity": "sensor.pv"}
    )
    when = (dt_util.now() - timedelta(hours=3)).replace(tzinfo=None).isoformat()
    await hass.services.async_call(
        DOMAIN, "add_charge", {"date": when, "energy_kwh": 10, "location": "home", "solar_share": 0.2}, blocking=True
    )
    # 2.2 kWh of solar at the meter, 0.5 saved on each.
    assert engine_of(entry).state.solar_savings == pytest.approx(1.1)


def test_old_state_has_no_solar_savings_until_they_are_valued():
    assert EngineState.from_dict({"charger_energy_solar": 10.0}).solar_savings is None
    assert EngineState.from_dict({}).solar_savings == 0.0
    assert EngineState.from_dict({"solar_savings": 3.0}).solar_savings == 3.0


async def test_upgrade_values_the_solar_energy_charged_so_far(hass, fcq, hass_storage):
    totals = {"charger_energy_solar": 4.0, "energy_used": 0.0}
    week_start = period_start("week", dt_util.now()).isoformat()
    _store(
        hass_storage,
        "solar_upgrade",
        {
            "charger_energy_solar": 10.0,
            "periods": {
                "snapshots": {
                    "week": {"start": week_start, "values": dict(totals)},
                    "total": {"start": "2000-01-03", "values": {**totals, "charger_energy_solar": 0.0}},
                },
                "previous": {"week": {"charger_energy_solar": 1.0}},
            },
        },
    )
    entry = await async_setup_ford_ev(
        hass, fcq, entry_id="solar_upgrade",
        options={"price_fixed": 1.0, "solar_price_fixed": 0.4, "solar_power_entity": "sensor.pv"},
    )
    engine = engine_of(entry)
    st = engine.state
    assert st.solar_savings == pytest.approx(6.0)
    assert period_value(st.periods, "total", "solar_savings", engine.totals()) == pytest.approx(6.0)
    assert period_value(st.periods, "week", "solar_savings", engine.totals()) == pytest.approx(3.6)
    assert st.periods.previous["week"]["solar_savings"] == pytest.approx(0.6)


async def test_upgrade_waits_for_the_solar_price(hass, fcq, hass_storage):
    _store(hass_storage, "solar_wait", {"charger_energy_solar": 10.0})
    entry = await async_setup_ford_ev(
        hass, fcq, entry_id="solar_wait",
        options={"price_fixed": 1.0, "solar_price_entity": "sensor.solar_price", "solar_power_entity": "sensor.pv"},
    )
    st = engine_of(entry).state
    assert st.solar_savings is None
    assert state(hass, "solar_savings").state == "unknown"
    hass.states.async_set("sensor.solar_price", "0.4")
    await hass.async_block_till_done()
    assert st.solar_savings == pytest.approx(6.0)
    assert float(state(hass, "solar_savings").state) == pytest.approx(6.0)


# ---------------------------------------------------------------------- period rollover after downtime


T0 = {"odometer": 1000.0, "energy_used": 10.0}


def test_rollover_after_a_missed_day_leaves_the_skipped_day_empty():
    st = roll_periods(PeriodState({}, {}), datetime(2026, 11, 16, 9), T0)  # Monday
    t1 = {"odometer": 1030.0, "energy_used": 14.0}  # driven on Monday
    st = roll_periods(st, datetime(2026, 11, 16, 20), t1)
    st = roll_periods(st, datetime(2026, 11, 19, 9), t1)  # back on Thursday
    assert st.previous["day"] == {"odometer": 0.0, "energy_used": 0.0}
    assert period_value(st, "day", "odometer", t1) == 0
    assert "week" not in st.previous


def test_rollover_after_missed_weeks_and_months():
    st = roll_periods(PeriodState({}, {}), datetime(2026, 9, 10, 9), T0)
    t1 = {"odometer": 1100.0, "energy_used": 20.0}
    st = roll_periods(st, datetime(2026, 11, 19, 9), t1)
    assert st.previous["week"] == {"odometer": 0.0, "energy_used": 0.0}
    assert st.previous["month"] == {"odometer": 0.0, "energy_used": 0.0}
    assert "year" not in st.previous


def test_rollover_across_one_boundary_after_downtime_keeps_the_totals():
    st = roll_periods(PeriodState({}, {}), datetime(2026, 11, 16, 9), T0)
    st = roll_periods(st, datetime(2026, 11, 16, 23), {"odometer": 1030.0, "energy_used": 14.0})
    st = roll_periods(st, datetime(2026, 11, 17, 9), {"odometer": 1030.0, "energy_used": 14.0})
    assert st.previous["day"] == {"odometer": 30.0, "energy_used": 4.0}


# ---------------------------------------------------------------------- negative prices


def test_battery_charged_at_a_negative_price_passes_its_credit_on():
    cost, left = consume_value(-2.0, 10.0, 5.0)
    assert cost == pytest.approx(-1.0)
    assert left == pytest.approx(-1.0)


async def test_negative_price_credit_reaches_the_cost_of_driving(hass, fcq):
    hass.states.async_set("input_number.price", "-0.2")
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    st = engine_of(entry).state
    assert st.battery_value == pytest.approx(30 * -0.2)  # 50 % of 60 kWh, valued at the home price
    await fcq.set("ignitionstatus", "ON")
    await fcq.set("soc", "25")  # half of the energy in the battery
    assert st.driving_cost == pytest.approx(-3.0)
    assert st.battery_value == pytest.approx(-3.0)
