"""The trip log: every finished trip with where it started and ended, kept in its own store.

The car reports its position only while parked, so a trip has a start and an end position and
sometimes a stop in between; the road driven is not known. Positions stay out of the engine state,
so they never reach the diagnostics download or the trip events.
"""

from __future__ import annotations

import bisect
from collections.abc import Callable
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

TRIP_LOG_VERSION = 1
# About 300 bytes a trip: some 3 MB, several years of driving.
TRIP_LOG_MAX = 10000
SAVE_DELAY_S = 10
# A trip of the engine's short list and a logged trip are the same when their ends are this close.
MATCH_S = 5.0
# A parked position this soon after a trip, before the ignition is on again, is where the trip ended.
LATE_POSITION_S = 1800
COORD_DIGITS = 5

Position = list[float]
Record = dict[str, Any]


def signal_trip_log(entry_id: str) -> str:
    """Dispatcher signal sent with the new revision whenever the log changes."""
    return f"{DOMAIN}_{entry_id}_trip_log"


def position_of(state: State | None) -> Position | None:
    """[latitude, longitude] of a tracker state, or None when it has no usable position."""
    if state is None:
        return None
    lat, lon = state.attributes.get("latitude"), state.attributes.get("longitude")
    for value in (lat, lon):
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return [round(float(lat), COORD_DIGITS), round(float(lon), COORD_DIGITS)]


