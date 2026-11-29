"""Tests for the charging efficiency between the charger and the battery (model battery, estimated
energy) and for a charge whose first rise is reported before the plug status."""

import pytest

from .conftest import async_setup_ford_ev
from .test_costs_trips import state
from .test_engine import advance, engine_of

AC = {"chargingType": "AC_BASIC"}
PRICES = {"price_fixed": 0.30, "ac_loss_pct": 10}


def measured_efficiency(engine, charger=20.0, battery=18.0):
    """Earlier sessions measured 90 %."""
    engine.state.eff_charger_kwh, engine.state.eff_battery_kwh, engine.state.eff_sessions = charger, battery, 1


async def unplug(hass, freezer, fcq):
    await fcq.set("elvehcharging", "NOT_PLUGGED_IN")
    await fcq.set("evccstatus", "A")
    await advance(hass, freezer, 121)


async def test_partial_charge_fills_the_model_with_what_reached_the_battery(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)  # 50 %, the model at 30 kWh
    engine = engine_of(entry)
    measured_efficiency(engine)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    for kwh in (5.0, 10.0, 15.0, 20.0):
        await advance(hass, freezer, 1800)
        await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": kwh, **AC})
    await fcq.set("soc", "80")
    await unplug(hass, freezer, fcq)
    st = engine.state
    assert st.cost_home == pytest.approx(20 * 1.1 * 0.30)  # billed: the charger's 20 kWh and the losses
    assert st.model.model_energy == pytest.approx(48.0)  # the battery's 18 kWh
    assert float(state(hass, "model_soc").state) == pytest.approx(80.0)
    assert st.model.cycle_charged == pytest.approx(18.0)


async def test_charge_without_a_counter_costs_what_was_forecast(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)
    engine = engine_of(entry)
    measured_efficiency(engine)
    engine.state.settings.charge_target = 80.0  # 50 % to 80 %: 18 kWh into the battery
    engine.notify_listeners()
    await hass.async_block_till_done()
    forecast = float(state(hass, "charge_to_target_cost").state)
    assert forecast == pytest.approx(20 * 1.1 * 0.30)
    cost_before = engine.state.cost_home
    await fcq.set("evccstatus", "C")  # this car reports no charger energy
    await fcq.set("soc", "80")
    await unplug(hass, freezer, fcq)
    st = engine.state
    assert st.cost_home - cost_before == pytest.approx(forecast)
    assert st.last_session["kwh"] == pytest.approx(20.0)
    assert st.model.model_energy == pytest.approx(48.0)


@pytest.mark.parametrize("plug_status_first", [False, True])
async def test_first_rise_before_the_plug_status(hass, fcq, freezer, plug_status_first):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)
    await fcq.set("evccstatus", "B")  # plugged in, not charging yet
    await advance(hass, freezer, 3600)
    if plug_status_first:
        await fcq.set("evccstatus", "C")
        await fcq.set("soc", "55")
    else:
        await fcq.set("soc", "55")  # the charge has begun; the plug status follows
        await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 3600)
    await fcq.set("soc", "80")
    await unplug(hass, freezer, fcq)
    st = engine_of(entry).state
    assert st.last_session["kwh"] == pytest.approx(18.0)
    assert st.last_session["start_soc"] == 50
    assert st.cost_home == pytest.approx(18 * 1.1 * 0.30)


async def test_rise_and_fall_while_plugged_before_a_charge(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)
    await fcq.set("evccstatus", "B")
    await fcq.set("soc", "51")  # the estimate moves while waiting for the charge
    await advance(hass, freezer, 3600)
    await fcq.set("soc", "50")
    await advance(hass, freezer, 3600)
    await fcq.set("soc", "55")
    await fcq.set("evccstatus", "C")
    await fcq.set("soc", "80")
    await unplug(hass, freezer, fcq)
    assert engine_of(entry).state.last_session["kwh"] == pytest.approx(18.0)


async def test_calibration_counts_what_reached_the_battery(hass, fcq, freezer):
    await fcq.set("soc", "100")
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)  # the cycle starts full
    engine = engine_of(entry)
    measured_efficiency(engine)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 3600)
    await fcq.set("odometer", "1100")
    await fcq.set("soc", "70")  # 18 kWh used
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 3600)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})
    await advance(hass, freezer, 600)
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 3600)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 20.0, **AC})  # 18 kWh reached the battery
    await fcq.set("soc", "100")
    await advance(hass, freezer, 301)
    result = engine.state.model.last_result
    assert result is not None
    assert (result["charged_kwh"], result["used_kwh"]) == (pytest.approx(18.0), pytest.approx(18.0))
    assert engine.state.model.model_energy == pytest.approx(60.0)


async def test_model_cost_prices_a_battery_kwh(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)
    measured_efficiency(engine_of(entry))
    engine_of(entry).notify_listeners()
    await hass.async_block_till_done()
    prices = state(hass, "model_cost_per_100km").attributes["prices_per_kwh"]
    # The model's consumption is taken from the battery: a battery kWh costs the charger's 1.1 kWh / 0.9.
    assert prices["home"] == pytest.approx(round(0.30 * 1.1 / 0.9, 3))


async def test_first_rise_before_the_plug_status_across_a_restart(hass, fcq, freezer):
    entry = await async_setup_ford_ev(hass, fcq, options=PRICES)
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 3600)
    await fcq.set("soc", "55")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await fcq.set("evccstatus", "C")
    await advance(hass, freezer, 3600)
    await fcq.set("soc", "80")
    await unplug(hass, freezer, fcq)
    st = engine_of(entry).state
    assert (st.last_session["kwh"], st.last_session["start_soc"]) == (pytest.approx(18.0), 50)
