"""Tests for re-pricing trips that closed before a price was known: a late tariff, and the first
valuation of the battery. A late price must leave every trip, band and total as if it had been known
when the energy was charged."""

from datetime import datetime

import pytest

from custom_components.ford_ev.state import EngineState

from .conftest import async_setup_ford_ev, default_states
from .test_costs_trips import AC, _store
from .test_engine import advance, engine_of

PRICE = "input_number.price"


async def price(hass, value):
    hass.states.async_set(PRICE, value)
    await hass.async_block_till_done()


async def _start(hass, fcq, hass_storage, entry_id, price_first):
    """A valued battery of 30 kWh at no cost (50 %), at home, parked."""
    for key, value in default_states().items():
        await fcq.set(key, value)
    if price_first:
        hass.states.async_set(PRICE, "0.30")
    else:
        hass.states.async_remove(PRICE)
    st = EngineState.new()
    st.soc.last_soc = 50.0
    st.battery_value = 0.0
    st.last_odometer_km = st.model.odo_accounted = 1000.0
    _store(hass_storage, entry_id, st.to_dict())
    return await async_setup_ford_ev(hass, fcq, entry_id=entry_id, options={"price_entity": PRICE, "ac_loss_pct": 0})


async def _charge(hass, fcq, freezer, soc_after):
    """20 kWh at home."""
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 5.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.5, **AC})
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 20.0, **AC})
    await fcq.set("soc", soc_after)
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    await fcq.set("evccstatus", "A")
    await fcq.set("elvehcharging", "NOT_PLUGGED_IN")


async def _trip(hass, freezer, fcq, socs, odometer):
    """A drive through the given states of charge (a rise is regeneration), closed after its delay."""
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 15 * 60)
    for soc in socs:
        await fcq.set("soc", soc)
    if odometer is not None:
        await fcq.set("odometer", odometer)
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)


def _snapshot(engine):
    st = engine.state
    return {
        "trips": [r.get("cost") for r in engine.trip_log.records],
        "last_trip": st.last_trip.get("cost") if st.last_trip else None,
        "bands": {k: v["cost"] for k, v in st.temp_bins.items()},
        "no_temp": (st.trips_no_temp or {}).get("cost"),
        "parked_cost": st.parked_cost,
        "regen_cost": st.regen_cost,
        "battery_value": st.battery_value,
        "driving_cost": st.driving_cost,
        "cost": st.cost,
    }


def _assert_same(late, known):
    assert late.keys() == known.keys()
    for key in known:
        if isinstance(known[key], dict):
            assert late[key].keys() == known[key].keys(), key
            for band in known[key]:
                assert late[key][band] == pytest.approx(known[key][band], abs=1e-6), (key, band)
        elif isinstance(known[key], list):
            assert late[key] == pytest.approx(known[key], abs=1e-4), key
        else:
            assert late[key] == pytest.approx(known[key], abs=1e-6), key


async def _run(hass, fcq, freezer, hass_storage, steps, entry_id, price_first):
    entry = await _start(hass, fcq, hass_storage, entry_id, price_first)
    holder = {"entry": entry}
    await steps(hass, fcq, freezer, holder)
    if not price_first:
        await price(hass, "0.30")
    snap = _snapshot(engine_of(holder["entry"]))
    assert engine_of(holder["entry"]).state.unpriced == []
    await hass.config_entries.async_remove(holder["entry"].entry_id)
    await hass.async_block_till_done()
    return snap


async def _differential(hass, fcq, freezer, hass_storage, steps, name):
    known = await _run(hass, fcq, freezer, hass_storage, steps, f"{name}_known", True)
    late = await _run(hass, fcq, freezer, hass_storage, steps, f"{name}_late", False)
    assert any(c for c in known["trips"]), known  # the scenario has trips with a cost
    _assert_same(late, known)
    return known


# ---------------------------------------------------------------------- a late tariff


