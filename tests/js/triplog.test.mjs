import { test } from "node:test";
import assert from "node:assert/strict";

import {
  adjacentWithTrips,
  belowStep,
  csvFileName,
  dayKey,
  findTripVehicles,
  groupByDay,
  matchesFilter,
  parseDayKey,
  periodKey,
  periodRange,
  placeLabel,
  showsAddress,
  stepBound,
  styleUrl,
  toCsv,
  tripsGeoJson,
  totals,
  zoneOf,
  zonesFrom,
} from "../../custom_components/ford_ev/frontend/ford-ev-trip-log.js";

// Made-up places, nowhere in particular.
const HOME = [10.0, 20.0];
const OFFICE = [10.05, 20.05];
const ELSEWHERE = [10.2, 20.2];
const STATES = {
  "zone.home": { entity_id: "zone.home", attributes: { latitude: 10.0, longitude: 20.0, radius: 100, friendly_name: "Home" } },
  "zone.office": { entity_id: "zone.office", attributes: { latitude: 10.05, longitude: 20.05, radius: 200, friendly_name: "Office" } },
  "zone.city": { entity_id: "zone.city", attributes: { latitude: 10.0, longitude: 20.0, radius: 20000, friendly_name: "City" } },
  "sensor.x": { entity_id: "sensor.x", attributes: {} },
};
const ZONES = zonesFrom(STATES);
const ts = (y, m, d, h = 12, min = 0) => new Date(y, m - 1, d, h, min).getTime() / 1000;

function trip(start, minutes, km, extra = {}) {
  return { id: Math.floor(start + minutes * 60), start, end: start + minutes * 60, km, min: minutes, kwh: km * 0.2, cost: km * 0.05, ...extra };
}

test("day keys round-trip in local time", () => {
  const d = new Date(2026, 10, 28, 23, 59);
  assert.equal(dayKey(d), "2026-11-28");
  assert.equal(parseDayKey("2026-11-28").getTime(), new Date(2026, 10, 28).getTime());
  assert.equal(parseDayKey("bad"), null);
});

test("period ranges", () => {
  const a = new Date(2026, 10, 26, 15); // Thursday
  assert.deepEqual(Object.values(periodRange("day", a)).map(dayKey), ["2026-11-26", "2026-11-27"]);
  assert.deepEqual(Object.values(periodRange("week", a)).map(dayKey), ["2026-11-23", "2026-11-30"]);
  assert.deepEqual(Object.values(periodRange("week", a, 0)).map(dayKey), ["2026-11-22", "2026-11-29"]);
  assert.deepEqual(Object.values(periodRange("month", a)).map(dayKey), ["2026-11-01", "2026-12-01"]);
  assert.deepEqual(Object.values(periodRange("year", a)).map(dayKey), ["2026-01-01", "2027-01-01"]);
  assert.deepEqual(periodRange("all", a), { start: null, end: null });
});

test("arrows jump to the nearest period with trips", () => {
  const ends = [ts(2026, 9, 3), ts(2026, 11, 2), ts(2026, 11, 20), ts(2026, 11, 28)].map((t) => t * 1000);
  const anchor = new Date(2026, 10, 20);
  assert.equal(dayKey(adjacentWithTrips("day", anchor, -1, ends)), "2026-11-02");
  assert.equal(dayKey(adjacentWithTrips("day", anchor, 1, ends)), "2026-11-28");
  assert.equal(dayKey(adjacentWithTrips("month", anchor, -1, ends)), "2026-09-03");
  assert.equal(adjacentWithTrips("month", anchor, 1, ends), null);
  assert.equal(adjacentWithTrips("all", anchor, -1, ends), null);
});

test("places are named by the smallest zone, else by coordinates", () => {
  assert.equal(ZONES.length, 3);
  assert.equal(zoneOf(HOME, ZONES).name, "Home");
  assert.equal(placeLabel(OFFICE, ZONES), "Office");
  assert.equal(placeLabel([10.1, 20.1], ZONES), "City");
  assert.equal(placeLabel(ELSEWHERE, ZONES), "10.2000, 20.2000");
  assert.equal(placeLabel(null, ZONES), "Unknown place");
});

test("outside every zone a looked-up address replaces the coordinates", () => {
  assert.equal(placeLabel(ELSEWHERE, ZONES, "Main Street 1, Springfield"), "Main Street 1, Springfield");
  assert.equal(placeLabel(ELSEWHERE, ZONES, null), "10.2000, 20.2000");
  // A zone created after the lookup wins.
  assert.equal(placeLabel(OFFICE, ZONES, "Main Street 1, Springfield"), "Office");
  assert.equal(placeLabel(null, ZONES, "Main Street 1, Springfield"), "Unknown place");
});

