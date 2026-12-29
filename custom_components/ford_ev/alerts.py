"""Alert conditions and the notifier that turns engine events into notifications."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_time_change, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ALERT_DELAY_MIN,
    CONF_DASHBOARD_PATH,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_NOTIFY_ENTITIES,
    CONF_NOTIFY_SERVICES,
    CONF_REMINDER_TIME,
    CONF_STALE_NO_UPDATE_H,
    CONF_STALE_UNAVAILABLE_H,
    CONF_WEEKLY_DAY,
    CONF_WEEKLY_TIME,
    DOMAIN,
    WEEKDAYS,
)
from .engine import FordEvEngine, signal_event
from .notify import async_send
from .periods import period_start, period_value
from .units import state_km, state_number, state_time

EVENT_TYPES: dict[str, list[str]] = {
    "alert": ["unlocked", "open", "warning_light", "data_stale", "night_activity", "plug_in_reminder"],
    "charging": ["session_started", "charging_complete", "charging_stopped_early", "unplugged_while_charging"],
    "report": ["weekly_summary", "calibration", "trip_finished"],
}
NOTIFY_FOR: dict[str, str] = {
    "charging_complete": "charging",
    "charging_stopped_early": "charging",
    "unlocked": "unlocked",
    "open": "open",
    "plug_in_reminder": "plug_in_reminder",
    "warning_light": "warning_light",
    "data_stale": "data_stale",
    "night_activity": "night_activity",
    "weekly_summary": "weekly_summary",
    "calibration": "calibration",
}
STALE_CHECK_INTERVAL = timedelta(minutes=10)
_IGNORED_ATTRS = {"friendly_name", "icon", "unit_of_measurement", "device_class"}
_CLOSED = {"CLOSED", "INVALID", "UNKNOWN", "LOCKED"}
_FALSY = (False, None, 0, "0", "false", "False", "OFF", "off")


class DelayedCondition:
    """Fires once when a condition has held for a delay; re-arms when it clears.

    The armed flag lives in a dict owned by the engine, so it survives restarts.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        delay_s: float,
        predicate: Callable[[], bool | None],
        on_fire: Callable[[], None],
        armed: dict[str, bool],
        save: Callable[[], None],
    ) -> None:
        self.hass = hass
        self.name = name
        self.delay_s = delay_s
        self.predicate = predicate
        self.on_fire = on_fire
        self.armed = armed
        self.save = save
        self._timer: CALLBACK_TYPE | None = None

    @callback
    def evaluate(self) -> None:
        """Re-check the condition after an input changed.

        A predicate returns None while its inputs are not known yet (FCQ not loaded after a
        restart); that leaves the armed state untouched, so an alert is not repeated.
        """
        result = self.predicate()
        if result is None:
            return
        if result:
            if self.armed.get(self.name, True) and self._timer is None:
                self._timer = async_call_later(self.hass, self.delay_s, self._expired)
        else:
            self.cancel()
            if not self.armed.get(self.name, True):
                self.armed[self.name] = True
                self.save()

    @callback
    def cancel(self) -> None:
        """Stop a running timer."""
        if self._timer is not None:
            self._timer()
            self._timer = None

    @callback
    def _expired(self, _now: datetime) -> None:
        self._timer = None
        if self.predicate() is True and self.armed.get(self.name, True):
            self.armed[self.name] = False
            self.on_fire()
            self.save()


def _parse_time(value: str) -> time:
    parsed = dt_util.parse_time(value)
    if parsed is None:
        raise ValueError(f"invalid time {value}")
    return parsed


def in_window(now: time, start: time, end: time) -> bool:
    """now is inside [start, end), where the window may wrap past midnight."""
    if start <= end:
        return start <= now < end
    return now >= start or now < end


def _attrs(state: State | None) -> dict[str, Any]:
    if state is None:
        return {}
    return {k: v for k, v in state.attributes.items() if k not in _IGNORED_ATTRS}


def _part_name(key: str) -> str:
    """A door or window by FCQ's name (frontRight), in words: front right."""
    return re.sub(r"([A-Z])", r" \1", key).lower().replace("inner tailgate", "tailgate")


