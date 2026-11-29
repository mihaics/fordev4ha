"""Tests for the rest of a drive's distance reported after its close, regeneration at the end of a
drive, and the solar share of a counter step whose surplus changes within it."""

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_HOMEASSISTANT_STOP
from homeassistant.util import dt as dt_util

from custom_components.ford_ev import accounting
from custom_components.ford_ev.state import EngineState

from .conftest import async_setup_ford_ev
from .test_costs_trips import _store, drive
from .test_engine import advance, capture, engine_of

AC = {"chargingType": "AC_BASIC"}


async def close_drive(hass, freezer, fcq, minutes, odometer, *socs):
    """A drive whose state of charge passes through socs; the odometer reads `odometer` at the close."""
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, minutes * 60)
    for soc in socs:
        await fcq.set("soc", soc)
    await fcq.set("odometer", odometer)
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)


def banded_km(st):
    return sum(b["km"] for b in st.temp_bins.values()) + (st.trips_no_temp or {}).get("km", 0.0)


# ---------------------------------------------------------------------- distance after the close


async def test_rest_of_the_distance_after_the_close_is_that_trips(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    events = capture(hass, entry.entry_id)
    await close_drive(hass, freezer, fcq, 30, "1010", "44")  # 20 km and 3.6 kWh; 10 km reported
    st = engine_of(entry).state
    assert st.last_trip["kwh100"] == pytest.approx(36.0)
    await advance(hass, freezer, 300)
    await fcq.set("odometer", "1020")  # the rest, while parked
    assert (st.last_trip["km"], st.last_trip["kwh100"]) == (20.0, pytest.approx(18.0))
    await drive(hass, freezer, fcq, 15, "1030", soc="41")  # 10 km, 1.8 kWh
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(20.0, pytest.approx(3.6)), (10.0, pytest.approx(1.8))]
    assert st.last_trip["kwh100"] == pytest.approx(18.0)
    records = engine_of(entry).trip_log.records
    assert [(r["km"], r["odo_start"], r["odo_end"]) for r in records] == [(20.0, 1000.0, 1020.0), (10.0, 1020.0, 1030.0)]
    assert st.model.cycle_km == pytest.approx(30.0)
    assert banded_km(st) == pytest.approx(30.0)
    assert sum(b["km"] for b in st.speed_bins.values()) == pytest.approx(30.0)
    # The trip was reported once, at its close.
    assert [e[1] for e in events if e[1] == "trip_finished"] == ["trip_finished", "trip_finished"]


async def test_distance_after_the_ignition_is_on_again_is_the_next_trips(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await close_drive(hass, freezer, fcq, 15, "1010", "47")
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 900)
    await fcq.set("odometer", "1020")
    await fcq.set("soc", "44")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert [(t["km"], t["kwh"]) for t in st.trips] == [(10.0, pytest.approx(1.8)), (10.0, pytest.approx(1.8))]


async def test_rest_of_the_distance_across_a_restart(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await close_drive(hass, freezer, fcq, 30, "1010", "44")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await fcq.set("odometer", "1020")  # reported while Home Assistant was stopped
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    st = engine_of(entry).state
    assert (st.last_trip["km"], st.last_trip["kwh100"]) == (20.0, pytest.approx(18.0))
    assert engine_of(entry).trip_log.records[-1]["odo_end"] == 1020.0


# ---------------------------------------------------------------------- regeneration at the end of a drive


async def test_regeneration_at_the_end_of_a_drive_stays_with_it(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.30})
    await fcq.set("soc", "60")
    st = engine_of(entry).state
    used_before, cost_before = st.soc.energy_used, st.driving_cost
    await close_drive(hass, freezer, fcq, 30, "1020", "50", "54")  # a climb, then a descent
    assert st.last_trip["kwh"] == pytest.approx(3.6)
    await close_drive(hass, freezer, fcq, 15, "1040", "50")
    trips = engine_of(entry).trip_log.records
    assert [r["kwh"] for r in trips] == [pytest.approx(3.6), pytest.approx(2.4)]
    assert trips[0]["cost"] == pytest.approx(trips[1]["cost"] * 1.5)
    assert trips[0]["cost"] + trips[1]["cost"] == pytest.approx(st.driving_cost - cost_before)
    assert st.soc.energy_used - used_before == pytest.approx(6.0)
    assert (st.soc.regen_credit, st.regen_kwh, st.parked_energy) == (0, 0, 0)


