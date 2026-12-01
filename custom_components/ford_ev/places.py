"""Street addresses for the trip log's positions, looked up on a Nominatim server (reverse geocoding).

Only while the option is on, and only for positions outside every Home Assistant zone: a place in a
zone is named after the zone and is never sent anywhere. Each place is looked up once and kept (also
"no address here", which is asked again after a month). One request at a time for all vehicles, at
least INTERVAL_S apart; on OpenStreetMap's public server at least PUBLIC_INTERVAL_S apart and at most
PUBLIC_DAILY_MAX a day, newest trips first, as its usage policy asks:
https://operations.osmfoundation.org/policies/nominatim/

The addresses are kept in their own store and stay out of the trip log records, the engine state and
the diagnostics download.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import CONF_GEOCODE_URL, CONF_REVERSE_GEOCODE, DEFAULT_GEOCODE_URL, DOMAIN, VERSION
from .trip_log import Position, Record, TripLog

_LOGGER = logging.getLogger(__name__)

PLACES_VERSION = 1
# About 11 m: a car parked again in the same spot, a few metres off, is the same place.
KEY_DIGITS = 4
USER_AGENT = f"ford_ev/{VERSION} (+https://github.com/mihaics/fordev4ha)"
PUBLIC_HOST = "nominatim.openstreetmap.org"
INTERVAL_S = 1.1
PUBLIC_INTERVAL_S = 2.0
PUBLIC_DAILY_MAX = 200
TIMEOUT_S = 10
# "No address here" is asked again after this long: the map is edited.
NO_ADDRESS_RETRY_S = 30 * 86400
# Server busy or unreachable: wait this long, doubled at each failure in a row.
BACKOFF_MIN_S = 60.0
BACKOFF_MAX_S = 3600.0
# Refused (blocked, or not a Nominatim server): nothing is asked for a day.
REFUSED_S = 86400.0
SAVE_DELAY_S = 10
# Open trip log cards are told at most this often while many places are looked up.
NOTIFY_EVERY_S = 10.0

_ROAD_KEYS = ("road", "pedestrian", "footway", "path", "cycleway", "square", "place")
_LOCALITY_KEYS = ("city", "town", "village", "hamlet", "municipality")
_SERVERS_KEY = f"{DOMAIN}_geocode_servers"
_PLACES_KEY = f"{DOMAIN}_places"

Zone = tuple[float, float, float]


def normalize_geocode_url(value: Any) -> str | None:
    """The server's base URL without a trailing / or /reverse; empty means the public server; None if invalid."""
    text = str(value or "").strip()
    if not text:
        return DEFAULT_GEOCODE_URL
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    path = parts.path.rstrip("/")
    if path.endswith("/reverse"):
        path = path[: -len("/reverse")]
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def place_key(pos: Position) -> str:
    """The place a position belongs to: latitude and longitude to KEY_DIGITS decimals."""
    lat, lon = (round(float(v), KEY_DIGITS) + 0.0 for v in pos)
    return f"{lat:.{KEY_DIGITS}f},{lon:.{KEY_DIGITS}f}"


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def format_address(data: Any) -> str | None:
    """A short address from a Nominatim jsonv2 answer: name, street and number, town."""
    if not isinstance(data, dict):
        return None
    address = data.get("address")
    if not isinstance(address, dict):
        address = {}
    road = next((_text(address.get(k)) for k in _ROAD_KEYS if _text(address.get(k))), "")
    number = _text(address.get("house_number"))
    street = f"{road} {number}" if road and number else road
    locality = next((_text(address.get(k)) for k in _LOCALITY_KEYS if _text(address.get(k))), "")
    name = _text(data.get("name"))
    if name.casefold() == road.casefold():
        name = ""
    parts: list[str] = []
    for part in (name, street, locality or _text(address.get("county"))):
        if part and all(part.casefold() != p.casefold() for p in parts):
            parts.append(part)
    if not parts:
        parts = [p.strip() for p in _text(data.get("display_name")).split(",") if p.strip()][:3]
    return ", ".join(parts) or None


