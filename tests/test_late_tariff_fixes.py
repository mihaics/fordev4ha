"""Tests for a tariff that arrives late (the battery's share, the open trip, the last charge), the first
valuation during a drive, and CO2 with the charging efficiency."""

import pytest

from custom_components.ford_ev.state import EngineState

from .conftest import async_setup_ford_ev
from .test_costs_trips import AC, _store, drive, state
from .test_engine import advance, capture, engine_of


async def price(hass, entity_id, value):
    hass.states.async_set(entity_id, value)
    await hass.async_block_till_done()


# ---------------------------------------------------------------------- first valuation during a drive


async def test_first_valuation_during_a_drive_leaves_earlier_energy_out_of_the_trip(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    engine = engine_of(entry)
    await fcq.set("soc", "30")  # 12 kWh used parked, while no price is known
    assert engine.state.battery_value is None
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 30 * 60)
    await fcq.set("soc", "26")  # 2.4 kWh used on the trip
    await price(hass, "input_number.price", "0.30")  # the first price: the battery is valued now
    await fcq.set("odometer", "1020")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    st = engine.state
    assert st.driving_cost == pytest.approx(14.4 * 0.30)
    assert st.last_trip["cost"] == pytest.approx(2.4 * 0.30)
    assert st.temp_bins[st.last_trip["bin"]]["cost"] == pytest.approx(2.4 * 0.30)


# ---------------------------------------------------------------------- CO2 with the charging efficiency


async def test_co2_counts_the_charging_efficiency_and_the_billing_loss(hass, fcq, hass_storage, freezer):
    st = EngineState.new()
    st.soc.last_soc = 50.0
    st.eff_charger_kwh, st.eff_battery_kwh, st.eff_sessions = 20.0, 18.0, 1  # 90 %
    _store(hass_storage, "co2_eff", st.to_dict())
    await async_setup_ford_ev(
        hass, fcq, entry_id="co2_eff",
        options={"ice_consumption": 8.0, "fuel_co2_kg_l": 2.5, "grid_co2_g_kwh": 400, "ac_loss_pct": 10},
    )
    await drive(hass, freezer, fcq, 60, "1100", soc="20")  # 18 kWh from the battery over 100 km
    # 22 kWh at the meter (18 / 0.9 x 1.1) at 0.4 kg, against 8 l x 2.5 kg.
    assert float(state(hass, "co2_savings").state) == pytest.approx(20.0 - 22.0 * 0.4)


# ---------------------------------------------------------------------- the last charge when its price arrives


async def _unpriced_charge(hass, fcq, freezer, entry_id, hass_storage):
    st = EngineState.new()
    st.soc.last_soc = 50.0
    st.battery_value = 0.0
    st.last_odometer_km = st.model.odo_accounted = 1000.0
    _store(hass_storage, entry_id, st.to_dict())
    entry = await async_setup_ford_ev(
        hass, fcq, entry_id=entry_id, options={"price_entity": "input_number.price", "ac_loss_pct": 0}
    )
    got = capture(hass, entry.entry_id)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 5.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 20.0, **AC})  # 20 kWh, no price yet
    await fcq.set("soc", "80")
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    await fcq.set("evccstatus", "A")
    assert got[-1][2]["unpriced_kwh"] == pytest.approx(20.0)
    assert got[-1][2]["price_per_kwh"] is None
    return entry


async def test_last_charge_summary_and_unit_price_follow_the_late_price(hass, fcq, hass_storage, freezer):
    entry = await _unpriced_charge(hass, fcq, freezer, "late_summary", hass_storage)
    await price(hass, "input_number.price", "0.30")
    last = engine_of(entry).state.last_session
    assert last["cost"] == pytest.approx(6.0)
    assert last["unpriced_kwh"] == 0
    assert last["price_per_kwh"] == pytest.approx(0.30)
    assert last["summary"].endswith(", 6.00 EUR")
    assert "+20.0 kWh" in last["summary"]


async def test_a_zero_tariff_settles_the_last_charge(hass, fcq, hass_storage, freezer):
    entry = await _unpriced_charge(hass, fcq, freezer, "zero_tariff", hass_storage)
    await price(hass, "input_number.price", "0")
    st = engine_of(entry).state
    assert st.unpriced == []
    last = st.last_session
    assert last["cost"] == 0
    assert last["unpriced_kwh"] == 0
    assert last["price_per_kwh"] == 0
    assert last["summary"].endswith(", 0.00 EUR")


async def test_a_zero_tariff_found_at_start_is_saved(hass, fcq, hass_storage, freezer):
    entry = await _unpriced_charge(hass, fcq, freezer, "zero_restart", hass_storage)
    hass.states.async_set("input_number.price", "0")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 30)
    stored = hass_storage[f"ford_ev.{entry.entry_id}"]["data"]
    assert stored["unpriced"] == []
    assert stored["last_session"]["unpriced_kwh"] == 0


