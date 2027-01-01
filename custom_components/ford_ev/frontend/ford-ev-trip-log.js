// Ford EV trip log card: every trip with where it started and ended, by day, week, month or year, on a map.
// Loaded on every frontend page by the integration; the map library loads only when a card is shown.
// The functions without DOM access are exported for the Node tests.

const DOMAIN = "ford_ev";
const DOCS = "https://github.com/mihaics/fordev4ha";
const CARD_TYPE = "ford-ev-trip-log-card";
const MAPLIBRE_VERSION = "5.24.1";
const MAPLIBRE_JS = `/${DOMAIN}/vendor/maplibre-gl.js?v=${MAPLIBRE_VERSION}`;
const MAPLIBRE_CSS = `/${DOMAIN}/vendor/maplibre-gl.css?v=${MAPLIBRE_VERSION}`;
// OpenFreeMap: free vector map styles, no key; the tiles carry their own attribution.
const STYLE_BASE = "https://tiles.openfreemap.org/styles/";
export const MAP_STYLES = ["liberty", "bright", "positron", "dark", "fiord"];
// The style with buildings that stand up when the map is tilted.
const STYLE_3D = "liberty";
const PITCH_3D = 60;
const KM_PER_MI = 1.609344;
const DAY_MS = 86400000;
const LIST_PAGE = 200;
const START_COLOR = "#43a047";
const END_COLOR = "#e53935";

export const MODES = [
  ["day", "Day"],
  ["week", "Week"],
  ["month", "Month"],
  ["year", "Year"],
  ["all", "All"],
];

// ------------------------------------------------------------------ dates
// A calendar day is a Date at midnight on the browser's clock, of which only the date counts. Instants become
// days, and days instants, in Home Assistant's time zone (dayOf, dayStart); without one, in the browser's.

export function startOfDay(d) {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate());
}

const pad = (n) => String(n).padStart(2, "0");

export function dayKey(d) {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export function parseDayKey(key) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(key || "");
  return m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : null;
}

const clocks = new Map();

