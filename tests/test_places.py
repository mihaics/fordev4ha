"""Tests for the trip log's addresses: what is looked up, when, how often, and what is kept."""

import json
import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry

from custom_components.ford_ev import places as places_module
from custom_components.ford_ev.const import DOMAIN, VERSION
from custom_components.ford_ev.places import format_address, normalize_geocode_url, place_key

from .conftest import VIN, async_setup_ford_ev
from .test_engine import advance, engine_of
from .test_trip_log import A, B, C, PRICED, device_id, drive_to, setup_at

URL = "https://nominatim.openstreetmap.org/reverse"
ON = {**PRICED, "reverse_geocode": True}
# B and C rounded to the 4 decimals sent.
KB, KC = "10.0100,20.0100", "10.0200,20.0200"


def answer(name, road, number, city):
    return {"name": name, "address": {"road": road, "house_number": number, "city": city}, "display_name": "x"}


def mock_place(aioclient_mock, key, **kwargs):
    lat, lon = key.split(",")
    aioclient_mock.get(f"{URL}?lat={lat}&lon={lon}", **kwargs)


def requested(aioclient_mock):
    return [f"{url.query['lat']},{url.query['lon']}" for _, url, _, _ in aioclient_mock.mock_calls]


@pytest.fixture
def home_zone(hass):
    hass.states.async_set("zone.home", "0", {"latitude": 10.0, "longitude": 20.0, "radius": 100, "friendly_name": "Home"})


# ---------------------------------------------------------------------- pure functions


def test_normalize_geocode_url():
    default = "https://nominatim.openstreetmap.org"
    assert normalize_geocode_url(None) == default
    assert normalize_geocode_url("  ") == default
    assert normalize_geocode_url(" https://geo.example.org/ ") == "https://geo.example.org"
    assert normalize_geocode_url("http://10.1.2.3:8080/nominatim/reverse?x=1") == "http://10.1.2.3:8080/nominatim"
    assert normalize_geocode_url("ftp://geo.example.org") is None
    assert normalize_geocode_url("geo.example.org") is None


def test_place_key_rounds_to_about_11_m():
    assert place_key([10.01004, 20.00996]) == "10.0100,20.0100"
    assert place_key([-0.00001, 0.0]) == "0.0000,0.0000"


def test_format_address():
    assert format_address(answer("Lidl", "Main Street", "10", "Springfield")) == "Lidl, Main Street 10, Springfield"
    # A name that is the road's, or the town's in another case, is not repeated.
    assert format_address(answer("Main Street", "Main Street", "", "Springfield")) == "Main Street, Springfield"
    assert format_address(answer("springfield", "", "", "Springfield")) == "springfield"
    # A house number without a road is left out; without a town, the county.
    assert format_address({"address": {"house_number": "42", "village": "Smallville"}}) == "Smallville"
    assert format_address({"address": {"road": "Route 7", "county": "North County"}}) == "Route 7, North County"
    assert format_address({"display_name": "A, , B, C, D", "address": {}}) == "A, B, C"
    assert format_address({"address": {}}) is None
    assert format_address(["not", "a", "dict"]) is None


# ---------------------------------------------------------------------- looking up


async def test_off_by_default_nothing_is_sent(hass, fcq, freezer, aioclient_mock, hass_ws_client, home_zone, hass_storage):
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 60)
    assert aioclient_mock.call_count == 0
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "ford_ev/trips", "device_id": device_id(hass)})
    [trip] = (await ws.receive_json())["result"]["trips"]
    assert "to_addr" not in trip
    assert await hass.config_entries.async_unload(entry.entry_id)
    # Nothing is written for a vehicle without addresses.
    assert f"{DOMAIN}.{entry.entry_id}.places" not in hass_storage


async def test_places_outside_zones_are_looked_up_once(hass, fcq, freezer, aioclient_mock, hass_ws_client, home_zone, hass_storage):
    mock_place(aioclient_mock, KB, json=answer("Lidl", "Main Street", "10", "Springfield"))
    entry = await setup_at(hass, fcq, options=ON)
    revision = engine_of(entry).trip_log.revision
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 3)
    # Home (the start) is in a zone: only the end is sent.
    assert requested(aioclient_mock) == [KB]
    _, url, _, headers = aioclient_mock.mock_calls[0]
    assert url.query["format"] == "jsonv2" and url.query["zoom"] == "18" and url.query["addressdetails"] == "1"
    assert url.query["accept-language"] == hass.config.language
    assert headers["User-Agent"] == f"ford_ev/{VERSION} (+https://github.com/mihaics/fordev4ha)"
    log = engine_of(entry).trip_log
    assert log.revision > revision
    # The address is kept apart from the trip log.
    assert "to_addr" not in log.records[0]
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "ford_ev/trips", "device_id": device_id(hass)})
    [trip] = (await ws.receive_json())["result"]["trips"]
    assert trip["from_addr"] is None and trip["to_addr"] == "Lidl, Main Street 10, Springfield" and trip["via_addr"] == []
    # Back home and a restart: nothing new to look up.
    await drive_to(hass, freezer, fcq, 10, "1020", A)
    await advance(hass, freezer, 3)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 3)
    assert aioclient_mock.call_count == 1
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}.places"]["data"]["places"]
    assert stored[KB]["a"] == "Lidl, Main Street 10, Springfield"