test("filter matches an address", () => {
  const t = trip(ts(2026, 11, 28, 8), 10, 5, { from: HOME, to: ELSEWHERE, from_addr: null, to_addr: "Main Street 1, Springfield" });
  assert.ok(matchesFilter(t, "springf", ZONES));
  assert.ok(matchesFilter(t, "home", ZONES));
  assert.ok(!matchesFilter(t, "10.2000", ZONES));
});

test("attribution only when an address is shown", () => {
  const plain = trip(ts(2026, 11, 28, 8), 10, 5, { from: HOME, to: ELSEWHERE });
  const inZone = trip(ts(2026, 11, 28, 9), 10, 5, { from: HOME, to: OFFICE, to_addr: "Office Road 2" });
  const viaStop = trip(ts(2026, 11, 28, 10), 10, 5, { from: HOME, to: HOME, via: [ELSEWHERE], via_addr: ["Main Street 1"] });
  assert.ok(!showsAddress([plain, inZone], ZONES));
  assert.ok(!showsAddress([{ ...plain, via: [ELSEWHERE], via_addr: [null] }], ZONES));
  assert.ok(showsAddress([plain, viaStop], ZONES));
});

test("filter matches start or end place", () => {
  const t = trip(ts(2026, 11, 28, 8), 10, 5, { from: HOME, to: OFFICE });
  assert.ok(matchesFilter(t, "offi", ZONES));
  assert.ok(matchesFilter(t, "", ZONES));
  assert.ok(!matchesFilter(t, "airport", ZONES));
});

test("elapsed and estimated driving time have independent coverage and CSV columns", () => {
  const rows = [trip(1000, 15, 5, { drive_s: 840, stop_gap_s: 2400 }), trip(4000, 60, 55, { gap_s: 1800 }), trip(9000, 10, 4)];
  const t = totals(rows);
  assert.deepEqual([t.min, t.minN, t.driveMin, t.driveN], [85, 3, 14, 1]);
  const lines = toCsv(rows, ZONES).trim().split("\n");
  assert.match(lines[1], /,840,,2400$/);
  assert.match(lines[2], /,,1800,$/);
});

test("totals cover only trips with energy and cost", () => {
  const t = totals([trip(ts(2026, 11, 28, 8), 30, 10), trip(ts(2026, 11, 28, 9), 60, 100, { kwh: null, cost: null })]);
  assert.equal(t.n, 2);
  assert.equal(t.km, 110);
  assert.equal(t.min, 90);
  assert.equal(t.kwhN, 1);
  assert.equal(t.costN, 1);
  // 2 kWh over the 10 km that have energy, not over 110 km.
  assert.equal(t.kwh100, 20);
});

test("days newest first, trips newest first", () => {
  const groups = groupByDay([
    trip(ts(2026, 11, 27, 8), 10, 5),
    trip(ts(2026, 11, 28, 8), 10, 5),
    trip(ts(2026, 11, 28, 18), 10, 7),
  ]);
  assert.deepEqual(groups.map((g) => g.key), ["2026-11-28", "2026-11-27"]);
  assert.deepEqual(groups[0].trips.map((t) => t.km), [7, 5]);
  assert.equal(groups[0].totals.km, 12);
});

test("a trip across midnight is under the day it ended, the day it is fetched for", () => {
  const groups = groupByDay([trip(ts(2026, 11, 23, 23, 50), 20, 15)]);
  assert.deepEqual(groups.map((g) => g.key), ["2026-11-24"]);
});

test("csv has a header and one row per trip, oldest first, quoting fields", () => {
  const csv = toCsv([trip(ts(2026, 11, 28, 18), 10, 7, { from: HOME, to: ELSEWHERE }), trip(ts(2026, 11, 28, 8), 10, 5, { from: null, to: OFFICE })], ZONES);
  const lines = csv.trim().split("\n");
  assert.equal(lines.length, 3);
  assert.match(lines[0], /^start,end,from,to,from_lat/);
  assert.match(lines[1], /,Unknown place,Office,/);
  assert.match(lines[2], /,Home,"10\.2000, 20\.2000",10,20,10\.2,20\.2,7\.0,/);
  assert.match(toCsv([trip(ts(2026, 11, 28), 10, 16.09344)], ZONES, "mi"), /distance_mi[\s\S]*,10\.0,/);
});

test("csv names places by their address, quoting line breaks", () => {
  const csv = toCsv([trip(ts(2026, 11, 28, 8), 10, 5, { from: HOME, to: ELSEWHERE, to_addr: "Shop\rName, Main Street 1" })], ZONES);
  assert.match(csv.split("\n")[1], /,Home,"Shop\rName, Main Street 1",10,20,10\.2,20\.2,/);
});

