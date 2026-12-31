"""Everything the engine persists, with (de)serialisation for the Store."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any

from .accounting import SocAccountingState
from .const import NOTIFY_DEFAULT_OFF, NOTIFY_KEYS
from .periods import LIFETIME, PeriodSnapshot, PeriodState, add_distance
from .range_model import RangeModelState

STORAGE_VERSION = 1
SESSION_LOG_SIZE = 50


def _default_notify() -> dict[str, bool]:
    return {key: key not in NOTIFY_DEFAULT_OFF for key in NOTIFY_KEYS}


@dataclass
class Settings:
    """Settings exposed as number and switch entities."""

    climate_on: bool = True
    climate_setpoint: float = 21.0
    charge_target: float = 100.0
    plug_in_reminder_soc: float = 40.0
    notify: dict[str, bool] = field(default_factory=_default_notify)


@dataclass
class ChargingSession:
    """An open charging session."""

    start_ts: float
    start_soc: float | None
    charger_at_start: float
    added_at_start: float
    cost_at_start: float
    model_soc_at_start: float | None
    home: bool
    # False until the session's first energy is counted, which fixes `home`.
    home_known: bool = True
    fallback_kwh: float = 0.0
    # Energy counted while the car reported DC charging; it stops reporting the type when unplugged.
    dc_kwh: float = 0.0
    # The charger counter was read in this session, and how often it started again from zero.
    counter_seen: bool = False
    counter_restarts: int = 0
    # The counter's first change in this session went up from the value an earlier run left: if
    # its start from zero was missed, that value is what the counter did not report.
    counter_missed_kwh: float = 0.0
    # Part of fallback_kwh the counter has not reported yet: later counter steps of the session
    # are set against it first, so the same energy is not counted twice.
    fallback_open: float = 0.0
    # Solar surplus of the session that counted energy did not use, for an estimate.
    solar_unused: float = 0.0
    # The charging type the car last reported in this session (True for DC); it clears it when
    # unplugged. None until one is known.
    dc: bool | None = None
    # Solar surplus over the session's counter steps, per power level as [seconds, kWh], and their
    # time: an estimate of energy the counter missed takes solar at the session's power, as a step
    # does. solar_at_start: the solar energy counted when the session began; None for a session
    # opened before 0.6.20, which keeps the old estimate (solar_unused).
    solar_profile: dict[str, list[float]] = field(default_factory=dict)
    solar_seconds: float = 0.0
    solar_at_start: float | None = None
    # Its cost can be set later (public_charges). Decided when it opens, and only ever changed to
    # False; a session opened before 0.8.0 cannot.
    correctable: bool = False


@dataclass
class EngineState:
    """All persisted engine state."""

    soc: SocAccountingState = field(default_factory=SocAccountingState)
    charger_last_reading: float | None = None
    charger_energy: float = 0.0
    charger_energy_home: float = 0.0
    charger_energy_solar: float = 0.0
    # What the meter billed for charging at home: the charger's kWh plus the losses set when it was
    # charged. None in state stored before 0.6.3 until it is derived.
    billed_energy_home: float | None = 0.0
    # Saved by the solar energy, at the price difference when it was charged. None in state stored
    # before 0.6.1 until the solar energy charged so far is valued.
    solar_savings: float | None = 0.0
    charger_last_ts: float | None = None
    # Solar surplus added up since solar_start_ts (the charger counter's last change, or a
    # session start), kept across a restart; the time Home Assistant was stopped counts nothing.
    solar_start_ts: float | None = None
    solar_kwh: float = 0.0
    # The same surplus per power level (kW, 0.1 kW steps) as [seconds, kWh]: energy charged at a
    # steady power over the step uses at most that power of it at any time. None in state stored
    # before 0.6.8 until it is derived from solar_kwh.
    solar_profile: dict[str, list[float]] | None = field(default_factory=dict)
    # cost is the total; it always equals cost_home + cost_public.
    cost: float = 0.0
    cost_home: float = 0.0
    cost_public: float = 0.0
    # The part of charger_energy and cost entered as past charges: the battery's first valuation
    # leaves it out, since that energy may have been used before tracking started.
    past_charger_energy: float = 0.0
    past_cost: float = 0.0
    # What is owed for energy charged while a configured price had no value, one entry per kind
    # (home, public) and session (its start_ts, or None): grid_kwh, solar_kwh, public_kwh waiting
    # for their price; for the solar savings, savings (known part) and savings_grid_kwh /
    # savings_solar_kwh waiting for the grid / solar price.
    unpriced: list[dict[str, Any]] = field(default_factory=list)
    # Public charges whose cost can be set to what was paid, oldest first (see public_charges.py): id,
    # session (its start_ts, None for energy counted just before one), end_ts and kwh once closed,
    # public_kwh billed and money booked, both also per holder as in unpriced and per day (parts).
    public_charges: list[dict[str, Any]] = field(default_factory=list)
    # Corrections made so far, and the trip log rows they changed, with their new cost, until the
    # stored log has them.
    cost_revision: int = 0
    trip_cost_fixes: list[dict[str, Any]] = field(default_factory=list)
    session: ChargingSession | None = None
    pending_session_end: dict[str, Any] | None = None
    # Estimated energy of the last closed session that the counter has not reported yet: a later
    # rise of the counter outside a session is set against it first.
    late_estimate: float = 0.0
    last_session: dict[str, Any] | None = None
    periods: PeriodState = field(default_factory=PeriodState)
    model: RangeModelState = field(default_factory=RangeModelState)
    settings: Settings = field(default_factory=Settings)
    pending_trip_end_ts: float | None = None
    last_odometer_km: float | None = None
    # Added to the odometer for the km tracked: after an odometer that went back (a new instrument
    # cluster) the distance goes on from where it was.
    odometer_offset: float = 0.0
    # The open trip began while Home Assistant was stopped: its start, duration and speed are not known.
    trip_start_unknown: bool = False
    alerts_armed: dict[str, bool] = field(default_factory=dict)
    # Money value of the energy now in the battery; None until cost tracking is seeded.
    battery_value: float | None = None
    # Cost of the energy taken out of the battery, driving and parked.
    driving_cost: float = 0.0
    parked_energy: float = 0.0
    parked_cost: float = 0.0
    parked_since: str | None = None  # ISO date
    trip_energy_start: float | None = None
    trip_cost_start: float | None = None
    last_trip: dict[str, Any] | None = None
    temp_bins: dict[str, dict[str, float]] = field(default_factory=dict)
    # Trips with measured energy but no outside temperature, in no band: km, kwh, cost. None in
    # state stored before 0.6.4 until it is taken from the trip log.
    trips_no_temp: dict[str, float] | None = field(default_factory=dict)
    speed_bins: dict[str, dict[str, float]] = field(default_factory=dict)
    # The last trips, oldest first: end_ts, km, kwh, min, speed, temp, pred (the model's kWh).
    trips: list[dict[str, Any]] = field(default_factory=list)
    # Part of parked_energy used with the ignition on and the car not moving.
    idle_energy: float = 0.0
    # Finished charging sessions that delivered energy.
    sessions_count: int = 0
    sessions_kwh: float = 0.0
    session_log: list[dict[str, Any]] = field(default_factory=list)
    sessions_measured_kwh: float = 0.0
    sessions_estimated_kwh: float = 0.0
    sessions_dc_kwh: float = 0.0
    sessions_start_soc_sum: float = 0.0
    sessions_start_soc_count: int = 0
    capacity_estimate: float | None = None
    # The last estimates, oldest first; the sensor shows their median.
    capacity_estimates: list[float] = field(default_factory=list)
    # Last value read from each price entity, by entity ID, for when it is unavailable.
    last_prices: dict[str, float] = field(default_factory=dict)
    # When each charging price ("home", "solar", "public") changed, as [ts, value], oldest first: a
    # counter step is priced at those in effect while it charged.
    price_history: dict[str, list[list[float]]] = field(default_factory=dict)
    # Charger and battery energy of the sessions long enough to compare the two.
    eff_charger_kwh: float = 0.0
    eff_battery_kwh: float = 0.0
    eff_sessions: int = 0
    eff_last_pct: float | None = None
    # The counters at the last weekly summary, with "ts"; the next one reports the difference.
    summary_totals: dict[str, float] | None = None
    # The open trip, for the trip log: position and car SoC at the start, positions seen since.
    trip_start_pos: list[float] | None = None
    trip_start_soc: float | None = None
    trip_via: list[list[float]] = field(default_factory=list)
    trip_pause_s: float = 0.0
    trip_gap_s: float = 0.0
    trip_refresh: str | None = None
    pending_gap: list[float] | None = None
    # End of the last logged trip while a late position may still correct where it ended.
    log_amend_end: float | None = None
    # A drive closed without distance, its energy booked as parked: the odometer may report the
    # distance late. Kept until the next ignition on.
    provisional_trip: dict[str, Any] | None = None
    # The state of charge before it began to rise while plugged in, with no session open yet: the
    # car may report the plug status after the charge's first rise.
    pre_session: dict[str, Any] | None = None
    # Usable capacity the model battery's kWh are stored at: a changed capacity rescales them.
    # None in state stored before 0.6.11.
    model_capacity_kwh: float | None = None
    # End of the last logged trip until the ignition is on again: distance the odometer reports
    # later is that trip's.
    odo_amend_end: float | None = None
    # State-of-charge points of the open trip's regeneration the credit still holds, and energy
    # (with its value) that trip took from regeneration credited to an earlier one.
    trip_regen: float = 0.0
    trip_extra_kwh: float = 0.0
    trip_extra_cost: float = 0.0
    # Regeneration taken off the trip it happened in that is still in the credit: the drop that
    # uses the credit used this energy, at this value.
    regen_kwh: float = 0.0
    regen_cost: float = 0.0

    @classmethod
    def new(cls) -> EngineState:
        """Fresh state for a new vehicle."""
        return cls()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable form."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EngineState:
        """Rebuild from stored data, ignoring unknown keys and defaulting missing ones."""
        st = _build(cls, data)
        if "cost_home" not in data:
            # Before 0.2.0 only charging at home was priced.
            st.cost_home = st.cost
        if "solar_savings" not in data and st.charger_energy_solar > 0:
            st.solar_savings = None
        if "billed_energy_home" not in data and st.charger_energy_home > 0:
            st.billed_energy_home = None
        st.soc =_build(SocAccountingState, data.get("soc") or {})
        st.model = _build(RangeModelState, data.get("model") or {})
        settings = _build(Settings, data.get("settings") or {})
        settings.notify = {**_default_notify(), **(settings.notify or {})}
        st.settings = settings
        periods = data.get("periods") or {}
        raw_snapshots = periods.get("snapshots") or {}
        st.periods = add_distance(
            PeriodState(
                snapshots={k: _build(PeriodSnapshot, v) for k, v in raw_snapshots.items()},
                previous=dict(periods.get("previous") or {}),
            )
        )
        lifetime, month = st.periods.snapshots.get(LIFETIME), st.periods.snapshots.get("month")
        if (
            lifetime is not None
            and "start_known" not in raw_snapshots.get(LIFETIME, {})
            and month is not None
            and lifetime.start == month.start
            and "month" not in st.periods.previous
        ):
            # Stored before 0.6.4: a lifetime that began with the month may have been seeded from it.
            lifetime.start_known = False
        session = data.get("session")
        st.session = _build(ChargingSession, session) if session else None
        if st.session is not None:
            st.session.solar_profile = _solar_profile(st.session.solar_profile, 0.0) or {}
        st.alerts_armed = dict(data.get("alerts_armed") or {})
        st.temp_bins = {str(k): dict(v) for k, v in (data.get("temp_bins") or {}).items()}
        no_temp = data.get("trips_no_temp")
        st.trips_no_temp = {str(k): float(v) for k, v in no_temp.items()} if isinstance(no_temp, dict) else None
        st.speed_bins = {str(k): dict(v) for k, v in (data.get("speed_bins") or {}).items()}
        st.trips = [dict(t) for t in data.get("trips") or []]
        st.session_log = [dict(r) for r in (data.get("session_log") or [])[-SESSION_LOG_SIZE:]]
        st.unpriced = _unpriced(data.get("unpriced"))
        st.public_charges = [
            {**c, "parts": [dict(p) for p in c.get("parts") or []]} for c in data.get("public_charges") or []
        ]
        st.trip_cost_fixes = [dict(f) for f in data.get("trip_cost_fixes") or []]
        st.solar_profile = _solar_profile(data.get("solar_profile"), st.solar_kwh)
        if "capacity_estimate" not in data:
            st.capacity_estimate = (st.model.last_result or {}).get("capacity_estimate_kwh")
        st.capacity_estimates = [float(v) for v in data.get("capacity_estimates") or []]
        if "capacity_estimates" not in data and st.capacity_estimate is not None:
            st.capacity_estimates = [float(st.capacity_estimate)]
        st.last_prices = {str(k): float(v) for k, v in (data.get("last_prices") or {}).items()}
        st.price_history = _price_history(data.get("price_history"))
        summary = data.get("summary_totals")
        st.summary_totals = dict(summary) if summary else None
        st.trip_start_pos = list(data["trip_start_pos"]) if data.get("trip_start_pos") else None
        st.trip_via = [list(p) for p in data.get("trip_via") or []]
        return st


def _solar_profile(raw: Any, solar_kwh: float) -> dict[str, list[float]] | None:
    if not isinstance(raw, dict):
        return None
    if raw and all(isinstance(v, int | float) for v in raw.values()):
        # 0.6.8 kept seconds only, at levels rounded to 0.1 kW: their energy, scaled to the exact sum.
        rounded = sum(float(level) * float(s) / 3600 for level, s in raw.items())
        share = solar_kwh / rounded if rounded > 0 else 0.0
        return {str(level): [float(s), float(level) * float(s) / 3600 * share] for level, s in raw.items()}
    return {
        str(level): [float(value[0]), float(value[1])]
        for level, value in raw.items()
        if isinstance(value, list | tuple) and len(value) == 2
    }


def _price_history(raw: Any) -> dict[str, list[list[float]]]:
    if not isinstance(raw, dict):
        return {}
    history: dict[str, list[list[float]]] = {}
    for kind, points in raw.items():
        if kind in ("home", "solar", "public") and isinstance(points, list):
            valid = [[float(p[0]), float(p[1])] for p in points if isinstance(p, list | tuple) and len(p) == 2]
            history[kind] = sorted(valid)
    return history


def _unpriced(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [dict(e) for e in raw if isinstance(e, dict) and e.get("kind") in ("home", "public")]
    if not isinstance(raw, dict):
        return []
    # 0.6.5 kept only kWh at the meter: every part waits for its price.
    entries: list[dict[str, Any]] = []
    billed, solar = float(raw.get("home_billed", 0.0)), float(raw.get("home_solar", 0.0))
    if billed > 0:
        home: dict[str, Any] = {"kind": "home", "session": None, "grid_kwh": billed - solar}
        if solar > 0:
            home.update(solar_kwh=solar, savings=0.0, savings_grid_kwh=solar, savings_solar_kwh=solar)
        entries.append(home)
    if float(raw.get("public_billed", 0.0)) > 0:
        entries.append({"kind": "public", "session": None, "public_kwh": float(raw["public_billed"])})
    return entries


def _build[T](cls: type[T], data: dict[str, Any]) -> T:
    names = {f.name for f in fields(cls)}  # type: ignore[arg-type]
    return cls(**{k: v for k, v in data.items() if k in names})