async def test_existing_trips_are_looked_up_newest_first_one_at_a_time(hass, fcq, freezer, aioclient_mock, home_zone):
    mock_place(aioclient_mock, KB, json=answer("", "B Street", "1", "Springfield"))
    mock_place(aioclient_mock, KC, json=answer("", "C Street", "2", "Springfield"))
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await drive_to(hass, freezer, fcq, 10, "1020", C)
    assert aioclient_mock.call_count == 0
    hass.config_entries.async_update_entry(entry, options=ON)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await advance(hass, freezer, 0.1)
    assert requested(aioclient_mock) == [KC]
    # OpenStreetMap's server: 2 s between requests.
    await advance(hass, freezer, 1)
    assert aioclient_mock.call_count == 1
    await advance(hass, freezer, 1.5)
    assert requested(aioclient_mock) == [KC, KB]
    places = engine_of(entry).places
    assert places.address([10.02, 20.02]) == "C Street 2, Springfield"
    assert places.address([10.01, 20.01]) == "B Street 1, Springfield"


async def test_positions_in_any_zone_are_never_sent(hass, fcq, freezer, aioclient_mock, home_zone):
    hass.states.async_set("zone.work", "0", {"latitude": 10.01, "longitude": 20.01, "radius": 50, "passive": True})
    await setup_at(hass, fcq, options=ON)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 3)
    assert aioclient_mock.call_count == 0


async def test_no_address_is_kept_and_asked_again_after_a_month(hass, fcq, freezer, aioclient_mock, home_zone):
    mock_place(aioclient_mock, KB, json={"error": "Unable to geocode"})
    entry = await setup_at(hass, fcq, options=ON)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 3)
    places = engine_of(entry).places
    assert places.cache[KB]["a"] is None and places.address([10.01, 20.01]) is None
    log = engine_of(entry).trip_log
    log.changed()
    await advance(hass, freezer, 3)
    assert aioclient_mock.call_count == 1
    freezer.tick(timedelta(days=31))
    log.changed()
    await advance(hass, freezer, 3)
    assert aioclient_mock.call_count == 2


async def test_busy_server_is_asked_again_after_the_back_off(hass, fcq, freezer, aioclient_mock, home_zone):
    mock_place(aioclient_mock, KB, status=429, headers={"Retry-After": "120"})
    entry = await setup_at(hass, fcq, options=ON)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 1)
    assert aioclient_mock.call_count == 1
    aioclient_mock.clear_requests()
    mock_place(aioclient_mock, KB, json=answer("", "Main Street", "1", "Springfield"))
    # Retry-After (120 s) is longer than the first back-off (60 s).
    await advance(hass, freezer, 100)
    assert aioclient_mock.call_count == 0
    await advance(hass, freezer, 25)
    assert aioclient_mock.call_count == 1
    assert engine_of(entry).places.address([10.01, 20.01]) == "Main Street 1, Springfield"


async def test_unreachable_server_backs_off(hass, fcq, freezer, aioclient_mock, home_zone):
    mock_place(aioclient_mock, KB, exc=TimeoutError())
    await setup_at(hass, fcq, options=ON)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 1)
    assert aioclient_mock.call_count == 1
    await advance(hass, freezer, 50)
    assert aioclient_mock.call_count == 1
    await advance(hass, freezer, 15)
    assert aioclient_mock.call_count == 2
    # Twice the wait after the second failure in a row.
    await advance(hass, freezer, 100)
    assert aioclient_mock.call_count == 2
    await advance(hass, freezer, 25)
    assert aioclient_mock.call_count == 3


async def test_refusal_stops_lookups_for_a_day_and_is_logged_once(hass, fcq, freezer, aioclient_mock, home_zone, caplog):
    mock_place(aioclient_mock, KB, status=403)
    await setup_at(hass, fcq, options=ON)
    with caplog.at_level(logging.WARNING):
        await drive_to(hass, freezer, fcq, 10, "1010", B)
        await advance(hass, freezer, 1)
        assert aioclient_mock.call_count == 1
        await advance(hass, freezer, 23 * 3600)
        assert aioclient_mock.call_count == 1
        await advance(hass, freezer, 2 * 3600)
        assert aioclient_mock.call_count == 2
    assert len([r for r in caplog.records if "refused" in r.getMessage()]) == 1


