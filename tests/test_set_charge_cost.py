"""Tests for ford_ev.set_charge_cost: the amount really paid for a public charge, set after it closed."""

from datetime import datetime, timedelta

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.const import DOMAIN
from custom_components.ford_ev.periods import period_value
from custom_components.ford_ev.state import EngineState

from .conftest import async_setup_ford_ev
from .test_engine import advance, engine_of

DC = {"chargingType": "DC_FAST"}
OPTIONS = {"price_fixed": 0.5, "public_price_fixed": 3.0, "ac_loss_pct": 0, "dc_loss_pct": 0}
PUBLIC = "input_number.public"


async def reading(fcq, value, state="CHARGING"):
    await fcq.set("elvehcharging", state, {"chargerEnergyOutput": value, **DC})


async def setup(hass, fcq, **options):
    """A battery of 30 kWh (50 %) worth 15, the car away from home."""
    await reading(fcq, 5.0, "NOT_PLUGGED_IN")
    await fcq.set("tracker", "not_home")
    return await async_setup_ford_ev(hass, fcq, options={**OPTIONS, **options})


async def plug(fcq):
    await fcq.set("evccstatus", "C")
    await reading(fcq, 0.0)


async def unplug(hass, freezer, fcq):
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    await fcq.set("evccstatus", "A")


async def charge(hass, freezer, fcq, kwh=10.0, soc="66.67"):
    await plug(fcq)
    await advance(hass, freezer, 1200)
    await reading(fcq, kwh)
    await fcq.set("soc", soc)
    await unplug(hass, freezer, fcq)


async def drive(hass, freezer, fcq, soc, odometer):
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 1800)
    await fcq.set("soc", soc)
    await fcq.set("odometer", odometer)
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)


async def set_cost(hass, total, charge_id=None, **data):
    if charge_id is not None:
        data["charge_id"] = charge_id
    await hass.services.async_call(DOMAIN, "set_charge_cost", {"total": total, **data}, blocking=True)


def money(st):
    return st.battery_value + st.driving_cost - (st.cost - st.past_cost)


# ---------------------------------------------------------------------- the correction


async def test_sets_the_total_of_the_last_charge(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    await charge(hass, freezer, fcq)
    st = engine.state
    assert (st.cost_public, st.battery_value) == pytest.approx((30.0, 45.0))
    before = money(st)
    await set_cost(hass, 20.0, st.last_session["charge_id"])
    assert (st.cost, st.cost_public, st.cost_home, st.battery_value) == pytest.approx((20.0, 20.0, 0.0, 35.0))
    assert money(st) == pytest.approx(before)
    assert st.last_session["cost"] == 20.0
    assert st.last_session["price_per_kwh"] == 2.0
    assert "20.00" in st.last_session["summary"]
    # It sets a total: again, it changes nothing.
    await set_cost(hass, 20.0, st.last_session["charge_id"])
    assert (st.cost_public, st.battery_value) == pytest.approx((20.0, 35.0))
    await set_cost(hass, 0, st.last_session["charge_id"])
    assert (st.cost_public, st.battery_value, st.last_session["cost"]) == pytest.approx((0.0, 15.0, 0.0))


async def test_without_a_public_price_the_total_is_the_cost(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq, public_price_fixed=None))
    await charge(hass, freezer, fcq)
    st = engine.state
    await set_cost(hass, 25.0, st.last_session["charge_id"])
    assert (st.cost_public, st.battery_value) == pytest.approx((25.0, 40.0))
    assert "25.00" in st.last_session["summary"]


async def test_the_correction_follows_the_energy(hass, fcq, freezer):
    """Used by a logged trip, parked, and by a trip that is open when the total comes."""

    async def run(price, total):
        entry = await setup(hass, fcq, public_price_fixed=price)
        engine = engine_of(entry)
        await charge(hass, freezer, fcq)
        await advance(hass, freezer, 3600)
        await drive(hass, freezer, fcq, "50", "1040")
        await advance(hass, freezer, 7200)
        await fcq.set("soc", "48")
        await fcq.set("ignitionstatus", "ON")
        await advance(hass, freezer, 1800)
        await fcq.set("soc", "40")
        if total is not None:
            await set_cost(hass, total, engine.state.last_session["charge_id"])
        await fcq.set("odometer", "1060")
        await fcq.set("ignitionstatus", "OFF")
        await advance(hass, freezer, 121)
        st = engine.state
        got = {
            "trips": [r["cost"] for r in engine.trip_log.records],
            "last": st.last_trip["cost"],
            "bands": sum(b["cost"] for b in st.temp_bins.values()),
            "parked": st.parked_cost,
            "battery": st.battery_value,
            "driving": st.driving_cost,
            "cost": st.cost,
        }
        await hass.config_entries.async_remove(entry.entry_id)
        for key, value in {"soc": "50", "odometer": "1000"}.items():
            await fcq.set(key, value)
        return got

    known = await run(2.0, None)
    corrected = await run(3.0, 20.0)
    assert len(known["trips"]) == 2 and known["parked"] > 0
    for key, value in known.items():
        assert corrected[key] == pytest.approx(value, abs=1e-3), key


