"""Random use of a car for the invariant tests (tests/test_invariants.py).

Actions describe what the car and Home Assistant do: plug in, a charging step, unplug, ignition on,
a driving step, ignition off, a restart of Home Assistant, a bad reading. They interleave freely; one
that does not fit the car's state (a driving step while the ignition is off) does nothing. Car turns
each into the FordConnect Query states the integration follows, keeps what really happened (energy,
distance), and checks that each charging session is billed in one place.

check() lists the rules the integration's state breaks after an action, check_truth() compares its
energy and distance with what really happened, outcome() and compare() compare two runs of the same
use that must end alike (with and without restarts, past charges, extra readings, values at install),
and Oracle keeps the exact totals of a clean run.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util
from hypothesis import strategies as st

from custom_components.ford_ev.const import DOMAIN
from custom_components.ford_ev.periods import LIFETIME, period_value

from .conftest import async_setup_ford_ev, default_states
from .test_engine import advance, engine_of

CAPACITY_KWH = 60.0
KWH_PER_PCT = CAPACITY_KWH / 100
PRICE = "input_number.price"
PV = "sensor.pv"
W = {"unit_of_measurement": "W"}
EPS = 1e-6
# An odometer that goes back by less than this is taken as rounding, and may lower the distance.
ODOMETER_ROUNDING_KM = 1.0
# Counters that only grow while every price is zero or more.
MONOTONE = (
    "energy_used",
    "energy_added",
    "charger_energy",
    "charger_energy_home",
    "charger_energy_solar",
    "cost",
    "cost_home",
    "cost_public",
    "billed_energy_home",
    "driving_cost",
)
DISTANCE = ("odometer", "distance")
PERIODS = ("day", "week", "month", "year", LIFETIME)

_entry_ids = itertools.count()


def local(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=dt_util.get_default_time_zone())


# Where a run starts: plain days and the eves of a week, month and year boundary.
STARTS = (
    (2026, 6, 10, 12, 0),
    (2026, 12, 13, 22, 30),  # a Sunday evening
    (2026, 11, 30, 21, 0),
    (2026, 12, 31, 20, 0),
)


# ---------------------------------------------------------------------- actions


@dataclass(frozen=True)
class SetPrice:
    value: float


@dataclass(frozen=True)
class SetSolar:
    watts: int


@dataclass(frozen=True)
class Tracker:
    home: bool


@dataclass(frozen=True)
class Plug:
    home: bool
    dc: bool
    pre_pct: int = 0  # the first counter step, reported just before the plug status
    drift: bool = False  # the position drifts out of the zone just after


@dataclass(frozen=True)
class ChargeStep:
    minutes: int
    pct: int  # state of charge points added
    changes: tuple = ()  # what changes within the step, at even intervals (SetPrice, SetSolar, Tracker)


@dataclass(frozen=True)
class Unplug:
    pass


@dataclass(frozen=True)
class IgnitionOn:
    pass


@dataclass(frozen=True)
class DriveStep:
    minutes: int
    km: int
    drop: int  # state of charge points used
    mid: SetPrice | SetSolar | Tracker | None = None


@dataclass(frozen=True)
class IgnitionOff:
    late_km: int = 0  # reported after the ignition is off
    late_drop: int = 0


@dataclass(frozen=True)
class Park:
    hours: int
    drop: int


@dataclass(frozen=True)
class Restart:
    km: int = 0  # driven while Home Assistant was stopped
    drop: int = 0
    price: float | None = None  # the home price changed while stopped
    hours: int = 0  # how long it was stopped
    ignition: bool = False  # the car was switched on while stopped


@dataclass(frozen=True)
class Glitch:
    kind: str  # soc_unavailable, odometer_unavailable, soc_bad, odometer_back, counter_negative
    value: float = 0.0


@dataclass(frozen=True)
class OdometerReset:
    to_km: int


@dataclass(frozen=True)
class PastCharge:
    days: int
    kwh: int
    home: bool
    cost: float | None


@dataclass(frozen=True)
class SetCost:
    """Sets what a public charge cost: the one `back` charges ago, or all of them (None)."""

    back: int | None
    per_kwh: float  # of its billed energy


@dataclass(frozen=True)
class Wait:
    hours: int


PRICES = st.sampled_from([0.0, 0.1, 0.25, 0.4, 1.0, 2.0])
CHANGE = st.one_of(
    st.builds(SetPrice, value=PRICES),
    st.builds(SetSolar, watts=st.sampled_from([0, 300, 1500, 4000, 8000])),
    st.builds(Tracker, home=st.booleans()),
)
CHANGE_NO_TRACKER = st.one_of(st.builds(SetPrice, value=PRICES), st.builds(SetSolar, watts=st.sampled_from([0, 300, 1500, 4000, 8000])))
MID = st.one_of(st.none(), CHANGE)
DOWNTIME = st.sampled_from([0, 0, 1, 5, 30, 24 * 10])


def actions(
    *,
    clean: bool = False,
    restarts: bool = True,
    past_charges: bool = True,
    glitches: bool = True,
    set_prices: bool = True,
    max_step_minutes: int = 600,
    min_changes: int = 0,
    owed_restarts: bool = False,
    set_costs: bool = False,
    size: int = 12,
) -> st.SearchStrategy[list[Any]]:
    """Random use, as charging sessions, drives and single actions, with other events within sessions
    and drives. clean: what Oracle can follow (fixed prices, no solar, no bad readings, restarts that
    change nothing). min_changes: changes within each charging step at least. owed_restarts: also a
    charge at home, then a restart during which the price arrives, after some hours stopped.
    set_costs: also what a public charge really cost, set at any time after it."""
    changes = st.just(()) if clean else st.lists(CHANGE if min_changes == 0 else CHANGE_NO_TRACKER, min_size=min_changes, max_size=2).map(tuple)
    charge_step = st.builds(ChargeStep, minutes=st.integers(1, max_step_minutes), pct=st.integers(0, 30), changes=changes)
    drive_step = st.builds(
        DriveStep,
        minutes=st.integers(1, 180),
        km=st.one_of(st.just(0), st.integers(1, 120)),
        drop=st.integers(0, 20),
        mid=st.none() if clean else MID,
    )
    events = [st.builds(Park, hours=st.integers(1, 72), drop=st.integers(0, 3)), st.builds(Wait, hours=st.integers(0, 24 * 40))]
    if restarts:
        events.append(
            st.builds(Restart, hours=DOWNTIME)
            if clean
            else st.builds(
                Restart,
                km=st.one_of(st.just(0), st.integers(1, 100)),
                drop=st.integers(0, 20),
                price=st.one_of(st.none(), PRICES),
                hours=DOWNTIME,
                ignition=st.booleans(),
            )
        )
    if not clean:
        events += [
            st.builds(SetSolar, watts=st.sampled_from([0, 300, 1500, 4000, 8000])),
            st.builds(Tracker, home=st.booleans()),
        ]
        if set_prices:
            events.append(st.builds(SetPrice, value=PRICES))
        if glitches:
            events += [
                st.builds(
                    Glitch,
                    kind=st.sampled_from(["soc_unavailable", "odometer_unavailable", "soc_bad", "odometer_back", "counter_negative"]),
                    value=st.sampled_from([-1.0, 150.0, 5.0, 500.0]),
                ),
                st.builds(OdometerReset, to_km=st.integers(0, 50)),
            ]
        if set_costs:
            events.append(st.builds(SetCost, back=st.integers(0, 2), per_kwh=st.sampled_from([0.0, 0.7, 2.0, 5.0])))
        if past_charges:
            events.append(
                st.builds(
                    PastCharge,
                    days=st.integers(1, 60),
                    kwh=st.integers(1, 60),
                    home=st.booleans(),
                    cost=st.one_of(st.none(), st.sampled_from([0.0, 5.0, 30.0])),
                )
            )
    event = st.one_of(*events)
    plug = st.builds(Plug, home=st.booleans(), dc=st.booleans(), pre_pct=st.integers(0, 5), drift=st.just(False) if clean else st.booleans())
    session = st.tuples(
        plug,
        st.lists(st.one_of(charge_step, charge_step, event), min_size=1, max_size=4),
        st.sampled_from([[Unplug()], [Unplug()], []]),
    ).map(lambda t: [t[0], *t[1], *t[2]])
    drive = st.tuples(
        st.lists(event, max_size=1),
        st.lists(st.one_of(drive_step, drive_step, event), min_size=1, max_size=4),
        st.sampled_from([[IgnitionOff()], [IgnitionOff()], []]) if clean else st.one_of(st.builds(lambda o: [o], st.builds(IgnitionOff, late_km=st.integers(0, 10), late_drop=st.integers(0, 3))), st.just([])),
    ).map(lambda t: [*t[0], IgnitionOn(), *t[1], *t[2]])
    single = st.one_of(event, st.just(Unplug()), st.builds(IgnitionOff)).map(lambda a: [a])
    kinds = [session, drive, single]
    if owed_restarts and restarts and not clean:
        kinds.append(
            st.tuples(
                st.builds(Plug, home=st.just(True), dc=st.booleans()),
                st.builds(ChargeStep, minutes=st.integers(10, 240), pct=st.integers(1, 30)),
                st.sampled_from([[Unplug()], []]),
                st.builds(Restart, price=PRICES, hours=st.sampled_from([5, 30, 24 * 10])),
            ).map(lambda t: [t[0], t[1], *t[2], t[3]])
        )
    blocks = st.lists(st.one_of(*kinds), min_size=1, max_size=size)
    return blocks.map(lambda bs: [a for b in bs for a in b])


# ---------------------------------------------------------------------- the clean run's exact totals


@dataclass
class Oracle:
    """Exact totals of a clean run: no losses, fixed prices, no solar, no bad readings."""

    home_price: float
    public_price: float
    soc: float = 50.0
    charger_kwh: float = 0.0
    home_kwh: float = 0.0
    public_kwh: float = 0.0
    used_kwh: float = 0.0
    added_kwh: float = 0.0
    parked_kwh: float = 0.0
    km: float = 0.0
    value: float = 0.0  # the battery's money value
    driving_cost: float = 0.0
    trips: list[tuple[float, float]] = field(default_factory=list)
    trip_km: float = 0.0
    trip_kwh: float = 0.0

    def __post_init__(self) -> None:
        # The battery is valued at the home price when tracking starts.
        self.value = self.soc * KWH_PER_PCT * self.home_price

    def use(self, points: float) -> float:
        kwh = points * KWH_PER_PCT
        if kwh > 0:
            before = self.soc * KWH_PER_PCT
            cost = self.value * min(kwh / before, 1.0) if before > 0 else 0.0
            self.value -= cost
            self.driving_cost += cost
            self.used_kwh += kwh
            self.soc -= points
        return kwh

    def charge(self, points: float, home: bool) -> None:
        kwh = points * KWH_PER_PCT
        self.charger_kwh += kwh
        self.added_kwh += kwh
        self.soc += points
        self.home_kwh += kwh if home else 0.0
        self.public_kwh += 0.0 if home else kwh
        self.value += kwh * (self.home_price if home else self.public_price)


# ---------------------------------------------------------------------- the car


class Car:
    """One Ford EV entry and the car it follows, driven by actions.

    The switches make the twin of a run: restarts=False runs a restart that changes nothing as no
    restart at all (a price set while stopped is set at the same moment); past_charges=False leaves
    past charges out; split_steps=True adds a counter reading wherever something changes within a
    charging step; start sets what the car reports at install ("clean", "odometer_late", "soc_late").
    """

    def __init__(
        self,
        hass,
        fcq,
        freezer,
        options: dict[str, Any],
        *,
        start_at: datetime,
        price_at_start: float | None,
        oracle: Oracle | None = None,
        restarts: bool = True,
        past_charges: bool = True,
        set_costs: bool = True,
        split_steps: bool = False,
        start: str = "clean",
    ):
        self.hass, self.fcq, self.freezer = hass, fcq, freezer
        self.set_costs = set_costs
        self.options = options
        self.start_at = start_at
        self.price_at_start = price_at_start
        self.oracle = oracle
        self.restarts, self.past_charges, self.split_steps, self.start_kind = restarts, past_charges, split_steps, start
        self.soc = 50.0
        self.odometer = 1000.0
        self.counter = 0.0
        self.plugged = self.ignition = self.dc = False
        # When the counter last changed and when the plug was reported: the engine takes a step as
        # charged at a steady power since the later of the two.
        self.counter_at = self.plug_at = 0.0
        self.home = True
        self.session_home: bool | None = None  # where the open session charges
        self.mark: tuple[float, float] | None = None  # charger energy and its home part at plug-in
        self.past_kwh = self.past_home_kwh = 0.0  # past charges entered and taken
        self.trip_kwh = self.trip_km = 0.0
        self.entry = None
        self.entry_id = f"inv{next(_entry_ids)}"
        # What really happened, whatever the readings said: kWh used, added and charged, km driven.
        self.truth = {"used": 0.0, "added": 0.0, "charged": 0.0, "km": 0.0}
        self.problems: list[str] = []

    @property
    def engine(self):
        return engine_of(self.entry)

    async def start(self) -> None:
        self.freezer.move_to(self.start_at)
        for key, value in default_states().items():
            await self.fcq.set(key, value)
        # The counter's value at install is its baseline.
        await self.set_counter("NOT_PLUGGED_IN")
        self.hass.states.async_remove(PRICE)
        if self.price_at_start is not None:
            self.hass.states.async_set(PRICE, str(self.price_at_start))
        self.hass.states.async_set(PV, "0", W)
        if self.start_kind == "odometer_late":
            await self.fcq.set("odometer", "unavailable")
        elif self.start_kind == "soc_late":
            await self.fcq.set("soc", "unavailable")
        await self.hass.async_block_till_done()
        self.entry = await async_setup_ford_ev(self.hass, self.fcq, options=self.options, entry_id=self.entry_id)
        if self.start_kind == "odometer_late":
            await self.set_odometer()
        elif self.start_kind == "soc_late":
            await self.set_soc()

    async def stop(self) -> None:
        if self.entry is not None:
            await self.hass.config_entries.async_unload(self.entry.entry_id)
            try:
                await self.hass.config_entries.async_remove(self.entry.entry_id)
            except KeyError:
                # The test entity registry can lose track of an entity of an entry set up and removed
                # this often; the entry is gone either way, and this must not hide a failed rule.
                pass
            await self.hass.async_block_till_done()

    async def wait(self, seconds: float) -> None:
        if seconds > 0:
            await advance(self.hass, self.freezer, seconds)

    async def set_soc(self, value: float | None = None) -> None:
        await self.fcq.set("soc", f"{self.soc if value is None else value:.2f}")

    async def set_odometer(self, value: float | None = None) -> None:
        await self.fcq.set("odometer", f"{self.odometer if value is None else value:.1f}")

    async def set_counter(self, state: str = "CHARGING", value: float | None = None, dc: bool = False) -> None:
        reading = self.counter if value is None else value
        current = self.hass.states.get(self.fcq.entity_id("elvehcharging"))
        if current is None or current.attributes.get("chargerEnergyOutput") != reading:
            self.counter_at = dt_util.utcnow().timestamp()
        attrs = {"chargingType": "DC_FAST" if dc else "AC_BASIC", "chargerEnergyOutput": reading}
        await self.fcq.set("elvehcharging", state, attrs)

    async def set_tracker(self, home: bool) -> None:
        self.home = home
        await self.fcq.set("tracker", "home" if home else "not_home")

    def _cap(self, pct: int) -> float:
        return max(min(pct, (90 if self.oracle is not None else 100) - self.soc), 0)

    # -------------------------------------------------------------- actions

    async def run(self, action: Any) -> None:
        handler = getattr(self, f"_{type(action).__name__.lower()}")
        await handler(action)

    async def _setprice(self, a: SetPrice) -> None:
        self.hass.states.async_set(PRICE, str(a.value))
        await self.hass.async_block_till_done()

    async def _setsolar(self, a: SetSolar) -> None:
        self.hass.states.async_set(PV, str(a.watts), W)
        await self.hass.async_block_till_done()

    async def _tracker(self, a: Tracker) -> None:
        if a.home != self.home:
            await self.set_tracker(a.home)

    async def _plug(self, a: Plug) -> None:
        if self.plugged or self.ignition:
            return
        if self.home != a.home:
            await self.set_tracker(a.home)
        st_ = self.engine.state
        self.mark = (st_.charger_energy - self.past_kwh, st_.charger_energy_home - self.past_home_kwh)
        self.plugged, self.session_home = True, a.home
        self.dc = a.dc
        pre = self._cap(a.pre_pct)
        if self.counter > 0 and pre * KWH_PER_PCT >= self.counter:
            # A new run's first reading at or above the last run's value reads as that run going on:
            # no engine can tell. Its first step is then reported after the plug status.
            pre = 0
        # A new charging run: its counter starts from zero.
        self.counter = pre * KWH_PER_PCT
        if pre:
            await self.set_counter(dc=a.dc)
        await self.fcq.set("evccstatus", "C")
        self.plug_at = dt_util.utcnow().timestamp()
        if not pre:
            await self.set_counter(dc=a.dc)
        else:
            self.soc += pre
            await self.set_soc()
            self._charged(pre)
        if a.drift and self.home:
            await self.set_tracker(False)

    def _charged(self, pct: float) -> None:
        kwh = pct * KWH_PER_PCT
        self.truth["added"] += kwh
        self.truth["charged"] += kwh
        if self.oracle is not None:
            self.oracle.charge(pct, bool(self.session_home))

    async def _chargestep(self, a: ChargeStep) -> None:
        if not self.plugged:
            return
        pct = self._cap(a.pct)
        part = a.minutes * 60 / (len(a.changes) + 1)
        since = max(self.counter_at, self.plug_at)
        end = dt_util.utcnow().timestamp() + a.minutes * 60
        # The same steady charge since the last counter change, read at each change as well; a step
        # longer than the engine's solar window is priced over its whole time and is not split.
        split = self.split_steps and pct and end - since <= 7200
        done = 0.0
        for change in a.changes:
            await self.wait(part)
            if split:
                now = dt_util.utcnow().timestamp()
                share = pct * (now - since) / (end - since) - done
                done += share
                self.counter += share * KWH_PER_PCT
                self.soc += share
                await self.set_counter(dc=self.dc)
                await self.set_soc()
            await self.run(change)
        await self.wait(part)
        self.counter += (pct - done) * KWH_PER_PCT
        self.soc += pct - done
        await self.set_counter(dc=self.dc)
        await self.set_soc()
        self._charged(pct)

    async def _unplug(self, _a: Unplug) -> None:
        if not self.plugged:
            return
        await self.fcq.set("evccstatus", "B")
        await self.set_counter("NOT_CHARGING", dc=self.dc)
        await self.wait(121)
        await self.fcq.set("evccstatus", "A")
        self.plugged = False
        self.check_session()
        self.mark = self.session_home = None

    def check_session(self) -> None:
        """The open or just closed charging session is billed in one place."""
        st_ = self.engine.state
        if self.mark is not None:
            total = st_.charger_energy - self.past_kwh - self.mark[0]
            home = st_.charger_energy_home - self.past_home_kwh - self.mark[1]
            if EPS < home < total - EPS:
                self.problems.append(f"one session billed in two places: {home} of {total} kWh at home")

    async def _ignitionon(self, _a: IgnitionOn) -> None:
        if self.ignition or self.plugged:
            return
        await self.fcq.set("ignitionstatus", "ON")
        self.ignition = True
        self.trip_kwh = self.trip_km = 0.0

    async def _drivestep(self, a: DriveStep) -> None:
        if not self.ignition:
            return
        await self.wait(a.minutes * 30)
        if a.mid is not None:
            await self.run(a.mid)
        await self.wait(a.minutes * 30)
        drop = min(a.drop, self.soc)
        self.odometer += a.km
        self.soc -= drop
        await self.set_odometer()
        await self.set_soc()
        self._drove(a.km, drop)

    def _drove(self, km: float, drop: float) -> None:
        self.truth["km"] += km
        self.truth["used"] += drop * KWH_PER_PCT
        self.trip_km += km
        self.trip_kwh += drop * KWH_PER_PCT
        if self.oracle is not None:
            self.oracle.use(drop)
            self.oracle.km += km

    async def _ignitionoff(self, a: IgnitionOff) -> None:
        if not self.ignition:
            return
        await self.fcq.set("ignitionstatus", "OFF")
        self.ignition = False
        await self.wait(121)
        if a.late_km:
            self.odometer += a.late_km
            await self.set_odometer()
        drop = min(a.late_drop, self.soc)
        if drop:
            self.soc -= drop
            await self.set_soc()
        self._drove(a.late_km, drop)
        if self.oracle is not None:
            if self.trip_km >= 1:
                self.oracle.trips.append((self.trip_km, self.trip_kwh))
            else:
                self.oracle.parked_kwh += self.trip_kwh

    async def _park(self, a: Park) -> None:
        await self.wait(a.hours * 3600)
        drop = min(a.drop, self.soc)
        if drop and not self.ignition and not self.plugged:
            self.soc -= drop
            await self.set_soc()
            self.truth["used"] += drop * KWH_PER_PCT
            if self.oracle is not None:
                self.oracle.parked_kwh += self.oracle.use(drop)

    async def _restart(self, a: Restart) -> None:
        switch_on = a.ignition and not self.ignition and not self.plugged
        moved = ((a.km or a.drop) and not self.plugged) or switch_on
        if not self.restarts and not moved:
            # The twin: the same time passes with Home Assistant running, then the price changes.
            await self.wait(a.hours * 3600)
            if a.price is not None:
                await self._setprice(SetPrice(a.price))
            return
        assert await self.hass.config_entries.async_unload(self.entry.entry_id)
        await self.wait(a.hours * 3600)
        if a.price is not None:
            self.hass.states.async_set(PRICE, str(a.price))
        if switch_on:
            await self.fcq.set("ignitionstatus", "ON")
            self.ignition = True
            self.trip_kwh = self.trip_km = 0.0
        if moved:
            drop = min(a.drop, self.soc)
            self.odometer += a.km
            self.soc -= drop
            await self.set_odometer()
            await self.set_soc()
            self.truth["km"] += a.km
            self.truth["used"] += drop * KWH_PER_PCT
            self.trip_km += a.km
            self.trip_kwh += drop * KWH_PER_PCT
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()

    async def _glitch(self, a: Glitch) -> None:
        if a.kind == "soc_unavailable":
            await self.fcq.set("soc", "unavailable")
            await self.set_soc()
        elif a.kind == "odometer_unavailable":
            await self.fcq.set("odometer", "unavailable")
            await self.set_odometer()
        elif a.kind == "soc_bad":
            # A value no battery reports; a plausible wrong one cannot be told from a real one.
            await self.set_soc(a.value if not 0 <= a.value <= 100 else -a.value - 1)
            await self.set_soc()
        elif a.kind == "odometer_back":
            await self.set_odometer(max(self.odometer - abs(a.value), 0.0))
            await self.set_odometer()
        elif a.kind == "counter_negative":
            state = self.hass.states.get(self.fcq.entity_id("elvehcharging")).state
            await self.set_counter(state, -1.0, dc=self.dc)
            await self.set_counter(state, dc=self.dc)

    async def _odometerreset(self, a: OdometerReset) -> None:
        if a.to_km >= self.odometer - ODOMETER_ROUNDING_KM - 1:
            return  # not back: a jump forward cannot be told from driving
        self.odometer = float(a.to_km)
        await self.set_odometer()
        await self.set_odometer(self.odometer + 0.5)  # the next reading confirms the new scale
        self.odometer += 0.5
        self.truth["km"] += 0.5
        self.trip_km += 0.5

    async def _pastcharge(self, a: PastCharge) -> None:
        if not self.past_charges:
            return
        when = (dt_util.now() - timedelta(days=a.days)).replace(tzinfo=None).isoformat()
        data: dict[str, Any] = {"date": when, "energy_kwh": a.kwh, "location": "home" if a.home else "public"}
        if a.cost is not None:
            data["cost"] = a.cost
        before = self.engine.state.past_charger_energy
        try:
            await self.hass.services.async_call(DOMAIN, "add_charge", data, blocking=True)
        except (HomeAssistantError, ValueError):
            pass  # refused while a price has no value: as for a user
        taken = self.engine.state.past_charger_energy - before
        self.past_kwh += taken
        self.past_home_kwh += taken if a.home else 0.0

    async def _setcost(self, a: SetCost) -> None:
        if not self.set_costs:
            return
        closed = [c for c in self.engine.state.public_charges if c.get("end_ts") is not None]
        for charge in closed if a.back is None else closed[: len(closed) - a.back][-1:]:
            data = {"charge_id": charge["id"], "total": a.per_kwh * charge["public_kwh"]}
            try:
                await self.hass.services.async_call(DOMAIN, "set_charge_cost", data, blocking=True)
            except ServiceValidationError:
                pass  # expired meanwhile: as for a user

    async def _wait(self, a: Wait) -> None:
        await self.wait(a.hours * 3600)


# ---------------------------------------------------------------------- the rules


def snapshot(engine) -> dict[str, Any]:
    st_ = engine.state
    totals = engine.totals()
    periods = {period: {c: period_value(st_.periods, period, c, totals) for c in (*MONOTONE, *DISTANCE)} for period in PERIODS}
    return {
        "totals": totals,
        "periods": periods,
        "battery_value": st_.battery_value,
        "driving_cost": st_.driving_cost,
        "parked_cost": st_.parked_cost,
        "parked_energy": st_.parked_energy,
        "money": None if st_.battery_value is None else st_.battery_value + st_.driving_cost - (st_.cost - st_.past_cost),
    }


def _near(a: float, b: float, rel: float = EPS) -> bool:
    return abs(a - b) <= rel * max(1.0, abs(a), abs(b))


# What a lower cost of a public charge takes back, and only that.
CORRECTED = ("cost", "cost_public", "driving_cost")


def check(engine, before: dict[str, Any] | None, money0: float | None, corrected: bool = False) -> list[str]:
    """Every rule the engine's state breaks now; before is the snapshot after the last action.
    corrected: a public charge's cost was set in this run. The cost of driving changes on the day of the
    correction, so its periods can go below zero and past a longer one's."""
    st_ = engine.state
    now = snapshot(engine)
    totals = now["totals"]
    out: list[str] = []
    if not _near(st_.cost, st_.cost_home + st_.cost_public):
        out.append(f"cost {st_.cost} != home {st_.cost_home} + public {st_.cost_public}")
    if money0 is not None and now["money"] is not None and not _near(now["money"], money0):
        out.append(f"money not conserved: battery + driving - tracked cost = {now['money']}, was {money0}")
    if st_.soc.last_soc is not None and not 0 <= st_.soc.last_soc <= 100:
        out.append(f"state of charge {st_.soc.last_soc} out of 0-100")
    if st_.charger_energy_home > st_.charger_energy + EPS:
        out.append(f"home charger energy {st_.charger_energy_home} > all {st_.charger_energy}")
    if st_.billed_energy_home is not None and st_.charger_energy_solar > st_.billed_energy_home + EPS:
        out.append(f"solar {st_.charger_energy_solar} > billed at home {st_.billed_energy_home}")
    if st_.parked_energy < -EPS or st_.parked_energy > st_.soc.energy_used + EPS:
        out.append(f"parked energy {st_.parked_energy} outside 0..used {st_.soc.energy_used}")
    for name in MONOTONE:
        value = totals.get(name)
        if value is not None and value < -EPS:
            out.append(f"{name} negative: {value}")
    if st_.battery_value is not None and st_.battery_value < -EPS:
        out.append(f"battery value negative: {st_.battery_value}")
    if st_.parked_cost < -EPS or st_.parked_cost > st_.driving_cost + EPS:
        out.append(f"parked cost {st_.parked_cost} outside 0..driving cost {st_.driving_cost}")
    if before is not None:
        for name in MONOTONE:
            a, b = before["totals"].get(name), totals.get(name)
            if a is not None and b is not None and b < a - EPS and not (corrected and name in CORRECTED):
                out.append(f"{name} went down: {a} -> {b}")
        for name in DISTANCE:
            a, b = before["totals"].get(name), totals.get(name)
            if a is not None and b is not None and b < a - ODOMETER_ROUNDING_KM:
                out.append(f"{name} went down: {a} -> {b}")
    periods = now["periods"]
    chains = (("day", "week"), ("day", "month"), ("month", "year"), ("year", LIFETIME), ("week", LIFETIME))
    for counter in (*MONOTONE, *DISTANCE):
        if corrected and counter == "driving_cost":
            continue
        slack = ODOMETER_ROUNDING_KM if counter in DISTANCE else 0.0
        values = {p: periods[p][counter] for p in periods}
        for period, value in values.items():
            if value is not None and value < -slack - EPS:
                out.append(f"{period} {counter} negative: {value}")
        for small, big in chains:
            a, b = values[small], values[big]
            if a is not None and b is not None and a > b + max(EPS, EPS * abs(b)) + slack:
                out.append(f"{small} {counter} {a} > {big} {b}")
    km_total = periods[LIFETIME]["odometer"]
    trip_km = trip_kwh = 0.0
    unknown_energy = False
    for record in engine.trip_log.records:
        if record.get("km") is not None:
            trip_km += record["km"]
            if record["km"] < -EPS:
                out.append(f"trip with negative km: {record}")
        if record.get("kwh") is None:
            unknown_energy = True
        else:
            trip_kwh += record["kwh"]
            if record["kwh"] < -EPS:
                out.append(f"trip with negative energy: {record}")
        if record.get("cost") is not None and record["cost"] < -EPS:
            out.append(f"trip with negative cost: {record}")
    if km_total is not None and trip_km > km_total + ODOMETER_ROUNDING_KM + 0.1 * len(engine.trip_log.records):
        out.append(f"trips add up to {trip_km} km, more than the {km_total} km tracked")
    if unknown_energy:
        out.append("a trip without its energy")
    if trip_kwh + st_.parked_energy > st_.soc.energy_used + 0.01:
        out.append(f"trips {trip_kwh} + parked {st_.parked_energy} kWh > used {st_.soc.energy_used}")
    return out


