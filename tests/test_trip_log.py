"""Tests for the trip log: positions, late corrections, seeding, storage and access over the WebSocket API."""

import json
from unittest.mock import patch

import pytest
from homeassistant.core import State
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry

from custom_components.ford_ev import trip_log as trip_log_module
from custom_components.ford_ev.const import DOMAIN
from custom_components.ford_ev.trip_log import TripLog, build_record, position_of, record_from_trip

from .conftest import async_setup_ford_ev
from .test_costs_trips import _store
from .test_engine import advance, capture, engine_of

# Made-up places.
A = {"latitude": 10.0, "longitude": 20.0}
B = {"latitude": 10.01, "longitude": 20.01}
C = {"latitude": 10.02, "longitude": 20.02}
PA, PB, PC = [10.0, 20.0], [10.01, 20.01], [10.02, 20.02]
PRICED = {"price_fixed": 1.0, "ac_loss_pct": 0}


def log_of(entry):
    return engine_of(entry).trip_log.records


def device_id(hass):
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device.id


async def setup_at(hass, fcq, pos=A, options=None):
    await fcq.set("tracker", "home", pos)
    return await async_setup_ford_ev(hass, fcq, options=options if options is not None else PRICED)


async def drive_to(hass, freezer, fcq, minutes, odometer, pos, soc=None):
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, minutes * 60)
    await fcq.set("odometer", odometer)
    if soc is not None:
        await fcq.set("soc", soc)
    await fcq.set("ignitionstatus", "OFF")
    if pos is not None:
        await fcq.set("tracker", "not_home", pos)
    await advance(hass, freezer, 121)


# ---------------------------------------------------------------------- pure functions


def test_position_of():
    assert position_of(State("device_tracker.x", "home", {"latitude": 10.123456789, "longitude": 20.5})) == [10.12346, 20.5]
    assert position_of(State("device_tracker.x", "home", {"latitude": 0.0, "longitude": 0.0})) is None
    assert position_of(State("device_tracker.x", "home", {"latitude": True, "longitude": 1.0})) is None
    assert position_of(State("device_tracker.x", "home", {"latitude": 91.0, "longitude": 1.0})) is None
    assert position_of(State("device_tracker.x", "home", {})) is None
    assert position_of(None) is None


def test_build_record_leaves_out_positions_equal_to_start_or_end():
    common = dict(
        start_ts=1.0, end_ts=601.0, km=5.04, minutes=10, kwh=1.23456, cost=None, speed=30, temp=5.0, pred=1.0,
        soc_start=50.0, soc_end=48.0, odo_start=1000.0, odo_end=1005.0,
    )
    record = build_record(**common, start_pos=PA, via=[PA, PB, PC], end_pos=PC)
    assert record["via"] == [PB] and record["from"] == PA and record["to"] == PC
    assert record["km"] == 5.0 and record["kwh"] == 1.235 and record["id"] == 601
    # No end position: the last one seen during the trip is the end.
    assert build_record(**common, start_pos=PA, via=[PB, PC], end_pos=None)["to"] == PC


def test_record_from_short_list_has_no_positions_and_an_approximate_start():
    record = record_from_trip({"end_ts": 7200.0, "km": 12.0, "kwh": 2.0, "min": 20, "speed": 36, "temp": 4.0, "pred": 2.1})
    assert record["start"] == 6000.0 and record["start_approx"] is True
    assert record["from"] is None and record["to"] is None and record["cost"] is None and record["odo_end"] is None
    assert record_from_trip({"km": 1.0}) is None


async def test_query_index_cap_and_replace(hass):
    log = TripLog(hass, "x")
    with patch.object(trip_log_module, "TRIP_LOG_MAX", 3):
        for end in (500.0, 100.0, 300.0, 200.0, 400.0):
            log.add(record_from_trip({"end_ts": end, "km": end / 100}))
    assert [r["end"] for r in log.records] == [300.0, 400.0, 500.0]
    assert [r["end"] for r in log.query(300.0, 500.0)] == [300.0, 400.0]
    assert log.index() == [[300.0, 3.0], [400.0, 4.0], [500.0, 5.0]]
    # The same trip again (within a few seconds) replaces its record.
    log.add({**record_from_trip({"end_ts": 402.0, "km": 9.0})})
    assert [r["km"] for r in log.records] == [3.0, 9.0, 5.0]
    assert log.find(398.0)["km"] == 9.0 and log.find(410.0) is None


