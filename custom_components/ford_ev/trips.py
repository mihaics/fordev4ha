"""Measured consumption per outside temperature and speed band, and statistics of the last trips.

Pure functions, no Home Assistant dependency.
"""

from __future__ import annotations

import math
import statistics
from typing import Any

BIN_WIDTH_C = 5
# A band needs this many km before its consumption means anything: 1 % of charge is several km.
MIN_BIN_KM = 20.0
MIN_TOTAL_KM = 10.0

Bins = dict[str, dict[str, float]]


def below_soc_step(kwh: float | None, step_kwh: float) -> bool:
    """A trip's energy is below one point of state of charge: the car's whole-percent level did not move.

    Trip energy is always a whole number of points, so this is a zero that float sums may blur.
    """
    return kwh is not None and step_kwh > 0 and abs(kwh) < step_kwh / 2


def step_bound(step_kwh: float) -> float:
    """One point of state of charge in kWh, rounded up to 0.1 so it stays an upper bound."""
    return math.ceil(round(step_kwh * 10, 6)) / 10


def bin_key(temp_c: float) -> str:
    """Lower bound of the temperature band, as the key used in storage."""
    return str(int(math.floor(temp_c / BIN_WIDTH_C) * BIN_WIDTH_C))


def add_to_bin(bins: Bins, key: str, km: float = 0.0, kwh: float = 0.0, cost: float = 0.0) -> None:
    """Add a trip, or energy that arrived after it, to a band."""
    add_to(bins.setdefault(key, {"km": 0.0, "kwh": 0.0, "cost": 0.0}), km, kwh, cost)


def add_to(group: dict[str, float], km: float = 0.0, kwh: float = 0.0, cost: float = 0.0) -> None:
    """Add a trip, or energy that arrived after it, to a band or another group of trips."""
    group["km"] = group.get("km", 0.0) + km
    group["kwh"] = group.get("kwh", 0.0) + kwh
    group["cost"] = group.get("cost", 0.0) + cost


def bin_rows(bins: Bins) -> list[dict[str, Any]]:
    """One row per band, coldest first; consumption only where enough km were driven."""
    rows = []
    for key in sorted(bins, key=int):
        band = bins[key]
        km = band.get("km", 0.0)
        enough = km >= MIN_BIN_KM
        rows.append(
            {
                "t": int(key),
                "km": round(km),
                "kwh100": round(band.get("kwh", 0.0) / km * 100, 1) if enough else None,
                "cost100": round(band.get("cost", 0.0) / km * 100, 2) if enough else None,
            }
        )
    return rows


def measured_consumption(bins: Bins, unbanded: dict[str, float] | None = None) -> float | None:
    """kWh/100 km over all bands and the trips with energy that are in none (no temperature)."""
    groups = [*bins.values(), *([unbanded] if unbanded else [])]
    km = sum(group.get("km") or 0.0 for group in groups)
    if km < MIN_TOTAL_KM:
        return None
    return sum(group.get("kwh") or 0.0 for group in groups) / km * 100


SPEED_BANDS = (0, 30, 60, 90)
TRIP_LOG_SIZE = 50
SHORT_TRIP_KM = 10.0
# A trip's energy is in whole percent of charge: below this distance it says little about the model.
MIN_MODEL_ERROR_KM = 20.0
WEEK_S = 7 * 86400


def speed_key(speed_kmh: float) -> str:
    """Lower bound of the average-speed band, as the key used in storage."""
    return str(max(band for band in SPEED_BANDS if band <= max(speed_kmh, 0.0)))


def speed_rows(bins: Bins) -> list[dict[str, Any]]:
    """One row per average-speed band, slowest first; consumption only where enough km were driven."""
    rows = []
    for key in sorted(bins, key=int):
        km = bins[key].get("km", 0.0)
        rows.append(
            {
                "speed": int(key),
                "km": round(km),
                "kwh100": round(bins[key].get("kwh", 0.0) / km * 100, 1) if km >= MIN_BIN_KM else None,
            }
        )
    return rows


def driving_conditions(trips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pool whole-percent readings before calculating consumption and signed model error."""
    groups: dict[str, list[dict[str, Any]]] = {"urban": [], "mixed": [], "long": []}
    for t in trips:
        if t.get("kwh") is None or t["km"] <= 0 or t.get("gap_s"):
            continue
        seconds = t.get("drive_s")
        speed = 3600 * t["km"] / seconds if seconds else t.get("speed")
        if not speed or speed <= 0:
            continue
        kind = "long" if t["km"] >= 40 else "urban" if speed < 30 else "mixed"
        groups[kind].append({**t, "hours": t["km"] / speed})
    rows = []
    for kind, group in groups.items():
        km = sum(t["km"] for t in group)
        if km < MIN_BIN_KM:
            continue
        energy = sum(t["kwh"] for t in group)
        paired = [t for t in group if t.get("pred") is not None]
        measured = sum(t["kwh"] for t in paired)
        predicted = sum(t["pred"] for t in paired)
        enough = sum(t["km"] for t in paired) >= MIN_BIN_KM and measured > 0
        rows.append({
            "condition": kind,
            "trips": len(group),
            "km": round(km, 1),
            "speed": round(km / sum(t["hours"] for t in group), 1),
            "kwh100": round(100 * energy / km, 1),
            "model_error_pct": round(100 * (predicted - measured) / measured, 1) if enough else None,
        })
    return rows


def trip_statistics(trips: list[dict[str, Any]]) -> dict[str, Any]:
    """Figures over the last trips (the last TRIP_LOG_SIZE)."""
    if not trips:
        return {"trips": 0}
    kms = [t["km"] for t in trips]
    total = sum(kms)
    rated = [t["kwh"] / t["km"] * 100 for t in trips if t["km"] >= SHORT_TRIP_KM and t.get("kwh") is not None]
    long = [t for t in trips if t["km"] >= MIN_MODEL_ERROR_KM and t.get("kwh") is not None and t.get("pred") is not None]
    measured = sum(t["kwh"] for t in long)
    return {
        "trips": len(trips),
        "mean_km": round(total / len(trips), 1),
        "median_km": round(statistics.median(kms), 1),
        "longest_km": round(max(kms), 1),
        "short_trip_km_pct": round(sum(k for k in kms if k < SHORT_TRIP_KM) / total * 100) if total > 0 else None,
        "best_kwh100": round(min(rated), 1) if rated else None,
        "worst_kwh100": round(max(rated), 1) if rated else None,
        # Model minus measured over the longer trips: an error figure between full charges.
        "model_error_pct": round((sum(t["pred"] for t in long) - measured) / measured * 100, 1) if measured > 0 else None,
        "model_error_trips": len(long),
    }
