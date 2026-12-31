import json
import shutil
import subprocess
from unittest.mock import patch

import pytest
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

from custom_components.ford_ev.trips import driving_conditions

from .conftest import async_setup_ford_ev
from .test_costs_trips import _store, charge, state
from .test_engine import advance, engine_of
from .test_open_parts_card import STRATEGY
from .test_trip_log import B, drive_to, setup_at


def test_conditions_use_pooled_measurements_and_pair_only_available_predictions():
    trips = [
        {"km": 5, "speed": 20, "kwh": 0, "pred": 1},
        {"km": 15, "speed": 20, "kwh": 5, "pred": 5},
        {"km": 5, "speed": 20, "kwh": 1},
        {"km": 40, "speed": 70, "kwh": 8, "pred": 6},
        {"km": 19, "speed": 50, "kwh": 3, "pred": 4},
        {"km": 40, "speed": 50, "kwh": 3, "pred": 4, "gap_s": 1800},
        {"km": 20, "speed": None, "kwh": 2, "pred": 5},
    ]
    urban, long = driving_conditions(trips)
    assert (urban["condition"], urban["kwh100"], urban["model_error_pct"]) == ("urban", 24, 20)
    assert (long["condition"], long["kwh100"], long["model_error_pct"]) == ("long", 20, -25)


async def test_session_balance_across_upgrade_pending_close_and_log_eviction(hass, fcq, freezer, hass_storage):
    _store(hass_storage, "legacy", {"sessions_count": 1, "sessions_kwh": 8, "charger_energy": 10})
    entry = await async_setup_ford_ev(hass, fcq, entry_id="legacy")
    engine = engine_of(entry)
    with patch("custom_components.ford_ev.engine.SESSION_LOG_SIZE", 1):
        for start in (0.5, 3.5):
            await fcq.set("evccstatus", "C")
            await charge(fcq, (start, start + 3))
            if start == 0.5:
                engine.add_past_charge(dt_util.now(), 6, True, False, cost=7)
            await fcq.set("evccstatus", "B")
            attrs = state(hass, "charging_sessions").attributes
            assert attrs["open_kwh"] == 3 and attrs["unattributed_kwh"] == 2
            await advance(hass, freezer, 121)
    assert await hass.config_entries.async_reload(entry.entry_id)
    attrs = state(hass, "charging_sessions").attributes
    assert attrs["manual_kwh"] == 6 and attrs["open_kwh"] == 0
    assert attrs["unattributed_kwh"] == 2 and attrs["legacy_kwh"] == 8
    assert attrs["measured_kwh"] == 6 and attrs["estimated_kwh"] == 0
    [row] = attrs["session_log"]
    assert row["kwh"] == row["measured_kwh"] == 3 and row["end_seen"]
    assert "cost" not in row


@pytest.mark.skipif(shutil.which("node") is None, reason="dashboard requires Node")
async def test_dashboard_renders_driving_and_charging_data(hass, fcq, freezer):
    await setup_at(hass, fcq)
    await drive_to(hass, freezer, fcq, 60, "1025", B, soc="40")
    await fcq.set("evccstatus", "C")
    await charge(fcq, (0.5, 4))
    await fcq.set("evccstatus", "B")
    await advance(hass, freezer, 121)
    ids = {key: state(hass, key).entity_id for key in ("trips", "last_trip", "charging_sessions")}
    script = f"""
    import({json.dumps(STRATEGY.as_uri())}).then(m => {{
        const o = {json.dumps(ids)};
        console.log([m.tripMarkdown(o), m.tripStatsMarkdown(o), m.sessionMarkdown(o.charging_sessions)].join("\\n"));
    }});
    """
    template = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=30).stdout
    rendered = Template(template, hass).async_render(parse_result=False)
    assert "60 min elapsed" in rendered and "~60 min driving" in rendered
    assert "Urban | 25.0 | 24.0" in rendered
    assert "3.5 measured" in rendered and "| 3.5 | 0.0 | 3.5 |" in rendered
