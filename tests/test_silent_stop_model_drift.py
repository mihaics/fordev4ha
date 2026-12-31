"""A stop without a signal while a trip is open, the speed learned by distance, and the model battery
kept near the car's.

12-29: the car stood 3.8 hours in an underground car park. The ignition off never reached Home
Assistant: the refresh time stood still, then the first update came with the ignition on and the
odometer unchanged. One trip of 232 km and 461 minutes was logged, with cabin heating counted for all
of it, and the model battery ended below empty while the car showed 32 %.
The test battery holds 60 kWh: one percent is 0.6 kWh.
"""

from dataclasses import replace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.range_model import (
    RangeModelState,
    TripInput,
    account_trip,
    calibrate,
    climate_kw,
    follow_car_soc,
    model_soc,
)

from .conftest import async_setup_ford_ev
from .test_costs_trips import drive, state
from .test_engine import advance, capture, engine_of
from .test_first_report_late_energy import car_update

HOUR = 3600
SETTLED = 6  # seconds: the update is complete


async def first_leg(hass, freezer, fcq):
    """An hour of driving, 60 km and 6 kWh, up to the car's last update before the silence."""
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, HOUR)
    await car_update(fcq, soc="40", odometer="1060")


async def second_leg(hass, freezer, fcq, soc="30", odometer="1120"):
    """Another hour, then the ignition off."""
    await advance(hass, freezer, HOUR)
    await car_update(fcq, soc=soc, odometer=odometer)
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)


# ---------------------------------------------------------------------- a stop without a signal


async def test_a_long_silence_without_distance_splits_the_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    got = capture(hass, entry.entry_id)
    await first_leg(hass, freezer, fcq)
    parked = dt_util.utcnow()
    await advance(hass, freezer, 4 * HOUR)
    back = dt_util.utcnow()
    await car_update(fcq, soc="39", odometer="1060")  # still "ignition on"
    await advance(hass, freezer, SETTLED)
    first = engine_of(entry).trip_log.records[-1]
    assert (first["km"], first["min"], first["speed"]) == (60.0, 60, 60)
    assert first["kwh"] == pytest.approx(6.6)  # with what the first update after the stop reports
    assert first["end"] == pytest.approx(parked.timestamp())
    assert first["stop_gap_s"] == 4 * HOUR
    assert engine_of(entry).state.model.trip_start_ts == pytest.approx(back.timestamp())
    await second_leg(hass, freezer, fcq)
    second = engine_of(entry).trip_log.records[-1]
    assert (second["km"], second["min"], second["speed"]) == (60.0, 60, 60)
    assert second["kwh"] == pytest.approx(5.4)
    assert (second["odo_start"], second["soc_start"]) == (1060.0, 39.0)
    assert len([g for g in got if g[1] == "trip_finished"]) == 2


