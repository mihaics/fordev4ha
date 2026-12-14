"""Tests for the battery's first valuation after charges were paid for: found by the invariant tests."""

import pytest

from .conftest import async_setup_ford_ev
from .test_engine import advance, engine_of

AC = {"chargingType": "AC_BASIC"}


async def test_a_charge_paid_before_the_first_valuation_stays_in_the_battery(hass, fcq, freezer):
    entry = await async_setup_ford_ev(
        hass, fcq, options={"price_entity": "input_number.price", "public_price_fixed": 0.5, "ac_loss_pct": 0}
    )
    st = engine_of(entry).state
    await fcq.set("tracker", "not_home")
    await fcq.set("evccstatus", "C")
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.0, **AC})  # a baseline
    await advance(hass, freezer, 600)
    await fcq.set("elvehcharging", "CHARGING", {"chargerEnergyOutput": 0.6, **AC})  # 0.6 kWh at 0.50
    await fcq.set("soc", "51")
    assert st.cost == pytest.approx(0.3)
    assert st.battery_value is None  # the home price has no value yet
    hass.states.async_set("input_number.price", "0")  # the first home price: the battery is valued now
    await hass.async_block_till_done()
    # The energy the car came with, at the home price (0); the 0.6 kWh charged, at what it cost.
    assert st.battery_value == pytest.approx(0.3)
    assert st.battery_value + st.driving_cost == pytest.approx(st.cost)