async def test_public_server_daily_limit(hass, fcq, freezer, aioclient_mock, home_zone):
    mock_place(aioclient_mock, KB, json=answer("", "B Street", "1", "Springfield"))
    mock_place(aioclient_mock, KC, json=answer("", "C Street", "2", "Springfield"))
    freezer.move_to("2026-12-01T10:00:00+00:00")
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await drive_to(hass, freezer, fcq, 10, "1020", C)
    hass.config_entries.async_update_entry(entry, options=ON)
    with patch.object(places_module, "PUBLIC_DAILY_MAX", 1):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await advance(hass, freezer, 3600)
        assert requested(aioclient_mock) == [KC]
        await advance(hass, freezer, 24 * 3600)
        assert requested(aioclient_mock) == [KC, KB]


async def test_own_server_has_no_daily_limit(hass, fcq, freezer, aioclient_mock, home_zone):
    aioclient_mock.get("http://geo.example.org/nominatim/reverse", json=answer("", "Main Street", "1", "Springfield"))
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await drive_to(hass, freezer, fcq, 10, "1020", C)
    hass.config_entries.async_update_entry(entry, options={**ON, "geocode_url": "http://geo.example.org/nominatim/"})
    with patch.object(places_module, "PUBLIC_DAILY_MAX", 0):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await advance(hass, freezer, 1.2)
        await advance(hass, freezer, 1.2)
    assert aioclient_mock.call_count == 2


async def test_a_place_known_for_another_vehicle_is_not_asked_again(hass, fcq, fcq2, freezer, aioclient_mock, home_zone):
    mock_place(aioclient_mock, KB, json=answer("", "Main Street", "1", "Springfield"))
    await fcq.set("tracker", "home", A)
    await fcq2.set("tracker", "home", A)
    await async_setup_ford_ev(hass, fcq, options=ON)
    second = await async_setup_ford_ev(hass, fcq2, options=ON)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 3)
    await drive_to(hass, freezer, fcq2, 10, "1010", B)
    await advance(hass, freezer, 3)
    assert aioclient_mock.call_count == 1
    assert engine_of(second).places.address([10.01, 20.01]) == "Main Street 1, Springfield"


async def test_addresses_are_removed_with_the_entry_and_left_out_of_diagnostics(
    hass, fcq, freezer, aioclient_mock, home_zone, hass_storage, hass_client
):
    assert await async_setup_component(hass, "diagnostics", {})
    entry = await setup_at(hass, fcq, options={**ON, "geocode_url": "https://user:secret@geo.example.org"})
    aioclient_mock.get("https://user:secret@geo.example.org/reverse", json=answer("Lidl", "Main Street", "10", "Springfield"))
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 3)
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = json.dumps(diag)
    assert "Main Street" not in text and "secret" not in text
    assert diag["config"]["geocode_url"] == "**REDACTED**"
    key = f"{DOMAIN}.{entry.entry_id}.places"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[key]["data"]["places"]
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


# ---------------------------------------------------------------------- options


async def test_options_flow_checks_and_normalizes_the_server(hass, fcq):
    hass.states.async_set("sensor.outside", "5", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=VIN,
        data={"vin": VIN, "device_id": fcq.device_id, "battery_kwh": 60, "temperature_sensor": "sensor.outside", "weather_entity": None},
    )
    entry.add_to_hass(hass)
    base = {"battery_kwh": 60, "temperature_sensor": "sensor.outside", "reverse_geocode": True}
    with patch("custom_components.ford_ev.async_setup_entry", return_value=True):
        r = await hass.config_entries.options.async_init(entry.entry_id)
        r = await hass.config_entries.options.async_configure(r["flow_id"], {**base, "geocode_url": "geo.example.org"})
        assert r["errors"] == {"geocode_url": "invalid_geocode_url"}
        r = await hass.config_entries.options.async_configure(r["flow_id"], {**base, "geocode_url": "https://geo.example.org/reverse"})
        await hass.async_block_till_done()
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["reverse_geocode"] is True and entry.options["geocode_url"] == "https://geo.example.org"
    with patch("custom_components.ford_ev.async_setup_entry", return_value=True):
        r = await hass.config_entries.options.async_init(entry.entry_id)
        r = await hass.config_entries.options.async_configure(r["flow_id"], base)
        await hass.async_block_till_done()
    # Cleared: OpenStreetMap's server.
    assert entry.options["geocode_url"] == "https://nominatim.openstreetmap.org"
