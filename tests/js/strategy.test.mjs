import { test } from "node:test";
import assert from "node:assert/strict";

import { buildDashboard, findVehicles } from "../../custom_components/ford_ev/frontend/ford-ev-strategy.js";

const OURS = [
  "energy_used", "energy_added", "charger_energy", "charger_energy_home", "charging_cost",
  "distance_day", "distance_week", "distance_month", "energy_used_week", "energy_used_month",
  "charger_energy_week", "charger_energy_month", "charger_energy_home_week", "charger_energy_home_month",
  "cost_week", "cost_month", "consumption_week", "consumption_month", "car_full_range", "car_km_per_percent",
  "charging_state", "charge_end", "door_lock", "data_age", "last_charge", "outside_temperature", "model_consumption", "model_soc",
  "model_range", "model_range_full", "model_range_full_tomorrow", "drive_factor", "climate_factor",
  "cycle_error", "calibrations", "last_calibration", "charging_session", "charge_target",
  "plug_in_reminder_soc", "climate_setpoint", "climate_on", "notify_charging", "notify_unlocked",
  "notify_open", "notify_plug_in_reminder", "notify_warning_light", "notify_data_stale",
  "notify_night_activity", "notify_weekly_summary", "notify_calibration", "alert", "charging", "report",
  "charging_cost_home", "charging_cost_public", "distance_year", "energy_used_year", "charger_energy_year", "cost_year",
  "consumption_year", "driving_cost", "battery_energy_price", "cost_per_100km_week", "cost_per_100km_month",
  "cost_per_100km_year", "cost_per_100km_total", "model_cost_per_100km", "model_cost_per_100km_tomorrow",
  "cost_month_projection", "charge_to_target_cost", "fuel_savings", "solar_savings", "consumption_by_temperature",
  "last_trip", "parked_energy", "capacity_estimate",
];
const FCQ = [
  "soc", "elveh", "odometer", "ignitionstatus", "evccstatus", "elvehplug", "elvehcharging",
  "doorlock", "doorstatus", "windowposition", "indicators", "lastrefresh", "tracker",
];

function fakeHass(n, { dropFcq = [] } = {}) {
  const entities = {};
  const devices = {};
  for (let i = 1; i <= n; i++) {
    devices[`dev_fcq_${i}`] = { id: `dev_fcq_${i}`, name: `Car ${i}` };
    devices[`dev_ev_${i}`] = { id: `dev_ev_${i}`, name: `EV Car ${i}`, via_device_id: `dev_fcq_${i}` };
    for (const key of OURS) {
      const id = `sensor.ford_ev_car_${i}_${key}`;
      entities[id] = { entity_id: id, platform: "ford_ev", device_id: `dev_ev_${i}`, translation_key: key };
    }
    for (const key of FCQ) {
      if (dropFcq.includes(key)) continue;
      const domain = key === "tracker" ? "device_tracker" : "sensor";
      const id = `${domain}.fcq_car${i}_${key}`;
      entities[id] = { entity_id: id, platform: "fordconnect_query", device_id: `dev_fcq_${i}`, translation_key: key };
    }
  }
  return { entities, devices, states: {} };
}

function headings(view) {
  return view.sections.map((s) => s.cards.find((c) => c.type === "heading").heading);
}

function referencedEntities(node, out = new Set()) {
  if (Array.isArray(node)) node.forEach((n) => referencedEntities(n, out));
  else if (node && typeof node === "object") {
    if (typeof node.entity === "string") out.add(node.entity);
    if (Array.isArray(node.entities)) node.entities.forEach((e) => out.add(typeof e === "string" ? e : e.entity));
    Object.values(node).forEach((v) => referencedEntities(v, out));
  }
  return out;
}

test("findVehicles groups our entities and links FCQ ones", () => {
  const [v] = findVehicles(fakeHass(1));
  assert.equal(v.name, "Car 1");
  assert.equal(v.ours.model_range, "sensor.ford_ev_car_1_model_range");
  assert.equal(v.fcq.soc, "sensor.fcq_car1_soc");
});

test("per vehicle a view with sections in order and a trips view", () => {
  const d = buildDashboard(fakeHass(2), {});
  assert.equal(d.title, "Ford EV");
  assert.deepEqual(d.views.map((v) => v.title), ["Car 1", "Car 1 trips", "Car 2", "Car 2 trips"]);
  assert.equal(d.views[0].type, "sections");
  assert.deepEqual(headings(d.views[0]), ["Now", "Location", "Driving", "Range estimate", "Charging", "Costs", "Settings"]);
});

