import { test } from "node:test";
import assert from "node:assert/strict";

// The browser is in UTC and Home Assistant in Romania, two or three hours ahead.
process.env.TZ = "UTC";
const TZ = "Europe/Bucharest";

// Just enough of a page for the card to run: every query finds the same element again.
const element = () => ({ dataset: {}, classList: { toggle() {} }, addEventListener() {}, innerHTML: "", textContent: "", value: "" });
globalThis.HTMLElement = class {
  isConnected = true;
  attachShadow() {
    const found = new Map();
    this.shadowRoot = {
      firstChild: {},
      addEventListener() {},
      querySelectorAll: () => [],
      querySelector(selector) {
        if (!found.has(selector)) found.set(selector, element());
        return found.get(selector);
      },
    };
  }
};
const defined = new Map();
globalThis.customElements = { get: (name) => defined.get(name), define: (name, cls) => defined.set(name, cls) };
globalThis.window = {};
globalThis.document = { createElement: () => ({}), head: { appendChild() {} } }; // the map library never loads

const { adjacentWithTrips, dayKey, dayOf, dayStart, groupByDay, toCsv } = await import(
  "../../custom_components/ford_ev/frontend/ford-ev-trip-log.js"
);

const at = (iso) => Date.parse(iso);
const trip = (start, end, km = 5) => ({ id: at(end) / 1000, start: at(start) / 1000, end: at(end) / 1000, km, min: 20 });
// 1 December, 00:10 to 00:30 in Romania: still November in the browser.
const AFTER_MIDNIGHT = trip("2026-12-01T00:10:00+02:00", "2026-12-01T00:30:00+02:00");
const iso = (ms) => new Date(ms).toISOString();

test("the day of an instant is the one in the given time zone", () => {
  assert.equal(dayKey(dayOf(at("2026-11-30T22:10:00Z"), TZ)), "2026-12-01");
  assert.equal(dayKey(dayOf(at("2026-11-30T21:59:59Z"), TZ)), "2026-11-30");
  assert.equal(dayKey(dayOf(at("2026-11-30T22:10:00Z"))), "2026-11-30"); // none given: the browser's
});

test("a day starts at midnight in the given time zone, also around a clock change", () => {
  const start = (y, m, d, tz = TZ) => iso(dayStart(new Date(y, m - 1, d), tz));
  assert.equal(start(2026, 12, 1), "2026-11-30T22:00:00.000Z");
  assert.equal(start(2026, 7, 1), "2026-06-30T21:00:00.000Z");
  // Romania: forward on 29 March, back on 25 October.
  assert.equal(start(2026, 3, 29), "2026-03-28T22:00:00.000Z");
  assert.equal(start(2026, 3, 30), "2026-03-29T21:00:00.000Z");
  assert.equal(start(2026, 10, 25), "2026-10-24T21:00:00.000Z");
  assert.equal(start(2026, 10, 26), "2026-10-25T22:00:00.000Z");
  // Chile goes forward at midnight: 6 September 2026 starts at 01:00.
  assert.equal(start(2026, 9, 6, "America/Santiago"), "2026-09-06T04:00:00.000Z");
});

test("trips are grouped by the day they ended in the given time zone", () => {
  assert.deepEqual(groupByDay([AFTER_MIDNIGHT], TZ).map((g) => g.key), ["2026-12-01"]);
});

test("the arrows find the periods of the given time zone", () => {
  const ends = [AFTER_MIDNIGHT.end * 1000];
  assert.equal(dayKey(adjacentWithTrips("month", new Date(2026, 10, 20), 1, ends, 1, TZ)), "2026-12-01");
  assert.equal(adjacentWithTrips("month", new Date(2026, 11, 20), -1, ends, 1, TZ), null);
});

test("csv times are in the given time zone, with its offset", () => {
  const rows = toCsv([AFTER_MIDNIGHT, trip("2026-07-01T10:00:00+03:00", "2026-07-01T10:20:00+03:00")], [], "km", TZ).split("\n");
  assert.match(rows[1], /^2026-07-01T10:00:00\.000\+03:00,2026-07-01T10:20:00\.000\+03:00,/);
  assert.match(rows[2], /^2026-12-01T00:10:00\.000\+02:00,2026-12-01T00:30:00\.000\+02:00,/);
});

test("the card shows and fetches trips in Home Assistant's time zone", async () => {
  const asked = [];
  const card = new (defined.get("ford-ev-trip-log-card"))();
  card.setConfig({});
  card.hass = {
    config: { time_zone: TZ },
    locale: { language: "en-GB", time_format: "24" },
    states: {},
    devices: { car: { name: "EV" } },
    entities: { "sensor.ev_last_trip": { platform: "ford_ev", translation_key: "last_trip", device_id: "car" } },
    connection: {
      subscribeMessage: async (onEvent) => {
        onEvent({ revision: 1 });
        return () => {};
      },
    },
    callWS: async (msg) => {
      if (msg.type === "ford_ev/trip_index") return { trips: [[AFTER_MIDNIGHT.end, AFTER_MIDNIGHT.km]] };
      asked.push(msg);
      return { trips: [AFTER_MIDNIGHT] };
    },
  };
  await new Promise((resolve) => setImmediate(resolve));

  assert.deepEqual(asked.map((m) => [iso(m.start * 1000), iso(m.end * 1000)]), [["2026-11-30T22:00:00.000Z", "2026-12-31T22:00:00.000Z"]]);
  assert.equal(card.shadowRoot.querySelector(".label").textContent, "December 2026");
  const list = card.shadowRoot.querySelector(".list").innerHTML;
  assert.match(list, /data-day="2026-12-01"/);
  assert.match(list, /00:10–00:30/);
});