async def test_regeneration_reported_after_the_close(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.30})
    await fcq.set("soc", "60")
    await close_drive(hass, freezer, fcq, 30, "1020", "50")
    await advance(hass, freezer, 300)
    await fcq.set("soc", "54")  # the descent, reported after the close
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(3.6)
    await close_drive(hass, freezer, fcq, 15, "1040", "50")
    assert [t["kwh"] for t in st.trips] == [pytest.approx(3.6), pytest.approx(2.4)]


async def test_drive_that_ends_higher_than_it_started(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await close_drive(hass, freezer, fcq, 20, "1010", "53")  # downhill only
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(-1.8)
    await close_drive(hass, freezer, fcq, 20, "1020", "47")
    assert st.last_trip["kwh"] == pytest.approx(3.6)
    assert sum(t["kwh"] for t in st.trips) == pytest.approx(1.8)  # 50 % to 47 %


async def test_regeneration_used_within_the_drive(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await close_drive(hass, freezer, fcq, 30, "1020", "45", "47", "44")
    st = engine_of(entry).state
    assert st.last_trip["kwh"] == pytest.approx(3.6)
    assert (st.soc.regen_credit, st.regen_kwh) == (0, 0)


async def test_regeneration_used_while_parked(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.30})
    await fcq.set("soc", "60")
    st = engine_of(entry).state
    used_before, cost_before = st.soc.energy_used, st.driving_cost
    await close_drive(hass, freezer, fcq, 30, "1020", "50", "54")
    await advance(hass, freezer, 7200)
    await fcq.set("soc", "52")  # used while parked, covered by the drive's regeneration
    assert st.parked_energy == pytest.approx(1.2)
    assert st.last_trip["kwh"] + st.parked_energy + st.regen_kwh == pytest.approx(st.soc.energy_used - used_before)
    assert st.last_trip["cost"] + st.parked_cost + st.regen_cost == pytest.approx(st.driving_cost - cost_before)
    assert st.regen_kwh == pytest.approx(1.2)  # two points of the credit are left


async def test_rise_while_parked_stays_a_plain_credit(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await advance(hass, freezer, 7200)
    await fcq.set("soc", "51")  # the battery's estimate corrected while parked
    await fcq.set("ignitionstatus", "ON")  # on without moving: not a drive
    await fcq.set("soc", "52")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert (st.idle_energy, st.regen_kwh, st.soc.regen_credit) == (0, 0, 2)
    await close_drive(hass, freezer, fcq, 20, "1010", "46")
    assert st.last_trip["kwh"] == pytest.approx(2.4)  # the credit covers the first 2 points, as before


# ---------------------------------------------------------------------- solar within a counter step


def test_steady_power_takes_only_its_own_power_from_the_surplus():
    profile = {"6.0": [300.0, 0.5], "0.0": [300.0, 0.0]}
    assert accounting.solar_at_power(profile, 600, 0.5) == pytest.approx(0.25)
    assert accounting.solar_at_power({"2.0": [600.0, 1 / 3]}, 600, 0.5) == pytest.approx(1 / 3)
    assert accounting.solar_at_power(profile, 600, 0.0) == 0.0


async def test_surplus_below_the_charging_power_counts_in_full(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "550", {"unit_of_measurement": "W"})  # 0.25 kW above the base load
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_fixed": 0.30, "ac_loss_pct": 0, "solar_power_entity": "sensor.pv"}
    )
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 600)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})  # 3 kW for 10 min
    # Not rounded to a level of 0.2 or 0.3 kW: exactly the surplus.
    assert engine_of(entry).state.charger_energy_solar == pytest.approx(0.25 / 6)