async def _every_path(hass, fcq, freezer, holder):
    await _charge(hass, fcq, freezer, "80")
    await fcq.set("soc", "78")  # parked
    # Trip 1 regenerates 2 points: taken off it at the close, kept in the credit.
    await _trip(hass, freezer, fcq, ["70", "72"], "1020")
    await advance(hass, freezer, 3600)
    # Trip 2 uses that credit first, then 4 points of its own.
    await _trip(hass, freezer, fcq, ["66"], "1035")
    await fcq.set("soc", "65")  # reported after its close: still trip 2's
    await hass.config_entries.async_reload(holder["entry"].entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 3600)
    # A drive whose odometer reports only after the close: parked first, then a trip.
    await _trip(hass, freezer, fcq, ["61"], None)
    await fcq.set("soc", "60")  # reported late for that drive
    await fcq.set("odometer", "1045")


async def test_a_late_tariff_prices_every_trip_as_if_known_when_charged(hass, fcq, freezer, hass_storage):
    known = await _differential(hass, fcq, freezer, hass_storage, _every_path, "every_path")
    assert len([c for c in known["trips"] if c]) == 3


async def _regen_beyond_use(hass, fcq, freezer, holder):
    await _charge(hass, fcq, freezer, "80")
    # Uses 1 point, regenerates 3: its cost goes below zero.
    await _trip(hass, freezer, fcq, ["79", "82"], "1010")
    await advance(hass, freezer, 3600)
    # Downhill only: nothing counted, 2 points regenerated, priced at the battery's price.
    await _trip(hass, freezer, fcq, ["84"], "1015")
    await advance(hass, freezer, 3600)
    # Uses the credit of both while it is open; the price may come before it closes.
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 15 * 60)
    await fcq.set("soc", "72")
    await fcq.set("odometer", "1040")


async def test_a_late_tariff_follows_regeneration_beyond_what_a_trip_used(hass, fcq, freezer, hass_storage):
    async def closed(hass, fcq, freezer, holder):
        await _regen_beyond_use(hass, fcq, freezer, holder)
        await fcq.set("ignitionstatus", "OFF")
        await advance(hass, freezer, 121)

    known = await _differential(hass, fcq, freezer, hass_storage, closed, "regen_closed")
    assert known["trips"][0] < 0  # more regenerated than used


async def test_a_late_tariff_during_a_trip_that_uses_earlier_regeneration(hass, fcq, freezer, hass_storage):
    async def then_close(hass, fcq, freezer, holder):
        await _regen_beyond_use(hass, fcq, freezer, holder)

    # The price arrives while the third trip is open; it closes after.
    entry = await _start(hass, fcq, hass_storage, "regen_open_known", True)
    await then_close(hass, fcq, freezer, {"entry": entry})
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    known = _snapshot(engine_of(entry))
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    entry = await _start(hass, fcq, hass_storage, "regen_open_late", False)
    await then_close(hass, fcq, freezer, {"entry": entry})
    await price(hass, "0.30")
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    _assert_same(_snapshot(engine_of(entry)), known)


async def test_a_session_adopting_owed_energy_keeps_every_holder(hass, fcq):
    from custom_components.ford_ev.state import ChargingSession  # noqa: PLC0415

    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": PRICE, "ac_loss_pct": 0})
    engine = engine_of(entry)
    st = engine.state
    st.battery_value, st.driving_cost, st.trip_cost_start = 0.0, 0.0, 0.0
    st.unpriced = [{
        "kind": "home", "session": None, "grid_kwh": 8.0,
        "kept_grid_kwh": 4.0, "open_grid_kwh": 2.0, "to_grid_kwh@parked": 3.0, "to_grid_kwh@regen": -1.0,
    }]
    st.session = ChargingSession(
        start_ts=1.0, start_soc=50.0, charger_at_start=0.0, added_at_start=0.0, cost_at_start=0.0,
        model_soc_at_start=None, home=True,
    )
    engine._move_owed("home", {"grid_kwh": 2.0}, 1.0)
    totals: dict[str, float] = {}
    for e in st.unpriced:
        for k, v in e.items():
            if k not in ("kind", "session"):
                totals[k] = totals.get(k, 0.0) + v
    assert totals == pytest.approx(
        {"grid_kwh": 8.0, "kept_grid_kwh": 4.0, "open_grid_kwh": 2.0, "to_grid_kwh@parked": 3.0, "to_grid_kwh@regen": -1.0}
    )
    adopted = next(e for e in st.unpriced if e["session"] == 1.0)
    assert adopted["kept_grid_kwh"] == pytest.approx(1.0)  # a quarter of each

    # An all-solar step owes no grid energy: nothing of the grid is handed over.
    st.unpriced = [{"kind": "home", "session": None, "grid_kwh": 0.0, "kept_grid_kwh": 0.0,
                    "solar_kwh": 4.0, "kept_solar_kwh": 4.0}]
    engine._move_owed("home", {"grid_kwh": 0.0, "solar_kwh": 4.0}, 1.0)
    adopted = next(e for e in st.unpriced if e["session"] == 1.0)
    assert adopted["solar_kwh"] == pytest.approx(4.0)
    assert adopted["kept_solar_kwh"] == pytest.approx(4.0)


