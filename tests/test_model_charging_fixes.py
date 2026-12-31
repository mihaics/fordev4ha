"""Tests for regeneration across a charge, startup after a charge, parked energy and the bounded fit
of the range model, negative solar savings, a day-one install, trips without a temperature, and the
estimated energy of a session (counter steps after it, and its solar)."""

from datetime import datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.accounting import SocAccountingState, apply_soc_change
from custom_components.ford_ev.const import DOMAIN
from custom_components.ford_ev.range_model import RangeModelState, _bounded_fit, calibrate
from custom_components.ford_ev.state import ChargingSession, EngineState

from .conftest import async_setup_ford_ev
from .test_costs_trips import AC, _store, drive, state
from .test_engine import advance, capture, engine_of


async def reading(fcq, value):
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": value, **AC})


# ---------------------------------------------------------------------- regeneration across a charge


def test_regeneration_credit_survives_a_charge():
    st = SocAccountingState(last_soc=50.0)
    st = apply_soc_change(st, 52.0, 100.0, plugged=False, home=True)  # regenerated
    st = apply_soc_change(st, 62.0, 100.0, plugged=True, home=True)  # charged
    st = apply_soc_change(st, 50.0, 100.0, plugged=False, home=True)  # driven
    assert st.energy_added == pytest.approx(10.0)
    assert st.energy_used == pytest.approx(10.0)


# ---------------------------------------------------------------------- startup after a charge


async def test_charge_finished_while_stopped_is_counted_in_its_session(hass, fcq, hass_storage):
    st = EngineState.new()
    st.soc.last_soc = 50.0
    st.charger_last_reading = 5.0
    st.charger_energy = st.charger_energy_home = 5.0
    st.cost = st.cost_home = 5.0
    st.session = ChargingSession(
        start_ts=dt_util.utcnow().timestamp() - 3 * 3600,
        start_soc=40.0,
        charger_at_start=0.0,
        added_at_start=0.0,
        cost_at_start=0.0,
        model_soc_at_start=None,
        home=True,
        counter_seen=True,
    )
    _store(hass_storage, "after_charge", st.to_dict())
    # While Home Assistant was stopped the charge went on to 12 kWh and finished.
    await reading(fcq, 12.0)
    await fcq.set("soc", "62")
    await fcq.set("evccstatus", "B")
    got = capture(hass, "after_charge")
    entry = await async_setup_ford_ev(hass, fcq, entry_id="after_charge", options={"price_fixed": 1.0, "ac_loss_pct": 0})
    data = got[-1][2]
    assert data["kwh"] == pytest.approx(12.0)
    assert data["cost"] == pytest.approx(12.0)
    assert data["battery_kwh"] == pytest.approx(7.2)  # 50 -> 62 % of 60 kWh, counted before the session closed
    assert engine_of(entry).state.charger_energy == pytest.approx(12.0)


async def test_restart_without_changes_books_nothing(hass, fcq, hass_storage):
    st = EngineState.new()
    st.soc.last_soc = 50.0
    st.charger_last_reading = 5.0
    st.charger_energy = 5.0
    _store(hass_storage, "no_change", st.to_dict())
    await reading(fcq, 5.0)
    entry = await async_setup_ford_ev(hass, fcq, entry_id="no_change")
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(5.0)
    assert (st.soc.energy_added, st.soc.energy_used) == (0.0, 0.0)


# ---------------------------------------------------------------------- range model


def test_parked_energy_is_not_fitted_as_driving():
    st = RangeModelState(cycle_x_drive=20, cycle_x_hvac=0, cycle_charged=30, cycle_km=125, cycle_parked=10,
                         cycle_deficit=0, model_energy=30)
    st2, r = calibrate(st, 60, 1_000_000, 30, 50, None)
    assert r.used_kwh == pytest.approx(20.0)
    assert r.parked_kwh == pytest.approx(10.0)
    assert r.error_pct == pytest.approx(0.0)
    assert r.a == pytest.approx(1.0)
    assert st2.cycle_parked == 0


async def test_parked_energy_is_counted_in_the_cycle(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await fcq.set("soc", "48")  # parked, ignition off
    await drive(hass, freezer, fcq, 5, "1000.3", soc="47")  # a short drive: idle energy
    st = engine_of(entry).state
    assert st.parked_energy == pytest.approx(1.8)
    assert st.model.cycle_parked == pytest.approx(1.8)


def test_fit_is_the_best_one_within_the_bounds():
    assert _bounded_fit(1700, 400, 200, 4100, 1100) == pytest.approx((2.0, 1.5))


def test_large_error_still_calibrates_with_less_influence():
    st = RangeModelState(cycle_x_drive=40, cycle_x_hvac=10, cycle_charged=100, cycle_km=250, cycle_deficit=0, model_energy=0)
    fitted, r = calibrate(st, 100, 1_000_000, None, None, None)
    assert r.valid
    assert r.fit_weight == pytest.approx(0.3)
    assert r.error_pct == -50 and fitted.model_energy == 100
    assert (fitted.s11, fitted.s12, fitted.s22, fitted.s1y, fitted.s2y) == pytest.approx((480, 120, 30, 1200, 300))
    assert 1 < 40 * r.a / 50 + 10 * r.b / 50 < 1.9


# ---------------------------------------------------------------------- negative solar savings


async def test_solar_savings_can_be_a_loss(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "23000", {"unit_of_measurement": "W"})
    entry = await async_setup_ford_ev(
        hass, fcq,
        options={"price_fixed": 0.10, "solar_price_fixed": 0.20, "ac_loss_pct": 0, "solar_power_entity": "sensor.pv"},
    )
    await reading(fcq, 0.5)
    freezer.tick(timedelta(minutes=30))
    await reading(fcq, 10.5)  # 10 kWh, all solar, worth 0.20 a kWh against a grid price of 0.10
    assert engine_of(entry).state.solar_savings == pytest.approx(-1.0)


# ---------------------------------------------------------------------- day-one install


async def test_install_on_the_first_day_of_a_month_has_a_daily_distance(hass, fcq, freezer):
    tz = dt_util.get_default_time_zone()
    freezer.move_to(datetime(2026, 11, 1, 0, 5, tzinfo=tz))
    await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0})
    await drive(hass, freezer, fcq, 60, "1100", soc="40")
    freezer.move_to(datetime(2026, 11, 6, 0, 5, tzinfo=tz))
    await fcq.set("lastrefresh", dt_util.utcnow().isoformat())  # an update refreshes the sensors
    assert state(hass, "days_of_range").attributes["daily_km"] == pytest.approx(20.0, abs=0.1)
    assert state(hass, "cost_month_projection").state not in ("unknown", "unavailable")


