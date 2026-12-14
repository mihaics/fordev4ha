"""Prices and solar surplus: what a kWh costs at each source, and the solar energy available.

A mixin of the engine. It reads the configured entities and options, and keeps the last value
of each price entity in the engine state.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfPower
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter

from .accounting import solar_level
from .const import (
    CONF_AC_LOSS_PCT,
    CONF_BASE_LOAD_W,
    CONF_DC_LOSS_PCT,
    CONF_FUEL_PRICE_ENTITY,
    CONF_FUEL_PRICE_FIXED,
    CONF_HOUSE_LOAD_ENTITY,
    CONF_ICE_CONSUMPTION,
    CONF_PRICE_ENTITY,
    CONF_PRICE_FIXED,
    CONF_PUBLIC_PRICE_ENTITY,
    CONF_PUBLIC_PRICE_FIXED,
    CONF_SOLAR_POWER_ENTITY,
    CONF_SOLAR_PRICE_ENTITY,
    CONF_SOLAR_PRICE_FIXED,
)
from .units import state_number

if TYPE_CHECKING:
    from .state import EngineState

# Longest stretch of solar production credited to one charger reading.
SOLAR_WINDOW_MAX_S = 7200
# Prices a charge is billed at, followed over time: a step is priced at those in effect while it charged.
PRICE_KINDS = ("home", "solar", "public")
_PRICE_ENTITY_KEYS = (CONF_PRICE_ENTITY, CONF_PUBLIC_PRICE_ENTITY, CONF_SOLAR_PRICE_ENTITY, CONF_FUEL_PRICE_ENTITY)


class PricingMixin:
    """Price and solar helpers of FordEvEngine."""

    hass: HomeAssistant
    config: dict[str, Any]
    state: EngineState
    capacity_kwh: float
    _solar_last_ts: float
    _solar_kw: float
    # The step's surplus profile split where a charging price changed, as (start, profile) in time
    # order: a step is priced part by part, so solar is set against the grid price of its own time.
    # None when the split is not known (after a restart): the step is priced over its whole time.
    _solar_parts: list[tuple[float, dict[str, list[float]]]] | None

    def _configured_price(self, entity_key: str, fixed_key: str) -> float | None:
        entity_id = self.config.get(entity_key)
        if entity_id:
            value = state_number(self.hass.states.get(entity_id))
            if value is not None:
                self.state.last_prices[entity_id] = value
                return value
            if entity_id in self.state.last_prices:
                # The entity has no value now: a charge must not be priced at nothing.
                return self.state.last_prices[entity_id]
        fixed = self.config.get(fixed_key)
        return float(fixed) if fixed is not None else None

    def _record_prices(self) -> bool:
        """Remember the value of every price entity, and when each charging price changed. True when
        anything changed."""
        before = dict(self.state.last_prices)
        for entity_key in _PRICE_ENTITY_KEYS:
            self._configured_price(entity_key, "")
        noted = self._note_prices(dt_util.utcnow().timestamp())
        return self.state.last_prices != before or noted

    def _charging_price(self, kind: str) -> float | None:
        """The price now of a kWh charged: "home" (grid), "solar" or "public"."""
        if kind == "home":
            return self.price()
        if kind == "solar":
            return self.known_solar_price()
        return self.public_price()

    def _note_prices(self, now_ts: float) -> bool:
        """Add each charging price that changed to its history. True when one did."""
        history = self.state.price_history
        noted = False
        for kind in PRICE_KINDS:
            value = self._charging_price(kind)
            if value is None:
                continue
            points = history.setdefault(kind, [])
            if not points or points[-1][1] != value:
                points.append([now_ts, value])
                noted = True
        return self._prune_prices(now_ts) or noted

    def _prune_prices(self, now_ts: float) -> bool:
        """Drop prices no charge can still need: before the open session, else before the longest
        step priced over its time. The last price before then stays: it was in effect then."""
        keep_from = now_ts - SOLAR_WINDOW_MAX_S
        if self.state.session is not None:
            keep_from = min(keep_from, self.state.session.start_ts)
        pruned = False
        for points in self.state.price_history.values():
            first = 0
            while first + 1 < len(points) and points[first + 1][0] <= keep_from:
                first += 1
            if first:
                del points[:first]
                pruned = True
        return pruned

    def _window_price(self, kind: str, since: float | None, until: float | None) -> float | None:
        """The price of a kWh charged at a steady power from since to until: the prices in effect
        over that time, each for its share of it. None while the price has no value (owed)."""
        current = self._charging_price(kind)
        points = self.state.price_history.get(kind) or []
        if current is None or since is None or until is None or until <= since or not points:
            return current
        value = points[0][1]
        for ts, price in points:
            if ts > since:
                break
            value = price
        total, t = 0.0, since
        for ts, price in points:
            if ts <= since:
                continue
            if ts >= until:
                break
            total += value * (ts - t)
            t, value = ts, price
        total += value * (until - t)
        return total / (until - since)

    def price(self) -> float | None:
        """Electricity price per kWh at home.

        The price entity, else its last known value, else the fixed price, else None.
        """
        return self._configured_price(CONF_PRICE_ENTITY, CONF_PRICE_FIXED)

    def price_waiting(self) -> bool:
        """A home price is configured but has had no value yet."""
        return self.price() is None and self._has_price(CONF_PRICE_ENTITY, CONF_PRICE_FIXED)

    def public_price_waiting(self) -> bool:
        """A public price is configured but has had no value yet."""
        return self.public_price() is None and self._has_price(CONF_PUBLIC_PRICE_ENTITY, CONF_PUBLIC_PRICE_FIXED)

    def public_price(self) -> float | None:
        """Price per kWh away from home: the public price entity, else the fixed one, else None."""
        return self._configured_price(CONF_PUBLIC_PRICE_ENTITY, CONF_PUBLIC_PRICE_FIXED)

    def solar_price(self) -> float:
        """Value of a solar kWh used for charging; 0 when not set."""
        return self._configured_price(CONF_SOLAR_PRICE_ENTITY, CONF_SOLAR_PRICE_FIXED) or 0.0

    def known_solar_price(self) -> float | None:
        """Value of a solar kWh; 0 when not set, None while a configured price is not known yet."""
        if not self._has_price(CONF_SOLAR_PRICE_ENTITY, CONF_SOLAR_PRICE_FIXED):
            return 0.0
        return self._configured_price(CONF_SOLAR_PRICE_ENTITY, CONF_SOLAR_PRICE_FIXED)

    def fuel_price(self) -> float | None:
        """Price of a litre of fuel, for the comparison with a combustion car."""
        return self._configured_price(CONF_FUEL_PRICE_ENTITY, CONF_FUEL_PRICE_FIXED)

    def ice_consumption(self) -> float | None:
        """Consumption of the combustion car to compare with, in l/100 km."""
        value = self.config.get(CONF_ICE_CONSUMPTION)
        return float(value) if value else None

    def _has_price(self, entity_key: str, fixed_key: str) -> bool:
        return bool(self.config.get(entity_key)) or self.config.get(fixed_key) is not None

    def scenario_prices(self) -> dict[str, float | None] | None:
        """What a kWh reported by the car costs at each configured source, losses included.

        A source that is not configured is left out. None while a configured price is not
        known yet (its entity has no value after a restart).
        """
        ac, dc = 1 + self.loss_pct(False) / 100, 1 + self.loss_pct(True) / 100
        prices: dict[str, float | None] = {}
        if self._has_price(CONF_PRICE_ENTITY, CONF_PRICE_FIXED):
            price = self.price()
            if price is None:
                return None
            prices["home"] = price * ac
        if self.config.get(CONF_SOLAR_POWER_ENTITY):
            if self._has_price(CONF_SOLAR_PRICE_ENTITY, CONF_SOLAR_PRICE_FIXED):
                price = self._configured_price(CONF_SOLAR_PRICE_ENTITY, CONF_SOLAR_PRICE_FIXED)
                if price is None:
                    return None
                prices["solar"] = price * ac
            else:
                prices["solar"] = 0.0
        if self._has_price(CONF_PUBLIC_PRICE_ENTITY, CONF_PUBLIC_PRICE_FIXED):
            price = self.public_price()
            if price is None:
                return None
            prices["public"] = price * dc
        return prices

    def battery_price(self) -> float | None:
        """Average price per kWh of the energy now in the battery."""
        st = self.state
        if st.battery_value is None or st.soc.last_soc is None:
            return None
        energy = (st.soc.last_soc - st.soc.regen_credit) / 100 * self.capacity_kwh
        return st.battery_value / energy if energy > 0 else None

    def loss_pct(self, dc: bool) -> float:
        """Energy billed above what the car reports, in percent."""
        return float(self.config[CONF_DC_LOSS_PCT] if dc else self.config[CONF_AC_LOSS_PCT])

    def _power_kw(self, entity_id: str | None) -> float | None:
        """A power entity's value in kW, or None without a usable value."""
        state = self.hass.states.get(entity_id) if entity_id else None
        value = state_number(state)
        if value is None:
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or UnitOfPower.WATT  # type: ignore[union-attr]
        try:
            return PowerConverter.convert(value, unit, UnitOfPower.KILO_WATT)
        except Exception:  # noqa: BLE001 - an unknown unit means no estimate, never a crash
            return None

    def solar_surplus_kw(self) -> float | None:
        """Solar power left after the house's own use, or None without a solar power entity.

        The house's use is the house load entity (without the car), else the fixed base load.
        """
        kw = self._power_kw(self.config.get(CONF_SOLAR_POWER_ENTITY))
        if kw is None:
            return None
        house = self._power_kw(self.config.get(CONF_HOUSE_LOAD_ENTITY))
        if house is None:
            house = float(self.config[CONF_BASE_LOAD_W]) / 1000
        return max(kw - max(house, 0.0), 0.0)

    def _solar_reset(self, now_ts: float) -> None:
        self.state.solar_start_ts = self._solar_last_ts = now_ts
        self.state.solar_kwh = 0.0
        self.state.solar_profile = {}
        self._solar_parts = [(now_ts, {})]
        self._solar_kw = self.solar_surplus_kw() or 0.0

    def _solar_flush(self, now_ts: float) -> None:
        if self.state.solar_start_ts is None:
            return
        seconds = max(now_ts - self._solar_last_ts, 0.0)
        self.state.solar_kwh += self._solar_kw * seconds / 3600
        if seconds > 0:
            profile = self.state.solar_profile if self.state.solar_profile is not None else {}
            level, kwh = solar_level(self._solar_kw), self._solar_kw * seconds / 3600
            entry = profile.setdefault(level, [0.0, 0.0])
            entry[0] += seconds
            entry[1] += kwh
            self.state.solar_profile = profile
            if self._solar_parts:
                part = self._solar_parts[-1][1].setdefault(level, [0.0, 0.0])
                part[0] += seconds
                part[1] += kwh
        self._solar_last_ts = now_ts

    def _solar_split(self, now_ts: float) -> None:
        """A charging price changed: the surplus from now on is a new part of the step."""
        if self.state.solar_start_ts is None or not self._solar_parts:
            return
        if now_ts - self.state.solar_start_ts > SOLAR_WINDOW_MAX_S:
            # A step this long is priced over its whole time: no parts to keep adding.
            self._solar_parts = None
            return
        self._solar_flush(now_ts)
        if now_ts > self._solar_parts[-1][0]:
            self._solar_parts.append((now_ts, {}))

    def _solar_step_parts(self, since: float | None, now_ts: float) -> list[tuple[float, float, dict[str, list[float]]]] | None:
        """The surplus of the step since `since` per price part, as (start, end, profile); None when it
        has a single part or was not followed over all of it, or is longer than SOLAR_WINDOW_MAX_S."""
        parts, st = self._solar_parts, self.state
        if (
            not parts
            or len(parts) < 2
            or since is None
            or st.solar_start_ts is None
            or abs(st.solar_start_ts - since) > 1.0
            or now_ts - since > SOLAR_WINDOW_MAX_S
            or not self.config.get(CONF_SOLAR_POWER_ENTITY)
        ):
            return None
        self._solar_flush(now_ts)
        ends = [start for start, _ in parts[1:]] + [now_ts]
        return [
            (max(start, since), end, {level: list(value) for level, value in profile.items()})
            for (start, profile), end in zip(parts, ends, strict=True)
        ]

    def _solar_resume(self, now_ts: float) -> None:
        """Go on adding up the solar surplus after a restart: the time stopped counts nothing."""
        st = self.state
        if st.solar_start_ts is None:
            return
        if st.solar_profile is None:
            # Stored before 0.6.8: only the energy is known, spread evenly over the step so far.
            seconds = max(now_ts - st.solar_start_ts, 0.0)
            kw = st.solar_kwh / (seconds / 3600) if seconds > 0 else 0.0
            st.solar_profile = {solar_level(kw): [seconds, st.solar_kwh]} if kw > 0 else {}
        # Where a price changed in the step before the restart is not known.
        self._solar_parts = None
        self._solar_last_ts = now_ts
        self._solar_kw = self.solar_surplus_kw() or 0.0

    def _solar_take(self, kwh: float) -> dict[str, list[float]]:
        """Solar energy of the step used by an estimate: the next counter step cannot use it again.

        Returns the part taken, per power level, for the session that used it.
        """
        st = self.state
        before = st.solar_kwh
        st.solar_kwh = max(before - kwh, 0.0)
        taken: dict[str, list[float]] = {}
        if before > 0 and st.solar_profile:
            # The surplus left, at the same power levels.
            share = st.solar_kwh / before
            taken = {level: [s * (1 - share), e * (1 - share)] for level, (s, e) in st.solar_profile.items()}
            st.solar_profile = {level: [s * share, e * share] for level, (s, e) in st.solar_profile.items()}
            if self._solar_parts:
                self._solar_parts = [
                    (start, {level: [s * share, e * share] for level, (s, e) in profile.items()})
                    for start, profile in self._solar_parts
                ]
        return taken

    @callback
    def _on_solar_change(self, _event: Event[EventStateChangedData]) -> None:
        self._solar_flush(dt_util.utcnow().timestamp())
        # No value means no solar energy, not the last value carried on.
        self._solar_kw = self.solar_surplus_kw() or 0.0

    def _solar_available(self, since: float | None, now_ts: float, capped: bool = True) -> float:
        """Solar surplus in kWh since `since`, at most SOLAR_WINDOW_MAX_S of it when capped.

        An estimate of a session's energy covers the whole time since `since`: not capped.
        """
        return self._solar_window(since, now_ts, capped)[0]

    def _solar_window(
        self, since: float | None, now_ts: float, capped: bool = True
    ) -> tuple[float, dict[str, list[float]], float]:
        """Solar surplus since `since`: its energy, its [seconds, kWh] at each power level, and the time.

        Capped, at most SOLAR_WINDOW_MAX_S of it, all three scaled alike.
        """
        if since is None or now_ts <= since or not self.config.get(CONF_SOLAR_POWER_ENTITY):
            return 0.0, {}, 0.0
        elapsed = now_ts - since
        if self.state.solar_start_ts is None or abs(self.state.solar_start_ts - since) > 1.0:
            # Not followed over the whole step (a restart): the power now, for the step.
            seconds = min(elapsed, SOLAR_WINDOW_MAX_S)
            kw = self.solar_surplus_kw() or 0.0
            # The surplus now, for at most that long; uncapped, over the whole time it covers.
            return kw * seconds / 3600, {solar_level(kw): [seconds, kw * seconds / 3600]}, seconds if capped else elapsed
        self._solar_flush(now_ts)
        share = min(1.0, SOLAR_WINDOW_MAX_S / elapsed) if capped else 1.0
        profile = {level: [s * share, kwh * share] for level, (s, kwh) in (self.state.solar_profile or {}).items()}
        return self.state.solar_kwh * share, profile, elapsed * share