class AlertManager:
    """Watches alert conditions for one vehicle, raises events, and sends notifications."""

    def __init__(self, hass: HomeAssistant, engine: FordEvEngine, config: dict[str, Any]) -> None:
        self.hass = hass
        self.engine = engine
        self.config = config
        self._unsubs: list[CALLBACK_TYPE] = []
        armed = engine.state.alerts_armed
        self.delay_min = int(config[CONF_ALERT_DELAY_MIN])
        self.unavailable_h = int(config[CONF_STALE_UNAVAILABLE_H])
        self.no_update_h = int(config[CONF_STALE_NO_UPDATE_H])
        save = engine.save
        self._conditions = [
            DelayedCondition(hass, "unlocked", self.delay_min * 60, self._is_unlocked, self._fire_unlocked, armed, save),
            DelayedCondition(hass, "open", self.delay_min * 60, self._is_open, self._fire_open, armed, save),
            DelayedCondition(
                hass,
                "data_stale_unavailable",
                self.unavailable_h * 3600,
                self._soc_unavailable,
                self._fire_unavailable,
                armed,
                save,
            ),
        ]

    async def async_start(self) -> None:
        """Subscribe to events and inputs. Conditions are evaluated by async_evaluate."""
        self._unsubs.append(
            async_dispatcher_connect(self.hass, signal_event(self.engine.entry.entry_id), self._on_event)
        )
        self._unsubs.append(self.engine.async_add_fcq_listener(self._on_fcq_change))
        reminder = _parse_time(self.config[CONF_REMINDER_TIME])
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._on_reminder_time, hour=reminder.hour, minute=reminder.minute, second=reminder.second
            )
        )
        weekly = _parse_time(self.config[CONF_WEEKLY_TIME])
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._on_weekly_time, hour=weekly.hour, minute=weekly.minute, second=weekly.second
            )
        )
        self._unsubs.append(async_track_time_interval(self.hass, self._check_no_update, STALE_CHECK_INTERVAL))

    @callback
    def async_evaluate(self) -> None:
        """Evaluate every condition against the current state."""
        for condition in self._conditions:
            condition.evaluate()
        self.engine.save()

    async def async_stop(self) -> None:
        """Unsubscribe and stop timers."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for condition in self._conditions:
            condition.cancel()

    # ------------------------------------------------------------------ conditions

    # Predicates return None while an input has no known value yet.

    def _is_unlocked(self) -> bool | None:
        ignition = self.engine.last_valid("ignitionstatus")
        lock = self.engine.last_valid("doorlock")
        if ignition is None or lock is None:
            return None
        return ignition == "OFF" and lock == "UNLOCKED"

    def _is_open(self) -> bool | None:
        ignition = self.engine.last_valid("ignitionstatus")
        doors = self.engine.last_valid("doorstatus")
        windows = self.engine.last_valid("windowposition")
        if ignition is None or (doors is None and windows is None):
            return None
        return ignition == "OFF" and (doors == "Open" or windows == "Open")

    def _soc_unavailable(self) -> bool | None:
        state = self.engine.fcq_state("soc")
        if state is None:
            return None
        return state.state == "unavailable"

    @callback
    def _on_fcq_change(self, key: str, prev: str | None, new_state: State) -> None:
        for condition in self._conditions:
            condition.evaluate()
        if key == "indicators":
            self._check_indicators(prev, new_state)
        elif key in ("ignitionstatus", "tracker"):
            self._check_night(key, prev, new_state)
        self.engine.save()

    def _check_indicators(self, prev: str | None, new_state: State) -> None:
        new = state_number(new_state)
        old = state_number(State(new_state.entity_id, prev)) if prev is not None else None
        if new is None or old is None or new <= old:
            return
        active = [k for k, v in _attrs(new_state).items() if v not in _FALSY]
        self.engine.emit("alert", "warning_light", {"count": int(new), "indicators": active})

    def _check_night(self, key: str, prev: str | None, new_state: State) -> None:
        new = new_state.state
        if new in ("unknown", "unavailable", "Unsupported"):
            return
        start = _parse_time(self.config[CONF_NIGHT_START])
        end = _parse_time(self.config[CONF_NIGHT_END])
        now = dt_util.now()
        if not in_window(now.time(), start, end):
            return
        if key == "ignitionstatus" and prev == "OFF" and new != "OFF":
            reason = "ignition"
        elif key == "tracker" and prev == "home" and new != "home":
            reason = "left_home"
        else:
            return
        self.engine.emit("alert", "night_activity", {"reason": reason, "state": new, "time": now.strftime("%H:%M")})

    # ------------------------------------------------------------------ alert events

    def _fire_unlocked(self) -> None:
        doors = [k for k, v in _attrs(self.engine.fcq_state("doorlock")).items() if v == "UNLOCKED"]
        location = "home" if self.engine.is_home() else "away"
        self.engine.emit("alert", "unlocked", {"location": location, "doors": doors, "delay_min": self.delay_min})

    def _fire_open(self) -> None:
        doors = [
            k
            for k, v in _attrs(self.engine.fcq_state("doorstatus")).items()
            if isinstance(v, str) and v.upper() not in _CLOSED
        ]
        windows = [
            k
            for k, v in _attrs(self.engine.fcq_state("windowposition")).items()
            if isinstance(v, dict) and _float((v.get("doubleRange") or {}).get("upperBound")) > 0
        ]
        data = {
            "doors": doors,
            "windows": windows,
            "window_open": self.engine.last_valid("windowposition") == "Open",
            "delay_min": self.delay_min,
        }
        self.engine.emit("alert", "open", data)

    def _fire_unavailable(self) -> None:
        self.engine.emit("alert", "data_stale", {"reason": "unavailable", "hours": self.unavailable_h, "last_update": None})

    @callback
    def _check_no_update(self, _now: datetime) -> None:
        when = state_time(self.engine.fcq_state("lastrefresh"))
        if when is None:
            return
        armed = self.engine.state.alerts_armed
        stale = dt_util.utcnow() - when > timedelta(hours=self.no_update_h)
        if stale and armed.get("data_stale_no_update", True):
            armed["data_stale_no_update"] = False
            self.engine.emit(
                "alert",
                "data_stale",
                {"reason": "no_update", "hours": self.no_update_h, "last_update": dt_util.as_local(when).isoformat()},
            )
            self.engine.save()
        elif not stale and not armed.get("data_stale_no_update", True):
            armed["data_stale_no_update"] = True
            self.engine.save()

    @callback
    def _on_reminder_time(self, _now: datetime) -> None:
        engine = self.engine
        soc = state_number(engine.fcq_state("soc"))
        if not engine.is_home() or soc is None or engine.is_plugged():
            return
        if soc >= engine.state.settings.plug_in_reminder_soc:
            return
        engine.emit("alert", "plug_in_reminder", {"soc": soc, "range_km": state_km(engine.fcq_state("elveh"))})

    @callback
    def _on_weekly_time(self, now: datetime) -> None:
        if dt_util.as_local(now).weekday() != WEEKDAYS.index(self.config[CONF_WEEKLY_DAY]):
            return
        engine = self.engine
        totals = engine.totals()
        periods = engine.state.periods
        # Since the last summary, so it covers seven days whatever weekday it is sent on. The
        # first one has no earlier summary and covers the calendar week so far.
        since = engine.state.summary_totals

        def amount(counter: str) -> float | None:
            if since is None:
                return period_value(periods, "week", counter, totals)
            if counter not in since or counter not in totals:
                return None
            return totals[counter] - since[counter]

        def week(counter: str) -> float:
            return amount(counter) or 0.0

        km = week("odometer")
        used = week("energy_used")
        driving_cost = amount("driving_cost")
        consumption = used / km * 100 if km >= 10 else None
        # The days it covers: seven, unless a summary was missed (Home Assistant stopped) or the
        # day was changed. Nothing is scaled: the figures are those of the whole span.
        local_now = dt_util.as_local(now)
        if since is not None and since.get("ts") is not None:
            start = dt_util.as_local(dt_util.utc_from_timestamp(since["ts"])).date()
            days = max(1, round((now.timestamp() - since["ts"]) / 86400))
        else:
            snap = periods.snapshots.get("week")
            start = date.fromisoformat(snap.start) if snap is not None else period_start("week", local_now)
            days = max(1, (local_now.date() - start).days + 1)
        engine.state.summary_totals = {**totals, "ts": now.timestamp(), "last_km": km, "last_days": days}
        if consumption is not None:
            engine.state.summary_totals["last_consumption"] = consumption
        engine.save()
        engine.emit(
            "report",
            "weekly_summary",
            {
                "start": start.isoformat(),
                "end": local_now.date().isoformat(),
                "days": days,
                "km": km,
                "energy_used": used,
                "consumption": consumption,
                # The summary before this one, to compare with.
                "previous_km": since.get("last_km") if since else None,
                "previous_consumption": since.get("last_consumption") if since else None,
                "previous_days": since.get("last_days") if since else None,
                "charger_energy": week("charger_energy"),
                "charger_energy_home": week("charger_energy_home"),
                "cost": week("cost"),
                "driving_cost": driving_cost,
                "cost_per_100km": driving_cost / km * 100 if driving_cost is not None and km >= 10 else None,
                "soc": state_number(engine.fcq_state("soc")),
            },
        )

    # ------------------------------------------------------------------ notifier

    @callback
    def _on_event(self, _entity_key: str, event_type: str, data: dict[str, Any]) -> None:
        notify_key = NOTIFY_FOR.get(event_type)
        if notify_key is None or not self.engine.state.settings.notify.get(notify_key, False):
            return
        services = list(self.config.get(CONF_NOTIFY_SERVICES) or [])
        entities = list(self.config.get(CONF_NOTIFY_ENTITIES) or [])
        if not services and not entities:
            return
        title, message = build_notification(event_type, data, self.hass.config.currency)
        night = event_type == "night_activity"
        self.engine.entry.async_create_task(
            self.hass,
            async_send(
                self.hass,
                services,
                entities,
                title,
                message,
                tag=f"{DOMAIN}-{self.engine.entry.entry_id}-{event_type}",
                channel="Car alert" if night else "Car",
                high_priority=night,
                click_action=self.config.get(CONF_DASHBOARD_PATH) or None,
            ),
            f"{DOMAIN} notification",
        )


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _num(value: Any, fmt: str = ".0f") -> str:
    return format(value, fmt) if isinstance(value, int | float) else "?"


def _days(n: int) -> str:
    return f"{n} day" if n == 1 else f"{n} days"


def build_notification(event_type: str, data: dict[str, Any], currency: str) -> tuple[str, str]:
    """Title and message for an event: short and neutral."""
    if event_type in ("charging_complete", "charging_stopped_early"):
        title = "Charging complete" if event_type == "charging_complete" else "Charging stopped early"
        return title, (
            f"{_num(data.get('end_soc'))}% (target {_num(data.get('target'))}%), "
            f"{_num(data.get('range_km'))} km. {data.get('summary', '')}"
        )
    if event_type == "unlocked":
        where = "at home" if data.get("location") == "home" else "away from home"
        message = f"Unlocked for {data.get('delay_min')} min, {where}."
        if data.get("doors"):
            message += f" Doors: {', '.join(data['doors'])}."
        return "Car unlocked", message
    if event_type == "open":
        message = f"Open for {data.get('delay_min')} min."
        if data.get("doors"):
            message += f" Doors: {', '.join(map(_part_name, data['doors']))}."
        if data.get("windows"):
            message += f" Windows: {', '.join(map(_part_name, data['windows']))}."
        elif data.get("window_open"):
            message += " Windows: open."
        return "Car open", message
    if event_type == "plug_in_reminder":
        return "Plug-in reminder", (
            f"Battery {_num(data.get('soc'))}%, {_num(data.get('range_km'))} km, not plugged in."
        )
    if event_type == "warning_light":
        message = f"{data.get('count')} active."
        if data.get("indicators"):
            message += f" {', '.join(data['indicators'])}."
        return "Warning light", message
    if event_type == "data_stale":
        hours = data.get("hours")
        if data.get("reason") == "unavailable":
            return "No data from car", f"FordConnect Query unavailable for {hours} h."
        last = dt_util.parse_datetime(str(data.get("last_update") or ""))
        last_txt = last.strftime("%d.%m %H:%M") if last else "unknown"
        return "No data from car", f"No update for {hours} h, last {last_txt}."
    if event_type == "night_activity":
        if data.get("reason") == "ignition":
            return "Night activity", f"Ignition {data.get('state')} at {data.get('time')}."
        return "Night activity", f"Left home at {data.get('time')}."
    if event_type == "weekly_summary":
        message = ""
        if data.get("start") and data.get("end") and data.get("days") is not None:
            start, end = date.fromisoformat(data["start"]), date.fromisoformat(data["end"])
            message = f"{start:%d.%m}-{end:%d.%m} ({_days(data['days'])}): "
        message += f"{_num(data.get('km'))} km, {_num(data.get('energy_used'), '.1f')} kWh used"
        if data.get("consumption") is not None:
            message += f" ({_num(data['consumption'], '.1f')} kWh/100 km)"
        message += (
            f". Charged {_num(data.get('charger_energy'), '.1f')} kWh, "
            f"{_num(data.get('charger_energy_home'), '.1f')} kWh at home, "
            f"cost {_num(data.get('cost'), '.2f')} {currency}."
        )
        if data.get("driving_cost") is not None:
            message += f" Driving cost {_num(data['driving_cost'], '.2f')} {currency}"
            if data.get("cost_per_100km") is not None:
                message += f" ({_num(data['cost_per_100km'], '.2f')}/100 km)"
            message += "."
        if data.get("previous_km") is not None:
            message += f" Before: {_num(data['previous_km'])} km"
            if data.get("previous_days") is not None:
                message += f" in {_days(data['previous_days'])}"
            if data.get("previous_consumption") is not None:
                message += f", {_num(data['previous_consumption'], '.1f')} kWh/100 km"
            message += "."
        message += f" Battery {_num(data.get('soc'))}%."
        return "Weekly summary", message
    if event_type == "calibration":
        return "Range calibrated", str(data.get("summary", ""))
    return "EV", str(data)
