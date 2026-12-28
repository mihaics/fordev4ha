"""Public charges whose cost can still be set to what was really paid.

A mixin of the engine. A charge is followed from its first energy: how much of it, in billed kWh and
in the money booked for it, the battery, the open trip, logged trips, parking and the regeneration
credit hold now. The engine moves both as it moves the energy (_move_pending, _create_pending), so
setting the total gives each holder its share of it, less what it already has.

Only a charge that started with a valued battery and a known public price (or none configured), billed
as public throughout, is followed; the others stay with EngineState.unpriced and add_charge.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from homeassistant.helpers.storage import Store

    from .state import ChargingSession, EngineState
    from .trip_log import Record, TripLog

# What is followed of a charge: its billed energy and the money booked for it.
ENERGY, MONEY = "public_kwh", "money"
# A closed charge can be corrected this long, and only the last ones.
KEEP_S = 45 * 86400
KEEP_CHARGES = 30
# A start given for a charge names the one that started this close to it: sessions are further apart.
START_MATCH_S = 60


class PublicChargesMixin:
    """Following and correcting public charges, for FordEvEngine."""

    hass: HomeAssistant
    state: EngineState
    trip_log: TripLog
    _free_step: dict[str, Any] | None
    _store: Store[dict[str, Any]]
    _roll: Callable[[], None]
    _price_holder: Callable[[str, float], None]
    _shift_periods: Callable[[date, dict[str, float]], None]
    _session_summary: Callable[..., str]
    notify_listeners: Callable[[], None]
    public_price_waiting: Callable[[], bool]

    # ------------------------------------------------------------------ following

    def _public_charge(self, session_ts: float | None) -> dict[str, Any] | None:
        """The charge of a session, or the energy counted without one (None)."""
        return next((c for c in self.state.public_charges if c["session"] == session_ts), None)

    def _drop_public_charge(self, session_ts: float | None) -> None:
        self.state.public_charges = [c for c in self.state.public_charges if c["session"] != session_ts]

    def _follow_public(self, billed_kwh: float, cost: float, priced: bool) -> None:
        """Public energy was counted at this cost, now in the battery's value. priced: not waiting for a price.

        Without a session it is kept until the next counter step: a session that starts in the same
        update of the car takes it.
        """
        st = self.state
        session = st.session
        if session is not None and not session.correctable:
            return
        if st.battery_value is None or not priced:
            if session is not None:
                self._not_correctable(session)
            return
        owner = session.start_ts if session is not None else None
        charge = self._public_charge(owner)
        if charge is None:
            charge = {"id": None, "session": owner, "currency": self.hass.config.currency, "confirmed": False, "parts": []}
            st.public_charges.append(charge)
            if session is not None:
                self._name_charge(charge, session)
        for key, value in ((ENERGY, billed_kwh), (MONEY, cost)):
            charge[key] = charge.get(key, 0.0) + value
            charge[f"kept_{key}"] = charge.get(f"kept_{key}", 0.0) + value
        # Per day, and per side of the weekly summary: a summary sent later has this money in its baseline.
        day = dt_util.now().date().isoformat()
        summary = (st.summary_totals or {}).get("ts")
        parts = charge["parts"]
        if not parts or (parts[-1]["day"], parts[-1]["summary"]) != (day, summary):
            parts.append({"day": day, "summary": summary, ENERGY: 0.0, MONEY: 0.0})
        parts[-1][ENERGY] += billed_kwh
        parts[-1][MONEY] += cost

    @staticmethod
    def _name_charge(charge: dict[str, Any], session: ChargingSession) -> None:
        charge["id"], charge["session"] = str(int(session.start_ts)), session.start_ts

    def _open_public_charge(self, session: ChargingSession, step: dict[str, Any] | None) -> None:
        """Decide, as a session opens, whether its cost can be set later. It can only change to no.

        step: the counter step just before it that the session takes. Its energy must have been
        followed too: counted as public, at a known price, into a valued battery.
        """
        counted = self._public_charge(None) if step is not None else None
        session.correctable = (
            self.state.battery_value is not None
            and not self.public_price_waiting()
            and (step is None or not step.get("counted") or counted is not None)
        )
        if session.correctable and counted is not None:
            self._name_charge(counted, session)
        self._drop_public_charge(None)

    def _not_correctable(self, session: ChargingSession) -> None:
        session.correctable = False
        self._drop_public_charge(session.start_ts)

    def _close_public_charge(self, session: ChargingSession, end_ts: float, kwh: float) -> str | None:
        """The session closed: its charge can be corrected from now on. Returns the charge's identifier."""
        charge = self._public_charge(session.start_ts)
        if charge is not None:
            charge["end_ts"], charge["kwh"] = end_ts, kwh
        self._prune_public_charges()
        return charge["id"] if charge is not None else None

    def _prune_public_charges(self) -> None:
        oldest = dt_util.utcnow().timestamp() - KEEP_S
        charges = [c for c in self.state.public_charges if c.get("end_ts") is None or c["end_ts"] >= oldest]
        closed = [c for c in charges if c.get("end_ts") is not None]
        dropped = {c["id"] for c in closed[: max(len(closed) - KEEP_CHARGES, 0)]}
        self.state.public_charges = [c for c in charges if c["id"] not in dropped]

    # ------------------------------------------------------------------ correcting

    def _find_public_charge(self, charge_id: str | None, start: datetime | None) -> dict[str, Any]:
        self._prune_public_charges()
        named = [c for c in self.state.public_charges if c["session"] is not None]
        if charge_id is not None:
            found = [c for c in named if c["id"] == charge_id]
        elif start is None:
            raise ValueError("Name the charge by its identifier or its start")
        elif start.tzinfo is None:
            raise ValueError("The start of the charge needs its UTC offset, for example 2026-01-31T18:05:00+02:00")
        else:
            found = [c for c in named if abs(c["session"] - start.timestamp()) < START_MATCH_S]
        if len(found) != 1:
            raise ValueError(
                "No public charge to correct there: it is unknown, too old, or was not followed "
                "(see the README); add_charge can still book a difference"
            )
        charge = found[0]
        if charge.get("end_ts") is None:
            raise ValueError("The charge is still open: set its cost once it has ended")
        if charge["currency"] != self.hass.config.currency:
            raise ValueError(f"The charge was booked in {charge['currency']}, not in {self.hass.config.currency}")
        return charge

    async def async_set_charge_cost(self, total: float, charge_id: str | None = None, start: datetime | None = None) -> None:
        """Set what a closed public charge cost in total. Setting it again changes nothing."""
        if not math.isfinite(total) or total < 0:
            raise ValueError("The total paid must be zero or more")
        self._set_public_cost(self._find_public_charge(charge_id, start), total)
        self.notify_listeners()
        # Written now, before the trip log writes its rows (after its delay): an interrupted
        # correction is completed from the engine state at the next start.
        await self._store.async_save(self.state.to_dict())

    def _set_public_cost(self, charge: dict[str, Any], total: float) -> None:
        self._roll()
        st = self.state
        unit = total / charge[ENERGY]
        # Each holder's share of the total, less what it has of this charge.
        change = total - charge[MONEY]
        shares: dict[str, float] = {}
        for name in [n for n in charge if n.endswith(f"_{ENERGY}") or n.startswith(f"to_{ENERGY}@")]:
            money = name.replace(ENERGY, MONEY, 1)
            target = charge[name] * unit
            shares[name] = target - charge.get(money, 0.0)
            charge[money] = target
        kept, opened = shares.pop(f"kept_{ENERGY}", 0.0), shares.pop(f"open_{ENERGY}", 0.0)
        charge[MONEY], charge["confirmed"] = total, True

        st.battery_value = (st.battery_value or 0.0) + kept
        st.driving_cost += change - kept
        if st.trip_cost_start is not None:
            # Only the open trip's own part is in its cost.
            st.trip_cost_start += change - kept - opened
        st.cost_revision += 1
        for name, share in shares.items():
            holder = name.removeprefix(f"to_{ENERGY}@")
            self._price_holder(holder, share)
            if holder.startswith("trip|"):
                self._note_trip_cost(self.trip_log.find(float(holder.split("|", 2)[1])))
        self.trip_log.set_cost_revision(st.cost_revision)

        st.cost += change
        st.cost_public += change
        summary = st.summary_totals
        for part in charge["parts"]:
            target = part[ENERGY] * unit
            moved, part[MONEY] = target - part[MONEY], target
            added = {"cost": moved, "cost_public": moved}
            self._shift_periods(date.fromisoformat(part["day"]), added)
            if summary is not None and summary.get("ts") != part["summary"]:
                for counter, value in added.items():
                    if counter in summary:
                        summary[counter] += value

        if st.session is not None:
            # The open session's cost is measured from the total; so is that of a session that
            # takes the energy counted just now.
            st.session.cost_at_start += change
        if self._free_step is not None:
            self._free_step["cost"] += change
        last = st.last_session
        if last is not None and last.get("start_ts") == charge["session"]:
            last["cost"] = round(total, 2)
            last["price_per_kwh"] = round(total / charge["kwh"], 3) if charge["kwh"] > 0 else None
            last["summary"] = self._session_summary(last, with_cost=True)

    # ------------------------------------------------------------------ the trip log's rows

    def _note_trip_cost(self, row: Record | None) -> None:
        """Keep a corrected row's cost in the engine state until the stored log is known to have it."""
        if row is None or row.get("cost") is None:
            return
        fixes = [f for f in self.state.trip_cost_fixes if f["end"] != row["end"]]
        self.state.trip_cost_fixes = [*fixes, {"end": row["end"], "cost": row["cost"], "revision": self.state.cost_revision}]

    def _renote_trip_cost(self, row: Record) -> None:
        """A row's cost changed for another reason: the kept cost, if any, follows."""
        for fix in self.state.trip_cost_fixes:
            if fix["end"] == row["end"]:
                fix["cost"] = row["cost"]

    def _complete_trip_costs(self) -> None:
        """At the start: give the log the corrected costs it was not written with."""
        st = self.state
        missing = [f for f in st.trip_cost_fixes if f["revision"] > self.trip_log.cost_revision]
        st.trip_cost_fixes = missing
        if not missing:
            return
        for fix in missing:
            row = self.trip_log.find(fix["end"])
            if row is not None:
                row["cost"] = fix["cost"]
        self.trip_log.set_cost_revision(st.cost_revision)