# ---------------------------------------------------------------------- capture


async def test_trip_logged_with_positions_battery_and_odometer(hass, fcq, freezer):
    entry = await setup_at(hass, fcq)
    got = capture(hass, entry.entry_id)
    await drive_to(hass, freezer, fcq, 30, "1030", B, soc="40")
    [record] = log_of(entry)
    assert record["from"] == PA and record["to"] == PB and record["via"] == []
    assert record["km"] == 30 and record["min"] == 30 and record["speed"] == 60
    assert record["kwh"] == pytest.approx(6.0) and record["cost"] == pytest.approx(6.0)
    assert record["soc_start"] == 50 and record["soc_end"] == 40
    assert record["odo_start"] == 1000 and record["odo_end"] == 1030
    assert record["end"] - record["start"] == pytest.approx(1800, abs=1)
    # Positions stay out of the last trip and of the event.
    last = engine_of(entry).state.last_trip
    assert not {"from", "to", "via"} & set(last)
    event = [g for g in got if g[1] == "trip_finished"][-1][2]
    assert "10.01" not in json.dumps(event)
    st = engine_of(entry).state
    assert st.trip_start_pos is None and st.trip_via == []


@pytest.mark.parametrize("tracker_first", [True, False])
async def test_short_stop_keeps_its_position_whatever_the_order(hass, fcq, freezer, tracker_first):
    entry = await setup_at(hass, fcq)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 600)
    await fcq.set("odometer", "1010")
    if tracker_first:
        await fcq.set("tracker", "not_home", B)
        await fcq.set("ignitionstatus", "OFF")
    else:
        await fcq.set("ignitionstatus", "OFF")
        await fcq.set("tracker", "not_home", B)
    await advance(hass, freezer, 60)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 300)
    await fcq.set("odometer", "1020")
    await fcq.set("ignitionstatus", "OFF")
    await fcq.set("tracker", "not_home", C)
    await advance(hass, freezer, 121)
    [record] = log_of(entry)
    assert (record["from"], record["via"], record["to"]) == (PA, [PB], PC)
    assert record["km"] == 20
    assert record["min"] == 16 and record["drive_s"] == pytest.approx(900)


async def test_missing_origin_uses_only_confirmed_previous_parked_position(hass, fcq, freezer):
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", None)
    log = engine_of(entry).trip_log
    assert log.parked_position(1010) is None
    await fcq.set("tracker", "not_home", B)
    assert log.parked_position(1011) is None
    await fcq.set("tracker", "unavailable")
    await drive_to(hass, freezer, fcq, 10, "1020", C)
    assert log.records[-1]["from"] == PB and log.records[-1]["to"] == PC


async def test_late_end_position_corrects_the_trip_until_the_car_moves(hass, fcq, freezer):
    entry = await setup_at(hass, fcq)
    # The position has not arrived when the trip is closed.
    await drive_to(hass, freezer, fcq, 10, "1010", None)
    assert log_of(entry)[-1]["to"] == PA
    await advance(hass, freezer, 600)
    revision = engine_of(entry).trip_log.revision
    await fcq.set("tracker", "not_home", B)
    assert log_of(entry)[-1]["to"] == PB
    assert engine_of(entry).trip_log.revision > revision
    # Ignition on without driving: a later position no longer belongs to the trip.
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 60)
    await fcq.set("ignitionstatus", "OFF")
    await advance(hass, freezer, 121)
    await fcq.set("tracker", "not_home", C)
    assert len(log_of(entry)) == 1 and log_of(entry)[-1]["to"] == PB


async def test_late_position_after_the_window_is_ignored(hass, fcq, freezer):
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await advance(hass, freezer, 1900)
    await fcq.set("tracker", "not_home", C)
    assert log_of(entry)[-1]["to"] == PB
    assert engine_of(entry).state.log_amend_end is None


