"""Day/week/month/year report periods from snapshots of cumulative counters.

Pure functions, no Home Assistant dependency. Weeks start on Monday. The lifetime snapshot holds
the counters when tracking started and never rolls.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta

PERIODS = ("day", "week", "month", "year")
LIFETIME = "total"


@dataclass
class PeriodSnapshot:
    """Counter values at the start of a period."""

    start: str  # ISO date
    values: dict[str, float] = field(default_factory=dict)
    # False for a lifetime snapshot that took the month's start because tracking began on a day
    # that is not known.
    start_known: bool = True


@dataclass
class PeriodState:
    """Current snapshot and the previous period's totals, per period."""

    snapshots: dict[str, PeriodSnapshot] = field(default_factory=dict)
    previous: dict[str, dict[str, float]] = field(default_factory=dict)


def period_start(period: str, now_local: datetime) -> date:
    """First day of the period containing now_local."""
    today = now_local.date()
    if period == "day":
        return today
    if period == "week":
        return today - timedelta(days=today.weekday())
    if period == "month":
        return today.replace(day=1)
    if period == "year":
        return today.replace(month=1, day=1)
    raise ValueError(f"unknown period {period}")


def roll_periods(st: PeriodState, now_local: datetime, totals: dict[str, float]) -> PeriodState:
    """Start new periods where the calendar moved on, recording the finished period's totals."""
    snapshots = dict(st.snapshots)
    previous = dict(st.previous)
    for period in PERIODS:
        start = period_start(period, now_local).isoformat()
        snap = snapshots.get(period)
        if snap is None:
            snapshots[period] = PeriodSnapshot(start, dict(totals))
            continue
        if snap.start != start:
            before = period_start(period, datetime.combine(date.fromisoformat(start) - timedelta(days=1), time()))
            if snap.start == before.isoformat():
                previous[period] = {c: totals[c] - snap.values[c] for c in snap.values if c in totals}
            else:
                # Stopped across more than one boundary: what the counters gained belongs to an older
                # period, and nothing was recorded in the one just finished.
                previous[period] = {c: 0.0 for c in snap.values if c in totals}
            snapshots[period] = PeriodSnapshot(start, dict(totals))
            continue
        missing = {c: v for c, v in totals.items() if c not in snap.values}
        if missing:
            snapshots[period] = replace(snap, values={**snap.values, **missing})
    lifetime = snapshots.get(LIFETIME)
    if lifetime is None:
        snapshots[LIFETIME] = PeriodSnapshot(now_local.date().isoformat(), dict(totals))
    else:
        missing = {c: v for c, v in totals.items() if c not in lifetime.values}
        if missing:
            snapshots[LIFETIME] = replace(lifetime, values={**lifetime.values, **missing})
    return PeriodState(snapshots, previous)


def seed_long_periods(st: PeriodState, now_local: datetime) -> PeriodState:
    """Give an installation from before the year and lifetime periods existed its history.

    While the month has never rolled over, its snapshot still holds the counters from when
    tracking started, so the year and the lifetime start from the same values. Otherwise they
    start when roll_periods first sees them.
    """
    month = st.snapshots.get("month")
    if month is None or "month" in st.previous:
        return st
    snapshots = dict(st.snapshots)
    year_start = period_start("year", now_local)
    if "year" not in snapshots and date.fromisoformat(month.start) >= year_start:
        snapshots["year"] = PeriodSnapshot(year_start.isoformat(), dict(month.values))
    if LIFETIME not in snapshots:
        snapshots[LIFETIME] = PeriodSnapshot(month.start, dict(month.values), start_known=False)
    return PeriodState(snapshots, dict(st.previous))


def add_distance(st: PeriodState) -> PeriodState:
    """Give state from before the distance counter existed its baselines, copied from the odometer.

    "distance" counts the same km as "odometer", but its baseline can be corrected for a period
    that began before tracking did. "odometer" stays the km tracked alongside the energy and cost.
    """
    snapshots = {
        k: replace(s, values={**s.values, "distance": s.values["odometer"]})
        if "odometer" in s.values and "distance" not in s.values
        else s
        for k, s in st.snapshots.items()
    }
    previous = {
        k: {**v, "distance": v["odometer"]} if "odometer" in v and "distance" not in v else v
        for k, v in st.previous.items()
    }
    return PeriodState(snapshots, previous)


def set_distance_start(st: PeriodState, period: str, odometer_km: float) -> PeriodState:
    """Set the odometer at the start of the current period, for the distance counter only."""
    snap = st.snapshots.get(period)
    if snap is None:
        raise ValueError(f"no {period} period yet")
    snapshots = {**st.snapshots, period: replace(snap, values={**snap.values, "distance": odometer_km})}
    return PeriodState(snapshots, dict(st.previous))


def period_value(st: PeriodState, period: str, counter: str, totals: dict[str, float]) -> float | None:
    """Amount of a counter since the start of the current period."""
    snap = st.snapshots.get(period)
    if snap is None or counter not in snap.values or counter not in totals:
        return None
    return totals[counter] - snap.values[counter]
