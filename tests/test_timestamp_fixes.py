"""Tests for a last refresh time reported without a time zone offset."""

from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service

from .conftest import async_setup_ford_ev
from .test_alerts import OPTS, PHONE, titles
from .test_costs_trips import state
from .test_engine import advance


async def test_a_last_refresh_without_an_offset_is_taken_as_utc(hass, fcq, freezer):
    freezer.move_to("2026-11-25 12:00:00+00:00")
    await async_setup_ford_ev(hass, fcq)
    await fcq.set("lastrefresh", "2026-11-25T10:00:00")
    await advance(hass, freezer, 61)
    # Two hours old, as UTC; read as local time it would be hours off.
    assert float(state(hass, "data_age").state) == pytest.approx(120.5, abs=1.0)


async def test_a_stale_last_refresh_without_an_offset_still_alerts(hass, fcq, freezer):
    calls = async_mock_service(hass, "notify", PHONE)
    stale = (dt_util.utcnow() - timedelta(hours=49)).replace(tzinfo=None).isoformat()
    await fcq.set("lastrefresh", stale)
    await async_setup_ford_ev(hass, fcq, options=OPTS)
    await advance(hass, freezer, 601)
    assert titles(calls) == ["No data from car"]
