"""Invariant tests: random use of the car, checked against rules that must always hold.

Not part of the default run. Run them with:

    pip install -r requirements_invariants.txt
    FORD_EV_INVARIANTS=1 pytest tests/test_invariants.py

FORD_EV_INVARIANTS_EXAMPLES sets the number of random runs per test (default 100);
FORD_EV_INVARIANTS_NO_SHRINK=1 reports a failure without shrinking it first. A failure shows the
shortest list of actions that breaks a rule; Hypothesis keeps it in .hypothesis/ and tries it first
on the next run.

- test_clean_use_matches_the_exact_totals: plausible use without losses, solar or bad readings, at
  fixed prices; every total, the battery's value and each trip as computed by hand.
- test_rules_hold_under_any_use: anything, bad readings and restarts included; after every action
  the rules in invariant_harness.check() hold, energy and distance match what really happened, and
  each charging session is billed in one place.
- The twin tests run the same use twice, with one difference that must not change the outcome:
  restarts that change nothing, past charges (for the battery's value and the cost of driving),
  extra counter readings at a change within a charging step, values arriving just after install.
"""

import logging
import os
from dataclasses import replace

import pytest

if not os.environ.get("FORD_EV_INVARIANTS"):
    pytest.skip("invariant tests run with FORD_EV_INVARIANTS=1", allow_module_level=True)
pytest.importorskip("hypothesis")

import freezegun  # noqa: E402
from hypothesis import HealthCheck, Phase, example, given, settings, strategies as st  # noqa: E402

from .invariant_harness import (  # noqa: E402
    PV,
    STARTS,
    Car,
    ChargeStep,
    IgnitionOff,
    Oracle,
    Plug,
    Restart,
    Unplug,
    actions,
    check,
    check_truth,
    compare,
    compare_with_oracle,
    local,
    outcome,
    Tracker,
    snapshot,
)

# The tests move the frozen clock by hours and days; Hypothesis times its shrinking with the real one.
freezegun.configure(extend_ignore_list=["hypothesis"])
# Each test runs all its examples in one task: asyncio's slow-task warnings and the setup logs of every
# example would bury the failing case.
logging.getLogger("asyncio").setLevel(logging.ERROR)
logging.getLogger("homeassistant").setLevel(logging.WARNING)

SETTINGS = settings(
    max_examples=int(os.environ.get("FORD_EV_INVARIANTS_EXAMPLES", "100")),
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow, HealthCheck.data_too_large],
    print_blob=True,
    phases=[p for p in Phase if p is not Phase.shrink] if os.environ.get("FORD_EV_INVARIANTS_NO_SHRINK") else list(Phase),
)
START = st.sampled_from(STARTS).map(lambda t: local(*t))
LOSSES = st.sampled_from([(0, 0), (10, 5), (15, 8)])
PRICE_AT_START = st.one_of(st.none(), st.sampled_from([0.0, 0.25, 1.0]))
EVERYTHING = ["total *", "day *", "week *", "month *", "year *", "previous *", "battery_value", "driving_cost", "parked_cost", "parked_energy", "trips"]


def options(public: float, losses: tuple[int, int], solar: bool) -> dict:
    opts = {"price_entity": "input_number.price", "public_price_fixed": public, "ac_loss_pct": losses[0], "dc_loss_pct": losses[1]}
    if solar:
        opts |= {"solar_power_entity": PV, "solar_price_fixed": 0.0}
    return opts


async def play(car: Car, steps, *, rules: bool = True, close: bool = False, oracle: Oracle | None = None) -> dict:
    """Run the steps and return the outcome; with rules, every rule must hold after each step."""
    await car.start()
    try:
        before = snapshot(car.engine)
        money0 = before["money"]
        if rules:
            problems = check(car.engine, None, money0) + check_truth(car.engine, car.truth)
            assert not problems, f"after setup: {problems}"
        if close:
            steps = [*steps, IgnitionOff(), Unplug()]
        for index, step in enumerate(steps):
            await car.run(step)
            if rules:
                now = snapshot(car.engine)
                problems = check(car.engine, before, money0) + check_truth(car.engine, car.truth) + car.problems
                assert not problems, f"after step {index} {step}: {problems}"
                if money0 is None:
                    money0 = now["money"]
                before = now
        if rules:
            car.check_session()
            assert not car.problems, f"at the end: {car.problems}"
        if oracle is not None:
            problems = compare_with_oracle(car.engine, oracle)
            assert not problems, f"after all steps: {problems}"
        return outcome(car.engine)
    finally:
        await car.stop()


@SETTINGS
@given(steps=actions(clean=True, size=12), start_at=START)
async def test_clean_use_matches_the_exact_totals(hass, fcq, freezer, steps, start_at):
    oracle = Oracle(home_price=1.0, public_price=3.0)
    opts = {"price_fixed": 1.0, "public_price_fixed": 3.0, "ac_loss_pct": 0, "dc_loss_pct": 0}
    car = Car(hass, fcq, freezer, opts, start_at=start_at, price_at_start=None, oracle=oracle)
    await play(car, steps, close=True, oracle=oracle)


