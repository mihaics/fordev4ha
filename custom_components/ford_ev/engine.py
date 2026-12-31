"""Per-vehicle engine: follows the FCQ entities, keeps the totals, sessions and range model.

All arithmetic lives in the pure modules (accounting, periods, range_model); this module wires
them to Home Assistant state changes and timers, persists the result, and signals entities.
"""

from __future__ import annotations

import contextlib
import logging
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .accounting import (
    SocAccountingState,
    apply_soc_change,
    charger_increment,
    consume_value,
    price_charge,
    seed_price,
    solar_at_power,
    used_share,
)
from .const import (
    CONF_BATTERY_KWH,
    CONF_CALIBRATE_AT_TARGET,
    CONF_FUEL_PRICE_ENTITY,
    CONF_HOUSE_LOAD_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_PUBLIC_PRICE_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    CONF_SOLAR_PRICE_ENTITY,
    CONF_TEMPERATURE_SENSOR,
    CONF_WEATHER_ENTITY,
    DOMAIN,
    merged_config,
)
from .discovery import FcqVehicle
from .fcq_locks import door_lock, fcq_coordinator
from .periods import PERIODS, period_start, roll_periods, seed_long_periods, set_distance_start
from .places import Places
from .pricing import SOLAR_WINDOW_MAX_S, PricingMixin
from .public_charges import MONEY, PublicChargesMixin
from .range_model import (
    FALLBACK_TEMP_C,
    MIN_TRIP_KM,
    MAX_TRIP_HOURS,
    SOC_FULL,
    CAPACITY_ESTIMATES_KEPT,
    RangeModelState,
    TripInput,
    account_trip,
    add_charge,
    calibrate,
    calibration_allowed,
    capacity_estimate,
    extend_trip,
    first_cycle_deficit,
    follow_car_soc,
    model_soc,
    seed_drive_factor,
    sync_full,
)
from .state import SESSION_LOG_SIZE, STORAGE_VERSION, ChargingSession, EngineState
from .trip_log import LATE_POSITION_S, Position, TripLog, build_record, position_of
from .trips import TRIP_LOG_SIZE, add_to, add_to_bin, below_soc_step, bin_key, speed_key, step_bound
from .units import state_celsius, state_km, state_soc, to_celsius, weather_celsius

_LOGGER = logging.getLogger(__name__)

SESSION_END_DELAY_S = 120
TRIP_END_DELAY_S = 120
# An odometer that goes back by more than this started again; less is a reading's rounding.
ODOMETER_BACK_KM = 1.0
# The car reports the state of charge later than the ignition: a drop this soon after a trip is the trip's.
TRIP_LATE_ENERGY_S = 1800
# An odometer this much above the last trip's end, before the ignition is on again, is that trip's.
ODO_AMEND_MIN_KM = 0.05
# Below this distance a trip's consumption is noise: 1 % of charge is several km.
MIN_TRIP_CONSUMPTION_KM = 5.0
MIN_SESSION_POWER_S = 300
# The state of charge is reported in whole percent at both ends of a session.
RECONCILE_TOLERANCE_POINTS = 1.5
CALIBRATION_DELAY_S = 300
LAST_SESSION_MAX_AGE = timedelta(hours=1)
SAVE_DELAY_S = 10
# A session's charger and battery energy are compared from this rise in state of charge on:
# the state of charge is in whole percent at both ends.
MIN_EFFICIENCY_POINTS = 20.0
# Shortest step of the charger counter that gives a charging power.
MIN_POWER_STEP_S = 120
# Outside these the state of charge jumped (it drifts and is corrected); the session is left out.
EFFICIENCY_BOUNDS_PCT = (75.0, 105.0)
# The car's entities change together, one poll apart: a counter step this soon before the plug
# status is in the same update.
SAME_UPDATE_S = 5.0
# The car sends updates every few minutes while it is driven. A silence this long with a trip open, at
# less than this speed over it, was a stop without a signal (an underground car park).
SILENT_STOP_S = 20 * 60
SILENT_STOP_KMH = 10.0
# Keys of a trip record that are bookkeeping, not part of what the trip_finished event reports.
_INTERNAL_TRIP_KEYS = ("end_ts", "bin", "speed_bin", "refresh")
# "Unsupported" is a transient FCQ value; it must not overwrite the last real value.
_INVALID = (STATE_UNKNOWN, STATE_UNAVAILABLE, "Unsupported")
# What the car's charging status says while it charges.
_CHARGING = ("IN_PROGRESS", "CHARGING")
# Energy owed while its price has no value. In the same entry, in the same billed kWh, tracking amounts
# say who holds the cost of that energy until the price arrives: kept_<key> the battery, open_<key>
# the open trip, to_<key>@<holder> parking ("parked"), the drive closed without distance ("prov"), the
# regeneration credit ("regen") or a logged trip ("trip|<end_ts>|<band>"). The rest has no known
# holder and goes to the cost of driving only. They are signed: regeneration can take more from a
# trip than it used. Entries stored before 0.6.18 have none until they owe more.
_OWED_ENERGY = ("grid_kwh", "solar_kwh", "public_kwh")
# Public charges whose cost can be set later keep the same amounts, and the money booked with them.
_FOLLOWED = (*_OWED_ENERGY, MONEY)


def _tracking(key: str) -> bool:
    return key.startswith(("kept_", "open_", "to_"))


def _merge_profile(into: dict[str, list[float]], add: dict[str, list[float]]) -> None:
    """Add a solar surplus profile ({level: [seconds, kWh]}) to another."""
    for level, (seconds, kwh) in add.items():
        entry = into.setdefault(level, [0.0, 0.0])
        entry[0] += seconds
        entry[1] += kwh


def _holder_key(key: str, holder: str) -> str:
    if holder == "kept":
        return f"kept_{key}"
    if holder == "open":
        return f"open_{key}"
    return f"to_{key}@{holder}"


def signal_update(entry_id: str) -> str:
    """Dispatcher signal sent whenever engine state or an input changed."""
    return f"{DOMAIN}_{entry_id}_update"


def signal_event(entry_id: str) -> str:
    """Dispatcher signal for events: (entity_key, event_type, data)."""
    return f"{DOMAIN}_{entry_id}_event"


def _valid(state: State | None) -> bool:
    return state is not None and state.state not in _INVALID