async def test_late_energy_corrects_energy_cost_and_battery_at_the_end(hass, fcq, freezer):
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 30, "1030", B)
    assert log_of(entry)[-1]["kwh"] == 0 and log_of(entry)[-1]["soc_end"] == 50
    await advance(hass, freezer, 600)
    await fcq.set("soc", "45")
    record = log_of(entry)[-1]
    assert record["kwh"] == pytest.approx(3.0) and record["cost"] == pytest.approx(3.0) and record["soc_end"] == 45
    assert engine_of(entry).state.last_trip["kwh"] == pytest.approx(3.0)


async def test_capture_survives_a_restart_during_the_trip(hass, fcq, freezer):
    entry = await setup_at(hass, fcq)
    await fcq.set("ignitionstatus", "ON")
    await advance(hass, freezer, 300)
    await fcq.set("tracker", "not_home", B)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 300)
    await fcq.set("odometer", "1015")
    await fcq.set("ignitionstatus", "OFF")
    await fcq.set("tracker", "not_home", C)
    await advance(hass, freezer, 121)
    [record] = log_of(entry)
    assert (record["from"], record["via"], record["to"]) == (PA, [PB], PC)


# ---------------------------------------------------------------------- storage


async def test_existing_trips_are_seeded_once(hass, fcq, hass_storage):
    _store(hass_storage, "e1", {"trips": [
        {"end_ts": 1_000_000.0, "km": 12.0, "kwh": 2.0, "min": 20, "speed": 36, "temp": 4.0, "pred": 2.1},
        {"end_ts": 1_090_000.0, "km": 3.0, "kwh": None, "min": None, "speed": None, "temp": None, "pred": None},
    ]})
    entry = await async_setup_ford_ev(hass, fcq, entry_id="e1")
    assert [(r["km"], r["from"]) for r in log_of(entry)] == [(12.0, None), (3.0, None)]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(log_of(entry)) == 2


async def test_stored_log_is_loaded_and_not_duplicated_by_seeding(hass, fcq, hass_storage):
    record = build_record(
        start_ts=999_000.0, end_ts=1_000_002.0, km=12.0, minutes=16, kwh=2.0, cost=0.5, speed=45, temp=4.0, pred=2.1,
        soc_start=60.0, soc_end=56.0, odo_start=900.0, odo_end=912.0, start_pos=PA, via=[], end_pos=PB,
    )
    key = f"{DOMAIN}.e1.trip_log"
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": {"trips": [{**record, "backfill": True}]}}
    _store(hass_storage, "e1", {"trips": [{"end_ts": 1_000_000.0, "km": 12.0, "kwh": 2.0, "min": 16}]})
    entry = await async_setup_ford_ev(hass, fcq, entry_id="e1")
    [loaded] = log_of(entry)
    assert loaded["to"] == PB and loaded["backfill"] is True


async def test_log_is_written_on_stop_and_removed_with_the_entry(hass, fcq, freezer, hass_storage):
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    key = f"{DOMAIN}.{entry.entry_id}.trip_log"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[key]["data"]["trips"][0]["to"] == PB
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
    assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage


async def test_diagnostics_leave_out_positions(hass, fcq, freezer, hass_client):
    assert await async_setup_component(hass, "diagnostics", {})
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    await fcq.set("ignitionstatus", "ON")
    await fcq.set("tracker", "not_home", C)
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = json.dumps(diag)
    for pos in (PA, PB, PC):
        assert json.dumps(pos) not in text
    assert diag["state"]["trip_start_pos"] == "**REDACTED**"
    assert diag["trip_log"] == {"trips": 1}


async def test_diagnostics_leave_out_positions_of_a_drive_without_distance(hass, fcq, freezer, hass_client):
    assert await async_setup_component(hass, "diagnostics", {})
    entry = await setup_at(hass, fcq)
    await fcq.set("ignitionstatus", "ON")
    await fcq.set("tracker", "not_home", B)
    # The odometer has not caught up when the drive ends: it is kept until a later reading.
    await drive_to(hass, freezer, fcq, 10, "1000", C)
    record = engine_of(entry).state.provisional_trip
    assert (record["start_pos"], record["end_pos"]) == (PA, PC) and PB in record["via"]
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = json.dumps(diag)
    for pos in (PA, PB, PC):
        assert json.dumps(pos) not in text
    assert diag["state"]["provisional_trip"]["start_pos"] == "**REDACTED**"
    # Only the positions: the rest of the record is what a report needs.
    assert diag["state"]["provisional_trip"]["odo"] == record["odo"]


