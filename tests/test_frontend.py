"""Tests for serving and registering the dashboard strategy."""

import hashlib
from pathlib import Path
from unittest.mock import call, patch

from homeassistant.setup import async_setup_component

from custom_components.ford_ev.const import DOMAIN

STRATEGY_URL = "/ford_ev/ford-ev-strategy.js"
STRATEGY_FILE = Path(__file__).parents[1] / "custom_components" / "ford_ev" / "frontend" / "ford-ev-strategy.js"
CARD_URL = "/ford_ev/ford-ev-trip-log.js"
CARD_FILE = STRATEGY_FILE.parent / "ford-ev-trip-log.js"


async def test_strategy_served(hass, hass_client, fcq):
    assert await async_setup_component(hass, DOMAIN, {})
    client = await hass_client()
    resp = await client.get(STRATEGY_URL)
    assert resp.status == 200
    assert "ll-strategy-dashboard-ford-ev" in await resp.text()


async def test_module_url_registered_when_frontend_loaded(hass):
    hass.config.components.add("frontend")
    with patch("custom_components.ford_ev.add_extra_js_url") as add:
        assert await async_setup_component(hass, DOMAIN, {})
    digest = hashlib.sha256(STRATEGY_FILE.read_bytes()).hexdigest()[:8]
    card_digest = hashlib.sha256(CARD_FILE.read_bytes()).hexdigest()[:8]
    assert add.call_args_list == [
        call(hass, f"{STRATEGY_URL}?v=0.6.13-{digest}"),
        call(hass, f"{CARD_URL}?v=0.6.13-{card_digest}"),
    ]


async def test_module_url_skipped_without_frontend(hass):
    with patch("custom_components.ford_ev.add_extra_js_url") as add:
        assert await async_setup_component(hass, DOMAIN, {})
    add.assert_not_called()


async def test_card_and_map_library_served(hass, hass_client, fcq):
    assert await async_setup_component(hass, DOMAIN, {})
    client = await hass_client()
    resp = await client.get(CARD_URL)
    assert resp.status == 200
    assert "ford-ev-trip-log-card" in await resp.text()
    resp = await client.get("/ford_ev/vendor/maplibre-gl.js")
    assert resp.status == 200
    assert "MapLibre GL JS" in (await resp.text())[:200]