def test_lifetime_seeded_from_the_month_has_an_unknown_start():
    st = EngineState.from_dict(
        {"periods": {"snapshots": {"month": {"start": "2026-11-01", "values": {}},
                                   "total": {"start": "2026-11-01", "values": {}}}}}
    )
    assert st.periods.snapshots["total"].start_known is False
    assert EngineState.from_dict(st.to_dict()).periods.snapshots["total"].start_known is False
    fresh = EngineState.from_dict(
        {"periods": {"snapshots": {"month": {"start": "2026-11-01", "values": {}},
                                   "total": {"start": "2026-11-01", "values": {}, "start_known": True}}}}
    )
    assert fresh.periods.snapshots["total"].start_known is True


# ---------------------------------------------------------------------- trips without a temperature


async def test_trips_without_a_temperature_stay_in_the_consumption(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 30, "1020", soc="44")  # 20 km, 3.6 kWh
    hass.states.async_set("sensor.outside", "unavailable")
    await drive(hass, freezer, fcq, 30, "1040", soc="33")  # 20 km, 6.6 kWh, no temperature
    await advance(hass, freezer, 600)
    await fcq.set("soc", "32")  # reported late: 0.6 kWh more for the trip without a temperature
    engine = engine_of(entry)
    assert engine.state.trips_no_temp == {"km": pytest.approx(20.0), "kwh": pytest.approx(7.2), "cost": 0.0}
    engine.trip_log.records.clear()  # the log keeps only the newest trips
    await fcq.set("lastrefresh", dt_util.utcnow().isoformat())  # an update refreshes the sensors
    assert float(state(hass, "consumption_by_temperature").state) == pytest.approx(27.0)


async def test_upgrade_takes_the_trips_without_a_temperature_from_the_log(hass, fcq, hass_storage):
    _store(hass_storage, "no_temp", {"temp_bins": {"15": {"km": 20.0, "kwh": 3.6, "cost": 0.0}}})
    key = f"{DOMAIN}.no_temp.trip_log"
    record = {"id": 1, "start": None, "end": dt_util.utcnow().timestamp() - 3600, "km": 20.0, "kwh": 7.2, "cost": None,
              "temp": None, "via": []}
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": {"trips": [record]}}
    entry = await async_setup_ford_ev(hass, fcq, entry_id="no_temp")
    assert engine_of(entry).state.trips_no_temp["km"] == pytest.approx(20.0)
    assert float(state(hass, "consumption_by_temperature").state) == pytest.approx(27.0)


# ---------------------------------------------------------------------- estimated session energy


async def test_counter_after_the_full_charge_estimate_is_not_counted_twice(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 0})
    got = capture(hass, entry.entry_id)
    await reading(fcq, 0.5)  # left by the previous session
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await fcq.set("soc", "100")  # 30 kWh, the counter has not moved yet
    await advance(hass, freezer, 301)  # full: the estimate is booked
    st = engine_of(entry).state
    assert st.charger_energy == pytest.approx(30.0)
    await reading(fcq, 10.0)  # the counter catches up
    assert st.charger_energy == pytest.approx(30.0)
    assert st.cost == pytest.approx(30.0)
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert got[-1][2]["kwh"] == pytest.approx(30.0)
    assert got[-1][2]["estimated_kwh"] == pytest.approx(30.0)
    assert st.session_log[-1]["estimated_kwh"] == 30
    assert st.session_log[-1]["measured_kwh"] == 0
    assert st.sessions_estimated_kwh == 30


async def test_estimate_of_a_session_without_a_counter_gets_its_solar(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "2300", {"unit_of_measurement": "W"})  # 2 kW over the base load
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 1.0, "solar_power_entity": "sensor.pv"})
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 3 * 3600)
    await fcq.set("soc", "60")  # 6 kWh by state of charge, no counter
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    # 3 h of 2 kW: the whole session's surplus, not only two hours of it, and none after its end.
    assert engine_of(entry).state.charger_energy_solar == pytest.approx(6.0, abs=0.01)


async def test_estimate_after_a_restart_gets_the_solar_its_steps_left(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "2300", {"unit_of_measurement": "W"})
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_fixed": 1.0, "ac_loss_pct": 10, "solar_power_entity": "sensor.pv"}
    )
    await reading(fcq, 5.0)
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await reading(fcq, 0.5)  # the run starts
    await advance(hass, freezer, 7200)
    await reading(fcq, 1.5)  # 1 kWh, 1.1 billed: 2.9 of the 4 kWh surplus left over
    await reading(fcq, 0.5)  # the run restarted
    await fcq.set("soc", "65")  # 9 kWh by state of charge: 7 kWh estimated
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    assert engine_of(entry).state.charger_energy_solar == pytest.approx(1.1 + 2.9, abs=0.01)