async def test_a_price_that_changed_while_charging_ends_at_one_price(hass, fcq, freezer):
    """Energy used between two steps at different prices: every holder gets its target."""
    hass.states.async_set(PUBLIC, "1")
    engine = engine_of(await setup(hass, fcq, public_price_entity=PUBLIC, public_price_fixed=None))
    st = engine.state
    await plug(fcq)
    await advance(hass, freezer, 600)
    await reading(fcq, 5.0)
    await fcq.set("soc", "58")
    await fcq.set("soc", "40")  # used while plugged in: parked
    hass.states.async_set(PUBLIC, "5")
    await advance(hass, freezer, 600)
    await reading(fcq, 10.0)
    await fcq.set("soc", "49")
    await unplug(hass, freezer, fcq)
    entry = st.public_charges[0]
    parked_kwh = entry["to_public_kwh@parked"]
    parked_before = st.parked_cost - entry["to_money@parked"]
    await set_cost(hass, 20.0, st.last_session["charge_id"])
    assert st.parked_cost == pytest.approx(parked_before + parked_kwh * 2.0)
    assert entry["to_money@parked"] == pytest.approx(parked_kwh * 2.0)
    assert entry["kept_money"] == pytest.approx(entry["kept_public_kwh"] * 2.0)


# ---------------------------------------------------------------------- periods


async def test_a_charge_over_new_year_is_corrected_in_both_years(hass, fcq, freezer):
    freezer.move_to(datetime(2026, 12, 31, 23, 40, tzinfo=dt_util.get_default_time_zone()))
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await plug(fcq)
    await advance(hass, freezer, 600)
    await reading(fcq, 4.0)
    await advance(hass, freezer, 1200)
    await reading(fcq, 10.0)
    await fcq.set("soc", "66.67")
    await unplug(hass, freezer, fcq)
    await advance(hass, freezer, 3600)
    await set_cost(hass, 20.0, st.last_session["charge_id"])
    for period in ("day", "month", "year"):
        assert period_value(st.periods, period, "cost_public", engine.totals()) == pytest.approx(12.0), period
        assert st.periods.previous[period]["cost_public"] == pytest.approx(8.0), period
        assert st.periods.previous[period]["cost"] == pytest.approx(8.0), period
    assert period_value(st.periods, "week", "cost_public", engine.totals()) == pytest.approx(20.0)


async def test_the_weekly_summary_keeps_each_part_on_its_side(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await plug(fcq)
    await advance(hass, freezer, 600)
    await reading(fcq, 4.0)
    # A summary is sent while the charge runs: 12 booked before it.
    st.summary_totals = {**engine.totals(), "ts": dt_util.utcnow().timestamp()}
    await advance(hass, freezer, 600)
    await reading(fcq, 10.0)
    await fcq.set("soc", "66.67")
    await unplug(hass, freezer, fcq)
    await set_cost(hass, 20.0, st.last_session["charge_id"])
    assert st.cost - st.summary_totals["cost"] == pytest.approx(12.0)
    assert st.cost_public - st.summary_totals["cost_public"] == pytest.approx(12.0)


async def test_used_energy_is_corrected_on_the_day_of_the_correction(hass, fcq, freezer):
    freezer.move_to(datetime(2026, 6, 10, 12, 0, tzinfo=dt_util.get_default_time_zone()))
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await charge(hass, freezer, fcq)
    await advance(hass, freezer, 3600)
    await drive(hass, freezer, fcq, "33.33", "1060")
    await advance(hass, freezer, 86400)
    engine._roll()
    yesterday = st.periods.previous["day"]["driving_cost"]
    await set_cost(hass, 20.0, st.last_session["charge_id"])
    assert st.periods.previous["day"]["driving_cost"] == pytest.approx(yesterday)
    assert period_value(st.periods, "day", "driving_cost", engine.totals()) < 0
    assert st.periods.previous["day"]["cost"] == pytest.approx(20.0)


# ---------------------------------------------------------------------- energy counted before the session


async def test_energy_counted_just_before_the_session_is_part_of_it(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await advance(hass, freezer, 600)
    await reading(fcq, 2.0)  # the first step, before the plug status in the same update
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 1200)
    await reading(fcq, 10.0)
    await fcq.set("soc", "66.67")
    await unplug(hass, freezer, fcq)
    assert st.last_session["cost"] == 30.0
    await set_cost(hass, 20.0, st.last_session["charge_id"])
    assert (st.cost_public, st.battery_value) == pytest.approx((20.0, 35.0))


async def test_energy_no_session_took_is_not_attached_to_a_charge(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await charge(hass, freezer, fcq)
    await advance(hass, freezer, 3600)
    await reading(fcq, 12.0)  # 2 kWh after the close, of unknown origin
    assert st.cost_public == pytest.approx(36.0)
    await set_cost(hass, 20.0, st.last_session["charge_id"])
    assert st.cost_public == pytest.approx(26.0)
    await advance(hass, freezer, 3600)
    await charge(hass, freezer, fcq, 5.0, "80")
    # The next charge does not take it either.
    assert st.public_charges[-1]["money"] == pytest.approx(15.0)


async def test_energy_counted_before_the_battery_had_a_value_makes_the_charge_not_correctable(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq, price_fixed=None, price_entity="input_number.home"))
    st = engine.state
    await advance(hass, freezer, 600)
    await reading(fcq, 2.0)
    hass.states.async_set("input_number.home", "0.5")  # the battery is valued now, with this energy
    await hass.async_block_till_done()
    assert st.battery_value is not None
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 1200)
    await reading(fcq, 10.0)
    await unplug(hass, freezer, fcq)
    assert st.last_session["charge_id"] is None
    assert st.public_charges == []


