"""A self-contained HTML overview of the index (no network access needed to view it)."""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from . import airports
from .config import CABINS, Config
from .db import DB, parse_iso, utcnow
from .planner import selected_groups
from .queries import find, scope
from .routes import daterange

STATUS_CODES = {"confirmed": 0, "likely": 1}


def _hm(value: str | None) -> str:
    if not value or "T" not in value:
        return ""
    return value[:16]


def collect(cfg: Config, db: DB, *, groups: list[str] | None = None, cabin: str | None = None,
            origins: list[str] | None = None, destinations: list[str] | None = None,
            today: date | None = None) -> dict:
    today = today or date.today()
    now = utcnow()
    origins, destinations, hubs = scope(cfg, origins=origins, destinations=destinations, groups=groups)
    sel = selected_groups(cfg, groups)
    cabins = [cabin] if cabin else sorted({c for g in sel for c in g.cabins} or {"business"}, key=CABINS.index)
    days = cfg.index.booking_window_days + 1
    end = today + timedelta(days=days - 1)

    codes = sorted(set(origins) | set(destinations), key=lambda c: (c not in origins, c))
    index = {c: i for i, c in enumerate(codes)}
    flights: dict[str, int] = {}
    records: list[list] = []
    for ci, c in enumerate(cabins):
        for r in find(cfg, db, origins=origins, destinations=destinations, cabin=c, start=today.isoformat(),
                      end=end.isoformat(), include_likely=True, hubs=hubs):
            if r.origin not in index or r.destination not in index or r.status not in STATUS_CODES:
                continue
            day = (date.fromisoformat(r.date) - today).days
            if not 0 <= day < days:
                continue
            fi = flights.setdefault(r.flights, len(flights))
            checked = parse_iso(r.checked_at)
            records.append([
                index[r.origin], index[r.destination], day, ci, STATUS_CODES[r.status], r.avios or 0,
                -1 if r.seats is None else r.seats, fi, int(r.avios_is_sum), _hm(r.departure), _hm(r.arrival),
                r.via or "", round((now - checked).total_seconds() / 3600, 1) if checked else -1,
                r.options,
            ])

    snaps = db.snapshot_times()
    searched: dict[str, str] = {}
    all_days = list(daterange(today, end))
    for ci, c in enumerate(cabins):
        for o in origins:
            for d in destinations:
                if o == d:
                    continue
                bits = bytearray((days + 7) // 8)
                hit = False
                for i, day in enumerate(all_days):
                    ds, nxt = day.isoformat(), (day + timedelta(days=1)).isoformat()
                    # Searched end to end, or both legs (the second leg often leaves the next day).
                    if (o, d, ds, c) in snaps or any(
                            (o, h, ds, c) in snaps and ((h, d, ds, c) in snaps or (h, d, nxt, c) in snaps)
                            for h in hubs if h not in (o, d)):
                        bits[i // 8] |= 1 << (i % 8)
                        hit = True
                if hit:
                    searched[f"{index[o]},{index[d]},{ci}"] = base64.b64encode(bytes(bits)).decode("ascii")

    events = []
    for ev in db.events_since(now - timedelta(days=7), ("opened", "connection")):
        if ev["origin"] in index and ev["destination"] in index and ev["cabin"] in cabins:
            if ev["origin"] in hubs or ev["destination"] in hubs:
                continue
            events.append([ev["at"], ev["kind"], ev["origin"], ev["destination"], ev["date"], ev["cabin"],
                           ev["avios"] or 0, -1 if ev["seats"] is None else ev["seats"], ev["flights"] or ""])

    last = db.last_search()
    order = list(airports.builtin_regions())  # geographic order: North America .. Oceania
    regions = sorted({airports.region_of(c) or "OTHER" for c in codes},
                     key=lambda r: (order.index(r) if r in order else len(order), r))
    group_names = ", ".join(g.name for g in sel) or "custom"
    return {
        "generated": datetime.now().astimezone().isoformat(timespec="minutes"),
        "start": today.isoformat(),
        "days": days,
        "cabins": cabins,
        "hubs": sorted(hubs),
        "groups": group_names,
        "airports": [[c, airports.city(c), airports.region_of(c) or "OTHER"] for c in codes],
        "regions": regions,
        "origins": [index[o] for o in origins],
        "destinations": [index[d] for d in destinations],
        "flights": list(flights),
        "records": records,
        "searched": searched,
        "events": events[-200:],
        "last_search_hours": round((now - parse_iso(last["started_at"])).total_seconds() / 3600, 1) if last else -1,
        "searches_24h": db.count_searches_since(now - timedelta(days=1)),
    }


def render_html(data: dict) -> str:
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    return HTML.replace("__DATA__", payload)


def write_report(cfg: Config, db: DB, out: Path, **kwargs) -> Path:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(collect(cfg, db, **kwargs)), encoding="utf-8")
    return out


HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Saver award availability - qrsearch</title>
<style>
:root {
  color-scheme: light;
  --page: #f9f9f9; --surface-1: #ffffff;
  --text-primary: #191919; --text-secondary: #666666;
  --grid: #e7e7e7; --axis: #c2c2c2; --border: rgba(11,11,11,0.10);
  --wash: rgba(11,11,11,0.05);
  --accent: #257de0;
  /* sequential blue, light -> dark = fewer -> more; "zero" is the neutral gray */
  --zero: #efefef; --seq-1: #9dc8f7; --seq-2: #519ced; --seq-3: #2370cd; --seq-4: #0f4a96;
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) {
    color-scheme: dark;
    --page: #0b0b0b; --surface-1: #191919;
    --text-primary: #efefef; --text-secondary: #9c9c9c;
    --grid: #303030; --axis: #474747; --border: rgba(255,255,255,0.10);
    --wash: rgba(255,255,255,0.06);
    --accent: #338ced;
    --zero: #383838; --seq-1: #0f4a96; --seq-2: #2370cd; --seq-3: #519ced; --seq-4: #b6d5f8;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --page: #0b0b0b; --surface-1: #191919;
  --text-primary: #efefef; --text-secondary: #9c9c9c;
  --grid: #303030; --axis: #474747; --border: rgba(255,255,255,0.10);
  --wash: rgba(255,255,255,0.06);
  --accent: #338ced;
  --zero: #383838; --seq-1: #0f4a96; --seq-2: #2370cd; --seq-3: #519ced; --seq-4: #b6d5f8;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--text-primary);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1680px; margin: 0 auto; padding: 24px 24px 48px; }
header { display: flex; flex-wrap: wrap; gap: 8px 24px; align-items: baseline; justify-content: space-between; }
h1 { font-size: 22px; font-weight: 600; margin: 0; }
h2 { font-size: 16px; font-weight: 600; margin: 0; }
.sub, .note { color: var(--text-secondary); margin: 4px 0 0; }
.note { font-size: 13px; }
.theme { color: var(--text-secondary); font-size: 13px; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin: 20px 0; }
.tile { background: var(--surface-1); border: 1px solid var(--border); border-radius: 8px; padding: 12px 16px; }
.tile .label { color: var(--text-secondary); font-size: 13px; }
.tile .value { font-size: 24px; font-weight: 600; margin-top: 2px; }
.filters { display: flex; flex-wrap: wrap; gap: 12px 20px; align-items: flex-end; margin: 0 0 16px; }
.filters label, .filters .group-label { display: block; color: var(--text-secondary); font-size: 12px; margin-bottom: 4px; }
select, button { font: inherit; color: var(--text-primary); background: var(--surface-1);
  border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px; }
button { cursor: pointer; }
button:hover, select:hover { background: var(--wash); }
.chips { display: flex; flex-wrap: wrap; gap: 4px; max-width: 760px; }
.chip { padding: 3px 8px; font-size: 12px; font-variant-numeric: tabular-nums; }
.chip[aria-pressed="true"] { border-color: var(--accent); box-shadow: inset 0 0 0 1px var(--accent); }
.chip[aria-pressed="false"] { color: var(--text-secondary); }
.card { background: var(--surface-1); border: 1px solid var(--border); border-radius: 10px; padding: 16px 16px 12px;
  margin: 0 0 16px; }
figure.card { margin: 0 0 16px; }
.legend { display: flex; flex-wrap: wrap; gap: 6px 16px; align-items: center; margin: 10px 0 12px;
  color: var(--text-secondary); font-size: 12px; }
.legend .key { display: inline-flex; align-items: center; gap: 6px; }
.legend .sw { width: 12px; height: 12px; border-radius: 2px; display: inline-block; }
.legend .sw.blank { border: 1px solid var(--axis); }
.heat { display: flex; align-items: flex-start; }
.labels { position: relative; flex: 0 0 auto; width: 168px; }
.labels div { position: absolute; left: 0; right: 8px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  font-size: 12px; line-height: 14px; }
.labels .region { color: var(--text-secondary); font-weight: 600; font-size: 11px; text-transform: uppercase;
  letter-spacing: .04em; }
.labels .code { font-variant-numeric: tabular-nums; }
.labels .city { color: var(--text-secondary); }
.scroll { position: relative; overflow-x: auto; flex: 1 1 auto; padding-bottom: 4px; }
.months { position: relative; height: 20px; }
.months span { position: absolute; top: 0; font-size: 11px; color: var(--text-secondary); white-space: nowrap; }
canvas { display: block; outline: none; }
canvas:focus-visible { box-shadow: 0 0 0 2px var(--accent); border-radius: 2px; }
.hl { position: absolute; pointer-events: none; border: 1.5px solid var(--text-primary); border-radius: 2px;
  display: none; }
.tip { position: fixed; z-index: 10; pointer-events: none; background: var(--surface-1); color: var(--text-primary);
  border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 4px 16px rgba(0,0,0,.12); padding: 8px 10px;
  font-size: 12px; max-width: 340px; }
.tip .t { color: var(--text-secondary); margin-bottom: 4px; }
.tip .v strong, .opt strong { font-size: 13px; }
.tip .row { display: flex; gap: 8px; align-items: baseline; font-variant-numeric: tabular-nums; }
.tip .row span, .muted { color: var(--text-secondary); }
.tip .more { color: var(--text-secondary); margin-top: 4px; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { text-align: left; padding: 5px 10px 5px 0; border-bottom: 1px solid var(--grid); white-space: nowrap; }
th { color: var(--text-secondary); font-weight: 600; font-size: 12px; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
.tablewrap { overflow-x: auto; }
.bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; margin-bottom: 8px; }
.empty { color: var(--text-secondary); padding: 8px 0; }
footer { color: var(--text-secondary); font-size: 12px; margin-top: 24px; }
</style>
</head>
<body>
<main>
  <header>
    <div>
      <h1 id="title">Saver award availability</h1>
      <p class="sub" id="subtitle"></p>
    </div>
    <label class="theme">Theme
      <select id="theme"><option value="">Auto</option><option value="light">Light</option><option value="dark">Dark</option></select>
    </label>
  </header>

  <section class="tiles" id="tiles" aria-label="Summary"></section>

  <section class="filters" aria-label="Filters">
    <div><label for="f-range">Dates</label>
      <select id="f-range">
        <option value="30">Next 30 days</option><option value="90">Next 90 days</option>
        <option value="180">Next 6 months</option><option value="0" selected>All dates</option>
      </select></div>
    <div><label for="f-cabin">Cabin</label><select id="f-cabin"></select></div>
    <div><label for="f-status">Show</label>
      <select id="f-status">
        <option value="likely">Confirmed + likely</option><option value="confirmed">Confirmed only</option>
      </select></div>
    <div><label for="f-rows">Rows</label>
      <select id="f-rows"><option value="destination">Destinations</option><option value="origin">Origins</option></select></div>
    <div><label for="f-sort">Order</label>
      <select id="f-sort"><option value="region">By region</option><option value="count">Most saver days</option></select></div>
    <div><span class="group-label" id="chips-label">Origins</span><div class="chips" id="chips" role="group" aria-labelledby="chips-label"></div></div>
  </section>

  <figure class="card" id="chart">
    <figcaption>
      <h2 id="chart-title"></h2>
      <p class="note" id="chart-note"></p>
    </figcaption>
    <div class="legend" id="legend"></div>
    <div class="heat">
      <div class="labels" id="labels"></div>
      <div class="scroll" id="scroll">
        <div class="months" id="months"></div>
        <canvas id="grid" tabindex="0" role="img"></canvas>
        <div class="hl" id="hl"></div>
      </div>
    </div>
  </figure>
  <div class="tip" id="tip" hidden></div>

  <section class="card" id="detail" hidden aria-live="polite">
    <div class="bar"><h2 id="detail-title"></h2><button id="detail-close" type="button">Close</button></div>
    <div class="tablewrap"><table id="detail-table"></table></div>
  </section>

  <section class="card" aria-labelledby="table-title">
    <div class="bar"><h2 id="table-title">Table view</h2><button id="csv" type="button">Download CSV</button></div>
    <p class="note" id="table-note"></p>
    <div class="tablewrap"><table id="table"></table></div>
    <p><button id="more" type="button" hidden>Show more</button></p>
  </section>

  <section class="card" aria-labelledby="events-title">
    <h2 id="events-title">Opened in the last 7 days</h2>
    <p class="note">Saver space that appeared after an earlier search showed none ("connection": a newly opened leg that completes a connection).</p>
    <div class="tablewrap"><table id="events"></table></div>
  </section>

  <footer id="footer"></footer>
</main>
<script id="qr-data" type="application/json">__DATA__</script>
<script>
"use strict";
(function () {
  const D = JSON.parse(document.getElementById("qr-data").textContent);
  const $ = (id) => document.getElementById(id);
  const A = D.airports;  // [code, city, region]
  const DAY_MS = 86400000;
  // Dates are calendar days: keep all date arithmetic in UTC so DST changes never shift a day.
  const start = Date.parse(D.start + "T00:00:00Z");
  const dayDate = (i) => new Date(start + i * DAY_MS);
  const DAY_FMT = {weekday: "short", day: "2-digit", month: "short", year: "numeric", timeZone: "UTC"};
  const fmtDay = (i) => dayDate(i).toLocaleDateString("en-GB", DAY_FMT);
  const fmtNum = (n) => n.toLocaleString("en-US");
  const fmtAge = (h) => h < 0 ? "-" : h < 1 ? Math.round(h * 60) + "m ago" : h < 48 ? Math.round(h) + "h ago" : Math.round(h / 24) + "d ago";
  const regionName = (r) => r.replace(/_/g, " ").toLowerCase().replace(/^\w/, (c) => c.toUpperCase());
  const STATUS = ["confirmed", "likely"];
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

  // ---------------------------------------------------------------- state
  const state = {
    range: 0, cabin: 0, status: "likely", rows: "destination", sort: "region",
    origins: new Set(D.origins), destinations: new Set(D.destinations),
  };
  const decoded = new Map();
  function searchedBits(o, d, c) {
    const key = o + "," + d + "," + c;
    if (!decoded.has(key)) {
      const b64 = D.searched[key];
      decoded.set(key, b64 ? Uint8Array.from(atob(b64), (ch) => ch.charCodeAt(0)) : null);
    }
    return decoded.get(key);
  }

  // ---------------------------------------------------------------- filters
  const cabinSel = $("f-cabin");
  D.cabins.forEach((c, i) => cabinSel.append(new Option(c[0].toUpperCase() + c.slice(1), String(i))));
  const themeSel = $("theme");
  themeSel.addEventListener("change", () => {
    if (themeSel.value) document.documentElement.dataset.theme = themeSel.value;
    else delete document.documentElement.dataset.theme;
    draw();
  });
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", draw);
  for (const [id, key, num] of [["f-range", "range", true], ["f-cabin", "cabin", true], ["f-status", "status", false],
                                 ["f-rows", "rows", false], ["f-sort", "sort", false]]) {
    $(id).addEventListener("change", (e) => { state[key] = num ? Number(e.target.value) : e.target.value; update(); });
  }

  function renderChips() {
    const box = $("chips");
    box.replaceChildren();
    // The chips filter the axis that is not shown as rows.
    const byDest = state.rows === "destination";
    $("chips-label").textContent = byDest ? "Origins" : "Destinations";
    const list = byDest ? D.origins : D.destinations;
    const set = byDest ? state.origins : state.destinations;
    const all = el("button", "chip", "All");
    all.type = "button";
    all.setAttribute("aria-pressed", String(set.size === list.length));
    all.addEventListener("click", () => {
      if (set.size === list.length) set.clear(); else list.forEach((i) => set.add(i));
      update();
    });
    box.append(all);
    for (const i of list) {
      const b = el("button", "chip", A[i][0]);
      b.type = "button";
      b.title = A[i][1];
      b.setAttribute("aria-pressed", String(set.has(i)));
      b.addEventListener("click", () => { set.has(i) ? set.delete(i) : set.add(i); update(); });
      box.append(b);
    }
  }

  // ---------------------------------------------------------------- model
  let M = null;
  function compute() {
    const days = state.range ? Math.min(state.range, D.days) : D.days;
    const byDest = state.rows === "destination";
    const rowItems = (byDest ? D.destinations : D.origins).slice();
    const other = byDest ? state.origins : state.destinations;
    const rowSet = byDest ? state.destinations : state.origins;
    const counts = new Map(), searched = new Map(), cells = new Map();
    for (const r of rowItems) { counts.set(r, new Uint16Array(days)); searched.set(r, new Uint8Array(days)); }
    const recs = [];
    for (let k = 0; k < D.records.length; k++) {
      const r = D.records[k];
      if (r[3] !== state.cabin || r[2] >= days) continue;
      if (state.status === "confirmed" && r[4] !== 0) continue;
      const row = byDest ? r[1] : r[0], col = byDest ? r[0] : r[1];
      if (!other.has(col) || !rowSet.has(row) || !counts.has(row)) continue;
      recs.push(k);
      counts.get(row)[r[2]]++;
      const key = row * 1000 + r[2];
      if (!cells.has(key)) cells.set(key, []);
      cells.get(key).push(k);
    }
    for (const row of rowItems) {
      const s = searched.get(row);
      for (const col of other) {
        const bits = byDest ? searchedBits(col, row, state.cabin) : searchedBits(row, col, state.cabin);
        if (!bits) continue;
        for (let i = 0; i < days; i++) if (bits[i >> 3] & (1 << (i & 7))) s[i] = 1;
      }
    }
    const totals = new Map(rowItems.map((r) => [r, counts.get(r).reduce((a, b) => a + (b > 0 ? 1 : 0), 0)]));
    let ordered = rowItems.filter((r) => rowSet.has(r));
    if (state.sort === "count") ordered.sort((a, b) => totals.get(b) - totals.get(a) || A[a][0].localeCompare(A[b][0]));
    else ordered.sort((a, b) => D.regions.indexOf(A[a][2]) - D.regions.indexOf(A[b][2]) || A[a][0].localeCompare(A[b][0]));
    // layout
    const ROW = 16, HEAD = 24;
    const rows = [];
    let y = 0, lastRegion = null;
    for (const r of ordered) {
      if (state.sort === "region" && A[r][2] !== lastRegion) {
        lastRegion = A[r][2];
        rows.push({type: "head", text: regionName(lastRegion), y: y, h: HEAD});
        y += HEAD;
      }
      rows.push({type: "row", item: r, y: y, h: ROW});
      y += ROW;
    }
    M = {days, byDest, counts, searched, cells, recs, rows, height: y, n: other.size, totals};
  }

  // class 1..4 by share of the selected items on the other axis
  const classOf = (c, n) => Math.max(1, Math.min(4, Math.ceil(4 * c / Math.max(n, 1))));

  // ---------------------------------------------------------------- drawing
  let geom = null;
  function layoutX() {
    const scroll = $("scroll");
    const avail = Math.max(scroll.clientWidth - 2, 300);
    const months = [];
    for (let i = 0; i < M.days; i++) if (i === 0 || dayDate(i).getUTCDate() === 1) months.push(i);
    const MONTH_GAP = 4;
    let dayW = Math.floor((avail - MONTH_GAP * (months.length - 1)) / M.days);
    dayW = Math.max(3, Math.min(dayW, 28));  // a whole year fits ~1150px; narrower windows scroll
    const gap = dayW >= 8 ? 2 : 1;
    const xs = new Float64Array(M.days);
    let m = -1;
    for (let i = 0; i < M.days; i++) {
      if (months.includes(i)) m++;
      xs[i] = i * dayW + m * MONTH_GAP;
    }
    const width = xs[M.days - 1] + dayW;
    return {dayW, gap, xs, width, months};
  }

  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

  function draw() {
    if (!M) return;
    geom = layoutX();
    const canvas = $("grid");
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.ceil(geom.width * dpr);
    canvas.height = Math.ceil(Math.max(M.height, 1) * dpr);
    canvas.style.width = geom.width + "px";
    canvas.style.height = M.height + "px";
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, geom.width, M.height);
    const zero = css("--zero"), seq = [null, css("--seq-1"), css("--seq-2"), css("--seq-3"), css("--seq-4")];
    const cw = geom.dayW - geom.gap;
    for (const row of M.rows) {
      if (row.type !== "row") continue;
      const counts = M.counts.get(row.item), seen = M.searched.get(row.item);
      for (let i = 0; i < M.days; i++) {
        const c = counts[i];
        if (!c && !seen[i]) continue;
        ctx.fillStyle = c ? seq[classOf(c, M.n)] : zero;
        ctx.fillRect(geom.xs[i], row.y + 1, cw, row.h - 2);
      }
    }
    // month axis
    const months = $("months");
    months.replaceChildren();
    months.style.width = geom.width + "px";
    let prevYear = null;
    for (const i of geom.months) {
      const d = dayDate(i);
      const year = d.getUTCFullYear();
      const label = d.toLocaleDateString("en-GB", {month: "short", timeZone: "UTC"}) + (year !== prevYear ? " " + year : "");
      prevYear = year;
      const span = el("span", null, label);
      span.style.left = geom.xs[i] + "px";
      months.append(span);
    }
    // row labels
    const labels = $("labels");
    labels.replaceChildren();
    labels.style.height = (M.height + 20) + "px";
    for (const row of M.rows) {
      const div = el("div", row.type === "head" ? "region" : null);
      div.style.top = (20 + row.y + (row.type === "head" ? 8 : 1)) + "px";
      if (row.type === "head") div.textContent = row.text;
      else {
        div.append(el("span", "code", A[row.item][0]), document.createTextNode(" "), el("span", "city", A[row.item][1]));
      }
      labels.append(div);
    }
    canvas.setAttribute("aria-label", $("chart-title").textContent + ". The table below lists the same data.");
    moveHighlight(cursor);
  }

  // ---------------------------------------------------------------- legend, titles, tiles
  function renderLegend() {
    const lg = $("legend");
    lg.replaceChildren();
    const noun = M.byDest ? "origin" : "destination";
    const key = (swatchColor, text, blank) => {
      const k = el("span", "key");
      const sw = el("span", "sw" + (blank ? " blank" : ""));
      if (!blank) sw.style.background = swatchColor;
      k.append(sw, document.createTextNode(text));
      lg.append(k);
    };
    key(null, "Not searched yet", true);
    key("var(--zero)", "Searched, no saver");
    // count ranges per class for the current number of selected items
    const ranges = new Map();
    for (let c = 1; c <= M.n; c++) {
      const k = classOf(c, M.n);
      if (!ranges.has(k)) ranges.set(k, [c, c]); else ranges.get(k)[1] = c;
    }
    for (const [k, [lo, hi]] of ranges) {
      const text = (lo === hi ? lo : lo + "-" + hi) + " " + noun + (hi === 1 ? "" : "s") + " with saver";
      key("var(--seq-" + k + ")", text);
    }
  }

  function renderText() {
    const cabin = D.cabins[state.cabin];
    const other = M.byDest ? "origins" : "destinations";
    $("chart-title").textContent = "Saver " + cabin + " space: " + other + " with availability, by " +
      (M.byDest ? "destination" : "origin") + " and departure date";
    $("chart-note").textContent = (state.status === "likely"
      ? "Counts include likely connections (both legs via " + D.hubs.join("/") + " show saver space, not yet confirmed end to end). "
      : "Counts include only itineraries an end-to-end search offered as a saver award. ") +
      "Out of " + M.n + " selected " + other + ". Hover or use the arrow keys for details; click or Enter to list the options.";
    $("subtitle").textContent = "Groups: " + D.groups + " · generated " + D.generated.replace("T", " ") +
      " · last search " + fmtAge(D.last_search_hours) + " · " + fmtNum(D.searches_24h) + " searches in the last 24 h";
    const tiles = $("tiles");
    tiles.replaceChildren();
    let pairDays = 0, searchedDays = 0;
    const rowSet = M.byDest ? state.destinations : state.origins;
    const other2 = M.byDest ? state.origins : state.destinations;
    for (const row of rowSet) for (const col of other2) {
      const o = M.byDest ? col : row, d = M.byDest ? row : col;
      if (o === d) continue;
      pairDays += M.days;
      const bits = searchedBits(o, d, state.cabin);
      if (bits) for (let i = 0; i < M.days; i++) if (bits[i >> 3] & (1 << (i & 7))) searchedDays++;
    }
    const dests = new Set(M.recs.map((k) => D.records[k][1]));
    const confirmed = M.recs.filter((k) => D.records[k][4] === 0).length;
    const tile = (label, value) => { const t = el("div", "tile"); t.append(el("div", "label", label), el("div", "value", value)); tiles.append(t); };
    tile("Route-days with saver space", fmtNum(M.recs.length));
    tile("Confirmed end to end", fmtNum(confirmed));
    tile("Destinations with saver space", fmtNum(dests.size) + " of " + fmtNum(state.destinations.size));
    tile("Route-days searched", pairDays ? Math.round(100 * searchedDays / pairDays) + "%" : "-");
  }

  // ---------------------------------------------------------------- hover, focus, detail
  let cursor = null;  // {r: index into M.rows, i: day}
  function hit(x, y) {
    if (!geom) return null;
    let r = -1;
    for (let k = 0; k < M.rows.length; k++) {
      const row = M.rows[k];
      if (row.type === "row" && y >= row.y && y < row.y + row.h) { r = k; break; }
    }
    if (r < 0) return null;
    let lo = 0, hi = M.days - 1;
    while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (geom.xs[mid] <= x) lo = mid; else hi = mid - 1; }
    if (x > geom.xs[lo] + geom.dayW + 2) return null;
    return {r, i: lo};
  }

  function cellOptions(c) {
    const row = M.rows[c.r].item;
    return (M.cells.get(row * 1000 + c.i) || []).map((k) => D.records[k]).sort((a, b) => a[4] - b[4] || a[5] - b[5]);
  }

  function moveHighlight(c) {
    const hl = $("hl");
    if (!c || !M.rows[c.r] || c.i >= M.days) { hl.style.display = "none"; return; }
    const row = M.rows[c.r];
    hl.style.display = "block";
    hl.style.left = (geom.xs[c.i] - 1.5) + "px";
    hl.style.top = (20 + row.y - 0.5) + "px";
    hl.style.width = (geom.dayW - geom.gap + 3) + "px";
    hl.style.height = (row.h + 1) + "px";
  }

  function showTip(c, px, py) {
    const tip = $("tip");
    if (!c) { tip.hidden = true; return; }
    const item = M.rows[c.r].item;
    const opts = cellOptions(c);
    const seen = M.searched.get(item)[c.i];
    tip.replaceChildren();
    tip.append(el("div", "t", A[item][0] + " " + A[item][1] + " · " + fmtDay(c.i)));
    const v = el("div", "v");
    if (opts.length) {
      v.append(el("strong", null, opts.length + " of " + M.n), document.createTextNode(" "),
               el("span", "muted", (M.byDest ? "origins" : "destinations") + " with saver space"));
    } else {
      v.append(el("span", "muted", seen ? "Searched: no saver space" : "Not searched yet"));
    }
    tip.append(v);
    for (const r of opts.slice(0, 8)) {
      const line = el("div", "row");
      line.append(el("strong", null, (r[8] ? "~" : "") + fmtNum(r[5])),
                  el("span", null, A[M.byDest ? r[0] : r[1]][0] + " · " + STATUS[r[4]] + (r[6] > 0 ? " · " + r[6] + " seats" : "")));
      tip.append(line);
    }
    if (opts.length > 8) tip.append(el("div", "more", "+" + (opts.length - 8) + " more: click to list them"));
    tip.hidden = false;
    const w = tip.offsetWidth, h = tip.offsetHeight;
    let x = px + 14, y = py + 14;
    if (x + w > innerWidth - 8) x = px - w - 14;
    if (y + h > innerHeight - 8) y = py - h - 14;
    tip.style.left = Math.max(8, x) + "px";
    tip.style.top = Math.max(8, y) + "px";
  }

  const canvas = $("grid");
  canvas.addEventListener("pointermove", (e) => {
    const rect = canvas.getBoundingClientRect();
    const c = hit(e.clientX - rect.left, e.clientY - rect.top);
    cursor = c;
    moveHighlight(c);
    showTip(c, e.clientX, e.clientY);
  });
  canvas.addEventListener("pointerleave", () => { $("tip").hidden = true; moveHighlight(null); });
  canvas.addEventListener("click", () => { if (cursor) openDetail(cursor); });
  canvas.addEventListener("keydown", (e) => {
    const rowsIdx = M.rows.map((r, k) => r.type === "row" ? k : -1).filter((k) => k >= 0);
    if (!rowsIdx.length) return;
    if (!cursor) cursor = {r: rowsIdx[0], i: 0};
    let pos = rowsIdx.indexOf(cursor.r);
    if (e.key === "ArrowRight") cursor.i = Math.min(M.days - 1, cursor.i + 1);
    else if (e.key === "ArrowLeft") cursor.i = Math.max(0, cursor.i - 1);
    else if (e.key === "ArrowDown") cursor.r = rowsIdx[Math.min(rowsIdx.length - 1, pos + 1)];
    else if (e.key === "ArrowUp") cursor.r = rowsIdx[Math.max(0, pos - 1)];
    else if (e.key === "Enter" || e.key === " ") { openDetail(cursor); e.preventDefault(); return; }
    else if (e.key === "Escape") { $("tip").hidden = true; return; }
    else return;
    e.preventDefault();
    moveHighlight(cursor);
    const rect = canvas.getBoundingClientRect();
    const row = M.rows[cursor.r];
    const x = rect.left + geom.xs[cursor.i] + geom.dayW, y = rect.top + row.y + row.h;
    const scroll = $("scroll");
    if (geom.xs[cursor.i] < scroll.scrollLeft || geom.xs[cursor.i] > scroll.scrollLeft + scroll.clientWidth - 20)
      scroll.scrollLeft = geom.xs[cursor.i] - scroll.clientWidth / 2;
    showTip(cursor, x, y);
  });
  canvas.addEventListener("blur", () => { $("tip").hidden = true; });

  function optionRows(table, recs, withRoute) {
    table.replaceChildren();
    const head = ["Date"].concat(withRoute ? ["Route"] : ["Origin", "Destination"],
      ["Via", "Avios", "Seats", "Flights", "Departs", "Arrives", "Status", "Options", "Checked"]);
    const numeric = head.map((h) => ["Avios", "Seats", "Options"].includes(h));
    const tr = el("tr");
    head.forEach((h, k) => tr.append(el("th", numeric[k] ? "num" : null, h)));
    const thead = el("thead"); thead.append(tr);
    const tbody = el("tbody");
    for (const r of recs) {
      const row = el("tr");
      const cells = [fmtDay(r[2])].concat(withRoute ? [A[r[0]][0] + "-" + A[r[1]][0]] : [A[r[0]][0], A[r[1]][0]],
        [r[11] || "nonstop", (r[8] ? "~" : "") + fmtNum(r[5]), r[6] >= 0 ? String(r[6]) : "-", D.flights[r[7]],
         (r[9] || "").replace("T", " "), (r[10] || "").replace("T", " "), STATUS[r[4]], r[13] > 1 ? String(r[13]) : "",
         fmtAge(r[12])]);
      cells.forEach((v, k) => row.append(el("td", numeric[k] ? "num" : null, v)));
      tbody.append(row);
    }
    table.append(thead, tbody);
  }

  function openDetail(c) {
    const item = M.rows[c.r].item;
    const opts = cellOptions(c);
    $("detail").hidden = false;
    $("detail-title").textContent = A[item][0] + " " + A[item][1] + " · " + fmtDay(c.i) + " · " +
      (opts.length ? opts.length + " option" + (opts.length === 1 ? "" : "s") : "no saver space");
    optionRows($("detail-table"), opts, false);
    $("detail").scrollIntoView({behavior: "smooth", block: "nearest"});
  }
  $("detail-close").addEventListener("click", () => { $("detail").hidden = true; });

  // ---------------------------------------------------------------- table view
  let shown = 200;
  function sortedRecs() {
    return M.recs.map((k) => D.records[k]).sort((a, b) => a[2] - b[2] || A[a[0]][0].localeCompare(A[b[0]][0]) ||
      A[a[1]][0].localeCompare(A[b[1]][0]));
  }
  function renderTable() {
    const recs = sortedRecs();
    optionRows($("table"), recs.slice(0, shown), true);
    $("table-note").textContent = recs.length
      ? fmtNum(recs.length) + " route-days, best option each (Options counts the alternatives). ~ = two legs' prices added up; the through price is usually lower."
      : "Nothing matches these filters yet.";
    $("more").hidden = recs.length <= shown;
    $("more").textContent = "Show more (" + fmtNum(Math.min(200, recs.length - shown)) + " of " + fmtNum(recs.length - shown) + " left)";
  }
  $("more").addEventListener("click", () => { shown += 200; renderTable(); });
  $("csv").addEventListener("click", () => {
    const rows = [["date", "origin", "destination", "cabin", "status", "avios", "avios_is_sum_of_legs", "seats", "flights", "via", "departs", "arrives", "options"]];
    for (const r of sortedRecs()) rows.push([dayDate(r[2]).toISOString().slice(0, 10), A[r[0]][0], A[r[1]][0], D.cabins[r[3]],
      STATUS[r[4]], r[5], r[8], r[6] >= 0 ? r[6] : "", D.flights[r[7]], r[11], r[9], r[10], r[13]]);
    const text = rows.map((r) => r.map((v) => /[",\n]/.test(String(v)) ? '"' + String(v).replace(/"/g, '""') + '"' : String(v)).join(",")).join("\n");
    const a = el("a");
    a.href = URL.createObjectURL(new Blob([text], {type: "text/csv"}));
    a.download = "saver-availability.csv";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });

  function renderEvents() {
    const t = $("events");
    t.replaceChildren();
    const cabin = D.cabins[state.cabin];
    const evs = D.events.filter((e) => e[5] === cabin).slice().reverse();
    if (!evs.length) { t.append(el("caption", "empty", "Nothing opened in the last 7 days (or the index is still on its first pass).")); return; }
    const tr = el("tr");
    ["When", "Change", "Route", "Date", "Avios", "Seats", "Flights"].forEach((h) => tr.append(el("th", ["Avios", "Seats"].includes(h) ? "num" : null, h)));
    const thead = el("thead"); thead.append(tr);
    const tbody = el("tbody");
    for (const e of evs) {
      const row = el("tr");
      const when = new Date(e[0]);
      [when.toLocaleString("en-GB", {day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit"}), e[1],
       e[2] + "-" + e[3], new Date(e[4] + "T00:00:00Z").toLocaleDateString("en-GB", DAY_FMT),
       (e[1] === "connection" ? "~" : "") + fmtNum(e[6]), e[7] >= 0 ? String(e[7]) : "-", e[8]]
        .forEach((v, k) => row.append(el("td", k === 4 || k === 5 ? "num" : null, v)));
      tbody.append(row);
    }
    t.append(thead, tbody);
  }

  $("footer").textContent = "qrsearch · Saver = Qatar's Off-Peak / Peak award pricing (including Privilege Deals); Flexi fares are excluded. " +
    "Availability changes constantly: always re-check on qatarairways.com before transferring points. " +
    "confirmed = an end-to-end search offered this itinerary as a saver award; likely = both legs via " + D.hubs.join("/") +
    " show saver space but no end-to-end search has confirmed it yet.";

  function update() {
    compute();
    cursor = null;
    shown = 200;
    renderChips();
    renderText();
    renderLegend();
    draw();
    renderTable();
    renderEvents();
    $("detail").hidden = true;
  }
  let resizeTimer = null;
  addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(draw, 120); });
  update();
})();
</script>
</body>
</html>
"""