test("vehicles are found by their last trip sensor", () => {
  const hass = {
    devices: { d1: { name: "EV Explorer" }, d2: { name: "EV" } },
    entities: {
      "sensor.a": { entity_id: "sensor.a", platform: "ford_ev", device_id: "d1", translation_key: "last_trip" },
      "sensor.b": { entity_id: "sensor.b", platform: "ford_ev", device_id: "d1", translation_key: "trips" },
      "sensor.c": { entity_id: "sensor.c", platform: "ford_ev", device_id: "d2", translation_key: "last_trip" },
      "sensor.d": { entity_id: "sensor.d", platform: "other", device_id: "d3", translation_key: "last_trip" },
    },
  };
  assert.deepEqual(findTripVehicles(hass), [
    { deviceId: "d2", name: "EV" },
    { deviceId: "d1", name: "Explorer" },
  ]);
});

test("map styles come from OpenFreeMap unless a URL is given", () => {
  assert.equal(styleUrl(undefined), "https://tiles.openfreemap.org/styles/liberty");
  assert.equal(styleUrl(undefined, true), "https://tiles.openfreemap.org/styles/dark");
  assert.equal(styleUrl("positron", true), "https://tiles.openfreemap.org/styles/positron");
  assert.equal(styleUrl("nonsense"), "https://tiles.openfreemap.org/styles/liberty");
  assert.equal(styleUrl("https://example.org/style.json"), "https://example.org/style.json");
  assert.equal(styleUrl("/local/style.json"), "/local/style.json");
});

test("trips as GeoJSON in longitude, latitude order", () => {
  const t1 = trip(ts(2026, 11, 28, 8), 10, 5, { from: HOME, to: OFFICE, via: [ELSEWHERE] });
  const t2 = trip(ts(2026, 11, 28, 9), 10, 5, { from: null, to: OFFICE });
  const t3 = trip(ts(2026, 11, 28, 10), 10, 5, { from: null, to: null });
  const data = tripsGeoJson([t1, t2, t3], t1.id, (t) => `trip ${t.km}`);
  const line = data.features.find((f) => f.geometry.type === "LineString");
  assert.deepEqual(line.geometry.coordinates, [[20.0, 10.0], [20.2, 10.2], [20.05, 10.05]]);
  assert.equal(line.properties.sel, true);
  const kinds = data.features.filter((f) => f.geometry.type === "Point").map((f) => [f.properties.kind, f.properties.sel]);
  assert.deepEqual(kinds, [["via", true], ["start", true], ["end", true], ["end", false]]);
  assert.equal(data.features.length, 5);
});

test("driving time sums the trips' elapsed time, rounded once", () => {
  // 40 trips of 8 min 30 s: each is logged as 8 whole minutes.
  const trips = Array.from({ length: 40 }, (_, i) => trip(ts(2026, 11, 2 + (i % 20), 8 + Math.floor(i / 20)), 8.5, 5, { min: 8 }));
  assert.equal(totals(trips).min, 340);
  assert.equal(totals([trip(ts(2026, 11, 28, 8), 30, 10, { start: null })]).min, 30);
});

test("trips fetched for one period are told apart from the next one's, and their CSV is named after them", () => {
  const may = new Date(2026, 4, 20);
  const june = new Date(2026, 5, 3);
  assert.equal(periodKey("month", may), "month:2026-05-01");
  assert.notEqual(periodKey("month", may), periodKey("month", june));
  assert.equal(periodKey("month", may), periodKey("month", new Date(2026, 4, 1)));
  assert.notEqual(periodKey("day", may), periodKey("month", may));
  assert.equal(periodKey("all", may), "all:all");
  assert.equal(csvFileName("month", may), "trips-2026-05-01-month.csv");
  assert.equal(csvFileName("week", may, 1), "trips-2026-05-18-week.csv");
  assert.equal(csvFileName("all", may), "trips-all-all.csv");
});

test("trips below one point of state of charge", () => {
  assert.equal(belowStep(0, 0.58), true);
  assert.equal(belowStep(1e-12, 0.58), true);
  assert.equal(belowStep(0.58, 0.58), false);
  assert.equal(belowStep(-0.58, 0.58), false); // downhill: a measured value
  assert.equal(belowStep(null, 0.58), false);
  assert.equal(belowStep(undefined, 0.58), false);
  // An older integration sends no step: trips show as before.
  assert.equal(belowStep(0, null), false);
  assert.equal(belowStep(0, undefined), false);
  assert.equal(stepBound(0.58), 0.6);
  assert.equal(stepBound(0.6), 0.6);
  assert.equal(stepBound(0.77), 0.8);
});