def check_truth(engine, truth: dict[str, float]) -> list[str]:
    """The engine's energy and distance against what really happened. Bad readings come back to the
    true value, so none of them may leave a trace."""
    st_ = engine.state
    out = []
    pairs = {
        "charged kWh (past charges left out)": (st_.charger_energy - st_.past_charger_energy, truth["charged"], 0.01),
        "used kWh": (st_.soc.energy_used, truth["used"], 0.01),
        "added kWh": (st_.soc.energy_added, truth["added"], 0.01),
        "km": (period_value(st_.periods, LIFETIME, "odometer", engine.totals()), truth["km"], ODOMETER_ROUNDING_KM + 0.1),
    }
    for name, (got, expected, tolerance) in pairs.items():
        if got is None or abs(got - expected) > tolerance:
            out.append(f"{name}: {got}, really {expected}")
    return out


def outcome(engine) -> dict[str, Any]:
    """What a run ends with, for comparing two runs of the same use."""
    st_ = engine.state
    snap = snapshot(engine)
    return {
        **{f"total {k}": v for k, v in snap["totals"].items()},
        **{f"{p} {c}": v for p, values in snap["periods"].items() for c, v in values.items()},
        **{f"previous {p} {c}": v for p, values in st_.periods.previous.items() for c, v in values.items()},
        "battery_value": st_.battery_value,
        "driving_cost": st_.driving_cost,
        "parked_cost": st_.parked_cost,
        "parked_energy": st_.parked_energy,
        "solar_savings": st_.solar_savings,
        "past_cost": st_.past_cost,
        "past_charger_energy": st_.past_charger_energy,
        "bands": sum(b.get("cost") or 0.0 for b in (*st_.temp_bins.values(), st_.trips_no_temp or {})),
        "summary cost": None if st_.summary_totals is None else st_.cost - st_.summary_totals["cost"],
        "summary cost_public": None if st_.summary_totals is None else st_.cost_public - st_.summary_totals["cost_public"],
        "last session": (st_.last_session or {}).get("cost"),
        "charges": {c["id"]: c["public_kwh"] for c in st_.public_charges},
        "public kWh billed": st_.charger_energy - st_.charger_energy_home,
        "trips": [(r.get("km"), r.get("kwh"), r.get("cost"), r.get("start")) for r in engine.trip_log.records],
    }


