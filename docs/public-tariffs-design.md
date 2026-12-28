# Public charging tariffs: design

Status: approved. Date: 2026-12-28. Extends [design.md](design.md).

## 1. Intent

Public charging is priced today at one value: `public_price_entity` or `public_price_fixed`. Real tariffs differ between operators, charger speeds and payment plans, so the cost of a public charge is often wrong, and so are the figures built on it: battery energy price, trip costs and cost per 100 km.

After a public charge, the integration should work out who runs the charger, apply that operator's tariff, and let the driver confirm it or enter the amount paid. It should remember the answer for that place.

No source can give the exact price every time: a map does not know how the driver paid or whether a promotion applied. The amount paid, entered by the driver, always wins.

## 2. Goals, non-goals, anti-goals

Goals:

- The right tariff without typing at a place already confirmed.
- One tap, or one number, at a new place.
- A corrected charge corrects everything that used its price, including energy already driven.
- An estimated price is always shown as an estimate.

Non-goals for this version:

- Reading invoices from e-mail. It can later use the same "set the amount paid" operation.
- Finding or comparing chargers before a charge.
- Session, parking and idle fees as separate items. They are covered by entering the total.
- Repricing charges made before this version. `ford_ev.add_charge` remains for those.

Anti-goals:

- Sending the car's position to any service for a tariff. (The optional address lookup of the trip log does send it; it stays a separate option.)
- Reading operators' web pages from users' Home Assistant installations.
- Changing how home charging is priced.
- Booking a correction twice.

## 3. What exists today

- A public charge is priced as its energy is counted, in `engine._add_charger_energy`, with DC or AC losses added.
- Energy charged while a configured price has no value is kept in `EngineState.unpriced`. Each entry follows where its energy goes (battery, open trip, logged trips, parking, regeneration). `_settle_owed` then prices each part where it ended up.
- `add_charge` with 0 kWh adds a cost difference to the totals only. It does not change the battery value, trips or the cost of driving, and running it twice counts twice.
- `places.py` already has the patterns needed here: an opt-in lookup, its own store, rate limits, and positions kept out of diagnostics.

## 4. Approaches

**A. Hold the cost back until the tariff is confirmed.** Uses `unpriced` as it is. The cost is missing until the driver answers, and stays missing if they never do. Rejected.

**B. Look up the tariff first, then price the energy as it arrives.** The map lookup would sit in the counting path, and a confirmed amount would still need a correction afterwards. Rejected.

**C. Price as today, then correct the charge when a better price is known. Chosen.** Totals are never empty, the counting path barely changes, and the lookup, the driver's answer and later invoices all use one operation.

## 5. Design

### 5.1 Setting the cost of a public charge

A charge can be corrected when all of this holds:

- its session started under a version with this feature;
- the battery already had a value;
- a public price was known, or none is configured;
- all its energy was billed as public.

This is decided when the session opens, energy counted just before it included, is stored with the session, and can only change to "not correctable". Every other charge keeps the accounting it has today, late prices through `unpriced` included, and `add_charge` remains for it. No energy is in both lists.

New list `EngineState.public_charges`, one entry per correctable session:

| Field | Meaning |
|---|---|
| `id`, `session` | the charge's identifier, and the `start_ts` of its session |
| `end_ts` | end of the session; missing while it is open |
| `kwh`, `public_kwh` | energy the car reported, and energy billed (losses included) |
| `money` | cost booked now |
| `kept_*`, `open_*`, `to_*@...` | where that energy, and that money, is now: same tracking as `unpriced` |
| `parts` | billed energy and money per local day and side of the weekly summary |
| `currency` | Home Assistant's currency when it was charged |
| `confirmed` | the cost was set by the driver |

One operation sets the total of a closed charge:

1. Each holder (battery, open trip, logged trips, parking, regeneration) gets its target, `total * its kWh / all kWh`, minus the money of this charge it already has. A charge whose price changed while it ran therefore ends at one price per kWh.
2. `cost` and `cost_public` change in the day, week, month and year each part was charged in, using `_shift_periods`; a part from before the last weekly summary also moves the summary's baseline.
3. An open session, at home or public, and the cost baseline kept for energy counted before a session opens, are offset: their cost does not change.
4. `last_session` gets the new cost, price and text if it is the same session.

It **sets** a total and never adds one, so repeating it changes nothing. Zero is valid: a free charge. A correction in another currency than the charge's is refused.

The cost of driving and parking changes on the day the correction arrives, as late tariffs do today. Trip rows are corrected in place, and that never starts an address lookup.

The engine state is written first, with a revision and the absolute new cost of each trip row; the trip log follows. If Home Assistant stops in between, the rows are completed at the next start.

Energy the car reports after the session closed is not attached to the charge: a total that was set stays. Entries are dropped 45 days after the charge, or when there are more than 30.

### 5.2 Choosing the tariff

This runs when a public session closes with more than 0 kWh. The first match wins:

1. **Remembered place** within 100 m, for the same AC or DC type.
2. **Operator found on the map** (5.3), with the tariff table (5.4) and the driver's plan for it.
3. **Fallback:** the public price configured today, marked `estimated`.

At a remembered place, the operator, speed and plan are reused with the table's current price. If the driver entered an amount matching no table price, the resulting price per kWh is reused, with the date it was confirmed.

**Charger speed.** The car's power does not prove the charger's rating: a car can draw 80 kW from a 400 kW charger. Power above a tier's limit rules that tier out. Otherwise the speed comes from the map if listed there. If several tiers remain, the price is not chosen silently: the driver is asked, and the fallback stays booked until they answer.

### 5.3 Finding the operator

- Source: OpenStreetMap, through an Overpass server. The address is configurable, as for geocoding.
- The area is downloaded in fixed 1° by 1° tiles and matched on the Home Assistant machine. The server learns the tile, never the position.
- Each tile holds charging stations, plus fuel stations and shops whose brand appears in the tariff table. The second group matters because many chargers are missing from the map while the fuel station hosting them is present.
- Tiles are kept for 30 days, with at most 10 downloads a day and one at a time. If a download fails, the old tile is used, and the lookup is retried for up to 24 hours.
- Match order: a charging station with a known operator within 100 m, then a host brand within 60 m. Two different operators in range count as "not known".
- A host brand is only a suggestion. It always needs one confirmation before the place is remembered.
- The position is the car's latest one when the session's first energy is counted.

### 5.4 Tariff table

One JSON file per country inside the integration folder (HACS installs only that), `tariffs/<country>.json`:

```json
{
  "country": "RO",
  "currency": "RON",
  "operators": {
    "petrom": {
      "name": "Petrom",
      "map_names": ["Petrom", "OMV eMotion"],
      "host_brands": ["Petrom"],
      "source": "https://www.petrom.ro/…",
      "checked": "2026-12-01",
      "plans": {"app": "App", "subscription": "Subscription", "terminal": "Card at the terminal"},
      "tiers": [
        {"id": "dc_fastest", "type": "dc", "over_kw": null, "up_to_kw": null,
         "prices": {"app": 3.00, "subscription": 2.80, "terminal": 3.20}}
      ]
    }
  }
}
```

The limits are left empty above because they still have to be read from the operator's page. The first version covers Romania with Petrom, OMV and Eldrive. Other operators and countries can be contributed.

- The release includes a copy. The integration downloads the current file from GitHub once a week and keeps the last valid one.
- A scheduled GitHub job reads the operators' pages and opens a pull request when a price changes. It never merges. If a page can no longer be read, the job fails visibly.
- A file is rejected if its structure is wrong, its currency differs from Home Assistant's, or a price is outside a plausible range.
- A price whose `checked` date is over 90 days old is still used, but marked `estimated`.

### 5.5 Asking the driver

A new notification, `charge_price`, has its own switch like the others. Known price:

> **Petrom, 3.00 RON/kWh**
> 20.0 kWh, about 60.00 RON. Is this right?
> [Yes] [Enter total]

Several possible prices:

> **Petrom: which price?**
> 20.0 kWh billed (estimated).
> [3.00] [2.80] [Enter total]

Unknown operator:

> **Public charge, 20.0 kWh**
> Booked at 2.50 RON/kWh (estimated): 50.00 RON.
> [Keep] [Enter total]

- Buttons and the text reply use the companion app's actionable notifications. Other notification targets get the text only.
- At a remembered place with an unchanged price, the message is informational, with only [Enter total].
- [Keep] accepts the cost as booked and moves no money. A free charge is confirmed by entering 0.
- A reply must be zero or more; comma and point are both accepted. If the price per kWh would be less than a quarter or more than four times the expected one, a second message asks for confirmation.
- Each button carries the session's identity. Replies for unknown or expired sessions are ignored and logged.
- With no answer, the best known price stays booked.

The same can be done without a phone, through a new action, `ford_ev.set_charge_cost`. It takes the total paid and the charge: its identifier, shown with the last charge, or its start with a UTC offset.

### 5.6 Settings and display

Options, in a new "Public charging tariffs" section:

- Look up public tariffs: **off by default**, because it downloads map data.
- Plan per operator, listed for the country set in Home Assistant.
- Map server address.
- Forget remembered places.

The existing public price settings stay and become the fallback. With the lookup off, prices are as today, and `set_charge_cost` still works.

The last-session data gains `operator`, `price_source` and `estimated`. The dashboard shows "estimated" next to such a cost.

### 5.7 Privacy

- Remembered places and map tiles are kept in their own store, removed with the config entry.
- The tariff lookup never puts positions in the engine state, logs, events or diagnostics, and never sends them. Diagnostics show counts only.
- Requests carry the integration's name and version, and nothing about the user or car.
- The README names OpenStreetMap as the map source and lists what is downloaded.

## 6. Failure cases

| Case | Result |
|---|---|
| No internet | Fallback, estimated; retried for 24 hours |
| No position, or an old one | Treated as unknown operator |
| Home Assistant restarts before the reply | Entry and pending question are stored; the reply still works |
| Charge interrupted and restarted | Two sessions, two questions |
| Energy partly used before the reply | The correction follows it into the trips |
| Battery value not set yet when the charge started | Not correctable; `add_charge` remains |
| Reply received twice | Second one changes nothing |

## 7. Tests

- The invariant "starting value + charge costs = cost of driving + battery value" holds after any sequence of charges, trips and corrections. Added to the existing invariant harness.
- Setting the cost once, twice, and to a different total; before, during and after a trip; across midnight, a week, a month and a year.
- A charge priced at X and corrected to Y ends with the same totals, battery value and trip costs as one priced at Y from the start.
- Matching: charging station, host brand, two operators, nothing in range, tile edges.
- Tariff files: valid, broken, wrong currency, old.
- Replies: valid, malformed, extreme, expired, repeated.
- No position in requests, diagnostics, events or logs.
- State stored by 0.7.8 loads unchanged.

## 8. Delivery

1. Stored entries and `ford_ev.set_charge_cost`. Useful alone: it replaces manual difference corrections for new charges.
2. Phone questions, with [Keep] and [Enter total] only, and remembered places.
3. Operator, plans, tariff table and map lookup.
4. Weekly table download and the scheduled price check.

Each step can be released separately. Step 1 touches the accounting and carries the most risk.

## 9. Calls made by the author

- Off by default.
- Ask at new places and on price changes; only inform otherwise.
- Prices are collected in the repository, not by each installation.
- Distances (100 m, 60 m), 45 days and 30 entries are starting values.
- The first version covers three operators.

## 10. Left to the builder

- Speed limits of each tier, read from the operators' pages.
- Exact notification fields for Android and iOS, checked against the companion app documentation.
- File names, class names and the split between modules.
