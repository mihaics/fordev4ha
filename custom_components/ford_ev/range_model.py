"""Independent range model, recalibrated at every charge to 100 %.

Trip energy = a * drive(km, T) + b * hours * climate(T, setpoint, on). At 100 % the battery is
full again, so the energy charged since the previous 100 % is the energy really used in that
cycle (less, for the cycle that began at setup, what the battery was short of full then); a and b are refitted from it by ridge least squares with forgetting.

Pure functions, no Home Assistant dependency.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, replace
from typing import Any

BASE_KWH_PER_KM = 0.16
REF_TEMP_C = 20
COLD_COEF = 0.01
HEAT_KW_PER_C = 0.12
COOL_KW_PER_C = 0.08
MIN_SPEED = 5
LAMBDA = 0.85
PRIOR_WEIGHT = 100
A_BOUNDS = (0.5, 2.0)
B_BOUNDS = (0.2, 3.0)
SOC_FULL = 99.5
FALLBACK_TEMP_C = 10.0
BY_TEMPERATURE = (-15, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35)

MIN_TRIP_KM = 0.5
MAX_TRIP_HOURS = 12
MAX_TRIP_SPEED = 160
SPEED_BOUNDS = (10.0, 130.0)
# Distance over which the average speed forgets: of older driving, 37 % is left after it.
SPEED_MEMORY_KM = 100.0
# Points of charge the model battery may be away from the car's. LFP drift stays within it; more is
# an error the model has added up since the last full charge.
MODEL_MAX_GAP = 10.0
MIN_CYCLE_CHARGED_KWH = 1.0
MIN_CALIBRATION_GAP_S = 6 * 3600
MIN_CYCLE_MODEL_KWH = 3.0
RATIO_BOUNDS = (0.5, 2.0)
FULL_WEIGHT_ERROR_PCT = 15.0
CAPACITY_ESTIMATE_MAX_START_SOC = 80
CAPACITY_ESTIMATES_KEPT = 5


def _clamp(value: float, bounds: tuple[float, float]) -> float:
    return min(max(value, bounds[0]), bounds[1])


def drive_kwh(km: float, temp_c: float) -> float:
    """Baseline driving energy, rising 1 % per °C below 20 °C."""
    return km * BASE_KWH_PER_KM * (1 + COLD_COEF * max(0.0, REF_TEMP_C - temp_c))


def climate_kw(temp_c: float, setpoint_c: float, on: bool) -> float:
    """Cabin heating or cooling power."""
    if not on:
        return 0.0
    return HEAT_KW_PER_C * max(0.0, setpoint_c - temp_c) + COOL_KW_PER_C * max(0.0, temp_c - setpoint_c)


def predicted_kwh_per_km(
    temp_c: float, a: float, b: float, avg_speed: float, setpoint_c: float, climate_on: bool
) -> float:
    """Predicted consumption per km at the given conditions."""
    return a * drive_kwh(1, temp_c) + b * climate_kw(temp_c, setpoint_c, climate_on) / max(avg_speed, MIN_SPEED)


@dataclass
class RangeModelState:
    """Learned factors, fit sums, the current cycle and the model battery."""

    a: float = 1.0
    b: float = 1.0
    a0: float = 1.0
    b0: float = 1.0
    s11: float = 0.0
    s12: float = 0.0
    s22: float = 0.0
    s1y: float = 0.0
    s2y: float = 0.0
    calibrations: int = 0
    last_error_pct: float | None = None
    last_calibration: float | None = None
    last_result: dict[str, Any] | None = field(default=None)
    cycle_x_drive: float = 0.0
    cycle_x_hvac: float = 0.0
    cycle_charged: float = 0.0
    # cycle_charged when the model battery was last set to a known full battery without a calibration.
    cycle_charged_synced: float = 0.0
    cycle_km: float = 0.0
    # Energy used while parked in this cycle (also with the ignition on, not moving): not driving.
    cycle_parked: float = 0.0
    # kWh the model battery was short of full when the cycle began: 0 after a calibration, more
    # for the cycle that began at setup or at a reset. None in state stored before 0.5.0.
    cycle_deficit: float | None = None
    model_energy: float | None = None
    avg_speed: float = 45.0
    odo_accounted: float | None = None
    trip_start_ts: float | None = None
    trip_start_temp: float | None = None
    # The last trip accounted, for distance the odometer reports after it: the average speed
    # before it, its time (None when not usable) and its km. None after anything else.
    last_speed_before: float | None = None
    last_hours: float | None = None
    last_km: float | None = None


def _learn_speed(avg_speed: float, km: float, hours: float | None) -> float:
    """The average speed after a trip, when it tells one.

    An average of the time per km, weighted by distance: heating follows time, and a few short
    trips in town must not set the speed a full battery is driven at.
    """
    if hours is None or hours < 0.1 or km < 2 or km / hours >= MAX_TRIP_SPEED:
        return avg_speed
    kept = math.exp(-km / SPEED_MEMORY_KM)
    return _clamp(1 / (kept / avg_speed + (1 - kept) * hours / km), SPEED_BOUNDS)


@dataclass(frozen=True)
class TripInput:
    """One finished trip."""

    odometer_km: float
    start_ts: float | None
    end_ts: float
    start_temp_c: float | None
    end_temp_c: float
    setpoint_c: float
    climate_on: bool


@dataclass(frozen=True)
class CalibrationResult:
    """Outcome of one calibration at 100 %."""

    valid: bool
    fit_weight: float
    ratio: float
    km: float
    charged_kwh: float
    # Energy used driving in the cycle: what was charged, less what only refilled a battery that
    # was not full when the cycle began, less parked_kwh.
    used_kwh: float
    parked_kwh: float
    predicted_kwh: float
    error_pct: float | None
    a: float
    b: float
    capacity_estimate_kwh: float | None
    soc_start_car: float | None
    soc_start_model: float | None
    soc_start_charger: float | None


def account_trip(st: RangeModelState, trip: TripInput, capacity_kwh: float) -> RangeModelState:
    """Charge one trip to the model and to the current cycle."""
    st = replace(st, trip_start_ts=None, trip_start_temp=None, last_speed_before=None, last_hours=None, last_km=None)
    if st.odo_accounted is None:
        return replace(st, odo_accounted=trip.odometer_km)
    km = trip.odometer_km - st.odo_accounted
    if km < 0:
        return replace(st, odo_accounted=trip.odometer_km)
    if km < MIN_TRIP_KM:
        # Not a trip: its distance is driven at the end temperature, without climate, and not
        # carried into the next trip.
        x1 = drive_kwh(km, trip.end_temp_c)
        return replace(
            st,
            odo_accounted=trip.odometer_km,
            model_energy=None if st.model_energy is None else max(st.model_energy - st.a * x1, -capacity_kwh),
            cycle_x_drive=st.cycle_x_drive + x1,
            cycle_km=st.cycle_km + km,
        )

    hours_raw = (trip.end_ts - trip.start_ts) / 3600 if trip.start_ts is not None else 0.0
    valid = (
        trip.start_ts is not None
        and 0 < hours_raw < MAX_TRIP_HOURS
        and km / max(hours_raw, 0.01) < MAX_TRIP_SPEED
    )
    hours = hours_raw if valid else km / st.avg_speed
    if valid and trip.start_temp_c is not None:
        temp = (trip.start_temp_c + trip.end_temp_c) / 2
    else:
        temp = trip.end_temp_c

    x1 = drive_kwh(km, temp)
    x2 = hours * climate_kw(temp, trip.setpoint_c, trip.climate_on)
    model_energy = st.model_energy
    if model_energy is not None:
        model_energy = max(model_energy - (st.a * x1 + st.b * x2), -capacity_kwh)

    # Its time, when it can tell a speed: distance reported later changes the speed it learns.
    timed = hours_raw if trip.start_ts is not None and 0 < hours_raw < MAX_TRIP_HOURS else None
    return replace(
        st,
        odo_accounted=trip.odometer_km,
        model_energy=model_energy,
        cycle_x_drive=st.cycle_x_drive + x1,
        cycle_x_hvac=st.cycle_x_hvac + x2,
        cycle_km=st.cycle_km + km,
        avg_speed=_learn_speed(st.avg_speed, km, timed),
        last_speed_before=st.avg_speed,
        last_hours=timed,
        last_km=km,
    )


def extend_trip(st: RangeModelState, odometer_km: float, temp_c: float, capacity_kwh: float) -> RangeModelState:
    """Add distance the odometer reported after the last trip was accounted to that trip.

    Only its driving part: the trip's time, and so its climate energy, is already counted.
    """
    if st.odo_accounted is None or odometer_km <= st.odo_accounted:
        return st
    km = odometer_km - st.odo_accounted
    x1 = drive_kwh(km, temp_c)
    st = replace(
        st,
        odo_accounted=odometer_km,
        model_energy=None if st.model_energy is None else max(st.model_energy - st.a * x1, -capacity_kwh),
        cycle_x_drive=st.cycle_x_drive + x1,
        cycle_km=st.cycle_km + km,
    )
    if st.last_km is None or st.last_speed_before is None:
        return st
    # The speed it learns is that of the whole trip, as if all of it had been there at the close.
    total = st.last_km + km
    return replace(st, last_km=total, avg_speed=_learn_speed(st.last_speed_before, total, st.last_hours))


def add_charge(st: RangeModelState, kwh: float, capacity_kwh: float) -> RangeModelState:
    """Add energy delivered by the charger to the model battery and the current cycle."""
    model_energy = None if st.model_energy is None else min(st.model_energy + kwh, capacity_kwh)
    return replace(st, model_energy=model_energy, cycle_charged=st.cycle_charged + kwh)


def capacity_estimate(session_kwh: float | None, start_soc_car: float | None) -> float | None:
    """Charger energy per 100 % of charge, from a session that ended full.

    It is the usable capacity plus the losses between the charger counter and the battery.
    """
    if session_kwh is None or session_kwh <= 0 or start_soc_car is None:
        return None
    if start_soc_car >= CAPACITY_ESTIMATE_MAX_START_SOC:
        return None
    return session_kwh / (100 - start_soc_car) * 100


def sync_full(st: RangeModelState, capacity_kwh: float, end_deficit: float = 0.0) -> RangeModelState:
    """A full battery (or the charge target) the factors may not be refitted at: the model battery
    is set to it all the same, once per charge. The cycle goes on to the next calibration, whose
    two ends are full batteries too."""
    if st.model_energy is None or st.cycle_charged <= st.cycle_charged_synced:
        return st
    return replace(st, model_energy=capacity_kwh - end_deficit, cycle_charged_synced=st.cycle_charged)


def calibration_allowed(st: RangeModelState, now_ts: float) -> bool:
    """Enough charged this cycle, and not calibrated in the last 6 hours."""
    if st.cycle_charged < MIN_CYCLE_CHARGED_KWH:
        return False
    return st.last_calibration is None or now_ts - st.last_calibration >= MIN_CALIBRATION_GAP_S


def _bounded_fit(p11: float, p12: float, p22: float, r1: float, r2: float) -> tuple[float, float]:
    """The (a, b) within A_BOUNDS and B_BOUNDS that minimises p11 a² + 2 p12 a b + p22 b² - 2 r1 a - 2 r2 b.

    The objective is convex: the free minimum when it is within the bounds, else the best of the
    four edges, each with one factor at a bound and the other at its best value for it.
    """
    det = p11 * p22 - p12 * p12
    a, b = (r1 * p22 - p12 * r2) / det, (p11 * r2 - p12 * r1) / det
    if A_BOUNDS[0] <= a <= A_BOUNDS[1] and B_BOUNDS[0] <= b <= B_BOUNDS[1]:
        return a, b
    edges = [(a_, _clamp((r2 - p12 * a_) / p22, B_BOUNDS)) for a_ in A_BOUNDS]
    edges += [(_clamp((r1 - p12 * b_) / p11, A_BOUNDS), b_) for b_ in B_BOUNDS]

    def objective(ab: tuple[float, float]) -> float:
        a_, b_ = ab
        return p11 * a_ * a_ + 2 * p12 * a_ * b_ + p22 * b_ * b_ - 2 * r1 * a_ - 2 * r2 * b_

    return min(edges, key=objective)


def calibrate(
    st: RangeModelState,
    capacity_kwh: float,
    now_ts: float,
    session_kwh: float | None,
    session_start_soc_car: float | None,
    session_start_soc_model: float | None,
    estimate_capacity: bool = True,
    end_deficit: float = 0.0,
    efficiency: float = 1.0,
) -> tuple[RangeModelState, CalibrationResult]:
    """Refit the factors from the finished cycle and reset the model to full.

    estimate_capacity is False when the session's energy was itself derived from the state of
    charge. end_deficit is what the battery is short of full now: 0 at 100 %, more for a
    calibration at a lower charge target, where the car's state of charge says how much.
    The cycle's charged energy is what reached the battery; session_kwh is the charger's, which
    the capacity estimate keeps and the session's start converts with the charging efficiency.
    Energy used = charged - (deficit at the start of the cycle) + (deficit now); the energy used
    while parked is left out, the model predicts only driving.
    """
    x1, x2 = st.cycle_x_drive, st.cycle_x_hvac
    y = max(st.cycle_charged - (st.cycle_deficit or 0.0) + end_deficit - st.cycle_parked, 0.0)
    pred = st.a * x1 + st.b * x2
    ratio = y / pred if pred > 0 else 0.0
    valid = x1 + x2 >= MIN_CYCLE_MODEL_KWH and RATIO_BOUNDS[0] <= ratio <= RATIO_BOUNDS[1]
    # Model against measured driving energy; not defined when none was measured.
    error_pct = (pred - y) / y * 100 if y > 0 else None

    updates: dict[str, Any] = {}
    a, b = st.a, st.b
    weight = 0.0
    if valid:
        # Huber weighting limits the influence of a large pre-fit error on the next cycle.
        weight = FULL_WEIGHT_ERROR_PCT / max(FULL_WEIGHT_ERROR_PCT, abs(error_pct or 0.0))
        w = PRIOR_WEIGHT
        s11 = LAMBDA * st.s11 + weight * x1 * x1
        s12 = LAMBDA * st.s12 + weight * x1 * x2
        s22 = LAMBDA * st.s22 + weight * x2 * x2
        s1y = LAMBDA * st.s1y + weight * x1 * y
        s2y = LAMBDA * st.s2y + weight * x2 * y
        a, b = _bounded_fit(s11 + w, s12, s22 + w, s1y + w * st.a0, s2y + w * st.b0)
        updates = {
            "s11": s11, "s12": s12, "s22": s22, "s1y": s1y, "s2y": s2y,
            "a": a, "b": b,
            "calibrations": st.calibrations + 1,
            "last_error_pct": error_pct,
        }

    estimate = capacity_estimate(session_kwh, session_start_soc_car) if estimate_capacity else None
    soc_start_charger = None
    if session_kwh is not None and session_kwh > 0:
        # The session ended end_deficit short of full.
        soc_start_charger = 100 - (session_kwh * efficiency + end_deficit) / capacity_kwh * 100

    result = CalibrationResult(
        valid=valid,
        fit_weight=weight,
        ratio=ratio,
        km=st.cycle_km,
        charged_kwh=st.cycle_charged,
        used_kwh=y,
        parked_kwh=st.cycle_parked,
        predicted_kwh=pred,
        error_pct=error_pct,
        a=a,
        b=b,
        capacity_estimate_kwh=estimate,
        soc_start_car=session_start_soc_car,
        soc_start_model=session_start_soc_model,
        soc_start_charger=soc_start_charger,
    )
    new_state = replace(
        st,
        **updates,
        model_energy=capacity_kwh - end_deficit,
        cycle_x_drive=0.0,
        cycle_x_hvac=0.0,
        cycle_charged=0.0,
        cycle_charged_synced=0.0,
        cycle_km=0.0,
        cycle_parked=0.0,
        cycle_deficit=end_deficit,
        last_calibration=now_ts,
        last_result=asdict(result),
    )
    return new_state, result


def seed_drive_factor(
    soc: float | None,
    range_km: float | None,
    capacity_kwh: float,
    temp_c: float,
    setpoint_c: float = 21.0,
    climate_on: bool = False,
    avg_speed: float = 45.0,
    b: float = 1.0,
) -> float:
    """Initial drive factor from the car's own range estimate.

    The prediction adds the climate energy per km to the driving energy: the drive factor takes
    the rest of the consumption the car's range implies, so the starting range is the car's. When
    climate alone takes more than that, the factor stays at its lower bound and the range is lower.
    """
    if soc is None or soc < 20 or range_km is None or range_km <= 0:
        return 1.0
    implied = soc / 100 * capacity_kwh / range_km
    climate = b * climate_kw(temp_c, setpoint_c, climate_on) / max(avg_speed, MIN_SPEED)
    return _clamp((implied - climate) / drive_kwh(1, temp_c), A_BOUNDS)


def first_cycle_deficit(st: RangeModelState, capacity_kwh: float) -> float:
    """The deficit of a cycle that began before it was recorded, from the cycle so far.

    Until the first calibration the factors do not change, so the model battery at the start
    of the cycle is what it holds now, plus what the model and parking took out, less what was
    charged.
    """
    if st.last_calibration is not None or st.model_energy is None:
        return 0.0
    start = st.model_energy + st.a * st.cycle_x_drive + st.b * st.cycle_x_hvac + st.cycle_parked - st.cycle_charged
    return _clamp(capacity_kwh - start, (0.0, capacity_kwh))


def model_soc(st: RangeModelState, capacity_kwh: float) -> float | None:
    """Model state of charge in %, clamped to 0-100."""
    if st.model_energy is None or capacity_kwh <= 0:
        return None
    return min(max(st.model_energy / capacity_kwh * 100, 0.0), 100.0)


def follow_car_soc(st: RangeModelState, car_soc: float | None, capacity_kwh: float) -> RangeModelState:
    """The model battery at the car's charge, when it is more than MODEL_MAX_GAP points away.

    Between two full charges nothing else corrects it. The cycle's sums stay as they are, so the
    next calibration does not see the correction.
    """
    if st.model_energy is None or car_soc is None or capacity_kwh <= 0:
        return st
    if abs(st.model_energy / capacity_kwh * 100 - car_soc) <= MODEL_MAX_GAP:
        return st
    return replace(st, model_energy=car_soc / 100 * capacity_kwh)