async def test_no_heating_is_counted_for_the_stop(hass, fcq, freezer):
    hass.states.async_set("sensor.outside", "5", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry = await async_setup_ford_ev(hass, fcq)
    await first_leg(hass, freezer, fcq)
    await advance(hass, freezer, 4 * HOUR)
    await car_update(fcq, soc="39")
    await advance(hass, freezer, SETTLED)
    await second_leg(hass, freezer, fcq)
    st = engine_of(entry).state
    two_hours = 2 * climate_kw(5, st.settings.climate_setpoint, True)
    assert st.model.cycle_x_hvac == pytest.approx(two_hours, rel=0.01)
    assert st.model.cycle_km == pytest.approx(120)


async def test_a_drive_without_a_signal_stays_one_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await first_leg(hass, freezer, fcq)
    await advance(hass, freezer, 1800)
    await car_update(fcq, soc="33", odometer="1100")  # 40 km in the half hour
    await advance(hass, freezer, SETTLED)
    assert engine_of(entry).trip_log.records == []
    await second_leg(hass, freezer, fcq, odometer="1160", soc="23")
    assert [(r["km"], r["min"]) for r in engine_of(entry).trip_log.records] == [(160.0, 150)]
    record = engine_of(entry).trip_log.records[-1]
    assert record["gap_s"] >= 1800 and record["drive_s"] is None


@pytest.mark.parametrize("offline", [True, False])
async def test_gap_survives_reload_before_or_after_refresh(hass, fcq, freezer, offline):
    entry = await async_setup_ford_ev(hass, fcq)
    await first_leg(hass, freezer, fcq)
    await advance(hass, freezer, 4 * HOUR)
    if offline:
        assert await hass.config_entries.async_unload(entry.entry_id)
    await car_update(fcq, soc="39", odometer="1060")
    if not offline:
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await advance(hass, freezer, SETTLED)
    [leg] = engine_of(entry).trip_log.records
    assert leg["stop_gap_s"] == 4 * HOUR and leg["km"] == 60
    assert engine_of(entry).state.pending_gap is None


async def test_a_short_silence_stays_in_the_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await first_leg(hass, freezer, fcq)
    await advance(hass, freezer, 15 * 60)
    await car_update(fcq, soc="40", odometer="1060")
    await advance(hass, freezer, SETTLED)
    assert engine_of(entry).trip_log.records == []


async def test_the_last_km_before_the_silence_do_not_hide_the_stop(hass, fcq, freezer):
    """The odometer is reported every few km: the rest of the way comes with the first update after."""
    entry = await async_setup_ford_ev(hass, fcq)
    await first_leg(hass, freezer, fcq)
    await advance(hass, freezer, 4 * HOUR)
    await car_update(fcq, soc="39", odometer="1066")
    await advance(hass, freezer, SETTLED)
    record = engine_of(entry).trip_log.records[-1]
    assert (record["km"], record["min"]) == (66.0, 60)


async def test_an_ignition_off_reported_after_the_silence_ends_the_trip_before_it(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await first_leg(hass, freezer, fcq)
    await advance(hass, freezer, 4 * HOUR)
    await fcq.set("ignitionstatus", "OFF")  # first in FCQ's order, before the refresh time
    await car_update(fcq, soc="39", odometer="1060")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert [(r["km"], r["min"]) for r in engine_of(entry).trip_log.records] == [(60.0, 60)]
    assert st.model.trip_start_ts is None and st.pending_trip_end_ts is None


async def test_a_silence_before_the_trip_does_not_touch_it(hass, fcq, freezer):
    """The car slept: its first update has the ignition on, then the refresh time."""
    entry = await async_setup_ford_ev(hass, fcq)
    await advance(hass, freezer, 10 * HOUR)
    await fcq.set("ignitionstatus", "ON")
    started = engine_of(entry).state.model.trip_start_ts
    await car_update(fcq, soc="50", odometer="1002")
    await advance(hass, freezer, SETTLED)
    assert engine_of(entry).trip_log.records == []
    assert engine_of(entry).state.model.trip_start_ts == started


async def test_the_silence_is_seen_over_a_restart(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await first_leg(hass, freezer, fcq)
    await advance(hass, freezer, HOUR)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 3 * HOUR)
    await car_update(fcq, soc="39", odometer="1060")
    await advance(hass, freezer, SETTLED)
    assert [(r["km"], r["min"]) for r in engine_of(entry).trip_log.records] == [(60.0, 60)]


async def test_unloading_while_the_update_settles_leaves_the_trip_open(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await first_leg(hass, freezer, fcq)
    await advance(hass, freezer, 4 * HOUR)
    await car_update(fcq, soc="39", odometer="1060")
    engine = engine_of(entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await advance(hass, freezer, SETTLED)
    assert engine.trip_log.records == [] and engine.state.model.trip_start_ts is not None


# ---------------------------------------------------------------------- average speed by distance


def _after(speed, trips):
    st = RangeModelState(avg_speed=speed, odo_accounted=0.0)
    odo = 0.0
    for km, hours in trips:
        odo += km
        st = account_trip(st, TripInput(odo, 0, hours * 3600, 20.0, 20.0, 21, False), 60)
    return st.avg_speed


def test_short_trips_do_not_outweigh_a_long_one():
    city = [(3, 0.15)] * 6  # 18 km at 20 km/h
    assert _after(45.0, [(200, 2.5), *city]) > 45


def test_the_same_drive_in_one_trip_or_in_two_teaches_the_same_speed():
    assert _after(45.0, [(100, 1.25), (100, 1.25)]) == pytest.approx(_after(45.0, [(200, 2.5)]))


def test_the_speed_gives_the_time_the_distance_takes():
    # Heating follows time: 100 km at 100 km/h and 100 km at 25 km/h take 5 hours, 40 km/h.
    speed = _after(45.0, [(10, 0.1), (10, 0.4)] * 100)
    assert speed == pytest.approx(40, rel=0.05)


# ---------------------------------------------------------------------- model battery near the car's


def test_far_from_the_car_the_model_battery_takes_its_charge():
    assert model_soc(follow_car_soc(RangeModelState(model_energy=-6.6), 32.0, 58.0), 58.0) == pytest.approx(32)
    assert model_soc(follow_car_soc(RangeModelState(model_energy=58.0), 32.0, 58.0), 58.0) == pytest.approx(32)


def test_near_the_car_the_model_battery_keeps_its_own_estimate():
    for energy in (24.1, 35.9):  # 40.2 % and 59.8 % against 50 %
        st = RangeModelState(model_energy=energy)
        assert follow_car_soc(st, 50.0, 60.0) is st


def test_without_a_charge_level_the_model_battery_stays():
    st = RangeModelState(model_energy=10.0)
    assert follow_car_soc(st, None, 60.0) is st
    empty = RangeModelState(model_energy=None)
    assert follow_car_soc(empty, 50.0, 60.0) is empty


def test_following_the_car_leaves_the_calibration_alone():
    st = RangeModelState(cycle_x_drive=40, cycle_x_hvac=10, cycle_charged=45, cycle_km=300, cycle_deficit=0, model_energy=-5)
    followed = follow_car_soc(st, 32.0, 60.0)
    assert replace(followed, model_energy=st.model_energy) == st
    assert calibrate(followed, 60, 1e6, 45, 25, 25) == calibrate(st, 60, 1e6, 45, 25, 25)


async def test_the_model_battery_follows_when_a_trip_closes(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    engine = engine_of(entry)
    engine.state.model = replace(engine.state.model, model_energy=6.0)  # 10 % against 50 %
    await drive(hass, freezer, fcq, 30, "1030", soc="41")
    assert float(state(hass, "model_soc").state) == pytest.approx(41)


async def test_the_model_battery_follows_at_the_start(hass, fcq, hass_storage):
    from .test_costs_trips import _store  # noqa: PLC0415

    entry_id = "01MODELDRIFT0000000000000A"
    _store(hass_storage, entry_id, {"soc": {"last_soc": 50.0}, "model": {"model_energy": -6.6, "odo_accounted": 1000.0}})
    await async_setup_ford_ev(hass, fcq, entry_id=entry_id)
    assert float(state(hass, "model_soc").state) == pytest.approx(50)


async def test_the_model_battery_follows_after_the_ignition_was_on_without_driving(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 300)
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert st.provisional_trip is not None  # its distance may still come
    st.model = replace(st.model, model_energy=-6.6)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert float(state(hass, "model_soc").state) == pytest.approx(50)


async def test_distance_that_comes_after_the_model_battery_followed_is_not_taken_off_twice(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    engine = engine_of(entry)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 1800)
    await fcq.set("soc", "44")
    await fcq.set("ignitionstatus", "OFF")
    engine.state.model = replace(engine.state.model, model_energy=-6.6)
    await advance(hass, freezer, 121)
    assert engine.state.model.model_energy == pytest.approx(26.4)  # the car's 44 %
    await fcq.set("odometer", "1020")  # 20 km: the 3.6 kWh booked as parked become the trip's
    model = engine.state.model
    assert model.model_energy == pytest.approx(26.4 + 3.6 - model.a * model.cycle_x_drive - model.b * model.cycle_x_hvac)


async def test_a_charge_level_reported_after_the_close_is_followed(hass, fcq, freezer):
    """At the close the car still shows the level before the drive; the right one comes a little later."""
    entry = await async_setup_ford_ev(hass, fcq)
    await drive(hass, freezer, fcq, 60, "1080")
    await advance(hass, freezer, 60)
    await fcq.set("soc", "26")
    soc = float(state(hass, "model_soc").state)
    assert soc == pytest.approx(26, abs=10)
    assert engine_of(entry).state.model.trip_start_ts is None


async def test_the_model_battery_does_not_follow_while_driving_or_charging(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    engine = engine_of(entry)
    await fcq.set("ignitionstatus", "ON")
    await fcq.set("soc", "35")  # the drive is taken off the model battery when it closes
    assert engine.state.model.model_energy == pytest.approx(30.0)
    await fcq.set("odometer", "1040")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    await fcq.set("elvehplug", "CONNECTED")
    await fcq.set("evccstatus", "C")
    before = engine.state.model.model_energy
    await fcq.set("soc", "60")  # the charger's energy has not been reported yet
    assert engine.state.model.model_energy == pytest.approx(before)