@SETTINGS
@given(
    steps=actions(),
    start_at=START,
    price_at_start=PRICE_AT_START,
    public=st.sampled_from([0.0, 0.5, 3.0]),
    solar=st.booleans(),
    losses=LOSSES,
)
async def test_rules_hold_under_any_use(hass, fcq, freezer, steps, start_at, price_at_start, public, solar, losses):
    car = Car(hass, fcq, freezer, options(public, losses, solar), start_at=start_at, price_at_start=price_at_start)
    await play(car, steps)


async def twins(hass, fcq, freezer, steps, opts, start_at, price_at_start, base: dict, twin: dict) -> tuple[dict, dict]:
    """The outcome of the same steps run twice, with the Car switches of each run."""
    a = await play(Car(hass, fcq, freezer, opts, start_at=start_at, price_at_start=price_at_start, **base), steps, rules=False)
    b = await play(Car(hass, fcq, freezer, opts, start_at=start_at, price_at_start=price_at_start, **twin), steps, rules=False)
    return a, b


@SETTINGS
@given(
    # Mostly no price at the start and prices arriving during restarts: energy owed and settled at a
    # start after a period boundary is the case where a restart has changed where an amount lands.
    steps=actions(size=12, set_prices=False, owed_restarts=True),
    start_at=START,
    price_at_start=st.sampled_from([None, None, None, 0.25]),
    public=st.sampled_from([0.5, 3.0]),
    losses=LOSSES,
)
# Energy owed, then a price found while stopped across a month end: rarely drawn at random.
@example(
    steps=[Plug(home=True, dc=False), ChargeStep(minutes=60, pct=10), Unplug(), Restart(price=0.3, hours=30)],
    start_at=local(2026, 11, 30, 21),
    price_at_start=None,
    public=3.0,
    losses=(0, 0),
)
async def test_a_restart_that_changes_nothing_changes_nothing(hass, fcq, freezer, steps, start_at, price_at_start, public, losses):
    # Without solar: the solar split of a step is not kept over a restart (a known limit).
    a, b = await twins(hass, fcq, freezer, steps, options(public, losses, False), start_at, price_at_start, {}, {"restarts": False})
    problems = compare(a, b, EVERYTHING)
    assert not problems, f"with and without the restarts: {problems}"


@SETTINGS
@given(
    steps=actions(size=12),
    start_at=START,
    price_at_start=PRICE_AT_START,
    public=st.sampled_from([0.5, 3.0]),
    solar=st.booleans(),
    losses=LOSSES,
)
async def test_past_charges_leave_the_battery_and_driving_costs_alone(hass, fcq, freezer, steps, start_at, price_at_start, public, solar, losses):
    a, b = await twins(hass, fcq, freezer, steps, options(public, losses, solar), start_at, price_at_start, {}, {"past_charges": False})
    problems = compare(a, b, ["battery_value", "driving_cost", "parked_cost", "parked_energy", "total energy_used", "total energy_added", "trips"])
    for name, past in (("total cost", "past_cost"), ("total charger_energy", "past_charger_energy")):
        if abs((a[name] - a[past]) - b[name]) > 1e-6 * max(1.0, abs(b[name])):
            problems.append(f"{name} less past charges: {a[name] - a[past]} != {b[name]}")
    assert not problems, f"with and without the past charges: {problems}"


@SETTINGS
@given(
    steps=actions(restarts=False, past_charges=False, max_step_minutes=120, min_changes=1, size=12),
    start_at=START,
    # A known price from the start: before the battery's first valuation, a cost paid is not in its
    # value, so a reading before or after that valuation changes it (a known limit of the seed).
    price_at_start=st.sampled_from([0.0, 0.25, 1.0]),
    public=st.sampled_from([0.5, 3.0]),
    losses=LOSSES,
)
async def test_more_counter_readings_change_nothing(hass, fcq, freezer, steps, start_at, price_at_start, public, losses):
    # A change of position within a step is left out: the position at the first energy counted bills
    # the session, and an extra reading before the change legitimately moves that.
    steps = [replace(s, changes=tuple(c for c in s.changes if not isinstance(c, Tracker))) if isinstance(s, ChargeStep) else s for s in steps]
    a, b = await twins(hass, fcq, freezer, steps, options(public, losses, True), start_at, price_at_start, {}, {"split_steps": True})
    problems = compare(a, b, ["total *", "battery_value", "driving_cost", "parked_cost", "parked_energy", "solar_savings", "trips"])
    assert not problems, f"with and without readings at each change: {problems}"


@SETTINGS
@given(
    steps=actions(size=12),
    start_at=START,
    price_at_start=PRICE_AT_START,
    late=st.sampled_from(["odometer_late", "soc_late"]),
    losses=LOSSES,
)
async def test_values_arriving_just_after_install_change_nothing(hass, fcq, freezer, steps, start_at, price_at_start, late, losses):
    a, b = await twins(hass, fcq, freezer, steps, options(3.0, losses, False), start_at, price_at_start, {"start": late}, {})
    keys = ["total energy_used", "total energy_added", "total charger_energy", "total cost", "battery_value", "driving_cost", "parked_cost", "parked_energy", "trips"]
    problems = compare(a, b, keys)
    assert not problems, f"{late} at install, against every value there: {problems}"