class FordEvEngine(PublicChargesMixin, PricingMixin):
    """Engine for one configured vehicle."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, vehicle: FcqVehicle) -> None:
        self.hass = hass
        self.entry = entry
        self.vehicle = vehicle
        self.config = merged_config(entry)
        self.state = EngineState.new()
        self.first_start = False
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.trip_log = TripLog(hass, entry.entry_id)
        self.places = Places(hass, entry, self.trip_log, self.config)
        self._key_of = {entity_id: key for key, entity_id in vehicle.entities.items()}
        self._last_valid: dict[str, str] = {}
        self._unsubs: list[CALLBACK_TYPE] = []
        self._session_end_timer: CALLBACK_TYPE | None = None
        self._trip_end_timer: CALLBACK_TYPE | None = None
        self._calibration_timer: CALLBACK_TYPE | None = None
        self.forecast_tomorrow_c: float | None = None
        self._loaded = False
        self._fcq_listeners: list[Callable[[str, str | None, State], None]] = []
        # The lock state worked out from FCQ's data, which replaces FCQ's lock sensor once found,
        # and the FCQ coordinator followed for it.
        self._lock: State | None = None
        self._lock_coordinator: Any = None
        self._lock_unsub: CALLBACK_TYPE | None = None
        # Time and power of the last solar change; the surplus added up is in the state.
        self._solar_last_ts = 0.0
        self._solar_kw = 0.0
        # An odometer reading that went back, held until the next one confirms it; not persisted.
        self._odometer_drop: float | None = None
        # The step's surplus, split where a price changed; not persisted.
        self._solar_parts: list[tuple[float, dict[str, list[float]]]] | None = None
        # Power of the running charge, from the last step of the charger counter; not persisted.
        self.charging_power_kw: float | None = None
        # The last change of the charger counter while no session was open, with the totals
        # before it; not persisted.
        self._free_step: dict[str, Any] | None = None
        # Times of the car's last two updates (its refresh time changes with each).
        self._refresh_last: float | None = None
        self._refresh_prev: float | None = None
        # The car's own refresh time of the update before its last one.
        self._refresh_before: str | None = None
        self._silence_timer: CALLBACK_TYPE | None = None
        # Amounts owed by the counter step being booked, while no session is open.
        self._owed_now: list[tuple[str, dict[str, float]]] | None = None
        # Window over which the charging power is measured: its start and the energy since.
        self._power_since: float | None = None
        self._power_kwh = 0.0

    # ------------------------------------------------------------------ lifecycle

    @property
    def capacity_kwh(self) -> float:
        """Usable battery capacity."""
        return float(self.config[CONF_BATTERY_KWH])

    @property
    def soc_step_kwh(self) -> float:
        """kWh of one point of state of charge: the car reports whole percent."""
        return self.capacity_kwh / 100

    def soc_step_cost(self) -> float | None:
        """What one point of state of charge costs at the battery's price, rounded up to the cent.

        None while the battery has no price, or a price of zero or less: no upper bound then.
        """
        if self.state.battery_value is None:
            return None
        price = self.battery_price()
        if price is None or price <= 0:
            return None
        return math.ceil(round(self.soc_step_kwh * price * 100, 6)) / 100

    async def async_load(self) -> None:
        """Load persisted state. Entities read it, so this runs before they are added."""
        data = await self._store.async_load()
        if data is None:
            self.first_start = True
            self.state = EngineState.new()
        else:
            self.state = EngineState.from_dict(data)
        # The step it was counted in is not kept over a restart: no session can take it now.
        self._drop_public_charge(None)
        # Before anything can add a trip: recovering a trip after a restart does.
        await self.trip_log.async_load()
        await self.places.async_load()
        self._loaded = True

    async def async_start(self) -> None:
        """Reconcile what happened while stopped, then start listening."""
        if not self._loaded:
            await self.async_load()
        self.state.periods = seed_long_periods(self.state.periods, dt_util.now())
        if self.state.parked_since is None:
            self.state.parked_since = dt_util.now().date().isoformat()

        for key, entity_id in self.vehicle.entities.items():
            st = self.hass.states.get(entity_id)
            if _valid(st):
                self._last_valid[key] = st.state  # type: ignore[union-attr]
        self._sync_lock()
        self._solar_resume(dt_util.utcnow().timestamp())
        self._init_baselines()
        self._record_prices()
        # Before the first valuation, which prices the trips logged so far.
        # Trips the log does not have yet (an older version kept only the short list).
        self.trip_log.seed(self.state.trips)
        self._complete_trip_costs()
        if self.state.trips_no_temp is None:
            # State from before 0.6.4: the trips without a temperature are in the log only.
            self.state.trips_no_temp = {"km": 0.0, "kwh": 0.0, "cost": 0.0}
            for record in self.trip_log.records:
                if record.get("temp") is None and record.get("kwh") is not None:
                    add_to(self.state.trips_no_temp, km=record["km"], kwh=record["kwh"], cost=record.get("cost") or 0.0)
        if self.state.unpriced:
            # A price found now lands in the report period it arrived in, as it does while running.
            self._roll()
        self._price_unpriced()
        self._ensure_cost_seed()
        self._ensure_solar_savings()
        self._ensure_billed_home()
        if self.state.last_trip and "end" in self.state.last_trip:
            # Its text again, as this version writes it (a trip below one point of charge, for one).
            self._finish_trip_record(self.state.last_trip)
        if self.first_start:
            self._seed_model()
        elif self.state.model.cycle_deficit is None and self.state.model.model_energy is not None:
            # State from before 0.5.0: the cycle may have begun at setup, with a battery not full.
            self.state.model = replace(
                self.state.model, cycle_deficit=first_cycle_deficit(self.state.model, self.capacity_kwh)
            )
        self._follow_capacity()
        self._open_downtime_record()
        self._open_running_trip()
        self._catch_up()
        self._recover_session()
        self._recover_trip()

        self._unsubs.append(
            async_track_state_change_event(self.hass, list(self.vehicle.entities.values()), self._on_fcq_change)
        )
        temperature_entities = [e for e in (self.config.get(CONF_TEMPERATURE_SENSOR), self.config.get(CONF_WEATHER_ENTITY)) if e]
        if temperature_entities:
            self._unsubs.append(
                async_track_state_change_event(self.hass, temperature_entities, self._on_temperature_change)
            )
        price_entities = [
            e
            for e in (
                self.config.get(CONF_PRICE_ENTITY),
                self.config.get(CONF_PUBLIC_PRICE_ENTITY),
                self.config.get(CONF_SOLAR_PRICE_ENTITY),
                self.config.get(CONF_FUEL_PRICE_ENTITY),
            )
            if e
        ]
        if price_entities:
            self._unsubs.append(async_track_state_change_event(self.hass, price_entities, self._on_price_change))
        solar_entities = [
            e for e in (self.config.get(CONF_SOLAR_POWER_ENTITY), self.config.get(CONF_HOUSE_LOAD_ENTITY)) if e
        ]
        if self.config.get(CONF_SOLAR_POWER_ENTITY):
            self._unsubs.append(async_track_state_change_event(self.hass, solar_entities, self._on_solar_change))
        self._unsubs.append(async_track_time_change(self.hass, self._on_midnight, hour=0, minute=0, second=5))
        # Home Assistant stopping does not unload the entry: keep the solar surplus added up to now.
        self._unsubs.append(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_ha_stop))
        self._unsubs.append(async_track_time_change(self.hass, self._on_forecast_time, minute=7, second=0))
        soc = state_soc(self.fcq_state("soc"))
        if soc is not None and soc >= SOC_FULL:
            self._start_calibration_timer()
        self._roll()
        odometer = state_km(self.fcq_state("odometer"))
        if odometer is not None:
            self._set_odometer(odometer)
            self._roll()
            self._reconcile_provisional(odometer)
            self._amend_trip_distance(odometer)
        self._follow_car_soc()
        self.save()
        self.notify_listeners()
        # After the trips recovered above; open trip log cards reload (an option may have changed).
        self.places.async_start()
        self.trip_log.notify()
        await self.async_refresh_forecast()

    def _open_downtime_record(self) -> None:
        """Home Assistant was stopped: the car may have been driven meanwhile.

        A record like a drive closed without distance: energy the car reports used just after the
        start is booked to it as parked, and an odometer that moved makes it a trip of its own, its
        start unknown. With nothing booked to it and no charge, the odometer that moved is the last
        trip's, reported late. A record from an earlier restart is kept, with its window renewed.
        """
        st = self.state
        if self.first_start or st.model.trip_start_ts is not None or st.pending_trip_end_ts is not None:
            return
        if self._last_valid.get("ignitionstatus") not in (None, "OFF") or st.model.odo_accounted is None:
            return
        now_ts = dt_util.utcnow().timestamp()
        record = st.provisional_trip
        if record is not None:
            if record.get("downtime"):
                record["end_ts"] = now_ts
            # A drive closed without distance keeps its own record.
            return
        st.provisional_trip = {
            "downtime": True,
            "booked": False,
            "charged": False,
            "start_ts": None,
            "start_temp": None,
            "end_ts": now_ts,
            "end_temp": self.current_temp_c(),
            "odo": st.model.odo_accounted,
            "kwh": None,
            "cost": None,
            "late_kwh": 0.0,
            "late_cost": 0.0,
            "start_pos": self.trip_log.parked_position(st.model.odo_accounted),
            "start_soc": st.soc.last_soc,
            "via": [],
            "end_pos": None,
            "end_soc": None,
            "setpoint": st.settings.climate_setpoint,
            "climate_on": st.settings.climate_on,
        }

    def _follow_capacity(self) -> None:
        """Keep the model battery within a usable capacity that was changed in the options.

        Its kWh were stored at the capacity then: they are rescaled, so the model's state of charge
        stays and the remaining range never exceeds the range at 100 %. State stored before 0.6.11
        does not say which capacity it was stored at: the model battery is only kept within it.
        """
        st = self.state
        capacity = self.capacity_kwh
        model, stored = st.model, st.model_capacity_kwh
        if stored and stored > 0 and abs(stored - capacity) > 1e-9:
            share = capacity / stored
            model = replace(
                model,
                model_energy=None if model.model_energy is None else model.model_energy * share,
                cycle_deficit=None if model.cycle_deficit is None else model.cycle_deficit * share,
            )
            st.regen_kwh *= share
        if model.model_energy is not None:
            model = replace(model, model_energy=min(max(model.model_energy, -capacity), capacity))
        st.model = model
        st.model_capacity_kwh = capacity

    def _catch_up(self) -> None:
        """Count what the car reported while Home Assistant was stopped, before a session is closed.

        Its current counter and state of charge are only seen again when they change. They are
        applied in the order of one update of the car: counter, state of charge, then the plug
        status, which _recover_session handles.
        """
        st = self.state
        charging = self.fcq_state("elvehcharging")
        reading = self._charger_reading(charging)
        if reading is not None and st.charger_last_reading is not None and reading != st.charger_last_reading:
            self._on_charger(reading, self._session_dc(charging))
        soc = state_soc(self.fcq_state("soc"))
        if soc is not None and st.soc.last_soc is not None and soc != st.soc.last_soc:
            self._on_soc(soc)

    async def async_stop(self) -> None:
        """Stop listening and save."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._follow_lock_coordinator(None)
        self._cancel_session_end_timer()
        for timer in (self._trip_end_timer, self._calibration_timer, self._silence_timer):
            if timer is not None:
                timer()
        self._trip_end_timer = self._calibration_timer = self._silence_timer = None
        self._solar_flush(dt_util.utcnow().timestamp())
        await self._store.async_save(self.state.to_dict())
        await self.trip_log.async_flush()
        await self.places.async_stop()

    @callback
    def _on_ha_stop(self, _event: Event) -> None:
        """Add up the solar surplus to the stop; the delayed save is written at the final write."""
        self._solar_flush(dt_util.utcnow().timestamp())
        self.save()

    def save(self) -> None:
        """Save soon."""
        self._store.async_delay_save(self.state.to_dict, SAVE_DELAY_S)

    # ------------------------------------------------------------------ helpers

    def fcq_state(self, key: str) -> State | None:
        """Current state of an FCQ key, if the vehicle has it."""
        if key == "doorlock" and self._lock is not None:
            return self._lock
        entity_id = self.vehicle.entities.get(key)
        return self.hass.states.get(entity_id) if entity_id else None

    def last_valid(self, key: str) -> str | None:
        """Last state of an FCQ key that was not unknown or unavailable."""
        return self._last_valid.get(key)

    def is_home(self) -> bool:
        """The car is in the home zone."""
        return self._last_valid.get("tracker") == "home"

    def billing_at_home(self) -> bool:
        """Where charging is billed: an open session's place once known, else where the car is."""
        session = self.state.session
        if session is not None and session.home_known:
            return session.home
        return self.is_home()

    def _efficiency(self) -> float:
        """Charging efficiency for converting between charger and battery energy: 100 % until measured."""
        return self.charging_efficiency() or 1.0

    def charging_efficiency(self) -> float | None:
        """Share of the charger's energy that reached the battery, over the measured sessions."""
        st = self.state
        return st.eff_battery_kwh / st.eff_charger_kwh if st.eff_charger_kwh > 0 and st.eff_battery_kwh > 0 else None

    def is_plugged(self) -> bool:
        """The charging cable is connected."""
        return self._last_valid.get("evccstatus") in ("B", "C") or self._last_valid.get("elvehplug") == "CONNECTED"

    def current_soc(self) -> float | None:
        """Car SoC now, or the last known one."""
        soc = state_soc(self.fcq_state("soc"))
        return soc if soc is not None else self.state.soc.last_soc

    def _ensure_cost_seed(self) -> bool:
        """Value the energy in the battery once, when cost tracking starts. True when it did.

        The energy already used is priced at the same rate, in the totals and in every report
        period, so the periods that are running keep their history. Waits for a state of
        charge and for every configured price.
        """
        st = self.state
        if st.battery_value is not None or st.soc.last_soc is None:
            return False
        prices = self.scenario_prices()
        if prices is None:
            return False
        # The average paid for charges tracked; past charges entered by hand are not the battery's.
        price = seed_price(
            st.cost - st.past_cost,
            st.charger_energy - st.past_charger_energy,
            [p for p in prices.values() if p is not None],
            prices.get("home"),
        )
        # That is per kWh at the charger; the battery's kWh, which energy used counts, cost more.
        price /= self._efficiency()
        energy = max(st.soc.last_soc - st.soc.regen_credit, 0.0) / 100 * self.capacity_kwh
        # Every kWh the battery has held since tracking began is one pool: what was charged since then
        # at the average paid for it, the rest at that price. A cost already paid is not lost.
        held = energy + st.soc.energy_used
        charger_kwh = st.charger_energy - st.past_charger_energy
        if held > 0 and charger_kwh > 0:
            efficiency = self._efficiency()
            charged = min(charger_kwh * efficiency, held)
            paid = (st.cost - st.past_cost) / (charger_kwh * efficiency)
            price = ((held - charged) * price + charged * paid) / held
        st.battery_value = energy * price
        st.driving_cost = st.soc.energy_used * price
        st.parked_cost = st.parked_energy * price
        if st.trip_cost_start is not None and st.trip_energy_start is not None:
            # A trip is open: its cost is measured from here, so energy used before it stays out.
            st.trip_cost_start = st.trip_energy_start * price
        self._seed_trip_costs(price)
        for snap in st.periods.snapshots.values():
            snap.values["driving_cost"] = snap.values.get("energy_used", st.soc.energy_used) * price
            snap.values["parked_cost"] = snap.values.get("parked_energy", st.parked_energy) * price
        if st.summary_totals is not None:
            st.summary_totals["driving_cost"] = st.summary_totals.get("energy_used", st.soc.energy_used) * price
            st.summary_totals["parked_cost"] = st.summary_totals.get("parked_energy", st.parked_energy) * price
        for previous in st.periods.previous.values():
            if "energy_used" in previous:
                previous["driving_cost"] = previous["energy_used"] * price
            if "parked_energy" in previous:
                previous["parked_cost"] = previous["parked_energy"] * price
        return True

    def _seed_trip_costs(self, price: float) -> None:
        """Trips closed while the battery had no value were logged at no cost: price them as the
        energy used is priced, at the same rate. Rows from before tracking (no cost) stay so."""
        st = self.state
        for band in st.temp_bins.values():
            band["cost"] = band.get("kwh", 0.0) * price
        if st.trips_no_temp is not None:
            st.trips_no_temp["cost"] = st.trips_no_temp.get("kwh", 0.0) * price
        st.regen_cost = st.regen_kwh * price
        st.trip_extra_cost = st.trip_extra_kwh * price
        p = st.provisional_trip
        if p is not None:
            if p.get("kwh") is not None:
                p["cost"] = p["kwh"] * price
            p["late_cost"] = p.get("late_kwh", 0.0) * price
        last = st.last_trip
        if last is not None and last.get("cost") is not None and last.get("kwh") is not None:
            last["cost"] = last["kwh"] * price
            self._finish_trip_record(last)
        changed = False
        for record in self.trip_log.records:
            if record.get("cost") == 0 and record.get("kwh") is not None:
                record["cost"] = round(record["kwh"] * price, 4)
                changed = True
        if changed:
            self.trip_log.changed()

    def _ensure_solar_savings(self) -> bool:
        """Value the solar energy charged before savings were added up, once. True when it did.

        State from before 0.6.1 kept only the solar kWh: they are valued at the price difference
        now, in the total and in every report period, which is what the savings showed until
        then. Waits for the home price and a configured solar price.
        """
        st = self.state
        if st.solar_savings is not None:
            return False
        price, solar_price = self.price(), self.known_solar_price()
        if price is None or solar_price is None:
            return False
        saving = price - solar_price
        st.solar_savings = st.charger_energy_solar * saving
        for snap in st.periods.snapshots.values():
            if "charger_energy_solar" in snap.values:
                snap.values["solar_savings"] = snap.values["charger_energy_solar"] * saving
        for previous in st.periods.previous.values():
            if "charger_energy_solar" in previous:
                previous["solar_savings"] = previous["charger_energy_solar"] * saving
        return True

    def _ensure_billed_home(self) -> None:
        """Derive the energy billed at home for state from before 0.6.3, once.

        That state kept only the charger's kWh: the losses set now are added, in the total and in
        every report period, which is what the solar share was compared with until then.
        """
        st = self.state
        if st.billed_energy_home is not None:
            return
        factor = 1 + self.loss_pct(False) / 100
        st.billed_energy_home = st.charger_energy_home * factor
        for snap in st.periods.snapshots.values():
            if "charger_energy_home" in snap.values:
                snap.values["billed_energy_home"] = snap.values["charger_energy_home"] * factor
        for previous in st.periods.previous.values():
            if "charger_energy_home" in previous:
                previous["billed_energy_home"] = previous["charger_energy_home"] * factor

    def totals(self) -> dict[str, float]:
        """Cumulative counters used for report periods."""
        st = self.state
        totals = {
            "energy_used": st.soc.energy_used,
            "energy_added": st.soc.energy_added,
            "charger_energy": st.charger_energy,
            "charger_energy_home": st.charger_energy_home,
            "charger_energy_solar": st.charger_energy_solar,
            "cost": st.cost,
            "cost_home": st.cost_home,
            "cost_public": st.cost_public,
            "parked_energy": st.parked_energy,
            "parked_cost": st.parked_cost,
        }
        if st.battery_value is not None:
            totals["driving_cost"] = st.driving_cost
        if st.solar_savings is not None:
            totals["solar_savings"] = st.solar_savings
        if st.billed_energy_home is not None:
            totals["billed_energy_home"] = st.billed_energy_home
        if st.last_odometer_km is not None:
            totals["odometer"] = totals["distance"] = st.last_odometer_km + st.odometer_offset
        return totals

    def set_setting(self, name: str, value: Any) -> None:
        """Change a setting; `notify.<key>` switches one notification type."""
        settings = self.state.settings
        if name.startswith("notify."):
            settings.notify[name.removeprefix("notify.")] = bool(value)
        else:
            setattr(settings, name, value)
        self.notify_listeners()
        self.save()

    def emit(self, entity_key: str, event_type: str, data: dict[str, Any]) -> None:
        """Fire an event for the event entities and the notifier."""
        async_dispatcher_send(self.hass, signal_event(self.entry.entry_id), entity_key, event_type, data)

    @callback
    def async_add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        """Call cb whenever engine state or an input changes."""
        return async_dispatcher_connect(self.hass, signal_update(self.entry.entry_id), cb)

    def notify_listeners(self) -> None:
        """Tell entities to refresh."""
        async_dispatcher_send(self.hass, signal_update(self.entry.entry_id))

    def _roll(self) -> None:
        self.state.periods = roll_periods(self.state.periods, dt_util.now(), self.totals())

    def _init_baselines(self) -> None:
        if self.state.soc.last_soc is None:
            soc = state_soc(self.fcq_state("soc"))
            if soc is not None:
                self.state.soc.last_soc = soc
        if self.state.charger_last_reading is None:
            reading = self._charger_reading(self.fcq_state("elvehcharging"))
            if reading is not None:
                self.state.charger_last_reading = reading

    @staticmethod
    def _is_dc(state: State | None) -> bool:
        return state is not None and "DC" in str(state.attributes.get("chargingType") or "").upper()

    @staticmethod
    def _charging_type(state: State | None) -> bool | None:
        """True for DC, False for AC, None when the car does not say (it clears it when unplugged)."""
        kind = str(state.attributes.get("chargingType") or "").upper() if state is not None else ""
        if "DC" in kind:
            return True
        if "AC" in kind:
            return False
        return None

    def _session_dc(self, state: State | None) -> bool:
        """DC as the car reports it now, else as it last did in the open session."""
        dc = self._charging_type(state)
        session = self.state.session
        if dc is None and session is not None and session.dc is not None:
            return session.dc
        return bool(dc)

    @staticmethod
    def _charger_reading(state: State | None) -> float | None:
        if not _valid(state):
            return None
        value = state.attributes.get("chargerEnergyOutput")  # type: ignore[union-attr]
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            return None
        # A meter counts up from zero: a value below it is not a reading, and is not a baseline either.
        if value < 0:
            return None
        return float(value)

    # ------------------------------------------------------------------ state changes

    @callback
    def _on_fcq_change(self, event: Event[EventStateChangedData]) -> None:
        key = self._key_of.get(event.data["entity_id"])
        new_state = event.data["new_state"]
        if key is None or new_state is None:
            return
        # Once the lock state comes from FCQ's data, its lock sensor is not followed.
        if key != "doorlock" or self._lock is None:
            self._dispatch_fcq(key, new_state)
        # FCQ may have been loaded or reloaded since the last look at its coordinator.
        self._sync_lock()

    @callback
    def _sync_lock(self) -> None:
        """Follow FCQ's coordinator and pass on a change of the lock state found in its data."""
        coordinator = fcq_coordinator(self.hass, self.vehicle.device_id)
        if coordinator is None:
            return
        if coordinator is not self._lock_coordinator:
            self._follow_lock_coordinator(coordinator)
        found = door_lock(getattr(coordinator, "data", None))
        if found is None:
            return
        state, attrs = found
        if self._lock is not None and self._lock.state == state and dict(self._lock.attributes) == attrs:
            return
        entity_id = self.vehicle.entities.get("doorlock") or f"sensor.{DOMAIN}_{self.vehicle.vin.lower()}_doorlock"
        self._lock = State(entity_id, state, attrs)
        self._dispatch_fcq("doorlock", self._lock)

    def _follow_lock_coordinator(self, coordinator: Any) -> None:
        if self._lock_unsub is not None:
            # The listener of a coordinator FCQ has shut down may be gone already.
            with contextlib.suppress(KeyError, ValueError):
                self._lock_unsub()
            self._lock_unsub = None
        self._lock_coordinator = coordinator
        if coordinator is not None:
            self._lock_unsub = coordinator.async_add_listener(self._sync_lock)

    @callback
    def _dispatch_fcq(self, key: str, new_state: State) -> None:
        prev = self._last_valid.get(key)
        if _valid(new_state):
            self._last_valid[key] = new_state.state
        self.handle_fcq_change(key, prev, new_state)
        for listener in list(self._fcq_listeners):
            listener(key, prev, new_state)
        self.notify_listeners()

    @callback
    def async_add_fcq_listener(self, cb: Callable[[str, str | None, State], None]) -> CALLBACK_TYPE:
        """Call cb(key, last valid state before the change, new state) after each FCQ change."""
        self._fcq_listeners.append(cb)

        def remove() -> None:
            self._fcq_listeners.remove(cb)

        return remove

    def handle_fcq_change(self, key: str, prev: str | None, new_state: State) -> None:
        """React to one FCQ state change. prev is the last valid state before it."""
        if key == "soc":
            soc = state_soc(new_state)
            if soc is not None:
                self._on_soc(soc)
        elif key == "elvehcharging":
            session = self.state.session
            dc = self._charging_type(new_state)
            if session is not None and dc is not None:
                session.dc = dc
            reading = self._charger_reading(new_state)
            if reading is not None:
                self._on_charger(reading, self._session_dc(new_state), run_start=prev not in _CHARGING)
        elif key == "lastrefresh":
            # Each update of the car: the one before this one bounds when a charge can have begun.
            self._refresh_prev, self._refresh_last = self._refresh_last, dt_util.utcnow().timestamp()
            self._refresh_before = prev
            if _valid(new_state):
                self._on_silence(prev, new_state.state)
        elif key == "evccstatus" and _valid(new_state):
            self._on_evcc(prev, new_state.state)
        elif key == "ignitionstatus" and _valid(new_state):
            self._on_ignition(prev, new_state)
        elif key == "odometer":
            odometer = state_km(new_state)
            if odometer is not None:
                self._on_odometer(odometer)
        elif key == "tracker" and _valid(new_state):
            session = self.state.session
            if session is not None and not session.home_known:
                # The car reports the plug and its position separately: until the session's
                # first energy is counted, the newest position is where it charges.
                session.home = new_state.state == "home"
                self.save()
            self._on_position(position_of(new_state))

    def _on_odometer(self, odometer_km: float) -> None:
        # Roll first, so distance driven before a missed period boundary stays in that period.
        self._roll()
        self._set_odometer(odometer_km)
        if self.state.pending_gap and self._silence_timer is None:
            self._resolve_gap()
        self._reconcile_provisional(odometer_km)
        self._amend_trip_distance(odometer_km)
        if self.state.pending_trip_end_ts is not None and self._trip_end_timer is None:
            # A trip was waiting for the odometer (FCQ not loaded yet after a restart).
            self._account_trip(self.state.pending_trip_end_ts)
        self.save()

    def _set_odometer(self, odometer_km: float) -> None:
        """Take an odometer reading.

        One that went back by more than ODOMETER_BACK_KM is held until the next reading: back on the
        old scale it was a bad reading and is dropped; still below it, the odometer started again (a
        new instrument cluster) and the offset takes the drop, so the km tracked go on from where they
        were. The first reading is where the range model starts when the odometer was not known as it
        was seeded and no trip is open.
        """
        st = self.state
        last = st.last_odometer_km
        if last is not None and odometer_km < last - ODOMETER_BACK_KM:
            if self._odometer_drop is None:
                self._odometer_drop = odometer_km
                return
            st.odometer_offset += last - self._odometer_drop
        self._odometer_drop = None
        st.last_odometer_km = odometer_km
        if st.model.odo_accounted is None and st.model.trip_start_ts is None and st.pending_trip_end_ts is None:
            st.model = replace(st.model, odo_accounted=odometer_km)

    def _on_soc(self, soc: float) -> None:
        self._roll()
        self._ensure_cost_seed()
        before = self.state.soc
        self.state.soc = apply_soc_change(
            before, soc, self.capacity_kwh, self.is_plugged(), self.is_home(), driving=self._driving()
        )
        # The first state of charge ever: nothing was used yet, the battery is valued as it is now.
        self._ensure_cost_seed()
        after = self.state.soc
        if after.energy_added > before.energy_added:
            self._downtime_charged()
            if self.state.session is None and self.state.pre_session is None:
                # Charging, but the session is not open yet: the car may report the plug status later.
                self.state.pre_session = {"added": before.energy_added, "soc": before.last_soc}
        elif after.last_soc is not None and before.last_soc is not None and after.last_soc < before.last_soc:
            self.state.pre_session = None
        used = after.energy_used - before.energy_used
        if used > 0:
            self._on_energy_used(used, before)
        credit = after.regen_credit - before.regen_credit
        if credit > 0:
            self._on_regen(credit)
        elif credit < 0:
            self._on_credit_used(-credit)
        if self.state.model.model_energy is None:
            capacity = self.capacity_kwh
            energy = soc / 100 * capacity
            self.state.model = replace(self.state.model, model_energy=energy, cycle_deficit=capacity - energy)
        if soc >= SOC_FULL:
            self._start_calibration_timer()
        elif self._calibration_timer is not None:
            self._calibration_timer()
            self._calibration_timer = None
        self._follow_car_soc()
        self.save()

    def _follow_car_soc(self) -> None:
        """Keep the model battery near the car's, once both have counted the same driving and charging.

        A drive closed without distance does not matter: its energy is off both, booked as parked.
        """
        st = self.state
        if st.model.trip_start_ts is not None or st.pending_trip_end_ts is not None:
            return
        if st.session is not None or st.pre_session is not None:
            return
        st.model = follow_car_soc(st.model, state_soc(self.fcq_state("soc")), self.capacity_kwh)

    def _driving(self) -> bool:
        """The car is on the road: a trip is open or the ignition is on, and it reports no charging.

        In one update the car reports the charger before the plug status: a charge starting in the
        same update as the state of charge, or still closing a trip, counts as charging.
        """
        st = self.state
        if st.model.trip_start_ts is None and self._last_valid.get("ignitionstatus") in (None, "OFF"):
            return False
        if self._last_valid.get("elvehcharging") in _CHARGING:
            return False
        now_ts = dt_util.utcnow().timestamp()
        return st.charger_last_ts is None or now_ts - st.charger_last_ts > SAME_UPDATE_S

    def _on_energy_used(self, used: float, before: SocAccountingState) -> None:
        """Price energy taken out of the battery, and decide whether it was driving or parked."""
        st = self.state
        cost, share = 0.0, 0.0
        if st.battery_value is not None:
            # Regenerated energy was never paid for and is not counted as used: leave it out.
            energy_before = max((before.last_soc or 0.0) - before.regen_credit, 0.0) / 100 * self.capacity_kwh
            cost, st.battery_value = consume_value(st.battery_value, energy_before, used)
            st.driving_cost += cost
            share = used_share(energy_before, used)
        holder = self._book_used(used, cost)
        # Of energy whose price is owed, the same share left the battery, to where the drop was booked.
        self._move_pending("kept", holder, share)

    def _move_pending(self, src: str, dst: str, ratio: float) -> None:
        """Hand ratio of what src holds of owed energy, and of followed public charges, to dst ("" for
        no known holder), as its cost moves."""
        if not ratio:
            return
        for entry in (*self.state.unpriced, *self.state.public_charges):
            for key in _FOLLOWED:
                name = _holder_key(key, src)
                amount = entry.get(name)
                if not amount:
                    continue
                moved = amount * ratio
                entry[name] = amount - moved
                if dst:
                    target = _holder_key(key, dst)
                    entry[target] = entry.get(target, 0.0) + moved

    def _create_pending(self, plus: str, minus: str, ratio: float) -> None:
        """A value taken at the battery's price moves from minus to plus: of owed energy, that price
        holds ratio of what the battery keeps, and the battery keeps it."""
        if not ratio:
            return
        for entry in (*self.state.unpriced, *self.state.public_charges):
            for key in _FOLLOWED:
                kept = entry.get(f"kept_{key}")
                if not kept:
                    continue
                amount = kept * ratio
                for holder, sign in ((plus, 1.0), (minus, -1.0)):
                    if holder:
                        name = _holder_key(key, holder)
                        entry[name] = entry.get(name, 0.0) + sign * amount

    def _battery_energy(self) -> float:
        """kWh the battery's value is spread over (regeneration credit left out), as battery_price."""
        soc = self.state.soc
        if soc.last_soc is None:
            return 0.0
        return (soc.last_soc - soc.regen_credit) / 100 * self.capacity_kwh

    def _regen_pending(self, holder: str, kwh: float, trip_kwh: float | None, trip_cost: float | None) -> None:
        """Regeneration takes value off a trip (see _regen_value): of owed energy, the same part."""
        if self.state.battery_value is None or not holder:
            return
        if trip_kwh and trip_kwh > 0 and trip_cost is not None:
            self._move_pending(holder, "regen", kwh / trip_kwh)
            return
        energy = self._battery_energy()
        if energy > 0:
            self._create_pending("regen", holder, kwh / energy)

    @staticmethod
    def _trip_holder(record: dict[str, Any]) -> str:
        """Holder name of a logged trip: its end and the band it was added to ("-": no temperature)."""
        band = record.get("bin")
        if band is None:
            band = "-" if record.get("kwh") is not None else ""
        return f"trip|{float(record.get('end_ts') or 0.0)!r}|{band}"

    def _book_used(self, used: float, cost: float, counted: bool = True) -> str:
        """Book energy used to the trip, to the last trip when reported late, or to parking.

        counted: the energy is in the energy used counter (a drop beyond the regeneration credit).
        Otherwise it is regeneration already taken off an earlier trip, used again by this drop.
        Returns who holds its cost: "open", "prov", a logged trip's holder name, "parked", or "".
        """
        st = self.state
        if st.model.trip_start_ts is not None or st.pending_trip_end_ts is not None:
            # A trip is open or being closed: its energy is taken from the counters when it is accounted.
            if not counted:
                st.trip_extra_kwh += used
                st.trip_extra_cost += cost
            return "open"
        ignition = self._last_valid.get("ignitionstatus")
        downtime = st.provisional_trip is not None and st.provisional_trip.get("downtime")
        # The car reports after a restart before its ignition is known: the restart's record takes it.
        if ignition != "OFF" and not (ignition is None and downtime):
            return ""
        target = self._late_target()
        if target is not None and target[0] == "provisional":
            # Reported late for the drive closed without distance: parked unless its odometer catches up.
            provisional = target[1]
            st.parked_energy += used
            st.parked_cost += cost
            self._take_parked(used)
            provisional["late_kwh"] += used
            provisional["late_cost"] += cost
            provisional["booked"] = True
            # Booked as parked today: if the drive becomes a trip, taken back from today.
            day = dt_util.now().date().isoformat()
            late_days = provisional.setdefault("late_days", {})
            late_days[day] = late_days.get(day, 0.0) + used
            return "prov"
        if target is not None:
            if target[1].get("kwh") is None:
                return ""
            self._amend_trip_energy(target[1], used, cost)
            return self._trip_holder(target[1])
        st.parked_energy += used
        st.parked_cost += cost
        self._take_parked(used)
        return "parked"

    def _late_target(self, first_update: bool = True) -> tuple[str, dict[str, Any]] | None:
        """The trip a reading after its close still belongs to: within TRIP_LATE_ENERGY_S of its end,
        or, with first_update, in the car's first update since."""
        st = self.state
        last = st.last_trip
        now_ts = dt_util.utcnow().timestamp()
        provisional = st.provisional_trip
        if (
            provisional is not None
            and (now_ts - provisional["end_ts"] <= TRIP_LATE_ENERGY_S or (first_update and self._first_update(provisional)))
            and (not last or provisional["end_ts"] > float(last.get("end_ts") or 0.0))
        ):
            if provisional.get("downtime") and last and now_ts - float(last.get("end_ts") or 0.0) <= TRIP_LATE_ENERGY_S:
                # A restart just after a trip: what the car reports now is still that trip's.
                return "trip", last
            return "provisional", provisional
        if last and (
            now_ts - float(last.get("end_ts") or 0.0) <= TRIP_LATE_ENERGY_S or (first_update and self._first_update(last))
        ):
            return "trip", last
        return None

    def _first_update(self, record: dict[str, Any]) -> bool:
        """The reading comes with the car's first update since the record closed, however late.

        The car can go to sleep with a trip's last readings unsent and send them when it wakes.
        The record keeps the car's refresh time at its close; a restart record has none.
        """
        refresh = record.get("refresh")
        if refresh is None or self._refresh_before != refresh or self._refresh_last is None:
            return False
        return dt_util.utcnow().timestamp() - self._refresh_last <= SAME_UPDATE_S

    def _amend_trip_energy(self, last: dict[str, Any], kwh: float, cost: float) -> None:
        """Energy reported after the trip was logged (negative for regeneration): add it to the trip."""
        st = self.state
        if last.get("kwh") is None:
            return
        last["kwh"] += kwh
        last["cost"] = (last.get("cost") or 0.0) + cost
        if last.get("bin") is not None:
            add_to_bin(st.temp_bins, last["bin"], kwh=kwh, cost=cost)
        elif st.trips_no_temp is not None:
            add_to(st.trips_no_temp, kwh=kwh, cost=cost)
        if last.get("speed_bin") is not None:
            add_to_bin(st.speed_bins, last["speed_bin"], kwh=kwh)
        if st.trips and st.trips[-1]["end_ts"] == last.get("end_ts") and st.trips[-1].get("kwh") is not None:
            st.trips[-1]["kwh"] += kwh
        self._finish_trip_record(last)
        logged = self.trip_log.find(float(last.get("end_ts") or 0.0))
        if logged is not None:
            logged["kwh"] = round(last["kwh"], 3)
            logged["cost"] = round(last["cost"], 4) if last.get("cost") is not None else None
            logged["soc_end"] = st.soc.last_soc
            self._renote_trip_cost(logged)
            self.trip_log.changed()

    def _regen_value(self, kwh: float, trip_kwh: float | None, trip_cost: float | None) -> float:
        """Value of regenerated energy: the price the trip paid for its energy, else the battery's."""
        if self.state.battery_value is None:
            return 0.0
        if trip_kwh and trip_kwh > 0 and trip_cost is not None:
            return kwh * trip_cost / trip_kwh
        return kwh * (self.battery_price() or 0.0)

    def _on_regen(self, points: float) -> None:
        """A small rise while unplugged: regeneration of the open trip, or of the last one reported late.

        The battery keeps it as a credit against the next drop (the energy used counter only rises);
        the trip it happened in is charged that much less, and the drop that uses the credit more.
        A rise while parked is not a trip's: it stays a plain credit, as before.
        """
        st = self.state
        if st.model.trip_start_ts is not None:
            # Taken off the trip when it is closed, for what the credit still holds then.
            st.trip_regen += points
            return
        ignition = self._last_valid.get("ignitionstatus")
        downtime = st.provisional_trip is not None and st.provisional_trip.get("downtime")
        if (ignition != "OFF" and not (ignition is None and downtime)) or st.pending_trip_end_ts is not None:
            return
        # Not in the car's first update after a long sleep: a rise then is more likely a charge,
        # whose plug status comes later in the same update.
        target = self._late_target(first_update=False)
        if target is not None and target[0] == "provisional":
            # Regeneration of the drive closed without distance, reported late: taken off it if it
            # becomes a trip. After a restart: the car was driven (downhill) or charged meanwhile.
            target[1]["regen"] = target[1].get("regen", 0.0) + points
            if target[1].get("downtime"):
                target[1]["booked"] = True
        if target is None or target[0] != "trip" or target[1].get("kwh") is None:
            return
        last = target[1]
        kwh = points / 100 * self.capacity_kwh
        self._regen_pending(self._trip_holder(last), kwh, last["kwh"], last.get("cost"))
        cost = self._regen_value(kwh, last["kwh"], last.get("cost"))
        self._amend_trip_energy(last, -kwh, -cost)
        st.regen_kwh += kwh
        st.regen_cost += cost

    def _on_credit_used(self, points: float) -> None:
        """A drop the regeneration credit covered, the newest regeneration first.

        Within a drive its own regeneration; then regeneration taken off an earlier trip, which is
        used again here; then a plain credit from a rise while parked, which counts nowhere.
        """
        st = self.state
        if st.model.trip_start_ts is not None:
            own = min(points, st.trip_regen)
            st.trip_regen -= own
            points -= own
        if points <= 0 or st.regen_kwh <= 0:
            return
        kwh = min(points / 100 * self.capacity_kwh, st.regen_kwh)
        ratio = kwh / st.regen_kwh
        cost = st.regen_cost * ratio
        st.regen_kwh -= kwh
        st.regen_cost -= cost
        if st.regen_kwh < 1e-9:
            st.regen_kwh = st.regen_cost = 0.0
            ratio = 1.0
        # Owed energy in the credit goes along, to whoever this drop is booked to.
        self._move_pending("regen", self._book_used(kwh, cost, counted=False), ratio)

    def _reconcile_provisional(self, odometer: float) -> None:
        """Make the drive closed without distance a trip, now that the odometer has caught up."""
        st = self.state
        p = st.provisional_trip
        if p is None or st.model.trip_start_ts is not None or st.pending_trip_end_ts is not None:
            return
        if p.get("odo") is None:
            return
        downtime = bool(p.get("downtime"))
        if downtime and not p.get("booked") and not p.get("charged"):
            if odometer - p["odo"] >= ODO_AMEND_MIN_KM:
                # Nothing used while Home Assistant was stopped: the last trip's distance, reported late.
                st.provisional_trip = None
                self._move_pending("prov", "parked", 1.0)
                self._amend_trip_distance(odometer)
            return
        if odometer - p["odo"] < MIN_TRIP_KM:
            return
        st.provisional_trip = None
        priced_late = p.get("priced_late") or {}
        if downtime and p.get("charged"):
            # Driven and charged while stopped: the drive's energy is not known; what was booked stays parked.
            kwh = cost = None
            self._move_pending("prov", "parked", 1.0)
        else:
            # Its energy was booked as parked (and idle, for what was known at the close).
            if p.get("kwh"):
                st.idle_energy -= p["kwh"]
                self._unpark(p["kwh"], p.get("cost") or 0.0)
            if p["late_kwh"]:
                self._unpark(p["late_kwh"], p["late_cost"])
            kwh = None if p.get("kwh") is None and not p["late_kwh"] else (p.get("kwh") or 0.0) + p["late_kwh"]
            cost = None if p.get("cost") is None and not p["late_kwh"] else (p.get("cost") or 0.0) + p["late_cost"]
            # Booked as parked when the drive closed, and later on the day each part was reported:
            # taken back there, not in a period begun since.
            for day, (booked_kwh, booked_cost) in self._provisional_booked_days(p).items():
                self._shift_periods(day, {"parked_energy": -booked_kwh, "parked_cost": -booked_cost})
            # Costs of its energy priced late, booked as parked on the day the price came: taken back there.
            for day, late in priced_late.items():
                st.parked_cost -= late
                self._shift_periods(date.fromisoformat(day), {"parked_cost": -late})
                cost = (cost or 0.0) + late
        # The drive's regeneration still in the credit is its own, as at the close of a trip.
        own = min(p.get("regen", 0.0), st.soc.regen_credit) / 100 * self.capacity_kwh
        if own > 0 and kwh is not None:
            self._regen_pending("prov", own, kwh, cost)
            value = self._regen_value(own, kwh, cost)
            kwh -= own
            cost = cost - value if cost is not None else None
            st.regen_kwh += own
            st.regen_cost += value
        end_soc = p["end_soc"] if p.get("end_soc") is not None else self.current_soc()
        end_pos = p["end_pos"] if p.get("end_pos") is not None else position_of(self.fcq_state("tracker"))
        before = replace(st.model, trip_start_ts=p["start_ts"], trip_start_temp=p["start_temp"])
        st.model = account_trip(
            before,
            TripInput(
                odometer_km=odometer,
                start_ts=p["start_ts"],
                end_ts=p["end_ts"],
                start_temp_c=p["start_temp"],
                end_temp_c=p["end_temp"] if p["end_temp"] is not None else FALLBACK_TEMP_C,
                setpoint_c=p["setpoint"],
                climate_on=p["climate_on"],
            ),
            self.capacity_kwh,
        )
        self._log_trip(before, p["odo"], odometer, p["end_ts"], p["end_temp"], kwh, cost,
                       p["start_pos"], p["start_soc"], p["via"], end_soc, end_pos, p.get("refresh"),
                       p.get("to_confirmed", False), p.get("timing"))
        self._move_pending("prov", self._trip_holder(st.last_trip or {}) if kwh is not None else "parked", 1.0)
        self._follow_car_soc()
        self.notify_listeners()

    @staticmethod
    def _provisional_booked_days(p: dict[str, Any]) -> dict[date, tuple[float, float]]:
        """kWh and cost a drive closed without distance has booked as parked, by the day booked.

        Late energy is split by the days in late_days; its cost in the same shares, so a price set
        since is followed. Late energy a record from before 0.7.8 kept no day for came within
        TRIP_LATE_ENERGY_S of the end: its day is the end's.
        """
        end_day = dt_util.as_local(dt_util.utc_from_timestamp(p["end_ts"])).date()
        booked: dict[date, list[float]] = {}
        if p.get("kwh"):
            booked[end_day] = [p["kwh"], p.get("cost") or 0.0]
        late = p["late_kwh"]
        if late:
            days = {date.fromisoformat(day): kwh for day, kwh in (p.get("late_days") or {}).items()}
            rest = late - sum(days.values())
            if rest > 1e-9:
                days[end_day] = days.get(end_day, 0.0) + rest
            for day, kwh in days.items():
                entry = booked.setdefault(day, [0.0, 0.0])
                entry[0] += kwh
                entry[1] += p["late_cost"] * kwh / late
        return {day: (kwh, cost) for day, (kwh, cost) in booked.items() if kwh}

    def _amend_trip_distance(self, odometer: float) -> None:
        """Distance the odometer reports after the last trip closed, before the car is on again: the trip's.

        The odometer can report part of a drive at the close and the rest a few minutes later.
        Only the driving part of the range model and the trip's figures change; its time, energy
        and notification stay.
        """
        st = self.state
        last, model = st.last_trip, st.model
        if (
            last is None
            or st.odo_amend_end is None
            or float(last.get("end_ts") or 0.0) != st.odo_amend_end
            or model.trip_start_ts is not None
            or st.pending_trip_end_ts is not None
            or st.provisional_trip is not None
            or model.odo_accounted is None
            or odometer - model.odo_accounted < ODO_AMEND_MIN_KM
        ):
            return
        extra = odometer - model.odo_accounted
        temp = last.get("temperature")
        st.model = extend_trip(model, odometer, temp if temp is not None else FALLBACK_TEMP_C, self.capacity_kwh)
        predicted = model.a * (st.model.cycle_x_drive - model.cycle_x_drive)
        kwh = last.get("kwh")
        if last.get("bin") is not None:
            add_to_bin(st.temp_bins, last["bin"], km=extra)
        elif kwh is not None and st.trips_no_temp is not None:
            add_to(st.trips_no_temp, km=extra)
        old_km = float(last["km"])
        km = old_km + extra
        logged = self.trip_log.find(st.odo_amend_end)
        start = logged.get("start") if logged is not None else None
        if start is not None:
            hours: float | None = (st.odo_amend_end - start) / 3600
        else:
            hours = last["duration_min"] / 60 if last.get("duration_min") is not None else None
        speed = km / hours if hours is not None and hours >= 0.02 else None
        old_band = last.get("speed_bin")
        band = speed_key(speed) if kwh is not None and speed is not None else None
        if old_band is not None and old_band == band:
            add_to_bin(st.speed_bins, band, km=extra)
        else:
            if old_band is not None and old_band in st.speed_bins:
                add_to(st.speed_bins[old_band], km=-old_km, kwh=-(kwh or 0.0))
                if st.speed_bins[old_band]["km"] < 0.1:
                    del st.speed_bins[old_band]
            if band is not None:
                add_to_bin(st.speed_bins, band, km=km, kwh=kwh or 0.0)
        last["km"] = round(km, 1)
        last["avg_speed"] = round(speed) if speed is not None else None
        last["speed_bin"] = band
        self._finish_trip_record(last)
        if st.trips and st.trips[-1]["end_ts"] == last.get("end_ts"):
            trip = st.trips[-1]
            trip["km"] = round(km, 1)
            trip["speed"] = round(speed) if speed is not None else None
            trip["pred"] = round((trip.get("pred") or 0.0) + predicted, 3)
        if logged is not None:
            logged["km"] = round(km, 1)
            logged["speed"] = last["avg_speed"]
            logged["odo_end"] = round(odometer, 1)
            logged["pred"] = round((logged.get("pred") or 0.0) + predicted, 3)
            self.trip_log.changed()
        self.notify_listeners()

    def _downtime_charged(self) -> None:
        """A charge while the restart's record is open: energy used meanwhile is not known."""
        record = self.state.provisional_trip
        if record is not None and record.get("downtime"):
            record["charged"] = True

    def _unpark(self, kwh: float, cost: float) -> None:
        """Take energy booked as parked back out: it was a drive's."""
        st = self.state
        st.parked_energy -= kwh
        st.parked_cost -= cost
        model = st.model
        energy = None if model.model_energy is None else min(model.model_energy + kwh, self.capacity_kwh)
        st.model = replace(model, model_energy=energy, cycle_parked=model.cycle_parked - kwh)

    def _take_parked(self, kwh: float) -> None:
        """Energy used while parked: out of the model battery, and kept apart from driving in the cycle."""
        model = self.state.model
        energy = None if model.model_energy is None else max(model.model_energy - kwh, -self.capacity_kwh)
        self.state.model = replace(model, model_energy=energy, cycle_parked=model.cycle_parked + kwh)

    def _on_charger(self, reading: float, dc: bool, run_start: bool = False) -> None:
        st = self.state
        now_ts = dt_util.utcnow().timestamp()
        since = st.charger_last_ts
        if st.session is not None:
            since = max(since or 0.0, st.session.start_ts)
        if run_start:
            # The first step of a charging run: at the car's update before this one it was not
            # charging, so the energy was charged since then, not over the time the counter stood.
            # The update that reports the step comes with its own refresh, just before it.
            last, before = self._refresh_last, self._refresh_prev
            bound = last if last is not None and now_ts - last > SAME_UPDATE_S else before
            if bound is not None:
                since = max(since or 0.0, bound)
        solar_kwh, solar_profile, solar_seconds = self._solar_window(since, now_ts)
        # Its surplus per price part, before the step's change starts the next one.
        solar_parts = self._solar_step_parts(since, now_ts)
        if st.session is not None:
            # The session's own time, all of it: an estimate at its end takes solar over the session.
            _, step_profile, step_seconds = self._solar_window(since, now_ts, capped=False)
        else:
            step_profile, step_seconds = solar_profile, solar_seconds
        # The step is priced at the prices in effect while it charged; without a session, over at
        # most as long as its solar.
        window: tuple[float, float] | None = None
        if since is not None:
            window = (since if st.session is not None else max(since, now_ts - SOLAR_WINDOW_MAX_S), now_ts)
        increment = charger_increment(st.charger_last_reading, reading)
        # The car is taken to charge at a steady power over the step: what the counter reports,
        # losses included, over the time since its last change.
        step_billed = increment * (1 + self.loss_pct(dc) / 100)
        if st.session is not None and increment > 0:
            # Readings can come every minute, each a small step: add them up over at least
            # MIN_POWER_STEP_S. After a restart the window starts at the last counter change.
            start = self._power_since if self._power_since is not None else since
            self._power_kwh += increment
            if start is not None and now_ts - start >= MIN_POWER_STEP_S:
                self.charging_power_kw = self._power_kwh / ((now_ts - start) / 3600)
                self._power_since, self._power_kwh = now_ts, 0.0
            else:
                self._power_since = start
        session, last = st.session, st.charger_last_reading
        if session is not None:
            if last is None:
                session.counter_seen = True
            elif reading != last:
                # The value an earlier run left can be reported again when a session starts; only
                # a change of it is this session's.
                if session.counter_seen and reading < last:
                    session.counter_restarts += 1
                elif not session.counter_seen and reading > last > 0:
                    session.counter_missed_kwh = last
                session.counter_seen = True
        elif reading != last:
            late = 0.0
            if st.late_estimate > 0:
                if last is not None and reading < last:
                    # The counter started again: a new run, not the closed session reported late.
                    st.late_estimate = 0.0
                elif increment > 0:
                    late = min(increment, st.late_estimate)
                    st.late_estimate -= late
                    increment -= late
            # Only the newest step can still be a session's.
            self._drop_public_charge(None)
            self._free_step = {
                "counted": increment > 0,
                "late": late,
                "dc": dc,
                "ts": now_ts,
                "before": last,
                "after": reading,
                "charger": st.charger_energy,
                "cost": st.cost,
                "added": st.soc.energy_added,
                "soc": st.soc.last_soc,
                "model_soc": model_soc(st.model, self.capacity_kwh),
                "dc_kwh": increment if dc else 0.0,
                "window": window,
                "solar": st.charger_energy_solar,
                "solar_profile": step_profile,
                "solar_s": step_seconds,
                # Where it is billed, below: a session that adopts it is billed there too, when the
                # step counted energy (not a restart from zero, nor a closed session's energy late).
                "home": self.is_home(),
                "home_known": increment > 0 and "tracker" in self._last_valid,
            }
        changed = reading != st.charger_last_reading
        if changed and st.charger_last_reading is not None:
            self._downtime_charged()
        if changed:
            # The energy of the next step builds up from this change on.
            st.charger_last_ts = now_ts
            self._solar_reset(now_ts)
        st.charger_last_reading = reading
        if session is not None and session.fallback_open > 0 and increment > 0:
            # Energy already estimated from the state of charge, reported late by the counter.
            late = min(increment, session.fallback_open)
            session.fallback_open -= late
            increment -= late
        solar_before = st.charger_energy_solar
        # What this step owes while no session is open goes with it if a session adopts the step.
        self._owed_now = [] if session is None else None
        if increment > 0:
            usable = solar_at_power(solar_profile, solar_seconds, step_billed)
            parts = None
            if solar_parts and since is not None:
                # At a steady power each part has its share of the step, by time, and the solar of
                # its own time: a cheap tariff while the sun shone does not price the grid energy later.
                elapsed = now_ts - since
                parts = []
                for start, end, profile in solar_parts:
                    if end > start:
                        share = (end - start) / elapsed
                        part_solar = solar_at_power(profile, end - start, step_billed * share)
                        parts.append((increment * share, part_solar, (start, end)))
            self._add_charger_energy(increment, dc, usable, window, parts)
        if session is None and changed and self._free_step is not None and self._free_step["ts"] == now_ts:
            self._free_step["owed"] = self._owed_now
        self._owed_now = None
        if session is not None and changed:
            if session.solar_at_start is None and (session.home if session.home_known else self.is_home()):
                # Opened before 0.6.20: its estimate takes the surplus the steps left, as it did then.
                session.solar_unused += max(solar_kwh - (st.charger_energy_solar - solar_before), 0.0)
            _merge_profile(session.solar_profile, step_profile)
            session.solar_seconds += step_seconds
        self._prune_prices(now_ts)
        self.save()

    # Solar surplus is added up between two changes of the charger counter, from the changes of
    # the solar power entity, so a cloud or a sunrise within the step counts for its duration.

    def _charging_at_home(self) -> bool:
        """Where energy being charged is billed.

        A session is billed in one place: where the car was when its first energy was counted.
        Later position changes (a tracker that drifts out of the zone) do not move it.
        """
        session = self.state.session
        if session is None:
            return self.is_home()
        if not session.home_known and "tracker" in self._last_valid:
            session.home = self.is_home()
            session.home_known = True
        return session.home if session.home_known else self.is_home()

    def _add_charger_energy(
        self,
        kwh: float,
        dc: bool = False,
        solar_kwh: float = 0.0,
        window: tuple[float, float] | None = None,
        parts: list[tuple[float, float, tuple[float, float]]] | None = None,
    ) -> None:
        """Count and price energy the charger reported, charged over window (since, until) at a steady
        power: at the prices in effect then. Without a window, at the prices now.

        parts splits a charge at home by time, as (kWh, solar kWh, window) adding up to it: each is
        priced on its own, so its solar is set against the grid price of its own time.
        """
        self._roll()
        self._ensure_cost_seed()
        self._ensure_solar_savings()
        st = self.state
        st.charger_energy += kwh
        if dc and st.session is not None:
            st.session.dc_kwh += kwh
        # The model battery, like the capacity, is the battery's side: what reached it.
        st.model = add_charge(st.model, kwh * self._efficiency(), self.capacity_kwh)
        since, until = window if window is not None else (None, None)
        if self._charging_at_home():
            st.charger_energy_home += kwh
            if st.session is not None:
                self._not_correctable(st.session)
            # What has a price is booked now, at that price; what waits for one is owed.
            owed: dict[str, float] = {}

            def owe(key: str, value: float) -> None:
                owed[key] = owed.get(key, 0.0) + value

            cost = 0.0
            for part_kwh, part_solar, part_window in parts or [(kwh, solar_kwh, window)]:
                start, end = part_window if part_window is not None else (None, None)
                price, solar_price = self._window_price("home", start, end), self._window_price("solar", start, end)
                priced = price_charge(part_kwh, self.loss_pct(dc), price or 0.0, part_solar, solar_price or 0.0)
                solar, grid = priced.solar_kwh, priced.billed_kwh - priced.solar_kwh
                st.charger_energy_solar += solar
                if st.billed_energy_home is not None:
                    st.billed_energy_home += priced.billed_kwh
                if price is not None:
                    cost += grid * price
                elif self.price_waiting():
                    owe("grid_kwh", grid)
                if solar > 0:
                    if solar_price is not None:
                        cost += solar * solar_price
                    else:
                        owe("solar_kwh", solar)
                    # The savings compare with a grid price; without one configured there are none.
                    if st.solar_savings is not None and (price is not None or self.price_waiting()):
                        if price is not None and solar_price is not None:
                            st.solar_savings += solar * (price - solar_price)
                        else:
                            owe("savings", solar * (price or 0.0) - solar * (solar_price or 0.0))
                            if price is None:
                                owe("savings_grid_kwh", solar)
                            if solar_price is None:
                                owe("savings_solar_kwh", solar)
            if owed:
                self._owe("home", owed)
            st.cost_home += cost
        else:
            public = self._window_price("public", since, until)
            priced = price_charge(kwh, self.loss_pct(dc), public or 0.0)
            cost = priced.cost
            waiting = public is None and self.public_price_waiting()
            if waiting:
                self._owe("public", {"public_kwh": priced.billed_kwh})
            st.cost_public += cost
            self._follow_public(priced.billed_kwh, cost, priced=not waiting)
        self._add_cost(cost)

    def _add_cost(self, cost: float) -> None:
        st = self.state
        st.cost += cost
        if st.battery_value is not None:
            st.battery_value += cost

    def _owe(
        self,
        kind: str,
        amounts: dict[str, float],
        session_ts: float | None = None,
        tracking: dict[str, float] | None = None,
    ) -> None:
        """Add to what is owed for energy of the open session (or of none) while a price has no value.

        New energy is all in the battery, unless tracking gives who holds it (energy handed over from
        another entry, by tracking key).
        """
        st = self.state
        owner = session_ts if session_ts is not None else (st.session.start_ts if st.session is not None else None)
        entry = next((e for e in st.unpriced if e["kind"] == kind and e.get("session") == owner), None)
        if entry is None:
            entry = {"kind": kind, "session": owner}
            st.unpriced.append(entry)
        for key, value in amounts.items():
            if key in _OWED_ENERGY:
                if f"kept_{key}" not in entry:
                    # Stored before 0.6.18, without tracking: all of it counts as still in the battery.
                    entry[f"kept_{key}"] = entry.get(key, 0.0)
                if tracking is None:
                    entry[f"kept_{key}"] += value
            entry[key] = entry.get(key, 0.0) + value
        for name, value in (tracking or {}).items():
            entry[name] = entry.get(name, 0.0) + value
        if self._owed_now is not None:
            self._owed_now.append((kind, dict(amounts)))

    def _move_owed(self, kind: str, amounts: dict[str, float], to_session: float) -> None:
        """Hand amounts owed without a session to a session that adopted their energy.

        Every holder's share goes along in proportion: both entries wait for the same price, so the
        holders keep their totals.
        """
        st = self.state
        entry = next((e for e in st.unpriced if e["kind"] == kind and e.get("session") is None), None)
        if entry is None:
            return
        tracking: dict[str, float] = {}
        for key, value in amounts.items():
            owed = entry.get(key, 0.0)
            entry[key] = owed - value
            if key not in _OWED_ENERGY or not value:
                continue
            if f"kept_{key}" not in entry:
                tracking[f"kept_{key}"] = tracking.get(f"kept_{key}", 0.0) + value  # stored before 0.6.18
                continue
            share = min(value / owed, 1.0) if owed > 0 else 1.0
            for name in [n for n in entry if _tracking(n) and (n.endswith(f"_{key}") or n.startswith(f"to_{key}@"))]:
                moved = entry[name] * share
                entry[name] -= moved
                tracking[name] = tracking.get(name, 0.0) + moved
        if not any(abs(v) > 1e-9 for k, v in entry.items() if k not in ("kind", "session") and not _tracking(k)):
            st.unpriced.remove(entry)
        self._owe(kind, amounts, to_session, tracking)

    @staticmethod
    def _owed_kwh(entry: dict[str, Any]) -> float:
        return entry.get("grid_kwh", 0.0) + entry.get("solar_kwh", 0.0) + entry.get("public_kwh", 0.0)

    def _price_unpriced(self) -> bool:
        """Price what was charged while a configured price had no value. True when it did.

        The cost lands in the report period when the price arrives, and in the session the energy
        was charged in: a session that is open meanwhile does not take it.
        """
        st = self.state
        price, solar_price, public = self.price(), self.known_solar_price(), self.public_price()
        no_grid_price = price is None and not self.price_waiting()
        done = False
        for entry in list(st.unpriced):
            cost = 0.0
            # Also at a price of zero: what was owed is settled, and the session says so.
            priced = False
            if entry["kind"] == "home":
                if entry.get("grid_kwh") and price is not None:
                    cost += self._settle_owed(entry, "grid_kwh", price)
                    priced = True
                elif no_grid_price:
                    self._drop_owed(entry, "grid_kwh")
                if entry.get("solar_kwh") and solar_price is not None:
                    cost += self._settle_owed(entry, "solar_kwh", solar_price)
                    priced = True
                if entry.get("savings_grid_kwh") and price is not None:
                    entry["savings"] = entry.get("savings", 0.0) + entry.pop("savings_grid_kwh") * price
                if entry.get("savings_solar_kwh") and solar_price is not None:
                    entry["savings"] = entry.get("savings", 0.0) - entry.pop("savings_solar_kwh") * solar_price
                if no_grid_price:
                    for key in ("savings", "savings_grid_kwh", "savings_solar_kwh"):
                        entry.pop(key, None)
                if "savings" in entry and not entry.get("savings_grid_kwh") and not entry.get("savings_solar_kwh"):
                    saving = entry.pop("savings")
                    if st.solar_savings is not None:
                        st.solar_savings += saving
                    done = True
                st.cost_home += cost
            elif entry.get("public_kwh") and public is not None:
                cost = self._settle_owed(entry, "public_kwh", public)
                priced = True
                st.cost_public += cost
            elif public is None and not self.public_price_waiting():
                self._drop_owed(entry, "public_kwh")
            if priced:
                st.cost += cost
                self._settle_in_session(entry.get("session"), cost)
                done = True
            if not any(v for k, v in entry.items() if k not in ("kind", "session") and not _tracking(k)):
                st.unpriced.remove(entry)
            if entry.get("session") is not None:
                self._report_unpriced(entry["session"])
        return done

    def _settle_owed(self, entry: dict[str, Any], key: str, unit_price: float) -> float:
        """Price one owed amount where its energy went, as if the price had been known when it was
        charged. Returns the cost.

        What is still in the battery adds to its value; what was used adds to the cost of driving and
        to whoever holds it: the open trip (through its cost at the close), a logged trip, parking,
        the drive closed without distance, or the regeneration credit. While a trip is open, only its
        own part is in its cost.
        """
        st = self.state
        owed = entry.pop(key)
        kept, opened = entry.pop(f"kept_{key}", None), entry.pop(f"open_{key}", 0.0)
        prefix = f"to_{key}@"
        held = {name.removeprefix(prefix): entry.pop(name) for name in [n for n in entry if n.startswith(prefix)]}
        cost = owed * unit_price
        if st.battery_value is None:
            # Valued later, at the average paid: this cost is part of it.
            return cost
        if kept is None:
            # Stored before 0.6.18: where its energy went is not known.
            st.battery_value += cost
            return cost
        on_trip = st.trip_cost_start is not None
        in_battery = kept * unit_price
        by_trip = opened * unit_price if on_trip else 0.0
        st.battery_value += in_battery
        st.driving_cost += cost - in_battery
        if on_trip:
            st.trip_cost_start += cost - in_battery - by_trip
        for holder, amount in held.items():
            self._price_holder(holder, amount * unit_price)
        return cost

    def _price_holder(self, holder: str, cost: float) -> None:
        """Add a late-priced cost to what holds it (it is already in the cost of driving)."""
        st = self.state
        if holder == "parked":
            st.parked_cost += cost
        elif holder == "prov":
            st.parked_cost += cost
            p = st.provisional_trip
            if p is not None:
                # Booked as parked today: if the drive becomes a trip, taken back from today.
                day = dt_util.now().date().isoformat()
                priced = p.setdefault("priced_late", {})
                priced[day] = priced.get(day, 0.0) + cost
        elif holder == "regen":
            if st.regen_kwh > 0:
                st.regen_cost += cost
        elif holder.startswith("trip|"):
            _, end, band = holder.split("|", 2)
            self._amend_trip_cost(float(end), band, cost)

    def _amend_trip_cost(self, end_ts: float, band: str, cost: float) -> None:
        """A late-priced cost of a logged trip: its log row, the last trip and its band."""
        st = self.state
        if band == "-":
            if st.trips_no_temp is not None:
                add_to(st.trips_no_temp, cost=cost)
        elif band:
            add_to_bin(st.temp_bins, band, cost=cost)
        last = st.last_trip
        if last is not None and float(last.get("end_ts") or 0.0) == end_ts and last.get("cost") is not None:
            last["cost"] += cost
            self._finish_trip_record(last)
        logged = self.trip_log.find(end_ts)
        if logged is not None and logged.get("cost") is not None:
            logged["cost"] = round(logged["cost"] + cost, 4)
            self._renote_trip_cost(logged)
            self.trip_log.costs_changed()

    @staticmethod
    def _drop_owed(entry: dict[str, Any], key: str) -> None:
        """Forget an owed amount whose price is no longer configured."""
        for name in [key, *[n for n in entry if _tracking(n) and (n.endswith(f"_{key}") or n.startswith(f"to_{key}@"))]]:
            entry.pop(name, None)

    def _settle_in_session(self, owner: float | None, cost: float) -> None:
        """Put a late-priced cost in the session it belongs to, and out of any other that is open.

        The last session's cost, price per kWh and summary change together, also at a price of zero.
        """
        st = self.state
        if st.session is not None and owner != st.session.start_ts:
            st.session.cost_at_start += cost
        last = st.last_session
        if owner is not None and last is not None and last.get("start_ts") == owner:
            last["cost"] = round((last.get("cost") or 0.0) + cost, 2)
            kwh = last.get("kwh") or 0.0
            last["price_per_kwh"] = round(last["cost"] / kwh, 3) if kwh > 0 else None
            if all(last.get(k) is not None for k in ("start", "end", "kwh", "location")):
                last["summary"] = self._session_summary(last, with_cost=True)

    def _report_unpriced(self, owner: float) -> None:
        last = self.state.last_session
        if last is not None and last.get("start_ts") == owner:
            owed = sum(self._owed_kwh(e) for e in self.state.unpriced if e.get("session") == owner)
            last["unpriced_kwh"] = round(owed, 3)

    def add_past_charge(
        self,
        when: datetime,
        kwh: float,
        home: bool,
        dc: bool,
        solar_share: float = 0.0,
        cost: float | None = None,
    ) -> None:
        """Count a charge that happened before it could be tracked.

        It goes into the lifetime totals and into the report period it belongs to; periods that
        started after it are left unchanged. The range model, SoC accounting and the cost of
        driving are not touched: its energy may have been used before tracking started.
        """
        if home and self.price_waiting() and (cost is None or solar_share > 0):
            raise ValueError("The home electricity price has no value yet")
        if home and solar_share > 0 and self.known_solar_price() is None:
            raise ValueError("The solar price has no value yet")
        if not home and cost is None and self.public_price_waiting():
            raise ValueError("The public charging price has no value yet")
        self._roll()
        self._ensure_solar_savings()
        st = self.state
        loss = self.loss_pct(dc)
        known_price, solar_price = self.price(), self.solar_price()
        price = known_price or 0.0
        if home:
            billed = kwh * (1 + loss / 100)
            priced = price_charge(kwh, loss, price, billed * solar_share, solar_price)
        else:
            priced = price_charge(kwh, loss, self.public_price() or 0.0)
        amount = priced.cost if cost is None else cost
        added = {
            "charger_energy": kwh,
            "charger_energy_home": kwh if home else 0.0,
            "charger_energy_solar": priced.solar_kwh if home else 0.0,
            "cost": amount,
            "cost_home" if home else "cost_public": amount,
        }
        if st.solar_savings is not None:
            # Without a home price there is nothing to compare the solar energy with.
            added["solar_savings"] = priced.solar_kwh * (price - solar_price) if home and known_price is not None else 0.0
        if st.billed_energy_home is not None:
            added["billed_energy_home"] = priced.billed_kwh if home else 0.0
        for counter, value in added.items():
            setattr(st, counter, getattr(st, counter) + value)
        st.past_charger_energy += kwh
        st.past_cost += amount
        if st.session is not None:
            # The open session's energy and cost are measured from these counters.
            st.session.charger_at_start += kwh
            st.session.cost_at_start += amount
            if st.session.solar_at_start is not None:
                st.session.solar_at_start += added["charger_energy_solar"]
        self._shift_periods(dt_util.as_local(when).date(), added)
        summary = st.summary_totals
        if summary is not None and when.timestamp() < summary.get("ts", 0.0):
            for counter, value in added.items():
                if counter in summary:
                    summary[counter] += value
        self.notify_listeners()
        self.save()

    def set_period_odometer(self, period: str, odometer_km: float) -> None:
        """Set the odometer at the start of the current period, for its distance only.

        For a period that began before tracking did. Consumption and costs per km keep the km
        tracked alongside the energy, so they do not change.
        """
        current = self.state.last_odometer_km
        if current is None:
            raise ValueError("the odometer is not known yet")
        if odometer_km > current:
            raise ValueError(f"{odometer_km:g} km is more than the odometer now, {current:g} km")
        self._roll()
        # The car's odometer, on the scale of the km tracked.
        self.state.periods = set_distance_start(self.state.periods, period, odometer_km + self.state.odometer_offset)
        self.notify_listeners()
        self.save()

    def _shift_periods(self, day: date, added: dict[str, float]) -> None:
        periods = self.state.periods
        for period in PERIODS:
            snap = periods.snapshots.get(period)
            if snap is None:
                continue
            start = date.fromisoformat(snap.start)
            if day >= start:
                continue
            for counter, value in added.items():
                if counter in snap.values:
                    snap.values[counter] += value
            previous = periods.previous.get(period)
            prev_start = period_start(period, datetime.combine(start - timedelta(days=1), datetime.min.time()))
            if previous is not None and prev_start <= day:
                for counter, value in added.items():
                    previous[counter] = previous.get(counter, 0.0) + value

    # ------------------------------------------------------------------ charging sessions

    def _on_evcc(self, prev: str | None, new: str) -> None:
        st = self.state
        if new == "A":
            self.state.pre_session = None
        if prev is None:
            # First valid value since start: reconcile a session left open while stopped.
            self._recover_session()
        if new == "C":
            if st.pending_session_end is not None:
                self._cancel_session_end_timer()
                st.pending_session_end = None
            elif st.session is None:
                self._start_session()
            self.save()
            return
        if st.session is None or st.pending_session_end is not None:
            return
        if (prev == "C" and new in ("A", "B")) or new == "A":
            now_ts = dt_util.utcnow().timestamp()
            # The solar surplus up to the end, for an estimate: later production is not this charge's.
            since = max(st.charger_last_ts or 0.0, st.session.start_ts)
            solar, profile, seconds = self._solar_window(since, now_ts, capped=False)
            st.pending_session_end = {"ts": now_ts, "to": new, "solar": solar, "solar_profile": profile, "solar_s": seconds}
            self._session_end_timer = async_call_later(self.hass, SESSION_END_DELAY_S, self._on_session_end_timer)
            self.save()

    def _start_session(self) -> None:
        st = self.state
        now_ts = dt_util.utcnow().timestamp()
        session = ChargingSession(
            start_ts=now_ts,
            start_soc=self.current_soc(),
            charger_at_start=st.charger_energy,
            added_at_start=st.soc.energy_added,
            cost_at_start=st.cost,
            model_soc_at_start=model_soc(st.model, self.capacity_kwh),
            home=self.is_home(),
            home_known=False,
            solar_at_start=st.charger_energy_solar,
        )
        session.dc = self._charging_type(self.fcq_state("elvehcharging"))
        self._power_since, self._power_kwh = now_ts, 0.0
        step, self._free_step = self._free_step, None
        # Counter energy from here on is this session's, not the last one reported late.
        st.late_estimate = 0.0
        if step is not None and now_ts - step["ts"] <= SAME_UPDATE_S:
            # The car reports the counter before the plug status in the same update: the run's
            # first step was counted just before the session opened. The session starts before it.
            session.charger_at_start, session.cost_at_start = step["charger"], step["cost"]
            session.added_at_start, session.dc_kwh = step["added"], step["dc_kwh"]
            if step["soc"] is not None:
                session.start_soc = step["soc"]
            session.model_soc_at_start = step["model_soc"]
            session.counter_seen = True
            if step.get("home_known"):
                # Its first energy was counted, and billed, where the car was then.
                session.home, session.home_known = step["home"], True
            before = step["before"]
            if before is not None and step["after"] > before > 0:
                session.counter_missed_kwh = before
            # Its solar too, for an estimate at the session's end.
            session.solar_at_start = step.get("solar", session.solar_at_start)
            _merge_profile(session.solar_profile, step.get("solar_profile") or {})
            session.solar_seconds += step.get("solar_s", 0.0)
        st.session = session
        self._open_public_charge(session, step if step is not None and now_ts - step["ts"] <= SAME_UPDATE_S else None)
        if step is not None and now_ts - step["ts"] <= SAME_UPDATE_S:
            for kind, amounts in step.get("owed") or []:
                self._move_owed(kind, amounts, session.start_ts)
        if step is not None and now_ts - step["ts"] <= SAME_UPDATE_S and step["late"] > 0:
            # That first step was taken for the last session reported late: it is this session's.
            self._add_charger_energy(step["late"], step["dc"], window=step.get("window"))
        pre, self.state.pre_session = self.state.pre_session, None
        if pre is not None and pre["added"] < session.added_at_start:
            # The state of charge rose while plugged in before the plug status said charging: the
            # charge had begun, its rise is this session's.
            session.added_at_start = pre["added"]
            if pre["soc"] is not None:
                session.start_soc = pre["soc"]
        self._solar_reset(st.session.start_ts)
        self.charging_power_kw = None
        self.emit("charging", "session_started", {"start_soc": st.session.start_soc, "location": self._location()})

    def _location(self) -> str:
        return "home" if self.is_home() else "away"

    def _cancel_session_end_timer(self) -> None:
        if self._session_end_timer is not None:
            self._session_end_timer()
            self._session_end_timer = None

    @callback
    def _on_session_end_timer(self, _now: datetime) -> None:
        self._session_end_timer = None
        pending = self.state.pending_session_end
        if pending is not None:
            self._finalise_session(
                pending["to"], pending["ts"], pending.get("solar"),
                solar_end=(pending.get("solar_profile"), pending.get("solar_s", 0.0)),
            )

    def _recover_session(self) -> None:
        st = self.state
        evcc = self._last_valid.get("evccstatus")
        if evcc is None:
            return
        if st.pending_session_end is not None and self._session_end_timer is None:
            if evcc == "C":
                st.pending_session_end = None
            else:
                pending = st.pending_session_end
                self._finalise_session(
                    pending["to"], pending["ts"], pending.get("solar"),
                    solar_end=(pending.get("solar_profile"), pending.get("solar_s", 0.0)),
                )
        elif st.session is not None and st.pending_session_end is None and evcc != "C":
            # It ended while Home Assistant was stopped: when is not known.
            self._finalise_session(evcc, dt_util.utcnow().timestamp(), end_seen=False)
        elif st.session is None and evcc == "C":
            # Started while the car was charging: no change to "charging" will come.
            self._start_session()

    def _apply_session_fallback(
        self,
        solar_at_end: float | None = None,
        end_ts: float | None = None,
        solar_end: tuple[dict[str, list[float]] | None, float] | None = None,
    ) -> None:
        """Count energy of the open session that the charger counter did not report.

        The counter restarts when a charging run restarts within a session, and the end of the
        earlier run is lost between two updates; some vehicles report no counter at all. In
        those two cases the session's rise in state of charge is used: when it exceeds what was
        counted, the difference is added. With a counter, a gap up to RECONCILE_TOLERANCE_POINTS
        is the rounding of the state of charge, not an undercount.

        The counter also starts from zero with each session. When its first change in the
        session goes up from the value the run before left, that start may have been missed:
        then exactly that value is missing, so at most that much is added, and only when it is
        more than the rounding. Otherwise a session whose counter ran through is never changed,
        because the state of charge itself drifts and is corrected in jumps.

        The estimate is taken as charged at the session's steady power over the session: solar at
        most that power at any moment, and the prices in effect over the session. solar_at_end and
        solar_end are the surplus since the counter last changed, up to end_ts, as kWh and as
        (profile, seconds); without them, up to now.
        """
        st = self.state
        session = st.session
        if session is None:
            return
        counted = st.charger_energy - session.charger_at_start
        # The state of charge says what reached the battery; the charger reported that much more.
        efficiency = self._efficiency()
        added = (st.soc.energy_added - session.added_at_start) / efficiency
        has_counter = counted - session.fallback_kwh > 0
        tolerance = RECONCILE_TOLERANCE_POINTS / 100 * self.capacity_kwh / efficiency if has_counter else 0.0
        missing = added - counted
        if has_counter and not session.counter_restarts:
            if session.counter_missed_kwh <= tolerance:
                return
            missing = min(missing, session.counter_missed_kwh - session.fallback_kwh)
        if missing > tolerance:
            now_ts = dt_util.utcnow().timestamp()
            dc = self._session_dc(self.fcq_state("elvehcharging"))
            window = (session.start_ts, end_ts if end_ts is not None else now_ts)
            # The surplus since the counter last changed.
            tail_profile: dict[str, list[float]] | None
            if solar_at_end is None:
                since = max(st.charger_last_ts or 0.0, session.start_ts)
                tail, tail_profile, tail_s = self._solar_window(since, now_ts, capped=False)
            else:
                tail = solar_at_end
                tail_profile, tail_s = solar_end if solar_end is not None else (None, 0.0)
            solar_before = st.charger_energy_solar
            if session.solar_at_start is None or tail_profile is None:
                # A session opened, or ended, before 0.6.20: the surplus the counted energy left.
                self._add_charger_energy(missing, dc, session.solar_unused + tail, window)
                used = st.charger_energy_solar - solar_before
                from_unused = min(used, session.solar_unused)
                session.solar_unused -= from_unused
                self._solar_take(used - from_unused)
            else:
                # The whole session at its steady power: what it could take from the surplus, less
                # what its counted energy already took.
                profile: dict[str, list[float]] = {}
                _merge_profile(profile, session.solar_profile)
                _merge_profile(profile, tail_profile)
                counted_billed = (counted + missing) * (1 + self.loss_pct(dc) / 100)
                usable = solar_at_power(profile, session.solar_seconds + tail_s, counted_billed)
                available = max(usable - (st.charger_energy_solar - session.solar_at_start), 0.0)
                self._add_charger_energy(missing, dc, available, window)
                used = st.charger_energy_solar - solar_before
                # The next counter step cannot use it again; a later estimate still sees the session's surplus.
                _merge_profile(session.solar_profile, self._solar_take(min(used, tail)))
            session.fallback_kwh += missing
            session.fallback_open += missing

    def _finalise_session(
        self,
        to: str,
        end_ts: float,
        solar_at_end: float | None = None,
        end_seen: bool = True,
        solar_end: tuple[dict[str, list[float]] | None, float] | None = None,
    ) -> None:
        """Close the session. Without end_seen, end_ts is when its end was noticed, not when it
        ended: its duration and average power are not known."""
        st = self.state
        session = st.session
        st.pending_session_end = None
        if session is None:
            return
        end_soc = self.current_soc()
        if solar_at_end is not None and (st.charger_last_ts or 0.0) > end_ts:
            # The counter changed after the end: the surplus up to then was offered to that step.
            solar_at_end, solar_end = 0.0, ({}, 0.0)
        self._apply_session_fallback(solar_at_end, end_ts, solar_end)
        st.late_estimate = session.fallback_open
        kwh = max(st.charger_energy - session.charger_at_start, 0.0)
        estimated_kwh = min(session.fallback_kwh, kwh)
        measured_kwh = kwh - estimated_kwh
        cost = st.cost - session.cost_at_start
        price = self.price() if session.home else self.public_price()
        battery_kwh = max(st.soc.energy_added - session.added_at_start, 0.0)
        efficiency_pct = self._session_efficiency(session, end_soc, kwh, battery_kwh)
        target = st.settings.charge_target

        if to == "B":
            complete = end_soc is not None and end_soc >= target - 1
            event_type = "charging_complete" if complete else "charging_stopped_early"
        else:
            event_type = "unplugged_while_charging"

        start = dt_util.as_local(dt_util.utc_from_timestamp(session.start_ts))
        end = dt_util.as_local(dt_util.utc_from_timestamp(end_ts))
        duration_s = max(end_ts - session.start_ts, 0.0)
        duration_min: int | None = int(duration_s // 60) if end_seen else None
        avg_kw = kwh / (duration_s / 3600) if end_seen and duration_s >= MIN_SESSION_POWER_S and kwh > 0 else None
        location = "home" if session.home else "away"

        data: dict[str, Any] = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            # False when the session ended while Home Assistant was stopped: "end" is when that
            # was noticed, and the duration and average power are not known.
            "end_seen": end_seen,
            "duration_min": duration_min,
            "start_soc": session.start_soc,
            "end_soc": end_soc,
            "kwh": round(kwh, 3),
            # Part of kwh taken from the state of charge because the charger counter missed it.
            "estimated_kwh": round(estimated_kwh, 3),
            "measured_kwh": round(measured_kwh, 3),
            # What reached the battery, from the state of charge, and its share of kwh.
            "battery_kwh": round(battery_kwh, 1),
            "efficiency_pct": round(efficiency_pct, 1) if efficiency_pct is not None else None,
            "cost": round(cost, 2),
            "avg_kw": round(avg_kw, 1) if avg_kw is not None else None,
            "price_per_kwh": round(cost / kwh, 3) if kwh > 0 and price is not None else None,
            "location": location,
            "target": target,
            "range_km": state_km(self.fcq_state("elveh")),
            "model_soc_at_start": session.model_soc_at_start,
            "start_ts": session.start_ts,
            # Energy charged while a configured price had no value: its cost is not in "cost" yet.
            "unpriced_kwh": round(sum(self._owed_kwh(e) for e in st.unpriced if e.get("session") == session.start_ts), 3),
        }
        # Names the charge for set_charge_cost; None when its cost cannot be set.
        data["charge_id"] = self._close_public_charge(session, end_ts, kwh)
        data["summary"] = self._session_summary(data, with_cost=price is not None)
        if kwh > 0:
            st.sessions_count += 1
            st.sessions_kwh += kwh
            st.sessions_measured_kwh += measured_kwh
            st.sessions_estimated_kwh += estimated_kwh
            row = {key: data[key] for key in ("start", "end", "end_seen", "kwh", "measured_kwh", "estimated_kwh")}
            st.session_log = [*st.session_log, row][-SESSION_LOG_SIZE:]
            st.sessions_dc_kwh += min(session.dc_kwh, kwh)
            if session.start_soc is not None:
                st.sessions_start_soc_sum += session.start_soc
                st.sessions_start_soc_count += 1
        self.charging_power_kw = None
        self._power_since, self._power_kwh = None, 0.0
        st.last_session = data
        st.session = None
        self._prune_prices(dt_util.utcnow().timestamp())
        self.emit("charging", event_type, data)
        if (
            event_type == "charging_complete"
            and self.config[CONF_CALIBRATE_AT_TARGET]
            and end_soc is not None
            and end_soc < SOC_FULL
        ):
            # Opted in: a charge that reached its target closes the cycle like a full one, with
            # the car's state of charge telling how far from full the battery is.
            self._calibrate(end_ts, end_deficit=(100 - end_soc) / 100 * self.capacity_kwh)
        self.notify_listeners()
        self.save()

    def _session_summary(self, data: dict[str, Any], with_cost: bool) -> str:
        """Text of a closed session, from its record: when it closes, and again when a late price
        gives it its cost."""
        start, end = dt_util.parse_datetime(data["start"]), dt_util.parse_datetime(data["end"])
        duration_min = data.get("duration_min")
        if duration_min is not None:
            when = f"{start:%d.%m %H:%M}-{end:%H:%M} ({duration_min // 60}h{duration_min % 60:02d})"
        else:
            when = f"{start:%d.%m %H:%M}-? (ended while Home Assistant was stopped, seen {end:%d.%m %H:%M})"
        start_soc, end_soc, avg_kw = data.get("start_soc"), data.get("end_soc"), data.get("avg_kw")
        start_soc_txt = f"{start_soc:.0f}" if start_soc is not None else "?"
        end_soc_txt = f"{end_soc:.0f}" if end_soc is not None else "?"
        power_txt = f" at {avg_kw:.1f} kW" if avg_kw is not None else ""
        summary = f"{when}, {start_soc_txt}% -> {end_soc_txt}%, +{data['kwh']:.1f} kWh{power_txt}, {data['location']}"
        if with_cost:
            summary += f", {data['cost']:.2f} {self.hass.config.currency}"
        return summary

    def _session_efficiency(
        self, session: ChargingSession, end_soc: float | None, kwh: float, battery_kwh: float
    ) -> float | None:
        """Battery energy as a share of the charger energy, for a session long enough to tell.

        Not for a session whose charger energy was itself taken from the state of charge.
        """
        if session.fallback_kwh > 0 or kwh <= 0 or session.start_soc is None or end_soc is None:
            return None
        if end_soc - session.start_soc < MIN_EFFICIENCY_POINTS:
            return None
        pct = battery_kwh / kwh * 100
        if not EFFICIENCY_BOUNDS_PCT[0] <= pct <= EFFICIENCY_BOUNDS_PCT[1]:
            return None
        st = self.state
        st.eff_charger_kwh += kwh
        st.eff_battery_kwh += battery_kwh
        st.eff_sessions += 1
        st.eff_last_pct = pct
        return pct

    # ------------------------------------------------------------------ temperature

    def current_temp_c(self) -> float | None:
        """Outside temperature: the sensor, else the weather entity, else None."""
        sensor = self.config.get(CONF_TEMPERATURE_SENSOR)
        if sensor:
            value = state_celsius(self.hass.states.get(sensor))
            if value is not None:
                return value
        weather = self.config.get(CONF_WEATHER_ENTITY)
        if weather:
            return weather_celsius(self.hass.states.get(weather))
        return None

    @callback
    def _on_temperature_change(self, event: Event[EventStateChangedData]) -> None:
        weather = self.config.get(CONF_WEATHER_ENTITY)
        if (
            self.forecast_tomorrow_c is None
            and weather
            and event.data["entity_id"] == weather
            and _valid(event.data["new_state"])
        ):
            # The weather entity was not there yet when the engine started.
            self.entry.async_create_task(self.hass, self.async_refresh_forecast(), "ford_ev forecast")
        self.notify_listeners()

    @callback
    def _on_price_change(self, _event: Event[EventStateChangedData]) -> None:
        recorded = self._record_prices()
        if recorded:
            self._solar_split(dt_util.utcnow().timestamp())
        if self.state.unpriced:
            self._roll()
        # Before the battery is valued: its seed is the average paid.
        priced = self._price_unpriced()
        seeded = self._ensure_cost_seed()
        if self._ensure_solar_savings() or seeded or priced:
            self._roll()
            self.save()
        elif recorded:
            self.save()
        self.notify_listeners()

    @callback
    def _on_forecast_time(self, _now: datetime) -> None:
        self.entry.async_create_task(self.hass, self.async_refresh_forecast(), "ford_ev forecast")

    async def async_refresh_forecast(self) -> None:
        """Tomorrow's mean temperature from the weather entity's daily forecast."""
        weather = self.config.get(CONF_WEATHER_ENTITY)
        value: float | None = None
        if weather and self.hass.services.has_service("weather", "get_forecasts"):
            try:
                response = await self.hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"type": "daily"},
                    target={"entity_id": weather},
                    blocking=True,
                    return_response=True,
                )
                value = self._parse_forecast(weather, response)
            except Exception:  # noqa: BLE001 - a missing forecast must never break the engine
                _LOGGER.debug("Forecast for %s unavailable", weather, exc_info=True)
        if value != self.forecast_tomorrow_c:
            self.forecast_tomorrow_c = value
            self.notify_listeners()

    def _parse_forecast(self, weather: str, response: Any) -> float | None:
        forecast = (response or {}).get(weather, {}).get("forecast") or []
        tomorrow = (dt_util.now() + timedelta(days=1)).date()
        state = self.hass.states.get(weather)
        unit = state.attributes.get("temperature_unit") if state else None
        for item in forecast:
            when = dt_util.parse_datetime(str(item.get("datetime", "")))
            if when is None or dt_util.as_local(when).date() != tomorrow:
                continue
            high = item.get("temperature")
            low = item.get("templow")
            if high is None:
                return None
            mean = (float(high) + float(low)) / 2 if low is not None else float(high)
            return to_celsius(mean, unit)
        return None

    # ------------------------------------------------------------------ trips

    def _on_ignition(self, prev: str | None, new_state: State) -> None:
        new = new_state.state
        st = self.state
        # prev is None for the first value after a restart: a trip may have started while stopped.
        if new != "OFF" and (prev == "OFF" or (prev is None and st.model.trip_start_ts is None)):
            self._leave_last_trip()
            if st.pending_trip_end_ts is not None and st.model.trip_start_ts is not None:
                # Back on before the trip was closed (a short stop): the same trip goes on.
                st.trip_pause_s += max(0.0, new_state.last_changed.timestamp() - st.pending_trip_end_ts)
                if self._trip_end_timer is not None:
                    self._trip_end_timer()
                    self._trip_end_timer = None
                st.pending_trip_end_ts = None
            else:
                self._open_trip(new_state.last_changed.timestamp())
            self.save()
        elif new == "OFF" and (
            prev not in (None, "OFF")
            # First value after a restart: close a trip that was open when Home Assistant stopped.
            or (prev is None and st.model.trip_start_ts is not None and st.pending_trip_end_ts is None)
        ):
            st.pending_trip_end_ts = new_state.last_changed.timestamp()
            if self._trip_end_timer is not None:
                self._trip_end_timer()
            self._trip_end_timer = async_call_later(self.hass, TRIP_END_DELAY_S, self._on_trip_end_timer)
            self.save()

    def _leave_last_trip(self) -> None:
        """The car moves again: a later position is no longer where the last logged trip ended, and a
        later odometer reading is this drive's, not the one closed without distance."""
        st = self.state
        st.log_amend_end = st.odo_amend_end = None
        if st.provisional_trip is not None:
            # Its energy stays booked as parked, and so does what it holds of owed energy.
            self._move_pending("prov", "parked", 1.0)
        st.provisional_trip = None

    def _open_trip(self, start_ts: float) -> None:
        """Begin a trip at what the car and the counters show now."""
        st = self.state
        st.model = replace(st.model, trip_start_ts=start_ts, trip_start_temp=self.current_temp_c())
        st.trip_energy_start = st.soc.energy_used
        st.trip_cost_start = st.driving_cost
        st.trip_start_unknown = False
        self._move_pending("open", "", 1.0)
        st.trip_regen = st.trip_extra_kwh = st.trip_extra_cost = 0.0
        st.trip_start_pos = position_of(self.fcq_state("tracker")) or self.trip_log.parked_position(st.model.odo_accounted)
        st.trip_start_soc = self.current_soc()
        st.trip_via = []
        st.trip_pause_s = st.trip_gap_s = 0.0
        st.trip_refresh = None
        st.pending_gap = None

    def _on_silence(self, prev: str | None, refresh: str) -> None:
        """An update of the car: after a long silence with a trip open, check whether it stood still.

        The refresh time comes before the update's odometer, so the check waits for the rest of it.
        """
        st = self.state
        opened, odometer = st.model.trip_start_ts, st.last_odometer_km
        if opened is None:
            return
        before, after = dt_util.parse_datetime(st.trip_refresh or prev or ""), dt_util.parse_datetime(refresh)
        if after is None or (before is not None and after.timestamp() <= before.timestamp()):
            return
        st.trip_refresh = refresh
        self.save()
        if odometer is None or before is None or before.timestamp() < opened:
            return
        if after.timestamp() - before.timestamp() < SILENT_STOP_S:
            return
        if dt_util.utcnow().timestamp() - opened <= SAME_UPDATE_S:
            # The trip began with this update: the car was silent before it.
            return
        st.pending_gap = [before.timestamp(), after.timestamp(), odometer]
        if self._silence_timer is not None:
            self._silence_timer()
        self._silence_timer = async_call_later(self.hass, SAME_UPDATE_S, self._on_silence_timer)

    @callback
    def _on_silence_timer(self, _now: datetime) -> None:
        """End the trip where the silence began, when the car hardly moved in it.

        The ignition off was not reported, or only now. What the first update after the silence reports
        is that trip's, as after any close; with the ignition on, a new trip runs since that update.
        """
        self._silence_timer = None
        self._resolve_gap()

    def _resolve_gap(self) -> None:
        st = self.state
        odometer = state_km(self.fcq_state("odometer"))
        if not st.pending_gap or st.model.trip_start_ts is None or odometer is None:
            return
        start, end, odometer_before = st.pending_gap
        st.pending_gap = None
        if odometer < odometer_before or odometer - odometer_before >= SILENT_STOP_KMH * (end - start) / 3600:
            st.trip_gap_s += end - start
            self.save()
            return
        running = st.pending_trip_end_ts is None and self._last_valid.get("ignitionstatus") != "OFF"
        if self._trip_end_timer is not None:
            self._trip_end_timer()
            self._trip_end_timer = None
        self._account_trip(start, stop_gap_s=end - start)
        if running:
            self._leave_last_trip()
            self._open_trip(end)
            st.trip_refresh = self._last_valid.get("lastrefresh")
            self.save()

    @callback
    def _on_trip_end_timer(self, _now: datetime) -> None:
        self._trip_end_timer = None
        if self.state.pending_trip_end_ts is not None:
            self._account_trip(self.state.pending_trip_end_ts)

    def _account_trip(self, end_ts: float, stop_gap_s: float = 0.0) -> None:
        """Charge the trip to the model; without an odometer reading it stays pending."""
        st = self.state
        odometer = state_km(self.fcq_state("odometer"))
        if odometer is None:
            st.pending_trip_end_ts = end_ts
            self.save()
            return
        st.pending_trip_end_ts = None
        if st.trip_start_unknown:
            # Begun while Home Assistant was stopped: a trip of unknown start, as a drive while stopped is.
            st.model = replace(st.model, trip_start_ts=None, trip_start_temp=None)
            st.trip_start_unknown = False
        temp = self.current_temp_c()
        before = st.model
        st.model = account_trip(
            st.model,
            TripInput(
                odometer_km=odometer,
                start_ts=st.model.trip_start_ts,
                end_ts=end_ts,
                start_temp_c=st.model.trip_start_temp,
                end_temp_c=temp if temp is not None else FALLBACK_TEMP_C,
                setpoint_c=st.settings.climate_setpoint,
                climate_on=st.settings.climate_on,
            ),
            self.capacity_kwh,
        )
        self._record_trip(before, odometer, end_ts, temp, stop_gap_s)
        self._follow_car_soc()
        self.notify_listeners()
        self.save()

    def _record_trip(
        self, before: RangeModelState, odometer: float, end_ts: float, end_temp: float | None, stop_gap_s: float
    ) -> None:
        """Keep the finished trip as a record and add it to its temperature band."""
        st = self.state
        energy_start, cost_start = st.trip_energy_start, st.trip_cost_start
        st.trip_energy_start = st.trip_cost_start = None
        # With the regeneration earlier trips left in the credit that this one used.
        extra_kwh, extra_cost, regen = st.trip_extra_kwh, st.trip_extra_cost, st.trip_regen
        st.trip_extra_kwh = st.trip_extra_cost = st.trip_regen = 0.0
        kwh = st.soc.energy_used - energy_start + extra_kwh if energy_start is not None else None
        cost = st.driving_cost - cost_start + extra_cost if kwh is not None and cost_start is not None else None
        km = odometer - before.odo_accounted if before.odo_accounted is not None else None
        start_pos, start_soc, via = st.trip_start_pos, st.trip_start_soc, st.trip_via
        st.trip_start_pos = st.trip_start_soc = None
        st.trip_via = []
        tracker = self.fcq_state("tracker")
        end_pos, soc_end = position_of(tracker), self.current_soc()
        confirmed = bool(
            tracker and end_pos and self._last_valid.get("ignitionstatus") == "OFF"
            and tracker.last_updated.timestamp() >= end_ts
        )
        timing = {"gap_s": st.trip_gap_s, "stop_gap_s": stop_gap_s, "pause_s": st.trip_pause_s}
        st.trip_gap_s = st.trip_pause_s = 0.0
        st.trip_refresh = st.pending_gap = None
        # The car's last update the trip was closed with: readings in its next one are still the trip's.
        refresh = self._last_valid.get("lastrefresh")
        if km is None or km < MIN_TRIP_KM:
            if kwh:
                # Ignition on without driving, for example to warm the cabin.
                st.idle_energy += kwh
                st.parked_energy += kwh
                st.parked_cost += cost or 0.0
                self._take_parked(kwh)
            # Booked as parked, through the record of a drive closed without distance when there is one.
            self._move_pending("open", ("prov" if km is not None else "parked") if kwh else "", 1.0)
            if km is not None:
                # Or a drive whose odometer has not caught up yet: a later reading makes it a trip.
                st.provisional_trip = {
                    "start_ts": before.trip_start_ts,
                    "start_temp": before.trip_start_temp,
                    "end_ts": end_ts,
                    "end_temp": end_temp,
                    "odo": before.odo_accounted,
                    "kwh": kwh,
                    "cost": cost,
                    "late_kwh": 0.0,
                    "late_cost": 0.0,
                    # Its regeneration the credit still holds (points): taken off when it becomes a trip.
                    "regen": min(st.soc.regen_credit, regen),
                    "start_pos": start_pos,
                    "start_soc": start_soc,
                    "via": via,
                    "end_pos": end_pos,
                    "to_confirmed": confirmed,
                    "timing": timing,
                    "end_soc": soc_end,
                    "setpoint": st.settings.climate_setpoint,
                    "climate_on": st.settings.climate_on,
                    "refresh": refresh,
                }
            return
        # Regeneration of this drive the credit still holds (a later drop within the drive did not
        # use it): its energy is this drive's, not the next one's.
        own = min(st.soc.regen_credit, regen) / 100 * self.capacity_kwh
        if own > 0 and kwh is not None:
            self._regen_pending("open", own, kwh, cost)
            value = self._regen_value(own, kwh, cost)
            kwh -= own
            cost = cost - value if cost is not None else None
            st.regen_kwh += own
            st.regen_cost += value
        self._log_trip(before, before.odo_accounted, odometer, end_ts, end_temp, kwh, cost,
                       start_pos, start_soc, via, soc_end, end_pos, refresh, confirmed, timing)
        self._move_pending("open", self._trip_holder(st.last_trip or {}), 1.0)

    def _log_trip(
        self,
        before: RangeModelState,
        odo_start: float | None,
        odometer: float,
        end_ts: float,
        end_temp: float | None,
        kwh: float | None,
        cost: float | None,
        start_pos: Position | None,
        start_soc: float | None,
        via: list[Any],
        soc_end: float | None,
        end_pos: Position | None,
        refresh: str | None,
        confirmed: bool,
        timing: dict[str, float] | None,
    ) -> None:
        """Record a finished trip: bands, statistics, the last trip, the log and its event.

        refresh: the car's refresh time at the close (see _first_update).
        """
        st = self.state
        km = odometer - (odo_start if odo_start is not None else odometer)
        start_ts = before.trip_start_ts
        hours = (end_ts - start_ts) / 3600 if start_ts is not None else None
        if hours is not None and not 0 < hours < MAX_TRIP_HOURS:
            start_ts = hours = None
        durations: dict[str, float | None] = {}
        if timing:
            durations = {"gap_s": timing["gap_s"], "stop_gap_s": timing["stop_gap_s"]}
            durations["drive_s"] = (
                max(0.0, end_ts - start_ts - timing["pause_s"]) if start_ts is not None and not timing["gap_s"] else None
            )
        if start_ts is not None and before.trip_start_temp is not None and end_temp is not None:
            temp: float | None = (before.trip_start_temp + end_temp) / 2
        else:
            temp = end_temp
        band = bin_key(temp) if kwh is not None and temp is not None else None
        if band is not None:
            add_to_bin(st.temp_bins, band, km=km, kwh=kwh or 0.0, cost=cost or 0.0)
        elif kwh is not None and st.trips_no_temp is not None:
            add_to(st.trips_no_temp, km=km, kwh=kwh, cost=cost or 0.0)
        speed = km / hours if hours is not None and hours >= 0.02 else None
        speed_band = speed_key(speed) if kwh is not None and speed is not None else None
        if speed_band is not None:
            add_to_bin(st.speed_bins, speed_band, km=km, kwh=kwh or 0.0)
        after = st.model
        predicted = before.a * (after.cycle_x_drive - before.cycle_x_drive) + before.b * (
            after.cycle_x_hvac - before.cycle_x_hvac
        )
        st.trips = [
            *st.trips,
            {
                "end_ts": end_ts,
                "km": round(km, 1),
                "kwh": kwh,
                "min": int(hours * 60) if hours is not None else None,
                "speed": round(speed) if speed is not None else None,
                "temp": round(temp, 1) if temp is not None else None,
                "pred": round(predicted, 3),
                **durations,
            },
        ][-TRIP_LOG_SIZE:]
        record: dict[str, Any] = {
            "start": dt_util.as_local(dt_util.utc_from_timestamp(start_ts)).isoformat() if start_ts is not None else None,
            "end": dt_util.as_local(dt_util.utc_from_timestamp(end_ts)).isoformat(),
            "end_ts": end_ts,
            "duration_min": int(hours * 60) if hours is not None else None,
            "km": round(km, 1),
            "avg_speed": round(km / hours) if hours is not None and hours >= 0.02 else None,
            "temperature": round(temp, 1) if temp is not None else None,
            "kwh": kwh,
            "cost": cost,
            "bin": band,
            "speed_bin": speed_band,
            "refresh": refresh,
            **durations,
        }
        self._finish_trip_record(record)
        st.last_trip = record
        logged = build_record(
            start_ts=start_ts,
            end_ts=end_ts,
            km=km,
            minutes=record["duration_min"],
            kwh=kwh,
            cost=cost,
            speed=record["avg_speed"],
            temp=record["temperature"],
            pred=round(predicted, 3),
            soc_start=start_soc,
            soc_end=soc_end,
            odo_start=odo_start,
            odo_end=odometer,
            start_pos=start_pos,
            via=via,
            end_pos=end_pos,
        )
        logged.update(durations, to_confirmed=confirmed)
        self.trip_log.add(logged)
        st.log_amend_end = st.odo_amend_end = end_ts
        self.emit("report", "trip_finished", {k: v for k, v in record.items() if k not in _INTERNAL_TRIP_KEYS})

    def _finish_trip_record(self, record: dict[str, Any]) -> None:
        """Derived figures and the text of a trip record; again when energy arrives late."""
        km, kwh, cost = record["km"], record.get("kwh"), record.get("cost")
        # Below one point of state of charge the energy is only known to be less than that point.
        below = below_soc_step(kwh, self.soc_step_kwh)
        if below:
            record["kwh_max"] = self.soc_step_kwh
            record["cost_max"] = self.soc_step_cost()
        else:
            record.pop("kwh_max", None)
            record.pop("cost_max", None)
        enough = km >= MIN_TRIP_CONSUMPTION_KM and not below
        record["kwh100"] = round(kwh / km * 100, 1) if kwh is not None and enough else None
        record["cost100"] = round(cost / km * 100, 2) if cost is not None and enough else None
        end = dt_util.parse_datetime(record["end"])
        start = dt_util.parse_datetime(record["start"]) if record.get("start") else None
        when = f"{start:%d.%m %H:%M}-{end:%H:%M}" if start and end else f"{end:%d.%m %H:%M}" if end else ""
        summary = f"{when}, {km:.0f} km"
        if below:
            summary += f", < {step_bound(record['kwh_max']):.1f} kWh"
        elif kwh is not None:
            summary += f", {kwh:.1f} kWh"
            if record["kwh100"] is not None:
                summary += f" ({record['kwh100']:.1f} kWh/100 km)"
        if record.get("temperature") is not None:
            summary += f", {record['temperature']:.0f} °C"
        if below and record["cost_max"] is not None:
            summary += f", < {record['cost_max']:.2f} {self.hass.config.currency}"
        elif cost is not None and self.state.battery_value is not None:
            summary += f", {cost:.2f} {self.hass.config.currency}"
        record["summary"] = summary

    def _on_position(self, pos: Position | None) -> None:
        """A new position: a stop of the open trip, or a late end of the last logged one."""
        st = self.state
        if pos is None:
            return
        if st.model.trip_start_ts is not None:
            # Also while the trip is being closed: the ignition may come back on (a short stop).
            last = st.trip_via[-1] if st.trip_via else st.trip_start_pos
            if pos != last:
                st.trip_via.append(pos)
                self.save()
            return
        if st.log_amend_end is None or self._last_valid.get("ignitionstatus") != "OFF":
            return
        if dt_util.utcnow().timestamp() - st.log_amend_end > LATE_POSITION_S:
            st.log_amend_end = None
            self.save()
            return
        logged = self.trip_log.find(st.log_amend_end)
        if logged is not None and (logged.get("to") != pos or not logged.get("to_confirmed")):
            logged["to"] = pos
            logged["to_confirmed"] = True
            self.trip_log.changed()

    def _recover_trip(self) -> None:
        st = self.state
        refresh = self._last_valid.get("lastrefresh")
        if st.model.trip_start_ts is not None and st.pending_trip_end_ts is None and refresh and not st.pending_gap:
            self._on_silence(None, refresh)
        if st.pending_gap:
            if self._silence_timer is not None:
                self._silence_timer()
                self._silence_timer = None
            self._resolve_gap()
        if st.pending_trip_end_ts is not None:
            self._account_trip(st.pending_trip_end_ts)
            return
        ignition = self.fcq_state("ignitionstatus")
        if st.model.trip_start_ts is not None and ignition is not None and ignition.state == "OFF":
            self._account_trip(ignition.last_changed.timestamp())

    def _open_running_trip(self) -> None:
        """The ignition is on as Home Assistant starts, with no trip open: no change will report it,
        so the drive is opened now, as a first value after a restart opens it. Before the catch-up:
        the energy used while stopped is the drive's, as its distance since the last trip is."""
        st = self.state
        ignition = self.fcq_state("ignitionstatus")
        if st.model.trip_start_ts is not None or not _valid(ignition) or ignition.state == "OFF":  # type: ignore[union-attr]
            return
        odometer, soc = state_km(self.fcq_state("odometer")), state_soc(self.fcq_state("soc"))
        moved = (odometer is not None and st.last_odometer_km is not None and odometer > st.last_odometer_km) or (
            soc is not None and st.soc.last_soc is not None and soc < st.soc.last_soc
        )
        self._on_ignition(None, ignition)  # type: ignore[arg-type]
        # Driven while stopped: the drive began before the ignition was seen on.
        st.trip_start_unknown = moved

    # ------------------------------------------------------------------ range model

    def _seeded_model(self, avg_speed: float | None = None) -> RangeModelState:
        soc = state_soc(self.fcq_state("soc"))
        temp = self.current_temp_c()
        speed = avg_speed if avg_speed is not None else RangeModelState().avg_speed
        settings = self.state.settings
        a0 = seed_drive_factor(
            soc,
            state_km(self.fcq_state("elveh")),
            self.capacity_kwh,
            temp if temp is not None else 20.0,
            settings.climate_setpoint,
            settings.climate_on,
            speed,
        )
        capacity = self.capacity_kwh
        energy = soc / 100 * capacity if soc is not None else None
        model = RangeModelState(
            a=a0,
            a0=a0,
            model_energy=energy,
            cycle_deficit=capacity - energy if energy is not None else None,
            odo_accounted=state_km(self.fcq_state("odometer")),
        )
        if avg_speed is not None:
            model = replace(model, avg_speed=avg_speed)
        return model

    def _seed_model(self) -> None:
        self.state.model = self._seeded_model()

    def reset_range_model(self) -> None:
        """Back to the initial factors; model SoC from the car's SoC. Keeps the average speed."""
        self.state.model = self._seeded_model(avg_speed=self.state.model.avg_speed)
        self.notify_listeners()
        self.save()

    def _start_calibration_timer(self) -> None:
        if self._calibration_timer is None:
            self._calibration_timer = async_call_later(self.hass, CALIBRATION_DELAY_S, self._on_calibration_timer)

    @callback
    def _on_calibration_timer(self, _now: datetime) -> None:
        self._calibration_timer = None
        soc = state_soc(self.fcq_state("soc"))
        now_ts = dt_util.utcnow().timestamp()
        if soc is None or soc < SOC_FULL:
            return
        # Vehicles without a charger counter: the open session's energy must be in this cycle.
        self._apply_session_fallback()
        self._calibrate(now_ts)

    def _calibrate(self, now_ts: float, end_deficit: float = 0.0) -> None:
        """Close the cycle. end_deficit is what the battery is short of full: 0 at 100 %."""
        if not calibration_allowed(self.state.model, now_ts):
            # Too soon after the last calibration, or too little charged to refit: the battery is
            # still known to be full (or at the target), and the model battery follows.
            self.state.model = sync_full(self.state.model, self.capacity_kwh, end_deficit)
            self.notify_listeners()
            self.save()
            return
        session_kwh, start_soc_car, start_soc_model, from_soc = self._calibration_session()
        # Below 100 % the session does not end at a known full battery: no capacity estimate.
        from_soc = from_soc or end_deficit > 0
        estimate = None if from_soc else capacity_estimate(session_kwh, start_soc_car)
        if estimate is not None:
            st = self.state
            st.capacity_estimate = estimate
            st.capacity_estimates = [*st.capacity_estimates, estimate][-CAPACITY_ESTIMATES_KEPT:]
        self.state.model, result = calibrate(
            self.state.model,
            self.capacity_kwh,
            now_ts,
            session_kwh,
            start_soc_car,
            start_soc_model,
            estimate_capacity=not from_soc,
            end_deficit=end_deficit,
            efficiency=self._efficiency(),
        )
        factors = (
            f"Drive x{result.a:.2f}, climate x{result.b:.2f}." if result.valid else f"Not used (ratio {result.ratio:.2f})."
        )
        parked = f" (+{result.parked_kwh:.1f} parked)" if result.parked_kwh > 0 else ""
        error = f"{result.error_pct:+.1f}%" if result.error_pct is not None else "no driving energy measured"
        summary = (
            f"{result.km:.0f} km, {result.used_kwh:.1f} kWh used{parked}, model {result.predicted_kwh:.1f} kWh "
            f"({error}). {factors}"
        )
        self.emit("report", "calibration", {**asdict(result), "summary": summary})
        self.notify_listeners()
        self.save()

    def _calibration_session(self) -> tuple[float | None, float | None, float | None, bool]:
        """The final charge of the cycle: kWh, car and model SoC at its start, and whether part
        of the kWh was taken from the state of charge."""
        st = self.state
        session = st.session
        if session is not None:
            return (
                st.charger_energy - session.charger_at_start,
                session.start_soc,
                session.model_soc_at_start,
                session.fallback_kwh > 0,
            )
        last = st.last_session
        if last:
            end = dt_util.parse_datetime(str(last.get("end", "")))
            if end is not None and dt_util.utcnow() - end <= LAST_SESSION_MAX_AGE:
                end_soc = last.get("end_soc")
                # Full now, but the session ended below full (the rest came downhill): its energy
                # is not a full battery's, so no capacity sample or start from the charger.
                ended_full = end_soc is not None and end_soc >= SOC_FULL
                return (
                    last.get("kwh") if ended_full else None,
                    last.get("start_soc"),
                    last.get("model_soc_at_start"),
                    (last.get("estimated_kwh") or 0.0) > 0,
                )
        return None, None, None, False

    # ------------------------------------------------------------------ timers

    @callback
    def _on_midnight(self, _now: datetime) -> None:
        self._roll()
        self.notify_listeners()
        self.save()


@dataclass
class FordEvRuntime:
    """Objects owned by one config entry."""

    engine: FordEvEngine
    alerts: Any = None


type FordEvConfigEntry = ConfigEntry[FordEvRuntime]