def _distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance, as the trip log card computes it."""
    rad = math.pi / 180
    d_lat = (b[0] - a[0]) * rad
    d_lon = (b[1] - a[1]) * rad
    h = math.sin(d_lat / 2) ** 2 + math.cos(a[0] * rad) * math.cos(b[0] * rad) * math.sin(d_lon / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(min(1.0, h)))


def zones_of(hass: HomeAssistant) -> list[Zone]:
    """(latitude, longitude, radius) of every zone, passive ones included: the card names those too."""
    zones = []
    for state in hass.states.async_all("zone"):
        lat, lon = state.attributes.get("latitude"), state.attributes.get("longitude")
        if isinstance(lat, int | float) and isinstance(lon, int | float):
            radius = state.attributes.get("radius")
            zones.append((float(lat), float(lon), float(radius) if isinstance(radius, int | float) else 0.0))
    return zones


def in_zone(pos: Position, zones: list[Zone]) -> bool:
    """Whether the position is in any of the zones."""
    return any(_distance_m((pos[0], pos[1]), (lat, lon)) <= radius for lat, lon, radius in zones)


def _valid(pos: Any) -> bool:
    return (
        isinstance(pos, list | tuple)
        and len(pos) == 2
        and all(isinstance(v, int | float) and not isinstance(v, bool) for v in pos)
    )


@dataclass
class _Server:
    """What all vehicles share about one server: the next allowed request, back-off, today's count."""

    next_ts: float = 0.0
    busy: bool = False
    backoff_s: float = 0.0
    day: str = ""
    count: int = 0
    refused_logged: bool = False