async def test_a_cloud_within_a_counter_step(hass, fcq, freezer):
    hass.states.async_set("sensor.pv", "6300", {"unit_of_measurement": "W"})  # 6 kW above the base load
    entry = await async_setup_ford_ev(
        hass,
        fcq,
        options={"price_fixed": 0.30, "solar_price_fixed": 0.0, "ac_loss_pct": 0, "solar_power_entity": "sensor.pv"},
    )
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 300)
    hass.states.async_set("sensor.pv", "0", {"unit_of_measurement": "W"})
    await advance(hass, freezer, 300)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})  # 3 kW for 10 min
    st = engine_of(entry).state
    assert st.charger_energy_solar == pytest.approx(0.25)
    assert st.cost_home == pytest.approx(0.075)


async def test_surplus_of_a_step_stored_before_its_levels(hass, fcq, freezer, hass_storage):
    now = dt_util.utcnow().timestamp()
    st = EngineState.new()
    st.soc.last_soc = 50.0
    data = st.to_dict()
    data.update(solar_start_ts=now - 3600, solar_kwh=1.5)
    del data["solar_profile"]
    _store(hass_storage, "sp", data)
    hass.states.async_set("sensor.pv", "300", {"unit_of_measurement": "W"})
    entry = await async_setup_ford_ev(hass, fcq, options={"solar_power_entity": "sensor.pv"}, entry_id="sp")
    assert engine_of(entry).state.solar_profile == {"1.5": [pytest.approx(3600.0), pytest.approx(1.5)]}


def test_levels_stored_by_0_6_8_take_the_exact_energy():
    st = EngineState.from_dict({"solar_kwh": 0.000233, "solar_profile": {"0.3": 3.3166}})
    assert st.solar_profile == {"0.3": [pytest.approx(3.3166), pytest.approx(0.000233)]}


async def test_surplus_up_to_a_shutdown_is_kept(hass, fcq, freezer, hass_storage):
    hass.states.async_set("sensor.pv", "1300", {"unit_of_measurement": "W"})  # 1 kW above the base load
    entry = await async_setup_ford_ev(hass, fcq, options={"price_fixed": 0.30, "solar_power_entity": "sensor.pv"})
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 1800)  # the production sensor does not change meanwhile
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    assert hass_storage[f"ford_ev.{entry.entry_id}"]["data"]["solar_kwh"] == pytest.approx(0.5)


# ---------------------------------------------------------------------- regeneration of a drive reconciled late


async def test_late_odometer_keeps_the_drives_regeneration(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await fcq.set("soc", "60")
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 1800)
    await fcq.set("soc", "50")  # a climb
    await fcq.set("soc", "54")  # and the descent
    await fcq.set("ignitionstatus", "OFF")  # the odometer has not moved yet
    await advance(hass, freezer, 121)
    await fcq.set("odometer", "1020")
    st = engine_of(entry).state
    assert (st.last_trip["kwh"], st.last_trip["kwh100"]) == (pytest.approx(3.6), pytest.approx(18.0))
    await close_drive(hass, freezer, fcq, 15, "1040", "50")
    assert [t["kwh"] for t in st.trips] == [pytest.approx(3.6), pytest.approx(2.4)]
    assert (st.parked_energy, st.regen_kwh, st.soc.regen_credit) == (pytest.approx(0), pytest.approx(0), 0)


async def test_late_odometer_keeps_regeneration_reported_late(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq)
    await fcq.set("soc", "60")
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 1800)
    await fcq.set("soc", "50")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    await fcq.set("soc", "54")  # the descent, reported after the close
    await fcq.set("odometer", "1020")
    assert engine_of(entry).state.last_trip["kwh"] == pytest.approx(3.6)