def _round(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


def build_record(
    *,
    start_ts: float | None,
    end_ts: float,
    km: float,
    minutes: int | None,
    kwh: float | None,
    cost: float | None,
    speed: int | None,
    temp: float | None,
    pred: float | None,
    soc_start: float | None,
    soc_end: float | None,
    odo_start: float | None,
    odo_end: float | None,
    start_pos: Position | None,
    via: list[Position],
    end_pos: Position | None,
) -> Record:
    """A log record. Positions seen during the trip that equal its start or end are left out."""
    stops = [list(p) for p in via]
    if end_pos is None and stops:
        # No position at the end: the last one seen is where the car stopped.
        end_pos = stops.pop()
    while stops and stops[-1] == end_pos:
        stops.pop()
    while stops and stops[0] == start_pos:
        stops.pop(0)
    return {
        "id": int(end_ts),
        "start": start_ts,
        "end": end_ts,
        "km": round(km, 1),
        "min": minutes,
        "kwh": _round(kwh, 3),
        "cost": _round(cost, 4),
        "speed": speed,
        "temp": temp,
        "pred": pred,
        "soc_start": soc_start,
        "soc_end": soc_end,
        "odo_start": _round(odo_start, 1),
        "odo_end": _round(odo_end, 1),
        "from": start_pos,
        "to": end_pos,
        "via": stops,
    }


def record_from_trip(trip: dict[str, Any]) -> Record | None:
    """A log record, without positions, from an entry of the engine's short trip list."""
    end, km = trip.get("end_ts"), trip.get("km")
    if not isinstance(end, int | float) or not isinstance(km, int | float):
        return None
    minutes = trip.get("min")
    record = build_record(
        start_ts=end - minutes * 60 if isinstance(minutes, int | float) else None,
        end_ts=float(end),
        km=float(km),
        minutes=minutes,
        kwh=trip.get("kwh"),
        cost=None,
        speed=trip.get("speed"),
        temp=trip.get("temp"),
        pred=trip.get("pred"),
        soc_start=None,
        soc_end=None,
        odo_start=None,
        odo_end=None,
        start_pos=None,
        via=[],
        end_pos=None,
    )
    # The list keeps whole minutes: the start time is approximate.
    record["start_approx"] = record["start"] is not None
    for key in ("drive_s", "gap_s", "stop_gap_s"):
        if key in trip:
            record[key] = trip[key]
    return record


class TripLog:
    """The stored log of one vehicle, oldest trip first."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._store: Store[dict[str, Any]] = Store(hass, TRIP_LOG_VERSION, f"{DOMAIN}.{entry_id}.trip_log")
        self.records: list[Record] = []
        self._ends: list[float] = []
        # The engine's cost correction the rows include (EngineState.cost_revision).
        self.cost_revision = 0
        # Changes on every change, also across restarts, so a page can tell its copy is stale.
        self.revision = dt_util.utcnow().timestamp()
        # Called on every change of the records (not when only the revision is bumped).
        self._listeners: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        """Read the stored log."""
        data = await self._store.async_load() or {}
        records = [dict(r) for r in data.get("trips") or [] if isinstance(r, dict) and isinstance(r.get("end"), int | float)]
        self.records = sorted(records, key=lambda r: r["end"])[-TRIP_LOG_MAX:]
        self._ends = [r["end"] for r in self.records]
        self.cost_revision = int(data.get("cost_revision") or 0)

    def find(self, end_ts: float) -> Record | None:
        """The record whose trip ended within MATCH_S of end_ts."""
        i = bisect.bisect_left(self._ends, end_ts - MATCH_S)
        if i < len(self.records) and abs(self.records[i]["end"] - end_ts) <= MATCH_S:
            return self.records[i]
        return None

    def parked_position(self, odometer: float | None) -> Position | None:
        """Only a confirmed endpoint of the immediately preceding drive can supply a start."""
        if not self.records or odometer is None:
            return None
        last = self.records[-1]
        if last.get("to_confirmed") and last.get("odo_end") == round(odometer, 1) and last.get("to"):
            return list(last["to"])
        return None

    def add(self, record: Record) -> None:
        """Add a finished trip; a record for the same trip is replaced."""
        existing = self.find(record["end"])
        if existing is not None:
            i = self.records.index(existing)
            del self.records[i]
            del self._ends[i]
        i = bisect.bisect_right(self._ends, record["end"])
        self.records.insert(i, record)
        self._ends.insert(i, record["end"])
        if len(self.records) > TRIP_LOG_MAX:
            del self.records[: len(self.records) - TRIP_LOG_MAX]
            self._ends = [r["end"] for r in self.records]
        self.changed()

    def seed(self, trips: list[dict[str, Any]]) -> int:
        """Add the trips of the engine's short list that the log does not have. Returns how many."""
        added = 0
        for trip in trips:
            record = record_from_trip(trip)
            if record is None or self.find(record["end"]) is not None:
                continue
            i = bisect.bisect_right(self._ends, record["end"])
            self.records.insert(i, record)
            self._ends.insert(i, record["end"])
            added += 1
        if added:
            self.records = self.records[-TRIP_LOG_MAX:]
            self._ends = [r["end"] for r in self.records]
            self.changed()
        return added

    def query(self, start: float | None = None, end: float | None = None) -> list[Record]:
        """Trips that ended in [start, end)."""
        lo = bisect.bisect_left(self._ends, start) if start is not None else 0
        hi = bisect.bisect_left(self._ends, end) if end is not None else len(self.records)
        return self.records[lo:hi]

    def index(self) -> list[list[float]]:
        """[end, km] of every trip: enough to find the days with trips."""
        return [[r["end"], r["km"]] for r in self.records]

    def changed(self) -> None:
        """Save soon and tell listeners and subscribers."""
        for listener in list(self._listeners):
            listener()
        self.costs_changed()

    def costs_changed(self) -> None:
        """Save soon and tell subscribers: only costs changed, no place to look up."""
        self._store.async_delay_save(self._data, SAVE_DELAY_S)
        self.notify()

    def set_cost_revision(self, revision: int) -> None:
        """The rows now include the engine's corrections up to revision."""
        self.cost_revision = revision
        self.costs_changed()

    def notify(self) -> None:
        """A new revision for subscribers (open cards reload), without a change of the records."""
        self.revision = max(dt_util.utcnow().timestamp(), self.revision + 0.001)
        async_dispatcher_send(self.hass, signal_trip_log(self.entry_id), self.revision)

    def add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call listener() on every change of the records; returns the function that removes it."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def _data(self) -> dict[str, Any]:
        return {"trips": self.records, "cost_revision": self.cost_revision}

    async def async_flush(self) -> None:
        """Write now; replaces a pending delayed save."""
        await self._store.async_save(self._data())


async def async_remove_trip_log(hass: HomeAssistant, entry_id: str) -> None:
    """Delete a vehicle's stored log."""
    await Store(hass, TRIP_LOG_VERSION, f"{DOMAIN}.{entry_id}.trip_log").async_remove()


@callback
def async_subscribe_trip_log(
    hass: HomeAssistant, entry_id: str, cb: Callable[[float], None]
) -> CALLBACK_TYPE:
    """Call cb(revision) on every change of a vehicle's log, also after the entry was reloaded."""
    return async_dispatcher_connect(hass, signal_trip_log(entry_id), cb)
