"""Read Home Assistant states as numbers in the integration's internal units (km, °C)."""

from __future__ import annotations

import math
from datetime import datetime

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfLength,
    UnitOfTemperature,
)
from homeassistant.core import State
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DistanceConverter, TemperatureConverter

_INVALID = (STATE_UNKNOWN, STATE_UNAVAILABLE, "", None)


def _number(value: object) -> float | None:
    if value in _INVALID:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    # "nan" and "inf" parse, but are no reading.
    return number if math.isfinite(number) else None


def state_number(state: State | None) -> float | None:
    """Return the numeric state, or None for missing, unknown, unavailable or non-numeric states."""
    if state is None:
        return None
    return _number(state.state)


def state_time(state: State | None) -> datetime | None:
    """Return a timestamp state as a time with its zone, or None. A time without an offset is taken
    as UTC: subtracting it from the time now would fail."""
    when = dt_util.parse_datetime(state.state) if state is not None else None
    if when is not None and when.tzinfo is None:
        when = when.replace(tzinfo=dt_util.UTC)
    return when


def state_soc(state: State | None) -> float | None:
    """Return a state of charge in %, or None as for state_number and also outside 0-100, which no
    battery reports."""
    value = state_number(state)
    return value if value is not None and 0 <= value <= 100 else None


def to_km(value: float, unit: str | None) -> float:
    """Convert a distance to km. A missing unit means km."""
    if unit is None or unit == UnitOfLength.KILOMETERS:
        return value
    return DistanceConverter.convert(value, unit, UnitOfLength.KILOMETERS)


def to_celsius(value: float, unit: str | None) -> float:
    """Convert a temperature to °C. A missing unit means °C."""
    if unit is None or unit == UnitOfTemperature.CELSIUS:
        return value
    return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)


def state_km(state: State | None) -> float | None:
    """Return a distance state in km."""
    value = state_number(state)
    if value is None:
        return None
    return to_km(value, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))


def state_celsius(state: State | None) -> float | None:
    """Return a temperature state in °C."""
    value = state_number(state)
    if value is None:
        return None
    return to_celsius(value, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))


def weather_celsius(state: State | None) -> float | None:
    """Return the current temperature of a weather entity in °C."""
    if state is None:
        return None
    value = _number(state.attributes.get("temperature"))
    if value is None:
        return None
    return to_celsius(value, state.attributes.get("temperature_unit"))