# ---------------------------------------------------------------------- a late tariff: the battery's share


async def test_late_tariff_values_only_what_is_still_in_the_battery_and_reprices_the_closed_trip(hass, fcq, hass_storage, freezer):
    # 30 kWh at no cost, then 20 kWh whose price comes later: 48 kWh in the battery at 80 %.
    entry = await _unpriced_charge(hass, fcq, freezer, "late_split", hass_storage)
    await drive(hass, freezer, fcq, 30, "1030", soc="60")  # 12 kWh, a quarter of the battery
    st = engine_of(entry).state
    assert st.last_trip["cost"] == 0
    await price(hass, "input_number.price", "0.30")
    assert st.cost == pytest.approx(6.0)
    # A quarter of the 20 kWh was used: 1.50 of driving; 15 kWh are still in the battery.
    assert st.battery_value == pytest.approx(4.5)
    assert st.driving_cost == pytest.approx(1.5)
    assert st.cost == pytest.approx(st.driving_cost + st.battery_value)
    # The trip closed before the price took that quarter: its row, the last trip and its band.
    assert st.last_trip["cost"] == pytest.approx(1.5)
    assert st.temp_bins[st.last_trip["bin"]]["cost"] == pytest.approx(1.5)
    assert engine_of(entry).trip_log.records[-1]["cost"] == pytest.approx(1.5)
    assert "1.50 EUR" in st.last_trip["summary"]
    assert st.unpriced == []


async def _late_tariff_mid_trip(hass, fcq, freezer, hass_storage, entry_id, restart):
    entry = await _unpriced_charge(hass, fcq, freezer, entry_id, hass_storage)
    await fcq.set("soc", "76")  # 2.4 kWh used parked: 1 kWh of the 20
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 30 * 60)
    await fcq.set("soc", "60")  # 9.6 kWh on the trip: 4 kWh of the 19 left
    if restart:
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    await price(hass, "input_number.price", "0.30")
    await fcq.set("odometer", "1030")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    st = engine_of(entry).state
    assert st.battery_value == pytest.approx(15 * 0.30)
    assert st.driving_cost == pytest.approx(5 * 0.30)
    # The trip takes the 4 kWh it used, not the 1 kWh used before it.
    assert st.last_trip["cost"] == pytest.approx(4 * 0.30)
    assert st.temp_bins[st.last_trip["bin"]]["cost"] == pytest.approx(4 * 0.30)


async def test_late_tariff_during_a_trip_gives_the_trip_its_own_share(hass, fcq, hass_storage, freezer):
    await _late_tariff_mid_trip(hass, fcq, freezer, hass_storage, "late_mid_trip", restart=False)


async def test_late_tariff_shares_are_kept_across_a_restart(hass, fcq, hass_storage, freezer):
    await _late_tariff_mid_trip(hass, fcq, freezer, hass_storage, "late_restart", restart=True)


async def test_a_session_adopting_owed_energy_takes_the_trip_share_along(hass, fcq):
    from custom_components.ford_ev.state import ChargingSession  # noqa: PLC0415

    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    engine = engine_of(entry)
    st = engine.state
    st.battery_value, st.driving_cost, st.trip_cost_start = 0.0, 0.0, 0.0  # a trip is being closed
    st.unpriced = [{"kind": "home", "session": None, "grid_kwh": 4.0, "kept_grid_kwh": 2.0, "open_grid_kwh": 2.0}]
    st.session = ChargingSession(
        start_ts=1.0, start_soc=50.0, charger_at_start=0.0, added_at_start=0.0, cost_at_start=0.0,
        model_soc_at_start=None, home=True,
    )
    engine._move_owed("home", {"grid_kwh": 4.0}, 1.0)
    assert st.unpriced == [
        {"kind": "home", "session": 1.0, "grid_kwh": 4.0, "kept_grid_kwh": 2.0, "open_grid_kwh": 2.0}
    ]
    hass.states.async_set("input_number.price", "0.30")
    engine._price_unpriced()
    assert st.battery_value == pytest.approx(0.6)
    assert st.driving_cost == pytest.approx(0.6)
    assert st.trip_cost_start == 0  # all of the used part is the trip's


async def test_owed_energy_stored_by_0_6_17_counts_as_still_in_the_battery(hass, fcq):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": "input_number.price", "ac_loss_pct": 0})
    engine = engine_of(entry)
    st = engine.state
    st.unpriced = [{"kind": "home", "session": None, "grid_kwh": 10.0}]
    engine._owe("home", {"grid_kwh": 5.0})
    assert st.unpriced[0]["grid_kwh"] == 15.0
    assert st.unpriced[0]["kept_grid_kwh"] == 15.0