def compare(a: dict[str, Any], b: dict[str, Any], keys) -> list[str]:
    """Where two outcomes differ, for the keys given (a key ending in * takes every key it starts)."""
    names: list[str] = []
    for key in keys:
        if key.endswith("*"):
            names += sorted(k for k in set(a) | set(b) if k.startswith(key[:-1]))
        else:
            names.append(key)
    out = []
    for name in names:
        x, y = a.get(name), b.get(name)
        if name == "trips":
            if len(x) != len(y) or any(not _same_trip(p, q) for p, q in zip(x, y, strict=True)):
                out.append(f"trips {x} != {y}")
        elif (x is None) != (y is None) or (x is not None and not _near(x, y, 1e-6)):
            out.append(f"{name}: {x} != {y}")
    return out


def _same_trip(p: tuple, q: tuple) -> bool:
    for x, y in zip(p, q, strict=True):
        if isinstance(x, float | int) and isinstance(y, float | int):
            if not _near(float(x), float(y), 1e-6):
                return False
        elif x != y:
            return False
    return True


def compare_with_oracle(engine, oracle: Oracle) -> list[str]:
    """The exact totals of a clean run against the engine's."""
    st_ = engine.state
    totals = engine.totals()
    expected = {
        "charger_energy": (st_.charger_energy, oracle.charger_kwh),
        "charger_energy_home": (st_.charger_energy_home, oracle.home_kwh),
        "cost_home": (st_.cost_home, oracle.home_kwh * oracle.home_price),
        "cost_public": (st_.cost_public, oracle.public_kwh * oracle.public_price),
        "energy_used": (st_.soc.energy_used, oracle.used_kwh),
        "energy_added": (st_.soc.energy_added, oracle.added_kwh),
        "parked_energy": (st_.parked_energy, oracle.parked_kwh),
        "driving_cost": (st_.driving_cost, oracle.driving_cost),
        "battery_value": (st_.battery_value, oracle.value),
        "lifetime km": (period_value(st_.periods, LIFETIME, "odometer", totals), oracle.km),
    }
    out = [f"{name}: {got}, expected {value}" for name, (got, value) in expected.items() if got is None or not _near(got, value, 1e-4)]
    trips = [(r["km"], r["kwh"]) for r in engine.trip_log.records]
    if len(trips) != len(oracle.trips) or any(
        abs(a[0] - b[0]) > 0.05 or a[1] is None or abs(a[1] - b[1]) > 1e-3 for a, b in zip(trips, oracle.trips, strict=False)
    ):
        out.append(f"trips {trips}, expected {oracle.trips}")
    return out