class Places:
    """The addresses of one vehicle's logged positions."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, trip_log: TripLog, config: dict[str, Any]) -> None:
        self.hass = hass
        self.entry = entry
        self.trip_log = trip_log
        url = normalize_geocode_url(config.get(CONF_GEOCODE_URL))
        self.url = url or DEFAULT_GEOCODE_URL
        self.enabled = bool(config.get(CONF_REVERSE_GEOCODE)) and url is not None
        self.public = urlsplit(self.url).hostname == PUBLIC_HOST
        self._store: Store[dict[str, Any]] = Store(hass, PLACES_VERSION, f"{DOMAIN}.{entry.entry_id}.places")
        # place key -> {"a": address or None (no address there), "t": when it was looked up}
        self.cache: dict[str, dict[str, Any]] = {}
        self._changed = False
        self._pending: list[str] = []
        self._positions: dict[str, Position] = {}
        self._in_flight: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._timer: CALLBACK_TYPE | None = None
        self._notify_timer: CALLBACK_TYPE | None = None
        self._last_notify = 0.0
        self._unnotified = False
        self._started = False
        self._running = False
        self._unsubs: list[CALLBACK_TYPE] = []

    # ------------------------------------------------------------------ lifecycle

    async def async_load(self) -> None:
        """Read the stored addresses."""
        data = await self._store.async_load() or {}
        places = data.get("places")
        if isinstance(places, dict):
            self.cache = {k: dict(v) for k, v in places.items() if isinstance(v, dict) and "t" in v}

    @callback
    def async_start(self) -> None:
        """Look up the places not known yet once Home Assistant has started (its zones are loaded then)."""
        if not self.enabled:
            return
        self._running = True
        self.hass.data.setdefault(_PLACES_KEY, set()).add(self)
        self._unsubs.append(self.trip_log.add_listener(self._on_log_change))
        self._unsubs.append(async_at_started(self.hass, self._on_started))

    async def async_stop(self) -> None:
        """Stop looking up and save."""
        self._running = False
        self.hass.data.get(_PLACES_KEY, set()).discard(self)
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for timer in (self._timer, self._notify_timer):
            if timer is not None:
                timer()
        self._timer = self._notify_timer = None
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._changed:
            await self._store.async_save(self._data())

    def _data(self) -> dict[str, Any]:
        return {"places": self.cache}

    # ------------------------------------------------------------------ reading

    def address(self, pos: Any) -> str | None:
        """The address of a position, if known and the option is on."""
        if not self.enabled or not _valid(pos):
            return None
        entry = self.cache.get(place_key(pos))
        return entry.get("a") if entry else None

    def annotate(self, record: Record) -> Record:
        """A copy of a trip with the addresses of its places (from_addr, to_addr, via_addr); unchanged when off."""
        if not self.enabled:
            return record
        return {
            **record,
            "from_addr": self.address(record.get("from")),
            "to_addr": self.address(record.get("to")),
            "via_addr": [self.address(p) for p in record.get("via") or []],
        }

    # ------------------------------------------------------------------ finding what to look up

    @callback
    def _on_started(self, _hass: HomeAssistant) -> None:
        self._started = True
        self.scan()

    @callback
    def _on_log_change(self) -> None:
        if self._started:
            self.scan()

    def _known(self, key: str, now: float) -> bool:
        """Whether the place is known (also from another vehicle) and need not be asked again."""
        entry = self.cache.get(key)
        if entry is None:
            for other in self.hass.data.get(_PLACES_KEY, ()):
                if other is not self and key in other.cache:
                    entry = self.cache[key] = dict(other.cache[key])
                    self._changed = True
                    self._store.async_delay_save(self._data, SAVE_DELAY_S)
                    break
        if entry is None:
            return False
        return entry.get("a") is not None or now - float(entry.get("t") or 0) < NO_ADDRESS_RETRY_S

    @callback
    def scan(self) -> None:
        """Queue the logged places outside every zone that are not known, newest trip first."""
        if not self._running:
            return
        zones = zones_of(self.hass)
        now = dt_util.utcnow().timestamp()
        seen: set[str] = set()
        pending: list[str] = []
        positions: dict[str, Position] = {}
        for record in reversed(self.trip_log.records):
            for pos in (record.get("to"), *reversed(record.get("via") or []), record.get("from")):
                if not _valid(pos):
                    continue
                key = place_key(pos)
                if key in seen:
                    continue
                seen.add(key)
                if key == self._in_flight or self._known(key, now) or in_zone(pos, zones):
                    continue
                pending.append(key)
                positions[key] = [float(pos[0]), float(pos[1])]
        self._pending, self._positions = pending, positions
        if pending:
            self._schedule(0)

    # ------------------------------------------------------------------ looking up

    def _server(self) -> _Server:
        servers: dict[str, _Server] = self.hass.data.setdefault(_SERVERS_KEY, {})
        return servers.setdefault(self.url, _Server())

    def _schedule(self, delay: float) -> None:
        """Take the next step after delay seconds, unless a request is under way (it schedules the next)."""
        if not self._running or self._task is not None:
            return
        if self._timer is not None:
            self._timer()
        self._timer = async_call_later(self.hass, max(0.0, delay), self._step)

    @callback
    def _step(self, _now: Any = None) -> None:
        self._timer = None
        if not self._running or self._task is not None or not self._pending:
            return
        server = self._server()
        now = dt_util.utcnow().timestamp()
        if server.busy:
            # Another vehicle's request; it is short.
            self._schedule(INTERVAL_S)
            return
        if server.next_ts > now:
            self._schedule(min(server.next_ts - now, REFUSED_S))
            return
        today = dt_util.now().date()
        if server.day != today.isoformat():
            server.day, server.count = today.isoformat(), 0
        if self.public and server.count >= PUBLIC_DAILY_MAX:
            tomorrow = dt_util.start_of_local_day(today + timedelta(days=1)).timestamp()
            self._schedule(max(1.0, tomorrow - now))
            return
        key = self._pending.pop(0)
        pos = self._positions.pop(key)
        if self._known(key, now) or in_zone(pos, zones_of(self.hass)):
            self._schedule(0)
            return
        server.busy = True
        server.count += 1
        server.next_ts = now + (PUBLIC_INTERVAL_S if self.public else INTERVAL_S)
        self._in_flight = key
        self._task = self.entry.async_create_task(self.hass, self._lookup(key, pos), "ford_ev reverse geocoding", eager_start=False)

    async def _lookup(self, key: str, pos: Position) -> None:
        server = self._server()
        try:
            outcome, value = await self._request(key)
        finally:
            server.busy = False
            self._in_flight = None
            self._task = None
        if not self._running:
            return
        now = dt_util.utcnow().timestamp()
        if outcome == "found":
            server.backoff_s = 0.0
            server.refused_logged = False
            self.cache[key] = {"a": value, "t": round(now)}
            self._changed = True
            self._store.async_delay_save(self._data, SAVE_DELAY_S)
            self._unnotified = True
            self._notify(force=not self._pending)
        else:
            # Asked again later, first.
            self._pending.insert(0, key)
            self._positions[key] = pos
            if outcome == "refused":
                server.next_ts = max(server.next_ts, now + REFUSED_S)
                if not server.refused_logged:
                    server.refused_logged = True
                    _LOGGER.warning(
                        "Reverse geocoding: %s refused the request (%s); no addresses are looked up for a day",
                        urlsplit(self.url).hostname,
                        value,
                    )
            else:
                server.backoff_s = min(max(server.backoff_s * 2, BACKOFF_MIN_S), BACKOFF_MAX_S)
                wait = max(server.backoff_s, min(float(value or 0), BACKOFF_MAX_S))
                server.next_ts = max(server.next_ts, now + wait)
                _LOGGER.debug("Reverse geocoding failed; trying again in %.0f s", wait)
        self._schedule(0)

    async def _request(self, key: str) -> tuple[str, Any]:
        """("found", address or None), ("retry", seconds to wait or None) or ("refused", HTTP status)."""
        lat, lon = key.split(",")
        params = {"format": "jsonv2", "lat": lat, "lon": lon, "zoom": "18", "addressdetails": "1"}
        if self.hass.config.language:
            params["accept-language"] = self.hass.config.language
        session = async_get_clientsession(self.hass)
        try:
            async with asyncio.timeout(TIMEOUT_S):
                async with session.get(f"{self.url}/reverse", params=params, headers={"User-Agent": USER_AGENT}) as resp:
                    status = resp.status
                    if 400 <= status < 500 and status != 429:
                        # Blocked, or not a Nominatim server: asking again soon would not help.
                        return "refused", status
                    if status != 200:
                        retry_after = resp.headers.get("Retry-After", "")
                        return "retry", float(retry_after) if retry_after.isdigit() else None
                    data = await resp.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError):
            return "retry", None
        if not isinstance(data, dict):
            return "retry", None
        if "error" in data:
            # Nominatim's answer for a place without an address; any other error is the server's.
            if "unable to geocode" in str(data["error"]).lower():
                return "found", None
            return "retry", None
        return "found", format_address(data)

    # ------------------------------------------------------------------ telling the cards

    def _notify(self, force: bool = False) -> None:
        """Bump the trip log's revision so open cards load the new addresses, at most every NOTIFY_EVERY_S."""
        if not self._unnotified:
            return
        now = dt_util.utcnow().timestamp()
        wait = self._last_notify + NOTIFY_EVERY_S - now
        if force or wait <= 0:
            if self._notify_timer is not None:
                self._notify_timer()
                self._notify_timer = None
            self._unnotified = False
            self._last_notify = now
            self.trip_log.notify()
        elif self._notify_timer is None:
            self._notify_timer = async_call_later(self.hass, wait, self._on_notify_timer)

    @callback
    def _on_notify_timer(self, _now: Any) -> None:
        self._notify_timer = None
        if self._running:
            self._notify(force=True)


async def async_remove_places(hass: HomeAssistant, entry_id: str) -> None:
    """Delete a vehicle's stored addresses."""
    await Store(hass, PLACES_VERSION, f"{DOMAIN}.{entry_id}.places").async_remove()