// How far a time zone is ahead of UTC at an instant, in ms.
function utcOffset(ms, timeZone) {
  if (!clocks.has(timeZone)) {
    const fields = { year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric" };
    clocks.set(timeZone, new Intl.DateTimeFormat("en-US", { ...fields, hourCycle: "h23", timeZone }));
  }
  const p = Object.fromEntries(clocks.get(timeZone).formatToParts(ms).map(({ type, value }) => [type, Number(value)]));
  return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - Math.floor(ms / 1000) * 1000;
}

// The calendar day of an instant in ms.
export function dayOf(ms, timeZone) {
  const d = new Date(ms + utcOffset(ms, timeZone));
  return new Date(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
}

// The instant a calendar day starts, in ms.
export function dayStart(day, timeZone) {
  const midnight = Date.UTC(day.getFullYear(), day.getMonth(), day.getDate());
  // The offsets before and after the day: when the clocks change around it, only one may give a time in it.
  const starts = [midnight - DAY_MS, midnight + DAY_MS].map((ms) => midnight - utcOffset(ms, timeZone));
  const inDay = starts.filter((ms) => dayKey(dayOf(ms, timeZone)) === dayKey(day));
  return Math.min(...(inDay.length ? inDay : starts));
}

// An instant in seconds as ISO 8601 with the time zone's offset.
function isoTime(ts, timeZone) {
  const offset = utcOffset(ts * 1000, timeZone);
  const min = Math.abs(offset) / 60000;
  const local = new Date(ts * 1000 + offset).toISOString().slice(0, -1);
  return `${local}${offset < 0 ? "-" : "+"}${pad(Math.floor(min / 60))}:${pad(Math.floor(min % 60))}`;
}

// [start, end) of the period that contains anchor; both null for "all". firstWeekday: 0 Sunday, 1 Monday.
export function periodRange(mode, anchor, firstWeekday = 1) {
  const d = startOfDay(anchor);
  const y = d.getFullYear();
  const m = d.getMonth();
  switch (mode) {
    case "day":
      return { start: d, end: new Date(y, m, d.getDate() + 1) };
    case "week": {
      const back = (d.getDay() - firstWeekday + 7) % 7;
      const start = new Date(y, m, d.getDate() - back);
      return { start, end: new Date(start.getFullYear(), start.getMonth(), start.getDate() + 7) };
    }
    case "month":
      return { start: new Date(y, m, 1), end: new Date(y, m + 1, 1) };
    case "year":
      return { start: new Date(y, 0, 1), end: new Date(y + 1, 0, 1) };
    default:
      return { start: null, end: null };
  }
}

// The same period as instants in ms.
function periodTimes(mode, anchor, firstWeekday, timeZone) {
  const { start, end } = periodRange(mode, anchor, firstWeekday);
  return { start: start && dayStart(start, timeZone), end: end && dayStart(end, timeZone) };
}

// Which period a list of trips was fetched for: the mode and the day the period starts.
export function periodKey(mode, anchor, firstWeekday = 1) {
  const { start } = periodRange(mode, anchor, firstWeekday);
  return `${mode}:${start ? dayKey(start) : "all"}`;
}

// File name of the CSV of a period's trips.
export function csvFileName(mode, anchor, firstWeekday = 1) {
  const { start } = periodRange(mode, anchor, firstWeekday);
  return `trips-${start ? dayKey(start) : "all"}-${mode}.csv`;
}

// The day of the nearest trip before (dir < 0) or after (dir > 0) the period shown; null when there is none.
// ends: end times of all trips in ms, ascending.
export function adjacentWithTrips(mode, anchor, dir, ends, firstWeekday = 1, timeZone = undefined) {
  const { start, end } = periodTimes(mode, anchor, firstWeekday, timeZone);
  if (start === null) return null;
  let t = null;
  if (dir < 0) {
    for (let i = ends.length - 1; i >= 0; i--) {
      if (ends[i] < start) {
        t = ends[i];
        break;
      }
    }
  } else {
    t = ends.find((e) => e >= end) ?? null;
  }
  return t === null ? null : dayOf(t, timeZone);
}

// ------------------------------------------------------------------ places

export function distanceM(a, b) {
  const rad = Math.PI / 180;
  const dLat = (b[0] - a[0]) * rad;
  const dLon = (b[1] - a[1]) * rad;
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(a[0] * rad) * Math.cos(b[0] * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * 6371000 * Math.asin(Math.sqrt(h));
}

export function zonesFrom(states) {
  const zones = [];
  for (const s of Object.values(states || {})) {
    if (!s.entity_id.startsWith("zone.")) continue;
    const { latitude, longitude, radius, friendly_name: name } = s.attributes || {};
    if (typeof latitude !== "number" || typeof longitude !== "number") continue;
    zones.push({ name: name || s.entity_id.slice(5), lat: latitude, lon: longitude, radius: Number(radius) || 0 });
  }
  return zones;
}

// The smallest zone the position is in.
export function zoneOf(pos, zones) {
  let best = null;
  for (const z of zones) {
    if (distanceM(pos, [z.lat, z.lon]) <= z.radius && (!best || z.radius < best.radius)) best = z;
  }
  return best;
}

// The zone's name, else the street address looked up by the integration, else the coordinates.
export function placeLabel(pos, zones, address) {
  if (!pos) return "Unknown place";
  const zone = zoneOf(pos, zones);
  if (zone) return zone.name;
  return address || `${pos[0].toFixed(4)}, ${pos[1].toFixed(4)}`;
}

export function matchesFilter(trip, text, zones) {
  const q = (text || "").trim().toLowerCase();
  if (!q) return true;
  return [
    [trip.from, trip.from_addr],
    [trip.to, trip.to_addr],
  ].some(([p, a]) => placeLabel(p, zones, a).toLowerCase().includes(q));
}

// Whether any of the trips shows a looked-up address (it then needs OpenStreetMap's attribution).
export function showsAddress(trips, zones) {
  const shown = (pos, addr) => Boolean(pos && addr && !zoneOf(pos, zones));
  return trips.some(
    (t) => shown(t.from, t.from_addr) || shown(t.to, t.to_addr) || (t.via || []).some((p, i) => shown(p, t.via_addr?.[i])),
  );
}

export const osmPoint = (p) => `https://www.openstreetmap.org/?mlat=${p[0]}&mlon=${p[1]}#map=17/${p[0]}/${p[1]}`;
export const googlePoint = (p) => `https://www.google.com/maps/search/?api=1&query=${p[0]},${p[1]}`;
export const osmRoute = (a, b) =>
  `https://www.openstreetmap.org/directions?engine=fossgis_osrm_car&route=${a[0]},${a[1]};${b[0]},${b[1]}`;
export const googleRoute = (a, b) =>
  `https://www.google.com/maps/dir/?api=1&origin=${a[0]},${a[1]}&destination=${b[0]},${b[1]}&travelmode=driving`;

// ------------------------------------------------------------------ map data

// URL of a map style: a name of MAP_STYLES or a URL of its own; by default Liberty, or Dark for a dark theme.
export function styleUrl(style, dark = false) {
  if (style && /^(https?:)?\/\//.test(style)) return style;
  if (style && style.startsWith("/")) return style;
  return STYLE_BASE + (MAP_STYLES.includes(style) ? style : dark ? "dark" : "liberty");
}

// The trips as GeoJSON, [longitude, latitude]: a line from the start through stops to the end, and the points.
export function tripsGeoJson(trips, selected, label = () => "") {
  const features = [];
  for (const t of trips) {
    const points = [t.from, ...(t.via || []), t.to].filter(Boolean);
    if (!points.length) continue;
    const sel = t.id === selected;
    const text = label(t);
    if (points.length > 1) {
      features.push({
        type: "Feature",
        geometry: { type: "LineString", coordinates: points.map(([lat, lon]) => [lon, lat]) },
        properties: { id: t.id, sel, label: text },
      });
    }
    const point = (pos, kind) =>
      features.push({ type: "Feature", geometry: { type: "Point", coordinates: [pos[1], pos[0]] }, properties: { id: t.id, kind, sel, label: text } });
    for (const p of t.via || []) point(p, "via");
    if (t.from) point(t.from, "start");
    if (t.to) point(t.to, "end");
  }
  return { type: "FeatureCollection", features };
}

// ------------------------------------------------------------------ figures

// A trip's energy is below one point of state of charge (kWh step): the car reports whole percent, so
// such a trip is only known to use less than that point. Without a step (an older integration), false.
export function belowStep(kwh, step) {
  return kwh != null && step != null && step > 0 && Math.abs(kwh) < step / 2;
}

// One point of state of charge in kWh, rounded up to 0.1 so it stays an upper bound.
export function stepBound(step) {
  return Math.ceil(Math.round(step * 1e7) / 1e6) / 10;
}

// Sums over the trips. Energy and cost only over the trips that have them, with how many those are.
// Elapsed time from each trip's start and end, rounded once.
export function totals(trips) {
  const t = { n: trips.length, km: 0, min: 0, minN: 0, driveMin: 0, driveN: 0, kwh: 0, kwhN: 0, kwhKm: 0, cost: 0, costN: 0 };
  for (const trip of trips) {
    t.km += trip.km || 0;
    if (trip.min != null) {
      t.min += trip.start != null && trip.end != null ? (trip.end - trip.start) / 60 : trip.min;
      t.minN++;
    }
    if (trip.drive_s != null) {
      t.driveMin += trip.drive_s / 60;
      t.driveN++;
    }
    if (trip.kwh != null) {
      t.kwh += trip.kwh;
      t.kwhKm += trip.km || 0;
      t.kwhN++;
    }
    if (trip.cost != null) {
      t.cost += trip.cost;
      t.costN++;
    }
  }
  t.kwh100 = t.kwhKm >= 1 ? (t.kwh / t.kwhKm) * 100 : null;
  t.min = Math.round(t.min);
  t.driveMin = Math.round(t.driveMin);
  return t;
}

// Days newest first, each with its trips newest first.
export function groupByDay(trips, timeZone) {
  const days = new Map();
  for (const trip of trips) {
    // The day it ended: the time trips are fetched by, and the one every trip has.
    const key = dayKey(dayOf(trip.end * 1000, timeZone));
    if (!days.has(key)) days.set(key, []);
    days.get(key).push(trip);
  }
  return [...days.entries()]
    .sort((a, b) => (a[0] < b[0] ? 1 : -1))
    .map(([key, list]) => ({ key, trips: list.sort((a, b) => b.end - a.end), totals: totals(list) }));
}

function csvField(value) {
  const s = value == null ? "" : String(value);
  return /[",\r\n;]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

export function toCsv(trips, zones, unit = "km", timeZone = undefined) {
  const factor = unit === "mi" ? 1 / KM_PER_MI : 1;
  const iso = (ts) => (ts == null ? "" : isoTime(ts, timeZone));
  const rows = [
    [
      "start", "end", "from", "to", "from_lat", "from_lon", "to_lat", "to_lon", `distance_${unit}`, "minutes",
      "kwh", "kwh_per_100km", "cost", "avg_speed_kmh", "temperature_c", "soc_start", "soc_end",
      "odometer_start_km", "odometer_end_km", "rebuilt",
      "estimated_driving_seconds", "telemetry_gap_seconds", "stop_gap_after_seconds",
    ],
  ];
  for (const t of [...trips].sort((a, b) => a.end - b.end)) {
    rows.push([
      iso(t.start), iso(t.end), placeLabel(t.from, zones, t.from_addr), placeLabel(t.to, zones, t.to_addr),
      t.from?.[0], t.from?.[1], t.to?.[0], t.to?.[1], (t.km * factor).toFixed(1), t.min,
      t.kwh?.toFixed(2), t.kwh != null && t.km >= 5 ? ((t.kwh / t.km) * 100).toFixed(1) : "",
      t.cost?.toFixed(2), t.speed, t.temp, t.soc_start, t.soc_end, t.odo_start, t.odo_end, t.backfill ? "yes" : "",
      t.drive_s, t.gap_s, t.stop_gap_s,
    ]);
  }
  return rows.map((r) => r.map(csvField).join(",")).join("\n") + "\n";
}

// ------------------------------------------------------------------ vehicles

// Ford EV devices that keep a trip log, by their last-trip sensor.
export function findTripVehicles(hass) {
  const devices = hass.devices || {};
  const found = [];
  for (const e of Object.values(hass.entities || {})) {
    if (e.platform !== DOMAIN || e.translation_key !== "last_trip" || !e.device_id) continue;
    const device = devices[e.device_id] || {};
    const name = (device.name_by_user || device.name || "EV").replace(/^(Ford )?EV (?=.)/, "");
    found.push({ deviceId: e.device_id, name });
  }
  return found.sort((a, b) => a.name.localeCompare(b.name));
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

// ------------------------------------------------------------------ the card

let maplibrePromise = null;

function loadMaplibre() {
  if (window.maplibregl?.Map) return Promise.resolve(window.maplibregl);
  if (!maplibrePromise) {
    maplibrePromise = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = MAPLIBRE_JS;
      script.async = true;
      script.onload = () => (window.maplibregl?.Map ? resolve(window.maplibregl) : reject(new Error("The map library did not load")));
      script.onerror = () => {
        maplibrePromise = null;
        reject(new Error("The map library did not load"));
      };
      document.head.appendChild(script);
    });
  }
  return maplibrePromise;
}

const COLOR = /^(#[0-9a-f]{3,8}|(rgb|hsl)a?\([^()]*\))$/i;

const STYLE = `
  :host { display: block; }
  ha-card { padding: 12px; }
  .bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 8px; }
  .modes { display: inline-flex; border: 1px solid var(--divider-color); border-radius: 8px; overflow: hidden; }
  .modes button { border: 0; border-radius: 0; }
  .modes button.on { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  button, input { font: inherit; color: var(--primary-text-color); background: var(--card-background-color);
    border: 1px solid var(--divider-color); border-radius: 8px; padding: 6px 10px; }
  button { cursor: pointer; }
  button:disabled { opacity: 0.4; cursor: default; }
  .label { font-weight: 500; min-width: 9em; text-align: center; }
  .grow { flex: 1 1 140px; min-width: 0; }
  .totals { color: var(--secondary-text-color); margin: 4px 0 10px; }
  .body { display: flex; flex-direction: column; gap: 12px; }
  .mapwrap { order: -1; position: relative; }
  .map { height: 320px; border-radius: 8px; overflow: hidden; }
  .mapbtn { position: absolute; top: 10px; left: 10px; z-index: 1; padding: 4px 10px; font-weight: 500; }
  .mapbtn.on { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  :host([wide]) .body { flex-direction: row; align-items: flex-start; }
  :host([wide]) .list { flex: 1 1 50%; min-width: 0; }
  :host([wide]) .mapwrap { order: 1; flex: 1 1 50%; position: sticky; top: 8px; }
  :host([wide]) .map { height: max(420px, calc(100vh - 230px)); }
  .note { color: var(--secondary-text-color); font-size: 0.85em; margin-top: 4px; }
  .day { margin-bottom: 10px; }
  .dayhead { display: flex; justify-content: space-between; gap: 8px; font-weight: 500; padding: 6px 4px;
    border-bottom: 1px solid var(--divider-color); cursor: pointer; }
  .dayhead span { color: var(--secondary-text-color); font-weight: 400; text-align: right; }
  .trip { padding: 8px 4px; border-bottom: 1px solid var(--divider-color); cursor: pointer; }
  .trip:hover { background: var(--secondary-background-color); }
  .trip.sel { background: var(--secondary-background-color); border-left: 3px solid var(--primary-color); }
  .row1 { display: flex; gap: 10px; }
  .time { white-space: nowrap; font-variant-numeric: tabular-nums; }
  .route { overflow-wrap: anywhere; }
  .stats { color: var(--secondary-text-color); font-size: 0.9em; margin-top: 2px; }
  .details { margin-top: 8px; font-size: 0.9em; display: grid; gap: 4px; }
  .details a { color: var(--primary-color); }
  .dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 4px; vertical-align: middle; }
  .empty, .error { padding: 16px 4px; color: var(--secondary-text-color); }
  .error { color: var(--error-color, #db4437); }
  .more { width: 100%; margin-top: 8px; }
  .maplibregl-map { font: inherit; background: var(--secondary-background-color); }
  .maplibregl-popup-content { background: var(--card-background-color); color: var(--primary-text-color); padding: 6px 10px; }
  .maplibregl-popup-tip { display: none; }
`;

if (typeof HTMLElement !== "undefined" && typeof customElements !== "undefined" && !customElements.get(CARD_TYPE)) {
  class FordEvTripLogCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._config = {};
      this._mode = "month";
      this._anchor = null; // the day shown, or one in the period shown: today once hass is set
      this._filter = "";
      this._trips = [];
      // One point of state of charge in kWh and what it costs, as the integration sent them.
      this._step = null;
      this._stepCost = null;
      // The period the trips were fetched for (periodKey) and their CSV file name: until the trips of
      // the period shown arrive, none are shown or exported.
      this._tripsPeriod = null;
      this._tripsFile = null;
      this._ends = [];
      this._zones = [];
      this._selected = null;
      this._revision = null;
      this._request = 0;
      this._limit = LIST_PAGE;
      this._positioned = false;
    }

    static getStubConfig(hass) {
      const vehicle = findTripVehicles(hass)[0];
      return vehicle ? { device_id: vehicle.deviceId } : {};
    }

    setConfig(config) {
      this._config = config || {};
    }

    getCardSize() {
      return 12;
    }

    set hass(hass) {
      const first = !this._hass;
      this._hass = hass;
      if (first) {
        this._anchor = dayOf(Date.now(), this._timeZone());
        this._build();
      }
      if (!this._vehicle) {
        const vehicles = findTripVehicles(hass);
        this._vehicle = this._config.device_id ? vehicles.find((v) => v.deviceId === this._config.device_id) : vehicles[0];
        if (!this._vehicle) {
          this._error = "No Ford EV vehicle found.";
          this._render();
          return;
        }
      }
      const zones = zonesFrom(hass.states);
      const signature = JSON.stringify(zones);
      if (first || signature !== this._zoneSignature) {
        this._zoneSignature = signature;
        this._zones = zones;
        this._render();
      }
      this._applyStyle();
      if (this.isConnected) this._subscribe();
    }

    connectedCallback() {
      if (!this._resize && typeof ResizeObserver !== "undefined") {
        // Outside the observer callback: changing the layout inside it would trigger it again.
        this._resize = new ResizeObserver(() =>
          requestAnimationFrame(() => {
            this.toggleAttribute("wide", this.clientWidth >= 900);
            this._map?.resize();
          }),
        );
      }
      this._resize?.observe(this);
      // A failed subscription is tried again when the card is shown again, not on every state change.
      this._subscribeFailed = false;
      if (this._hass) this._subscribe();
      // The map is removed when the card leaves the page; it is made again when the card returns.
      if (this._mapEl && !this._map) this._renderMap();
    }

    disconnectedCallback() {
      this._resize?.disconnect();
      this._unsub?.();
      this._unsub = null;
      // Free the map's WebGL context, observers and listeners; a card kept for later would hold them otherwise.
      this._map?.remove();
      this._map = null;
      this._style = null;
    }

    // ---------------------------------------------------------------- data

    async _subscribe() {
      if (this._unsub || this._subscribing || this._subscribeFailed || !this._vehicle) return;
      this._subscribing = true;
      try {
        const unsub = await this._hass.connection.subscribeMessage((event) => this._onRevision(event.revision), {
          type: "ford_ev/trip_log/subscribe",
          device_id: this._vehicle.deviceId,
        });
        if (this.isConnected) this._unsub = unsub;
        else unsub();
      } catch (err) {
        this._subscribeFailed = true;
        this._error = err?.message || String(err);
        this._render();
      } finally {
        this._subscribing = false;
      }
    }

    _onRevision(revision) {
      if (revision === this._revision) return;
      this._revision = revision;
      this._refresh();
    }

    async _refresh() {
      try {
        const index = await this._hass.callWS({ type: "ford_ev/trip_index", device_id: this._vehicle.deviceId });
        this._ends = index.trips.map(([end]) => end * 1000);
        if (!this._positioned && this._ends.length) {
          // Open on the period of the newest trip.
          this._positioned = true;
          const newest = this._ends[this._ends.length - 1];
          const { end } = periodTimes(this._mode, this._anchor, this._firstWeekday(), this._timeZone());
          if ((end !== null && newest >= end) || !this._hasTrips(this._mode, this._anchor)) {
            this._anchor = dayOf(newest, this._timeZone());
          }
        }
        await this._loadTrips();
      } catch (err) {
        this._error = err?.message || String(err);
        this._render();
      }
    }

    async _loadTrips() {
      const request = ++this._request;
      const weekday = this._firstWeekday();
      const period = periodKey(this._mode, this._anchor, weekday);
      const file = csvFileName(this._mode, this._anchor, weekday);
      const { start, end } = periodTimes(this._mode, this._anchor, weekday, this._timeZone());
      const msg = { type: "ford_ev/trips", device_id: this._vehicle.deviceId };
      if (start !== null) {
        msg.start = start / 1000;
        msg.end = end / 1000;
      }
      const result = await this._hass.callWS(msg);
      if (request !== this._request) return; // a newer period was asked for meanwhile
      const shown = this._tripsPeriod;
      this._trips = result.trips;
      this._step = result.kwh_step ?? null;
      this._stepCost = result.kwh_step_cost ?? null;
      this._tripsPeriod = period;
      this._tripsFile = file;
      this._error = null;
      if (this._selected !== null && !this._trips.some((t) => t.id === this._selected)) this._selected = null;
      // A new period is fitted on the map; the same one reloaded (new addresses, a new trip) keeps the view.
      if (period !== shown) this._fitPending = true;
      this._render();
    }

    _hasTrips(mode, anchor) {
      const { start, end } = periodTimes(mode, anchor, this._firstWeekday(), this._timeZone());
      return start === null || this._ends.some((e) => e >= start && e < end);
    }

    _firstWeekday() {
      const first = this._hass?.locale?.first_weekday;
      return first === "sunday" ? 0 : first === "saturday" ? 6 : 1;
    }

    // The trips held are those of the period shown (not of the one before, while it loads).
    _current() {
      return this._tripsPeriod === periodKey(this._mode, this._anchor, this._firstWeekday());
    }

    _visible() {
      if (!this._current()) return [];
      return this._trips.filter((t) => matchesFilter(t, this._filter, this._zones));
    }

    // ---------------------------------------------------------------- formatting

    _lang() {
      return this._hass?.locale?.language || this._hass?.language || undefined;
    }

    _timeZone() {
      return this._hass?.config?.time_zone;
    }

    _unit() {
      return this._hass?.config?.unit_system?.length === "mi" ? "mi" : "km";
    }

    _num(value, digits) {
      return new Intl.NumberFormat(this._lang(), { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(value);
    }

    _dist(km) {
      const unit = this._unit();
      const value = unit === "mi" ? km / KM_PER_MI : km;
      return `${this._num(value, value < 10 ? 1 : 0)} ${unit}`;
    }

    _per100(kwh, km) {
      return this._unit() === "mi" ? `${this._num((kwh / km) * 100 * KM_PER_MI, 1)} kWh/100 mi` : `${this._num((kwh / km) * 100, 1)} kWh/100 km`;
    }

    _money(value) {
      return `${this._num(value, 2)} ${this._hass?.config?.currency || ""}`.trim();
    }

    _time(ts) {
      const format = this._hass?.locale?.time_format;
      const hour12 = format === "12" ? true : format === "24" ? false : undefined;
      const opts = { hour: "2-digit", minute: "2-digit", hour12, timeZone: this._timeZone() };
      return new Intl.DateTimeFormat(this._lang(), opts).format(new Date(ts * 1000));
    }

    // A calendar day, not an instant: no time zone.
    _date(d, opts) {
      return new Intl.DateTimeFormat(this._lang(), opts).format(d);
    }

    _duration(min) {
      return min >= 60 ? `${Math.floor(min / 60)} h ${min % 60} min` : `${min} min`;
    }

    _periodLabel() {
      const { start, end } = periodRange(this._mode, this._anchor, this._firstWeekday());
      switch (this._mode) {
        case "day":
          return this._date(start, { weekday: "short", day: "numeric", month: "short", year: "numeric" });
        case "week": {
          const last = new Date(end.getFullYear(), end.getMonth(), end.getDate() - 1);
          return `${this._date(start, { day: "numeric", month: "short" })} – ${this._date(last, { day: "numeric", month: "short", year: "numeric" })}`;
        }
        case "month":
          return this._date(start, { month: "long", year: "numeric" });
        case "year":
          return String(start.getFullYear());
        default:
          return "All trips";
      }
    }

    _summary(t, { coverage = false } = {}) {
      const parts = [`${t.n} ${t.n === 1 ? "trip" : "trips"}`, this._dist(t.km)];
      if (t.minN) parts.push(`${this._duration(t.min)} elapsed${t.minN < t.n ? ` (${t.minN}/${t.n})` : ""}`);
      if (t.driveN) parts.push(`~${this._duration(t.driveMin)} driving${t.driveN < t.n ? ` (${t.driveN}/${t.n})` : ""}`);
      if (t.kwhN) {
        parts.push(`${this._num(t.kwh, 1)} kWh`);
        if (t.kwh100 !== null) parts.push(this._per100(t.kwh, t.kwhKm));
      }
      if (t.costN) parts.push(this._money(t.cost));
      let text = parts.join(" · ");
      if (coverage && t.n && (t.kwhN < t.n || t.costN < t.n)) {
        text += ` (energy known for ${t.kwhN}, cost for ${t.costN} of ${t.n} trips)`;
      }
      return text;
    }

    // ---------------------------------------------------------------- rendering

    _build() {
      const modes = MODES.map(([key, name]) => `<button data-mode="${key}">${name}</button>`).join("");
      this.shadowRoot.innerHTML = `
        <link rel="stylesheet" href="${MAPLIBRE_CSS}">
        <style>${STYLE}</style>
        <ha-card>
          <div class="bar">
            <div class="modes">${modes}</div>
            <button data-act="prev" title="Previous period with trips">&lsaquo;</button>
            <span class="label"></span>
            <button data-act="next" title="Next period with trips">&rsaquo;</button>
            <input type="date" data-act="date" title="Go to a date">
            <button data-act="newest" title="Newest trips">Newest</button>
          </div>
          <div class="bar">
            <input type="search" class="grow" data-act="filter" placeholder="Filter by place">
            <button data-act="csv" title="Download the trips shown as CSV">CSV</button>
          </div>
          <div class="totals"></div>
          <div class="body">
            <div class="list"></div>
            <div class="mapwrap">
              <button class="mapbtn" data-act="3d" title="Tilt the map and show buildings in 3D">3D</button>
              <div class="map"></div>
              <div class="note">The car reports its position only when parked: lines join where a trip started
                and ended (and stops seen on the way), not the road driven.</div>
            </div>
          </div>
        </ha-card>`;
      const root = this.shadowRoot;
      this._mapEl = root.querySelector(".map");
      this._listEl = root.querySelector(".list");
      root.addEventListener("click", (ev) => this._onClick(ev));
      root.querySelector('[data-act="date"]').addEventListener("change", (ev) => {
        const day = parseDayKey(ev.target.value);
        if (!day) return;
        this._anchor = day;
        if (this._mode === "all") this._mode = "day";
        this._go();
      });
      root.querySelector('[data-act="filter"]').addEventListener("input", (ev) => {
        this._filter = ev.target.value;
        this._fitPending = true;
        this._render();
      });
    }

    _go() {
      this._selected = null;
      this._limit = LIST_PAGE;
      this._render();
      this._loadTrips().catch((err) => {
        this._error = err?.message || String(err);
        this._render();
      });
    }

    _onClick(ev) {
      const path = ev.composedPath();
      if (path.some((el) => el.tagName === "A")) return;
      const target = path.find((el) => el.dataset && (el.dataset.mode || el.dataset.act || el.dataset.id || el.dataset.day));
      if (!target) return;
      const { mode, act, id, day } = target.dataset;
      if (mode) {
        this._mode = mode;
        this._go();
      } else if (act === "prev" || act === "next") {
        const next = adjacentWithTrips(this._mode, this._anchor, act === "prev" ? -1 : 1, this._ends, this._firstWeekday(), this._timeZone());
        if (next) {
          this._anchor = next;
          this._go();
        }
      } else if (act === "newest" && this._ends.length) {
        this._anchor = dayOf(this._ends[this._ends.length - 1], this._timeZone());
        if (this._mode === "all") this._mode = "day";
        this._go();
      } else if (act === "3d") {
        this._3d = !this._3d;
        target.classList.toggle("on", this._3d);
        this._applyStyle();
        this._map?.easeTo({ pitch: this._3d ? PITCH_3D : 0, bearing: this._3d ? -20 : 0, duration: 800 });
      } else if (act === "csv") {
        this._downloadCsv();
      } else if (act === "more") {
        this._limit += LIST_PAGE;
        this._renderList();
      } else if (day) {
        this._anchor = parseDayKey(day);
        this._mode = "day";
        this._go();
      } else if (id) {
        const trip = Number(id);
        this._select(this._selected === trip ? null : trip, "list");
      }
    }

    _select(id, from) {
      this._selected = id;
      this._fitPending = true;
      this._renderList();
      this._renderMap();
      if (id === null) return;
      if (from === "map") {
        this.shadowRoot.querySelector(`.trip[data-id="${id}"]`)?.scrollIntoView({ block: "nearest", behavior: "smooth" });
      } else if (!this.hasAttribute("wide")) {
        this._mapEl.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
    }

    _render() {
      if (!this.shadowRoot.firstChild) return;
      const root = this.shadowRoot;
      for (const button of root.querySelectorAll("[data-mode]")) button.classList.toggle("on", button.dataset.mode === this._mode);
      root.querySelector(".label").textContent = this._periodLabel();
      const all = this._mode === "all";
      const prev = root.querySelector('[data-act="prev"]');
      const next = root.querySelector('[data-act="next"]');
      prev.hidden = next.hidden = all;
      const weekday = this._firstWeekday();
      prev.disabled = !all && !adjacentWithTrips(this._mode, this._anchor, -1, this._ends, weekday, this._timeZone());
      next.disabled = !all && !adjacentWithTrips(this._mode, this._anchor, 1, this._ends, weekday, this._timeZone());
      root.querySelector('[data-act="date"]').value = dayKey(this._anchor);
      root.querySelector('[data-act="csv"]').disabled = !this._current() || !this._trips.length;
      const visible = this._visible();
      root.querySelector(".totals").textContent = visible.length ? this._summary(totals(visible), { coverage: true }) : "";
      this._renderList();
      this._renderMap();
    }

    _renderList() {
      if (this._error) {
        this._listEl.innerHTML = `<div class="error">${escapeHtml(this._error)}</div>`;
        return;
      }
      const visible = this._visible();
      if (!visible.length) {
        const loading = this._revision === null || !this._current();
        const text = loading ? "Loading…" : this._trips.length ? "No trip matches the filter." : "No trips in this period.";
        this._listEl.innerHTML = `<div class="empty">${text}</div>`;
        return;
      }
      let shown = 0;
      const html = [];
      const thisYear = dayOf(Date.now(), this._timeZone()).getFullYear();
      for (const day of groupByDay(visible, this._timeZone())) {
        if (shown >= this._limit) break;
        const date = parseDayKey(day.key);
        const sameYear = date.getFullYear() === thisYear;
        const title = this._date(date, { weekday: "short", day: "numeric", month: "short", year: sameYear ? undefined : "numeric" });
        html.push(`<div class="day"><div class="dayhead" data-day="${day.key}" title="Show this day">${escapeHtml(title)}<span>${escapeHtml(this._summary(day.totals))}</span></div>`);
        for (const trip of day.trips) {
          if (shown++ >= this._limit) break;
          html.push(this._tripHtml(trip));
        }
        html.push("</div>");
      }
      if (visible.length > this._limit) html.push(`<button class="more" data-act="more">Show more</button>`);
      if (showsAddress(visible, this._zones)) {
        html.push(`<div class="note">Addresses © <a href="https://www.openstreetmap.org/copyright" target="_blank"
          rel="noopener noreferrer">OpenStreetMap contributors</a></div>`);
      }
      this._listEl.innerHTML = html.join("");
    }

    _tripHtml(t) {
      const zones = this._zones;
      const when = t.start != null ? `${t.start_approx ? "~" : ""}${this._time(t.start)}–${this._time(t.end)}` : `–${this._time(t.end)}`;
      const route = `${escapeHtml(placeLabel(t.from, zones, t.from_addr))} → ${escapeHtml(placeLabel(t.to, zones, t.to_addr))}`;
      const stats = [this._dist(t.km)];
      if (t.min != null) stats.push(`${this._duration(t.min)} elapsed`);
      if (t.drive_s != null) stats.push(`~${this._duration(Math.floor(t.drive_s / 60))} driving`);
      if (t.gap_s) stats.push(`Telemetry gap ${this._duration(Math.round(t.gap_s / 60))}, driving time unknown`);
      if (t.stop_gap_s) stats.push(`Estimated stop after trip ${this._duration(Math.round(t.stop_gap_s / 60))} without telemetry`);
      const below = belowStep(t.kwh, this._step);
      if (below) {
        stats.push(`< ${this._num(stepBound(this._step), 1)} kWh`);
        // No upper bound without a positive battery price: the cost as measured, as for other trips.
        if (this._stepCost != null) stats.push(`< ${this._money(this._stepCost)}`);
        else if (t.cost != null) stats.push(`${t.backfill ? "~" : ""}${this._money(t.cost)}`);
      } else {
        if (t.kwh != null) {
          stats.push(`${this._num(t.kwh, 1)} kWh`);
          if (t.km >= 5) stats.push(this._per100(t.kwh, t.km));
        }
        if (t.cost != null) stats.push(`${t.backfill ? "~" : ""}${this._money(t.cost)}`);
      }
      if (t.temp != null) stats.push(`${this._num(t.temp, 0)} °C`);
      const selected = t.id === this._selected;
      return `<div class="trip${selected ? " sel" : ""}" data-id="${t.id}">
        <div class="row1"><span class="time">${when}</span><span class="route">${route}</span></div>
        <div class="stats">${escapeHtml(stats.join(" · "))}</div>
        ${selected ? this._detailsHtml(t) : ""}
      </div>`;
    }

    _detailsHtml(t) {
      const zones = this._zones;
      const link = (href, text) => `<a href="${href}" target="_blank" rel="noopener noreferrer">${text}</a>`;
      const end = (label, color, ts, pos, addr, soc, odo) => {
        const bits = [`<span class="dot" style="background:${color}"></span>${label}${ts != null ? ` ${this._time(ts)}` : ""}`];
        bits.push(escapeHtml(placeLabel(pos, zones, addr)));
        if (soc != null) bits.push(`battery ${this._num(soc, 0)} %`);
        if (odo != null) bits.push(`odometer ${this._dist(odo)}`);
        if (pos) bits.push(`${link(osmPoint(pos), "OpenStreetMap")} ${link(googlePoint(pos), "Google Maps")}`);
        return `<div>${bits.join(" · ")}</div>`;
      };
      const lines = [end("Start", START_COLOR, t.start, t.from, t.from_addr, t.soc_start, t.odo_start)];
      if (t.via?.length) {
        const stops = t.via.map((p, i) => escapeHtml(placeLabel(p, zones, t.via_addr?.[i])));
        lines.push(`<div>Stops seen on the way: ${stops.join("; ")}</div>`);
      }
      lines.push(end("End", END_COLOR, t.end, t.to, t.to_addr, t.soc_end, t.odo_end));
      const more = [];
      if (t.speed != null) more.push(`average ${this._num(this._unit() === "mi" ? t.speed / KM_PER_MI : t.speed, 0)} ${this._unit()}/h`);
      if (t.pred != null) {
        const measured = belowStep(t.kwh, this._step) ? `< ${this._num(stepBound(this._step), 1)}` : t.kwh != null ? this._num(t.kwh, 1) : null;
        more.push(`range model ${this._num(t.pred, 1)} kWh${measured != null ? `, measured ${measured} kWh` : ""}`);
      }
      if (more.length) lines.push(`<div>${escapeHtml(more.join(" · "))}</div>`);
      if (t.from && t.to) {
        lines.push(`<div>Route between start and end: ${link(osmRoute(t.from, t.to), "OpenStreetMap")} ${link(googleRoute(t.from, t.to), "Google Maps")}
          <span class="note">(computed by the map service: the car does not report the road taken)</span></div>`);
      }
      if (t.backfill) lines.push(`<div class="note">Rebuilt from Home Assistant's history: the cost is approximate.</div>`);
      if (t.start_approx) lines.push(`<div class="note">Recorded before positions were kept: the start time is approximate.</div>`);
      return `<div class="details">${lines.join("")}</div>`;
    }

    _styleUrl() {
      if (this._3d && !this._config.map_style) return styleUrl(STYLE_3D);
      return styleUrl(this._config.map_style, Boolean(this._hass?.themes?.darkMode));
    }

    // A new style when the theme or 3D changes; the trips are drawn again once it has loaded.
    _applyStyle() {
      const url = this._styleUrl();
      if (!this._map || url === this._style) return;
      this._style = url;
      this._map.setStyle(url);
    }

    _accent() {
      const value = getComputedStyle(this).getPropertyValue("--primary-color").trim();
      return COLOR.test(value) ? value : "#03a9f4";
    }

    _addLayers() {
      const map = this._map;
      if (map.getSource("trips")) return;
      const sel = ["get", "sel"];
      map.addSource("trips", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
      map.addLayer({
        id: "trip-lines",
        type: "line",
        source: "trips",
        filter: ["==", ["geometry-type"], "LineString"],
        layout: { "line-cap": "round", "line-join": "round", "line-sort-key": ["case", sel, 1, 0] },
        paint: {
          "line-color": ["case", sel, this._accent(), "#607d8b"],
          "line-width": ["case", sel, 5, 3],
          "line-opacity": ["case", sel, 0.95, 0.55],
          "line-dasharray": [2, 2],
        },
      });
      map.addLayer({
        id: "trip-points",
        type: "circle",
        source: "trips",
        filter: ["==", ["geometry-type"], "Point"],
        layout: { "circle-sort-key": ["case", sel, 1, 0] },
        paint: {
          "circle-radius": ["case", sel, ["match", ["get", "kind"], "via", 5, 8], ["match", ["get", "kind"], "via", 3, 5]],
          "circle-color": ["match", ["get", "kind"], "start", START_COLOR, "end", END_COLOR, "#9e9e9e"],
          "circle-opacity": ["case", sel, 1, 0.8],
          "circle-stroke-color": "#ffffff",
          "circle-stroke-width": 2,
        },
      });
    }

    _createMap(maplibregl) {
      this._style = this._styleUrl();
      const map = new maplibregl.Map({
        container: this._mapEl,
        style: this._style,
        center: [0, 20],
        zoom: 1,
        pitch: this._3d ? PITCH_3D : 0,
        bearing: this._3d ? -20 : 0,
        attributionControl: { compact: true },
      });
      this._map = map;
      map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), "top-right");
      map.on("style.load", () => {
        this._addLayers();
        this._fitPending = true;
        this._drawTrips();
      });
      const layers = ["trip-points", "trip-lines"];
      const popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 10 });
      map.on("click", (e) => {
        const [feature] = map.getSource("trips") ? map.queryRenderedFeatures(e.point, { layers }) : [];
        if (feature) this._select(feature.properties.id, "map");
      });
      map.on("mousemove", (e) => {
        const [feature] = map.getSource("trips") ? map.queryRenderedFeatures(e.point, { layers }) : [];
        map.getCanvas().style.cursor = feature ? "pointer" : "";
        if (feature) popup.setLngLat(e.lngLat).setText(feature.properties.label).addTo(map);
        else popup.remove();
      });
      map.on("mouseout", () => popup.remove());
      requestAnimationFrame(() => {
        if (this._map === map) map.resize();
      });
    }

    async _renderMap() {
      let maplibregl;
      try {
        maplibregl = await loadMaplibre();
        // Removed from the page while the library loaded: no map now, connectedCallback makes it on return.
        if (!this.isConnected) return;
        if (!this._map) this._createMap(maplibregl);
      } catch (err) {
        this._mapEl.innerHTML = `<div class="error">${escapeHtml(err?.message || String(err))}</div>`;
        return;
      }
      this._drawTrips();
    }

    _drawTrips() {
      const map = this._map;
      const source = map?.getSource("trips");
      if (!source) return; // the style is still loading; it draws when it has
      const zones = this._zones;
      const visible = this._visible();
      const label = (t) =>
        `${t.start != null ? this._time(t.start) + " " : ""}${placeLabel(t.from, zones, t.from_addr)} → ${placeLabel(t.to, zones, t.to_addr)}, ${this._dist(t.km)}`;
      const data = tripsGeoJson(visible, this._selected, label);
      source.setData(data);
      if (!this._fitPending) return;
      this._fitPending = false;
      const chosen = data.features.filter((f) => f.properties.sel);
      const fit = chosen.length ? chosen : data.features;
      if (!fit.length) return;
      const bounds = new window.maplibregl.LngLatBounds();
      for (const f of fit) {
        const coords = f.geometry.type === "Point" ? [f.geometry.coordinates] : f.geometry.coordinates;
        for (const c of coords) bounds.extend(c);
      }
      map.fitBounds(bounds, { padding: 40, maxZoom: chosen.length ? 16 : 15, duration: 400 });
    }

    _downloadCsv() {
      if (!this._current()) return; // the trips of the period shown have not arrived yet
      const csv = toCsv(this._visible(), this._zones, this._unit(), this._timeZone());
      const url = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
      const a = document.createElement("a");
      a.href = url;
      a.download = this._tripsFile;
      this.shadowRoot.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
  }

  customElements.define(CARD_TYPE, FordEvTripLogCard);
  window.customCards = window.customCards || [];
  if (!window.customCards.some((c) => c.type === CARD_TYPE)) {
    window.customCards.push({
      type: CARD_TYPE,
      name: "Ford EV trip log",
      description: "Trips by day, week, month or year, with where each started and ended on a map",
      documentationURL: DOCS,
    });
  }
}