test("charge end tile is shown only while charging", () => {
  const view = buildDashboard(fakeHass(1), {}).views[0];
  const now = view.sections.find((s) => s.cards[0].heading === "Now");
  const tile = now.cards.find((c) => c.entity === "sensor.ford_ev_car_1_charge_end");
  assert.ok(tile);
  assert.deepEqual(tile.visibility, [{ condition: "state", entity: "sensor.ford_ev_car_1_charging_state", state: "charging" }]);
});

test("what is open is named, only while something is open", () => {
  const cards = (hass) => buildDashboard(hass, {}).views[0].sections[0].cards.filter((c) => c.type === "markdown");
  const [doors, windows] = cards(fakeHass(1));
  assert.deepEqual(doors.visibility, [{ condition: "state", entity: "sensor.fcq_car1_doorstatus", state: "Open" }]);
  assert.deepEqual(windows.visibility, [{ condition: "state", entity: "sensor.fcq_car1_windowposition", state: "Open" }]);
  assert.ok(doors.content.includes("Doors open") && doors.content.includes("sensor.fcq_car1_doorstatus"));
  assert.ok(windows.content.includes("Windows open") && windows.content.includes("sensor.fcq_car1_windowposition"));
  assert.equal(cards(fakeHass(1, { dropFcq: ["doorstatus", "windowposition"] })).length, 0);
});

test("locks tile shows our lock sensor, else FCQ's", () => {
  const locks = (hass) => buildDashboard(hass, {}).views[0].sections[0].cards.find((c) => c.name === "Locks").entity;
  assert.equal(locks(fakeHass(1)), "sensor.ford_ev_car_1_door_lock");
  const hass = fakeHass(1);
  delete hass.entities["sensor.ford_ev_car_1_door_lock"];
  assert.equal(locks(hass), "sensor.fcq_car1_doorlock");
});

test("every referenced entity exists", () => {
  const hass = fakeHass(1);
  for (const e of referencedEntities(buildDashboard(hass, {}))) assert.ok(e in hass.entities, e);
});

test("device_id filter", () => {
  const d = buildDashboard(fakeHass(2), { device_id: "dev_ev_2" });
  assert.deepEqual(d.views.map((v) => v.title), ["Car 2", "Trips"]);
});

test("trips view is a panel with the trip log card of its vehicle", () => {
  const view = buildDashboard(fakeHass(1), {}).views[1];
  assert.equal(view.type, "panel");
  assert.equal(view.path, "car-1-trips");
  assert.deepEqual(view.cards, [{ type: "custom:ford-ev-trip-log-card", device_id: "dev_ev_1" }]);
});

test("missing optional entity skips card", () => {
  const hass = fakeHass(1, { dropFcq: ["indicators"] });
  const refs = referencedEntities(buildDashboard(hass, {}));
  assert.ok(![...refs].some((e) => e.endsWith("_indicators")));
});

test("markdown embeds resolved entity ids and calibration hint", () => {
  const text = JSON.stringify(buildDashboard(fakeHass(1), {}));
  assert.match(text, /sensor\.ford_ev_car_1_model_consumption/);
  assert.match(text, /Not calibrated yet: charge to 100 % once\./);
});

test("no vehicles shows help", () => {
  const d = buildDashboard({ entities: {}, devices: {}, states: {} }, {});
  assert.equal(d.views.length, 1);
  assert.match(JSON.stringify(d), /FordConnect Query/);
});

test("a device named just EV keeps the title EV", () => {
  const hass = fakeHass(1);
  hass.devices.dev_ev_1.name = "EV";
  assert.equal(findVehicles(hass)[0].name, "EV");
});

test("settings rows carry short names", () => {
  const view = buildDashboard(fakeHass(1), {}).views[0];
  const settings = view.sections.find((s) => s.cards[0].heading === "Settings");
  for (const card of settings.cards.filter((c) => c.type === "entities")) {
    for (const row of card.entities) assert.ok(row.name && row.name.length <= 24, JSON.stringify(row));
  }
});

test("battery gauge shows red, yellow and green zones", () => {
  const text = JSON.stringify(buildDashboard(fakeHass(1), {}));
  const gauge = JSON.parse(text.match(/\{"type":"gauge"[^}]*\}[^}]*\}/)[0]);
  assert.equal(gauge.needle, true);
  assert.deepEqual(gauge.severity, { green: 40, yellow: 20, red: 0 });
});

test("every graph line has its own name, so FordConnect Query names never show", () => {
  const view = buildDashboard(fakeHass(1), {}).views[0];
  const graphs = view.sections.flatMap((s) => s.cards).filter((c) => c.type.endsWith("-graph"));
  assert.ok(graphs.length > 0);
  for (const g of graphs) {
    for (const e of g.entities) assert.ok(typeof e === "object" && e.name, `${g.title}: ${JSON.stringify(e)}`);
  }
});

