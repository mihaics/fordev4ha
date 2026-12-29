"""The dashboard's text that names the open doors and windows, rendered by Home Assistant."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from homeassistant.helpers.template import Template

STRATEGY = Path(__file__).parent.parent / "custom_components/ford_ev/frontend/ford-ev-strategy.js"
DOORS, WINDOWS = "sensor.car_doorstatus", "sensor.car_windowposition"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="the text is built by JavaScript")


def render(hass, label, entity_id):
    script = f"import({json.dumps(STRATEGY.as_uri())}).then((m) => console.log(m.openMarkdown({json.dumps(label)}, {json.dumps(entity_id)})))"
    content = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=30).stdout
    return Template(content, hass).async_render(parse_result=False)


def window(percent):
    return {"doubleRange": {"lowerBound": percent, "upperBound": percent}}


async def test_the_open_window_is_named(hass):
    hass.states.async_set(WINDOWS, "Open", {
        "friendly_name": "Window position", "icon": "mdi:car-door",
        "frontLeft": window(0.0), "frontRight": window(100.0), "rearLeft": window(0.0), "rearRight": window(0.0),
    })
    assert render(hass, "Windows", WINDOWS) == "**Windows open:** front right"


async def test_every_open_door_is_named(hass):
    hass.states.async_set(DOORS, "Open", {
        "friendly_name": "Door status", "icon": "mdi:car-door",
        "frontLeft": "CLOSED", "rearLeft": "AJAR", "innerTailgate": "OPEN", "hood": "OPEN", "rearRight": "UNKNOWN",
    })
    assert render(hass, "Doors", DOORS) == "**Doors open:** rear left, tailgate, hood"


async def test_open_without_saying_which(hass):
    hass.states.async_set(WINDOWS, "Open", {"friendly_name": "Window position"})
    assert render(hass, "Windows", WINDOWS) == "**Windows open**"