async def test_a_late_price_of_a_drive_reconciled_later_is_taken_back_where_it_was_booked(
    hass, fcq, freezer, hass_storage
):
    freezer.move_to(datetime(2026, 11, 29, 20, 0))  # a Sunday evening
    entry = await _start(hass, fcq, hass_storage, "prov_periods", False)
    engine = engine_of(entry)
    await _charge(hass, fcq, freezer, "80")
    await _trip(hass, freezer, fcq, ["70"], None)  # closed without distance: booked as parked
    freezer.move_to(datetime(2026, 11, 30, 8, 0))  # Monday: a new day and a new week
    await advance(hass, freezer, 1)
    await price(hass, "0.30")
    st = engine.state
    assert st.provisional_trip is not None
    await fcq.set("odometer", "1030")  # the odometer catches up: it was a drive
    assert st.provisional_trip is None
    assert st.parked_cost == pytest.approx(0.0, abs=1e-9)
    assert st.last_trip["cost"] > 0
    for period in ("day", "week"):
        snap = st.periods.snapshots[period]
        now = engine.totals()["parked_cost"] - snap.values.get("parked_cost", 0.0)
        assert now == pytest.approx(0.0, abs=1e-9), period
        assert st.periods.previous[period].get("parked_cost", 0.0) == pytest.approx(0.0, abs=1e-9), period


# ---------------------------------------------------------------------- the first valuation


async def test_first_valuation_prices_trips_closed_before_it(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options={"price_entity": PRICE, "ac_loss_pct": 0})
    engine = engine_of(entry)
    await _trip(hass, freezer, fcq, ["44"], "1020")  # 3.6 kWh, the battery has no value yet
    await advance(hass, freezer, 3600)
    await _trip(hass, freezer, fcq, ["40", "41"], "1030")  # 2.4 kWh, 0.6 regenerated
    st = engine.state
    assert st.battery_value is None
    assert [r["cost"] for r in engine.trip_log.records] == [0, 0]
    await price(hass, "0.30")
    assert [r["cost"] for r in engine.trip_log.records] == pytest.approx([3.6 * 0.3, 1.8 * 0.3])
    assert st.last_trip["cost"] == pytest.approx(1.8 * 0.3)
    assert sum(b["cost"] for b in st.temp_bins.values()) == pytest.approx(5.4 * 0.3)
    assert st.regen_cost == pytest.approx(0.6 * 0.3)
    assert st.driving_cost == pytest.approx(6.0 * 0.3)


async def test_first_valuation_after_an_upgrade_prices_the_rebuilt_unbanded_trips(hass, fcq, hass_storage):
    st = EngineState.new()
    st.soc.last_soc = 50.0
    st.battery_value = None
    st.soc.energy_used = 10.0
    st.trips_no_temp = None  # stored before 0.6.4
    st.trips = [{"end_ts": 1_700_000_000.0, "km": 30.0, "kwh": 10.0, "min": 40, "speed": 45, "temp": None, "pred": 9.0}]
    _store(hass_storage, "upgrade_seed", st.to_dict())
    hass.states.async_set(PRICE, "0.30")
    entry = await async_setup_ford_ev(hass, fcq, entry_id="upgrade_seed", options={"price_entity": PRICE, "ac_loss_pct": 0})
    state = engine_of(entry).state
    assert state.trips_no_temp["kwh"] == pytest.approx(10.0)
    assert state.trips_no_temp["cost"] == pytest.approx(3.0)
    # The row from the short list never had a cost: it keeps none.
    assert engine_of(entry).trip_log.records[0]["cost"] is None