# ---------------------------------------------------------------------- other open costs


async def test_an_open_home_session_keeps_its_cost(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await charge(hass, freezer, fcq)
    public = st.last_session["charge_id"]
    await fcq.set("tracker", "home")
    await advance(hass, freezer, 3600)
    await plug(fcq)
    await advance(hass, freezer, 1200)
    await reading(fcq, 4.0)
    await set_cost(hass, 20.0, public)
    await unplug(hass, freezer, fcq)
    assert st.last_session["location"] == "home"
    assert st.last_session["cost"] == 2.0
    assert st.last_session["charge_id"] is None


async def test_a_correction_between_the_first_step_and_its_session(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await charge(hass, freezer, fcq)
    public = st.last_session["charge_id"]
    await fcq.set("tracker", "home")
    await advance(hass, freezer, 3600)
    await reading(fcq, 4.0)
    await set_cost(hass, 20.0, public)
    await fcq.set("evccstatus", "C")
    await unplug(hass, freezer, fcq)
    assert (st.last_session["kwh"], st.last_session["cost"]) == (4.0, 2.0)


# ---------------------------------------------------------------------- what cannot be corrected


async def test_a_price_without_a_value_leaves_the_charge_to_the_late_price(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq, public_price_entity=PUBLIC, public_price_fixed=None))
    st = engine.state
    st.battery_value = 15.0
    await charge(hass, freezer, fcq)
    assert st.last_session["charge_id"] is None
    assert st.last_session["unpriced_kwh"] == 10.0
    hass.states.async_set(PUBLIC, "2")
    await hass.async_block_till_done()
    assert st.cost_public == pytest.approx(20.0)


async def test_a_session_partly_billed_at_home_is_not_correctable(hass, fcq, freezer):
    entry = await setup(hass, fcq)
    engine = engine_of(entry)
    st = engine.state
    engine._last_valid.pop("tracker")  # the position is not known yet: billed as public
    await plug(fcq)
    await advance(hass, freezer, 600)
    await reading(fcq, 3.0)
    assert len(st.public_charges) == 1
    await fcq.set("tracker", "home")
    await advance(hass, freezer, 600)
    await reading(fcq, 6.0)
    assert st.charger_energy_home == pytest.approx(3.0)
    await unplug(hass, freezer, fcq)
    assert st.last_session["charge_id"] is None
    assert st.public_charges == []


async def test_a_session_from_an_older_version_is_not_correctable(hass, fcq, freezer, hass_storage):
    entry = await setup(hass, fcq)
    st = engine_of(entry).state
    await plug(fcq)
    await advance(hass, freezer, 600)
    await reading(fcq, 3.0)
    data = st.to_dict()
    del data["session"]["correctable"], data["public_charges"]
    old = EngineState.from_dict(data)
    assert old.session.correctable is False
    assert old.public_charges == []


async def test_refused_targets_change_nothing(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await charge(hass, freezer, fcq)
    closed = st.last_session["charge_id"]
    await advance(hass, freezer, 3600)
    await plug(fcq)
    await advance(hass, freezer, 600)
    await reading(fcq, 3.0)
    before = st.to_dict()
    with pytest.raises(ServiceValidationError, match="still open"):
        await set_cost(hass, 5.0, st.public_charges[-1]["id"])
    with pytest.raises(ServiceValidationError, match="No public charge"):
        await set_cost(hass, 5.0, "123")
    with pytest.raises(ServiceValidationError, match="No public charge"):
        await set_cost(hass, 5.0, start="2020-01-01T10:00:00+02:00")
    with pytest.raises(ServiceValidationError, match="UTC offset"):
        await set_cost(hass, 5.0, start="2026-12-01T10:00:00")
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(Exception):  # noqa: B017 - refused by the schema or the engine
            await set_cost(hass, bad, closed)
    with pytest.raises(Exception):  # noqa: B017 - no charge named
        await set_cost(hass, 5.0)
    await hass.config.async_update(currency="USD")
    with pytest.raises(ServiceValidationError, match="booked in EUR"):
        await set_cost(hass, 5.0, closed)
    assert st.to_dict() == before


async def test_found_by_its_start(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await charge(hass, freezer, fcq)
    start = dt_util.parse_datetime(st.last_session["start"]).replace(second=0, microsecond=0)
    await set_cost(hass, 20.0, start=dt_util.as_utc(start).isoformat())
    assert st.cost_public == pytest.approx(20.0)


async def test_an_old_charge_expires(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    await charge(hass, freezer, fcq)
    await advance(hass, freezer, timedelta(days=46).total_seconds())
    with pytest.raises(ServiceValidationError, match="No public charge"):
        await set_cost(hass, 5.0, st.last_session["charge_id"])
    assert st.cost_public == pytest.approx(30.0)


async def test_only_the_last_thirty_charges_are_kept(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    st = engine.state
    for _ in range(32):
        await charge(hass, freezer, fcq, 1.0, "50")
        await advance(hass, freezer, 3600)
    assert len(st.public_charges) == 30
    assert st.public_charges[-1]["id"] == st.last_session["charge_id"]


# ---------------------------------------------------------------------- restarts and the trip log


async def test_a_correction_after_a_restart(hass, fcq, freezer):
    entry = await setup(hass, fcq)
    await charge(hass, freezer, fcq)
    await advance(hass, freezer, 3600)
    await drive(hass, freezer, fcq, "50", "1040")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    engine = engine_of(entry)
    before = engine.trip_log.records[-1]["cost"]
    await set_cost(hass, 20.0, engine.state.last_session["charge_id"])
    assert engine.state.cost_public == pytest.approx(20.0)
    assert engine.trip_log.records[-1]["cost"] < before


async def test_an_interrupted_correction_is_completed_at_the_next_start(hass, fcq, freezer, hass_storage):
    """The engine state is written at once; Home Assistant stops before the trip log is."""
    entry = await setup(hass, fcq)
    await charge(hass, freezer, fcq)
    await advance(hass, freezer, 3600)
    await drive(hass, freezer, fcq, "50", "1040")
    await advance(hass, freezer, 60)  # both stores written
    engine = engine_of(entry)
    key, log_key = f"{DOMAIN}.{entry.entry_id}", f"{DOMAIN}.{entry.entry_id}.trip_log"
    old_cost = hass_storage[log_key]["data"]["trips"][-1]["cost"]
    await set_cost(hass, 20.0, engine.state.last_session["charge_id"])
    new_cost = engine.trip_log.records[-1]["cost"]
    assert new_cost < old_cost
    assert hass_storage[key]["data"]["cost_public"] == pytest.approx(20.0)
    assert hass_storage[log_key]["data"]["trips"][-1]["cost"] == old_cost
    engine_data = hass_storage[key]["data"]
    log_data = {**hass_storage[log_key]["data"], "trips": [{**r, "cost": old_cost} for r in hass_storage[log_key]["data"]["trips"]]}
    await hass.config_entries.async_unload(entry.entry_id)
    hass_storage[key]["data"], hass_storage[log_key]["data"] = engine_data, log_data
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert engine_of(entry).trip_log.records[-1]["cost"] == new_cost
    # Once the log has it, a later start leaves its rows alone.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert engine_of(entry).state.trip_cost_fixes == []


async def test_a_correction_looks_up_no_address(hass, fcq, freezer):
    engine = engine_of(await setup(hass, fcq))
    await charge(hass, freezer, fcq)
    await advance(hass, freezer, 3600)
    await drive(hass, freezer, fcq, "50", "1040")
    calls = []
    engine.trip_log.add_listener(lambda: calls.append(1))
    revision = engine.trip_log.revision
    await set_cost(hass, 20.0, engine.state.last_session["charge_id"])
    assert calls == []
    assert engine.trip_log.revision > revision  # open cards still reload