async def test_diagnostics_leave_out_the_position_kept_over_a_restart(hass, fcq, freezer, hass_client):
    assert await async_setup_component(hass, "diagnostics", {})
    entry = await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 10, "1010", B)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    record = engine_of(entry).state.provisional_trip
    assert record["downtime"] and record["start_pos"] == PB
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert json.dumps(PB) not in json.dumps(diag)


# ---------------------------------------------------------------------- WebSocket API


async def test_websocket_trips_index_and_range(hass, fcq, freezer, hass_ws_client):
    entry = await setup_at(hass, fcq)
    # Within the access token's lifetime; the socket is opened after the clock has moved.
    await drive_to(hass, freezer, fcq, 5, "1010", B)
    await advance(hass, freezer, 300)
    await drive_to(hass, freezer, fcq, 5, "1020", C)
    first, second = log_of(entry)
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "ford_ev/trips", "device_id": device_id(hass)})
    msg = await ws.receive_json()
    assert msg["success"] and [t["to"] for t in msg["result"]["trips"]] == [PB, PC]
    await ws.send_json_auto_id({"type": "ford_ev/trips", "device_id": device_id(hass), "start": second["end"] - 1, "end": second["end"] + 1})
    msg = await ws.receive_json()
    assert [t["id"] for t in msg["result"]["trips"]] == [second["id"]]
    await ws.send_json_auto_id({"type": "ford_ev/trip_index", "device_id": device_id(hass)})
    msg = await ws.receive_json()
    assert msg["result"]["trips"] == [[first["end"], 10.0], [second["end"], 10.0]]
    await ws.send_json_auto_id({"type": "ford_ev/trips", "device_id": "nope"})
    msg = await ws.receive_json()
    assert not msg["success"] and msg["error"]["code"] == "not_found"


async def test_websocket_needs_read_access_to_the_tracker(hass, fcq, hass_ws_client, hass_admin_user):
    await setup_at(hass, fcq)
    hass_admin_user.mock_policy({"entities": {"entity_ids": {"sensor.something_else": True}}})
    ws = await hass_ws_client(hass)
    for command in ("ford_ev/trips", "ford_ev/trip_index", "ford_ev/trip_log/subscribe"):
        await ws.send_json_auto_id({"type": command, "device_id": device_id(hass)})
        msg = await ws.receive_json()
        assert not msg["success"] and msg["error"]["code"] == "unauthorized", command


async def test_websocket_allows_a_user_who_may_read_the_tracker(hass, fcq, hass_ws_client, hass_read_only_access_token):
    await setup_at(hass, fcq)
    ws = await hass_ws_client(hass, hass_read_only_access_token)
    await ws.send_json_auto_id({"type": "ford_ev/trips", "device_id": device_id(hass)})
    msg = await ws.receive_json()
    assert msg["success"] and msg["result"]["trips"] == []


async def test_subscription_sends_a_new_revision_on_every_change(hass, fcq, hass_ws_client):
    entry = await setup_at(hass, fcq)
    log = engine_of(entry).trip_log
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "ford_ev/trip_log/subscribe", "device_id": device_id(hass)})
    assert (await ws.receive_json())["success"]
    first = (await ws.receive_json())["event"]["revision"]
    log.add(record_from_trip({"end_ts": 1_000_000.0, "km": 5.0}))
    added = (await ws.receive_json())["event"]["revision"]
    assert added > first
    # The entry is reloaded: the subscription follows the new engine.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    engine_of(entry).trip_log.records[-1]["to"] = PB
    engine_of(entry).trip_log.changed()
    revisions = []
    while not revisions or revisions[-1] <= added:
        revisions.append((await ws.receive_json())["event"]["revision"])
    assert revisions[-1] > added