test("costs section has the period table and the temperature table", () => {
  const view = buildDashboard(fakeHass(1), {}).views[0];
  const costs = view.sections.find((s) => s.cards[0].heading === "Costs");
  const text = costs.cards.filter((c) => c.type === "markdown").map((c) => c.content).join("\n");
  for (const period of ["week", "month", "year", "total"]) assert.match(text, new RegExp(`sensor\\.ford_ev_car_1_cost_per_100km_${period}`));
  assert.match(text, /by_temperature/);
  assert.match(text, /Measured on trips/);
});

test("cost table fits a phone and labels rows that began before tracking", () => {
  const view = buildDashboard(fakeHass(1), {}).views[0];
  const costs = view.sections.find((s) => s.cards[0].heading === "Costs");
  const table = costs.cards.find((c) => c.type === "markdown" && c.content.includes("cost_per_100km_week")).content;
  const header = table.split("\n").find((line) => line.startsWith("| | "));
  assert.equal(header.split("|").length - 2, 5, header);
  assert.match(header, /\| \| Tracked km \| Charged \| Driven \|/);
  assert.doesNotMatch(table, /charging_cost_home|charging_cost_public/);
  for (const [label, period] of [["Week", "week"], ["Month", "month"], ["Year", "year"]]) {
    assert.match(table, new RegExp(`\\| ${label}\\{% set s = state_attr\\('sensor\\.ford_ev_car_1_cost_per_100km_${period}', 'since'\\)`));
  }
  assert.doesNotMatch(table, /state_attr\('sensor\.ford_ev_car_1_cost_per_100km_total', 'since'\)/);
  assert.match(table, /\| Since start \|/);
  assert.match(table, /<br><small>since&nbsp;/);
});

test("costs section leaves out sensors a vehicle does not have", () => {
  const hass = fakeHass(1);
  delete hass.entities["sensor.ford_ev_car_1_fuel_savings"];
  delete hass.entities["sensor.ford_ev_car_1_solar_savings"];
  const refs = referencedEntities(buildDashboard(hass, {}));
  assert.ok(![...refs].some((e) => e.endsWith("_savings")));
});

test("car and model keep the same order and names on every comparison graph", () => {
  const view = buildDashboard(fakeHass(1), {}).views[0];
  const graphs = view.sections.flatMap((s) => s.cards).filter((c) => c.type.endsWith("-graph") && / vs /.test(c.title));
  assert.deepEqual(graphs.map((g) => g.title), ["Range: car vs model", "SoC: car vs model", "Range at 100 %: car vs model"]);
  for (const g of graphs) assert.deepEqual(g.entities.map((e) => e.name), ["Car", "Model"], g.title);
});

test("the range summary shows a reading without a value as -, not 0", () => {
  const view = buildDashboard(fakeHass(1), {}).views[0];
  const range = view.sections.flatMap((s) => s.cards).find((c) => c.type === "markdown" && c.content.includes("**Now:**"));
  assert.doesNotMatch(range.content, /float\(0\)/);
  assert.doesNotMatch(range.content, /'on' if is_state/);
  for (const key of ["outside_temperature", "climate_setpoint", "model_consumption", "model_soc"]) {
    assert.match(range.content, new RegExp(`has_value\\('sensor\\.ford_ev_car_1_${key}'\\)`), key);
  }
  assert.match(range.content, /has_value\('sensor\.fcq_car1_soc'\)/);
});

test("consumption shows the unit the entity is displayed in, not a fixed kWh/100 km", () => {
  const view = buildDashboard(fakeHass(1), {}).views[0];
  const id = "sensor.ford_ev_car_1_model_consumption";
  const card = view.sections.flatMap((s) => s.cards).find((c) => c.type === "markdown" && c.content.includes("**Consumption:**"));
  const range = card.content.split("**Consumption:**")[1].split(" (driving")[0];
  assert.ok(range.includes(`state_attr('${id}', 'unit_of_measurement')`), range);
  assert.ok(!range.includes("kWh/100 km"), range);
  const titles = view.sections.flatMap((s) => s.cards.filter((c) => c.type === "tile").map((c) => c.name));
  const consumption = ["consumption_week", "consumption_month", "consumption_year", "consumption_by_temperature"];
  const tiles = view.sections.flatMap((s) => s.cards.filter((c) => c.type === "tile" && consumption.some((k) => c.entity.endsWith(k))));
  assert.equal(tiles.length, 4, titles.join(", "));
  for (const tile of tiles) assert.ok(!tile.name.includes("kWh"), tile.name);
});
