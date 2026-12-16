"use strict";

/* Admin page for the gateway. It only calls the /admin routes, with the admin key sent in the
   Authorization header, exactly like curl or Postman. Everything is drawn with textContent
   (never as HTML), so text from the server cannot run as script. Sizes and colours are set with
   classes or element.style (the CSP forbids style="..." attributes). */

const KEY_STORE = "gateway_admin_key";
const state = {
  key: sessionStorage.getItem(KEY_STORE) || "",
  catalog: undefined,
  dash: { preset: "30d", from: "", to: "", measure: "cost" },
  usage: { preset: "month", from: "", to: "", groupBy: "model", teamId: "", keyId: "", measure: "cost" },
};
let renderToken = 0;
let toastTimer = null;

const $ = (selector) => document.querySelector(selector);
const SVG_NS = "http://www.w3.org/2000/svg";

/* ---------- small helpers ---------- */

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "class") el.className = value;
    else if (name.startsWith("on")) el.addEventListener(name.slice(2), value);
    else if (name === "value") el.value = value;
    else el.setAttribute(name, value === true ? "" : String(value));
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : String(kid));
  }
  return el;
}

function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    el.setAttribute(name, String(value));
  }
  for (const kid of kids.flat(Infinity)) if (kid) el.append(kid);
  return el;
}

const ICONS = {
  requests: "M3 12h4l3-8 4 16 3-8h4",
  spend: "M12 3v18M16 7.5c-.6-1.2-2-2-4-2-2.3 0-4 1.1-4 2.8 0 4 8 1.9 8 5.9 0 1.7-1.8 2.8-4 2.8-2.1 0-3.6-.9-4.2-2.2",
  cache: "M13 2L4 14h7l-1 8 9-12h-7z",
  errors: "M12 3l10 18H2zM12 10v5M12 18v.5",
  latency: "M12 7v5l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z",
  tokens: "M5 9h14M5 15h14M10 4L8 20M16 4l-2 16",
};

function icon(name) {
  return s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" }, s("path", { d: ICONS[name] }));
}

const num = (n) => (n === null || n === undefined ? "—" : Math.round(Number(n)).toLocaleString());
const when = (iso) => (iso ? new Date(iso).toLocaleString() : "—");
const day = (iso) => (iso ? new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : "—");
const ratio = (part, whole) => (whole ? ((100 * part) / whole).toFixed(1) + "%" : "—");

function compact(n) {
  n = Number(n || 0);
  const a = Math.abs(n);
  const trim = (x) => String(+x.toFixed(1));
  if (a >= 1e9) return trim(n / 1e9) + "B";
  if (a >= 1e6) return trim(n / 1e6) + "M";
  if (a >= 1e4) return trim(n / 1e3) + "K";
  return Math.round(n).toLocaleString();
}

function usd(micro) {
  const value = Number(micro || 0) / 1e6;
  if (value === 0) return "$0";
  if (value < 0.01) return "$" + value.toFixed(6).replace(/0+$/, "");
  if (value < 1) return "$" + value.toFixed(4);
  return "$" + value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// all ticks on one axis use the same number of decimals ($0.5 / $1.0 / $1.5, never $0.5 / $1 / $1.5)
function usdAxis(micro, ticks) {
  const value = Number(micro || 0) / 1e6;
  if (value === 0) return "$0";
  if (value >= 1000) return "$" + compact(value);
  const all = (ticks || [micro]).map((t) => t / 1e6);
  let decimals = 4;
  for (let d = 0; d <= 4; d++) {
    if (all.every((v) => Math.abs(v * 10 ** d - Math.round(v * 10 ** d)) < 1e-6)) {
      decimals = d;
      break;
    }
  }
  return "$" + value.toFixed(decimals);
}

function errText(error) {
  return (error.param ? error.param + ": " : "") + error.message;
}

function toast(message, bad) {
  const box = $("#toast");
  box.textContent = message;
  box.className = "show" + (bad ? " bad" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    box.className = "";
  }, 4500);
}

// wraps an event handler: a failed request becomes a message instead of a silent error
const guard = (fn) => async (event) => {
  try {
    await fn(event);
  } catch (error) {
    if (error.status !== 401) toast(errText(error), true);
  }
};

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("Copied");
  } catch {
    toast("Could not copy: select the text and copy it by hand", true);
  }
}

/* ---------- talking to the gateway ---------- */

class ApiError extends Error {
  constructor(status, message, param) {
    super(message);
    this.status = status;
    this.param = param;
  }
}

async function api(method, path, body) {
  const headers = { Authorization: "Bearer " + state.key };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new ApiError(0, "Could not reach the gateway");
  }
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }
  if (!response.ok) {
    if (response.status === 401) lock();
    const info = data && data.error ? data.error : {};
    throw new ApiError(response.status, info.message || "HTTP " + response.status, info.param);
  }
  return data;
}

// the model list is an optional route: pages work without it (a text box replaces the pickers)
async function loadCatalog() {
  if (state.catalog !== undefined) return state.catalog;
  try {
    state.catalog = await api("GET", "/admin/models");
  } catch (error) {
    if (error.status === 401) throw error;
    state.catalog = null;
  }
  return state.catalog;
}

/* ---------- the key field ---------- */

function showLock() {
  const locked = !state.key;
  $("#unlock").hidden = !locked;
  $("#unlocked").hidden = locked;
}

function lock() {
  state.key = "";
  state.catalog = undefined;
  sessionStorage.removeItem(KEY_STORE);
  showLock();
  render();
}

async function unlock(event) {
  event.preventDefault();
  const typed = $("#key").value.trim();
  if (!typed) return;
  state.key = typed;
  try {
    await api("GET", "/admin/teams");
  } catch (error) {
    state.key = "";
    toast(error.status === 401 ? "That is not the admin key" : errText(error), true);
    return;
  }
  sessionStorage.setItem(KEY_STORE, typed);
  $("#key").value = "";
  state.catalog = undefined;
  showLock();
  render();
}

async function checkReady() {
  const dot = $("#dot");
  const label = $("#ready");
  try {
    const response = await fetch("/ready");
    const data = await response.json();
    dot.className = "dot " + (response.ok ? "ok" : "bad");
    if (response.ok) {
      label.textContent = "Gateway ready";
    } else {
      const down = Object.entries(data).filter(([name, value]) => name !== "status" && value !== "ok");
      label.textContent = "Not ready: " + down.map(([name]) => name).join(", ");
    }
  } catch {
    dot.className = "dot bad";
    label.textContent = "Gateway unreachable";
  }
}

/* ---------- periods (shared by Dashboard and Usage) ---------- */

const PRESETS = [
  ["today", "Today"],
  ["7d", "Last 7 days"],
  ["30d", "Last 30 days"],
  ["month", "This month"],
  ["90d", "Last 90 days"],
  ["custom", "Custom"],
];

function startOfDay(date) {
  const copyOf = new Date(date);
  copyOf.setHours(0, 0, 0, 0);
  return copyOf;
}

function parseDate(value) {
  if (!/^\d{4}-\d\d-\d\d$/.test(value || "")) return null;
  const date = new Date(value + "T00:00:00");
  return Number.isNaN(date.getTime()) ? null : date;
}

// -> { since: Date, until: Date | null }   (null = up to now)
function rangeOf(cfg) {
  const now = new Date();
  const back = (days) => {
    const date = startOfDay(now);
    date.setDate(date.getDate() - days);
    return date;
  };
  if (cfg.preset === "today") return { since: startOfDay(now), until: null };
  if (cfg.preset === "7d") return { since: back(6), until: null };
  if (cfg.preset === "30d") return { since: back(29), until: null };
  if (cfg.preset === "90d") return { since: back(89), until: null };
  if (cfg.preset === "custom") {
    const from = parseDate(cfg.from);
    const to = parseDate(cfg.to);
    const since = from || new Date(now.getFullYear(), now.getMonth(), 1);
    let until = null;
    if (to) {
      until = new Date(to);
      until.setDate(until.getDate() + 1);
    }
    if (until && until <= since) until = null;
    return { since, until };
  }
  return { since: new Date(now.getFullYear(), now.getMonth(), 1), until: null };
}

function previousOf(range) {
  const end = range.until || new Date();
  const length = end.getTime() - range.since.getTime();
  return { since: new Date(range.since.getTime() - length), until: range.since };
}

function rangeText(range) {
  const fmt = (date) => date.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  const end = range.until ? new Date(range.until.getTime() - 1) : new Date();
  const a = fmt(range.since);
  const b = fmt(end);
  return a === b ? a : a + " – " + b;
}

function usageUrl(groupBy, range, extra) {
  const params = new URLSearchParams({ group_by: groupBy });
  params.set("since", range.since.toISOString());
  if (range.until) params.set("until", range.until.toISOString());
  for (const [name, value] of Object.entries(extra || {})) if (value) params.set(name, value);
  return "/admin/usage?" + params;
}

const ZERO = { requests: 0, errors: 0, prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, cost_micro_usd: 0, avg_latency_ms: null, cache_hits: 0, cache_misses: 0, idempotent_replays: 0, saved_micro_usd: 0, cached_prompt_tokens: 0 };

// one entry per calendar day, so quiet days show as empty columns instead of disappearing
function fillDays(groups, range) {
  if (!groups.every((g) => /^\d{4}-\d\d-\d\d$/.test(g.group))) return groups;
  const byDay = new Map(groups.map((g) => [g.group, g]));
  const end = range.until ? new Date(range.until.getTime() - 1) : new Date();
  const first = Date.UTC(range.since.getUTCFullYear(), range.since.getUTCMonth(), range.since.getUTCDate());
  const last = Date.UTC(end.getUTCFullYear(), end.getUTCMonth(), end.getUTCDate());
  const out = [];
  for (let t = first; t <= last && out.length < 400; t += 864e5) {
    const key = new Date(t).toISOString().slice(0, 10);
    out.push(byDay.get(key) || { group: key, ...ZERO });
  }
  return out.length ? out : groups;
}

function fmtDay(key, long) {
  const date = new Date(key + "T00:00:00Z");
  if (Number.isNaN(date.getTime())) return key;
  return date.toLocaleDateString(undefined, long ? { weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "UTC" } : { day: "numeric", month: "short", timeZone: "UTC" });
}

/* ---------- measures ---------- */

const MEASURES = {
  cost: { label: "Spend", cls: "c1", get: (g) => g.cost_micro_usd, fmt: usd, axis: usdAxis },
  requests: { label: "Requests", cls: "c7", get: (g) => g.requests, fmt: num, axis: compact },
  tokens: { label: "Tokens", cls: "c5", get: (g) => g.total_tokens, fmt: num, axis: compact },
};
const MEASURE_OPTIONS = Object.entries(MEASURES).map(([id, m]) => [id, m.label]);

/* ---------- building blocks ---------- */

function segmented(options, value, onChange, label) {
  return h(
    "div",
    { class: "segmented", role: "group", "aria-label": label },
    options.map(([id, text]) => h("button", { type: "button", class: id === value ? "on" : "", "aria-pressed": String(id === value), onclick: () => onChange(id) }, text)),
  );
}

function rangeBar(cfg) {
  const bar = h("div", { class: "rangebar" });
  bar.append(
    segmented(PRESETS, cfg.preset, (id) => {
      cfg.preset = id;
      render();
    }, "Period"),
  );
  if (cfg.preset === "custom") {
    for (const [name, label] of [["from", "From"], ["to", "To"]]) {
      bar.append(
        h(
          "label",
          { class: "datefield" },
          label,
          h("input", {
            type: "date",
            value: cfg[name],
            onchange: (event) => {
              cfg[name] = event.target.value;
              render();
            },
          }),
        ),
      );
    }
  }
  return bar;
}

function chip(text, kind) {
  return h("span", { class: "chip " + (kind || "") }, text);
}

function kv(label, value) {
  return h("div", { class: "kv" }, h("span", {}, label), h("span", {}, value));
}

function empty(text) {
  return h("div", { class: "empty" }, text);
}

function table(headers, rows, options) {
  const opts = options || {};
  if (!rows.length) return empty(opts.empty || "Nothing here yet.");
  return h(
    "div",
    { class: "table-wrap" },
    h(
      "table",
      { class: opts.numeric ? "nums" : "" },
      h("thead", {}, h("tr", {}, headers.map((title) => h("th", {}, title)))),
      h("tbody", {}, rows.map((cells) => h("tr", {}, cells.map((cell) => h("td", {}, cell))))),
    ),
  );
}

function field(label, input, hint) {
  return h("label", { class: "field" }, h("span", {}, label), input, hint ? h("small", {}, hint) : null);
}

function select(name, options, value) {
  const el = h("select", { name }, options.map(([id, text]) => h("option", { value: id, selected: String(id) === String(value) }, text)));
  return el;
}

function numberInput(name, value, step) {
  return h("input", { name, type: "number", min: "0", step: step || "1", value: value === null || value === undefined ? "" : value });
}

function readNumber(form, name, label, integer) {
  const raw = form.elements[name].value.trim();
  if (raw === "") return null;
  const value = Number(raw);
  if (!Number.isFinite(value) || (integer && !Number.isInteger(value))) {
    throw new ApiError(0, "Enter " + (integer ? "a whole number" : "a number") + " for " + label, name);
  }
  return value;
}

function openDialog(title, ...content) {
  const dialog = $("#dialog");
  dialog.replaceChildren(h("h3", {}, title), ...content);
  if (!dialog.open) dialog.showModal();
}

function closeDialog() {
  const dialog = $("#dialog");
  if (dialog.open) dialog.close();
}

// a list of ticks when the gateway can list its models, a text box when it cannot
function modelPicker(catalog, selected) {
  if (catalog && catalog.models.length) {
    const boxes = catalog.models.map((model) => {
      const input = h("input", { type: "checkbox", value: model.id, checked: Boolean(selected && selected.includes(model.id)) });
      return h("label", { class: "check" }, input, model.id);
    });
    return {
      node: h("div", { class: "checks" }, boxes),
      read: () => {
        const ids = boxes.map((box) => box.firstChild).filter((input) => input.checked).map((input) => input.value);
        return ids.length ? ids : null;
      },
    };
  }
  const input = h("input", { type: "text", placeholder: "groq/gpt-oss-20b, gemini/3.5-flash", value: selected ? selected.join(", ") : "" });
  return {
    node: input,
    read: () => {
      const ids = input.value.split(",").map((id) => id.trim()).filter(Boolean);
      return ids.length ? ids : null;
    },
  };
}

/* ---------- tooltip (one shared box; it never carries information the table view lacks) ---------- */

const tipBox = () => $("#tip");

function showTip(x, y, title, rows) {
  const box = tipBox();
  box.replaceChildren(
    h("div", { class: "tip-title" }, title),
    ...rows.map((row) => h("div", { class: "tip-row" + (row.cls ? " " + row.cls : "") }, row.cls ? h("span", { class: "tk" }) : null, h("strong", {}, row.value), h("span", { class: "muted" }, row.name))),
  );
  box.hidden = false;
  const width = box.offsetWidth;
  const height = box.offsetHeight;
  let left = x + 16;
  let top = y + 16;
  if (left + width > window.innerWidth - 8) left = Math.max(8, x - width - 16);
  if (top + height > window.innerHeight - 8) top = Math.max(8, y - height - 16);
  box.style.left = left + "px";
  box.style.top = top + "px";
}

function hideTip() {
  tipBox().hidden = true;
}

// content() -> [title, rows]; works with the pointer and with the keyboard
function attachTip(el, content) {
  const move = (event) => {
    event.stopPropagation(); // a segment's tooltip wins over its row's
    const [title, rows] = content();
    showTip(event.clientX, event.clientY, title, rows);
  };
  el.addEventListener("pointermove", move);
  el.addEventListener("pointerleave", hideTip);
  el.addEventListener("focus", () => {
    const box = el.getBoundingClientRect();
    const [title, rows] = content();
    showTip(box.left + box.width / 2, box.top, title, rows);
  });
  el.addEventListener("blur", hideTip);
}

/* ---------- charts ---------- */

function niceScale(value) {
  if (!(value > 0)) return { max: 1, ticks: [0, 1] };
  const raw = value / 4;
  const power = Math.pow(10, Math.floor(Math.log10(raw)));
  const f = raw / power;
  const step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * power;
  const count = Math.ceil(value / step - 1e-9);
  const ticks = [];
  for (let i = 0; i <= count; i++) ticks.push(i * step);
  return { max: count * step, ticks };
}

function legend(entries) {
  return h("div", { class: "legend" }, entries.map((entry) => h("span", { class: entry.cls }, h("i", { class: "sw" }), entry.name)));
}

// columns: one slot per item, stacked parts, bars at most 24px wide, 4px rounded tops
function columnChart({ items, series, fmt, axisFmt }) {
  const totals = items.map((item) => item.parts.reduce((a, b) => a + b, 0));
  const { max, ticks } = niceScale(Math.max(0, ...totals));
  const area = h("div", { class: "col-area" });
  const yaxis = h("div", { class: "yaxis" });
  for (const t of ticks) {
    const label = h("span", { class: "ytick" }, axisFmt(t, ticks));
    label.style.bottom = (100 * t) / max + "%";
    yaxis.append(label);
    if (t > 0) {
      const line = h("div", { class: "gridline" });
      line.style.bottom = (100 * t) / max + "%";
      area.append(line);
    }
  }
  const cols = h("div", { class: "cols" });
  const xaxis = h("div", { class: "xaxis" });
  const every = Math.max(1, Math.ceil(items.length / 8));
  items.forEach((item, i) => {
    const slot = h("div", { class: "slot", tabindex: "0", role: "img", "aria-label": item.tipTitle + ": " + fmt(totals[i]) });
    const stack = h("div", { class: "stack" });
    stack.style.height = (100 * totals[i]) / max + "%";
    item.parts.forEach((value, j) => {
      if (value > 0) {
        const seg = h("div", { class: "seg " + series[j].cls });
        seg.style.flexGrow = String(value);
        stack.append(seg);
      }
    });
    slot.append(stack);
    attachTip(slot, () => {
      const rows = series.map((entry, j) => ({ cls: entry.cls, value: fmt(item.parts[j]), name: entry.name }));
      if (series.length > 1) rows.push({ value: fmt(totals[i]), name: "Total" });
      return [item.tipTitle, rows];
    });
    cols.append(slot);
    xaxis.append(h("div", { class: "xs" }, i % every === 0 ? h("span", { class: "xlab" }, item.label) : null));
  });
  area.append(cols);
  return h("div", {}, h("div", { class: "plot" }, yaxis, area, xaxis), series.length > 1 ? legend(series) : null);
}

// horizontal bars: rows = [{label, sub, parts:[{value, cls, name, tip}], total, shown}]
function hbars(rows, max) {
  const wrap = h("div", { class: "hbars" });
  for (const row of rows) {
    const fill = h("div", { class: "hfill" });
    fill.style.width = Math.max(0.4, (100 * row.total) / max) + "%";
    const segs = row.parts.map((part) => {
      const seg = h("div", { class: "hseg " + part.cls });
      seg.style.flexGrow = String(part.value);
      attachTip(seg, () => part.tip);
      return seg;
    });
    fill.append(...segs);
    const line = h(
      "div",
      { class: "hrow", tabindex: "0", role: "img", "aria-label": row.label + ": " + row.shown },
      h("div", { class: "hlabel", title: row.label }, h("strong", {}, row.label), row.sub ? h("small", {}, row.sub) : null),
      h("div", { class: "htrack" }, fill),
      h("div", { class: "hval" }, row.shown),
    );
    if (row.parts.length === 1) attachTip(line, () => row.parts[0].tip);
    else attachTip(line, () => [row.label, [{ value: row.shown, name: "Total" }]]);
    wrap.append(line);
  }
  return wrap;
}

// a chart card with a table twin, so every value is readable without hovering
function chartCard({ title, subtitle, controls, chart, twin }) {
  const body = h("div", { class: "card-body" }, chart);
  let showingTable = false;
  const toggle = h(
    "button",
    {
      type: "button",
      class: "ghost small",
      onclick: () => {
        showingTable = !showingTable;
        hideTip();
        body.replaceChildren(showingTable ? twin : chart);
        toggle.textContent = showingTable ? "Show chart" : "Show table";
      },
    },
    "Show table",
  );
  return h(
    "section",
    { class: "card" },
    h("header", { class: "card-head" }, h("div", {}, h("h3", {}, title), subtitle ? h("p", { class: "muted" }, subtitle) : null), h("div", { class: "head-actions" }, controls, twin ? toggle : null)),
    body,
  );
}

function sparkline(values, cls) {
  if (values.length < 2) return null;
  const width = 220;
  const height = 30;
  const pad = 4;
  const max = Math.max(...values);
  const min = Math.min(...values);
  const points = values.map((v, i) => [pad + ((width - 2 * pad) * i) / (values.length - 1), height - pad - (height - 2 * pad) * (max === min ? 0.5 : (v - min) / (max - min))]);
  const last = points[points.length - 1];
  return s(
    "svg",
    { class: "spark " + cls, viewBox: `0 0 ${width} ${height}`, width, height, "aria-hidden": "true" },
    s("polyline", { class: "line", points: points.map((p) => p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" ") }),
    s("circle", { class: "end", cx: last[0].toFixed(1), cy: last[1].toFixed(1), r: 4 }),
  );
}

// tone: "neutral" | "upGood" (more is better) | "upBad" (more is worse)
function delta(current, previous, tone) {
  const cur = Number(current || 0);
  const prev = Number(previous || 0);
  if (!cur && !prev) return null;
  if (!prev) return h("span", { class: "delta" }, "New vs previous period");
  const change = ((cur - prev) / prev) * 100;
  if (Math.abs(change) < 0.5) return h("span", { class: "delta" }, "No change vs previous period");
  const up = change > 0;
  let kind = "";
  if (tone === "upGood" && up) kind = "good";
  if (tone === "upBad") kind = up ? "bad" : "good";
  return h("span", { class: "delta " + kind }, (up ? "▲ " : "▼ ") + Math.abs(change).toFixed(0) + "%", h("span", { class: "muted" }, " vs previous period"));
}

function statTile({ label, value, note, iconName, cls, deltaNode, spark }) {
  return h(
    "div",
    { class: "tile " + cls },
    h("div", { class: "tile-top" }, h("span", { class: "tile-label" }, label), h("span", { class: "chip-icon" }, icon(iconName))),
    h("div", { class: "tile-value" }, value),
    spark ? h("div", { class: "tile-spark" }, sparkline(spark, cls)) : null,
    h("div", { class: "tile-foot" }, deltaNode, note ? h("div", { class: "tile-note" }, note) : null),
  );
}

function totalsTiles(totals, before, days) {
  const lookups = totals.cache_hits + totals.cache_misses;
  const prev = before || null;
  const dayValues = (get) => (days ? days.map(get) : null);
  return h(
    "div",
    { class: "tiles" },
    statTile({ label: "Spend", value: usd(totals.cost_micro_usd), cls: "c1", iconName: "spend", deltaNode: prev && delta(totals.cost_micro_usd, prev.cost_micro_usd, "neutral"), spark: dayValues((d) => d.cost_micro_usd) }),
    statTile({ label: "Requests", value: num(totals.requests), cls: "c7", iconName: "requests", deltaNode: prev && delta(totals.requests, prev.requests, "neutral"), spark: dayValues((d) => d.requests) }),
    statTile({ label: "Saved by cache", value: usd(totals.saved_micro_usd), cls: "c3", iconName: "cache", note: lookups ? ratio(totals.cache_hits, lookups) + " hit rate · " + num(totals.cache_hits) + " hits" : "No cacheable requests", deltaNode: prev && delta(totals.saved_micro_usd, prev.saved_micro_usd, "upGood"), spark: dayValues((d) => d.saved_micro_usd) }),
    statTile({ label: "Error rate", value: ratio(totals.errors, totals.requests), cls: "cbad", iconName: "errors", note: num(totals.errors) + " failed of " + num(totals.requests), spark: dayValues((d) => (d.requests ? d.errors / d.requests : 0)) }),
    statTile({ label: "Average latency", value: totals.avg_latency_ms === null ? "—" : num(totals.avg_latency_ms) + " ms", cls: "c2", iconName: "latency", deltaNode: prev && delta(totals.avg_latency_ms, prev.avg_latency_ms, "upBad"), spark: dayValues((d) => d.avg_latency_ms || 0) }),
    statTile({ label: "Tokens", value: compact(totals.total_tokens), cls: "c5", iconName: "tokens", note: compact(totals.prompt_tokens) + " in · " + compact(totals.completion_tokens) + " out", deltaNode: prev && delta(totals.total_tokens, prev.total_tokens, "neutral"), spark: dayValues((d) => d.total_tokens) }),
  );
}

/* ---------- Dashboard ---------- */

function dayCharts(days, cfg) {
  const items = days.map((d) => ({ label: fmtDay(d.group), tipTitle: fmtDay(d.group, true), cost: d.cost_micro_usd, ok: Math.max(0, d.requests - d.errors), failed: d.errors }));
  const spend = columnChart({ items: items.map((i) => ({ ...i, parts: [i.cost] })), series: [{ name: "Spend", cls: "c1" }], fmt: usd, axisFmt: usdAxis });
  const requests = columnChart({ items: items.map((i) => ({ ...i, parts: [i.ok, i.failed] })), series: [{ name: "Succeeded", cls: "c7" }, { name: "Failed", cls: "cbad" }], fmt: num, axisFmt: compact });
  const twinOf = (headers, build) => table(headers, days.map((d) => build(d)), { numeric: true });
  return [
    chartCard({ title: "Spend per day", subtitle: "What your keys cost each day", chart: spend, twin: twinOf(["Day", "Spend"], (d) => [fmtDay(d.group, true), usd(d.cost_micro_usd)]) }),
    chartCard({ title: "Requests per day", subtitle: "Succeeded and failed requests", chart: requests, twin: twinOf(["Day", "Succeeded", "Failed"], (d) => [fmtDay(d.group, true), num(Math.max(0, d.requests - d.errors)), num(d.errors)]) }),
  ];
}

// stacked horizontal bars: one row per team, one segment per key
function teamKeyCard(teams, keys, byKey, cfg) {
  const m = MEASURES[cfg.measure];
  const keyById = new Map(keys.map((k) => [String(k.id), k]));
  const slotOf = new Map([...keys].sort((a, b) => a.id - b.id).map((k, i) => [String(k.id), i]));
  const teamName = new Map(teams.map((t) => [t.id, t.name]));
  const rows = new Map();
  const used = new Map();
  let otherUsed = false;
  const flat = [];

  for (const g of byKey.groups) {
    const value = m.get(g);
    if (!(value > 0)) continue;
    const key = keyById.get(g.group);
    const teamId = key ? key.team_id : "gone";
    const slot = slotOf.get(g.group);
    const cls = slot !== undefined && slot < 8 ? "c" + (slot + 1) : "cother";
    const keyLabel = key ? key.name : "Deleted key #" + g.group;
    const teamLabel = key ? teamName.get(key.team_id) || "Team #" + key.team_id : "Deleted keys";
    if (cls === "cother") otherUsed = true;
    else used.set(slot, { name: keyLabel, cls });
    if (!rows.has(teamId)) rows.set(teamId, { label: teamLabel, parts: [], total: 0 });
    const row = rows.get(teamId);
    row.total += value;
    row.parts.push({ value, cls, name: keyLabel, tip: [teamLabel + " · " + keyLabel, [{ cls: "c1", value: m.fmt(value), name: m.label }, { value: num(g.requests), name: "requests" }, { value: usd(g.cost_micro_usd), name: "spend" }]] });
    flat.push([teamLabel, keyLabel, m.fmt(value), num(g.requests), usd(g.cost_micro_usd)]);
  }

  const list = [...rows.values()].sort((a, b) => b.total - a.total);
  for (const row of list) {
    row.parts.sort((a, b) => b.value - a.value);
    row.shown = m.fmt(row.total);
    row.sub = row.parts.length + (row.parts.length === 1 ? " key" : " keys");
    // the first part's tooltip swatch should use that segment's own colour
    for (const part of row.parts) part.tip[1][0].cls = part.cls;
  }
  const max = Math.max(1, ...list.map((r) => r.total));
  const entries = [...used.entries()].sort((a, b) => a[0] - b[0]).map(([, entry]) => entry);
  if (otherUsed) entries.push({ name: "Other keys", cls: "cother" });

  const chart = list.length ? h("div", {}, hbars(list, max), legend(entries)) : empty("Nothing to show for this measure in this period.");
  return chartCard({
    title: "By team and key",
    subtitle: "Each row is a team; each colour is one of its keys",
    chart,
    twin: table(["Team", "Key", m.label, "Requests", "Spend"], flat, { numeric: true, empty: "Nothing to show for this measure." }),
  });
}

function topModelsCard(byModel, cfg) {
  const m = MEASURES[cfg.measure];
  const sorted = byModel.groups.filter((g) => m.get(g) > 0).sort((a, b) => m.get(b) - m.get(a));
  const top = sorted.slice(0, 8);
  const max = Math.max(1, ...top.map((g) => m.get(g)));
  const rows = top.map((g) => ({
    label: g.group,
    sub: cfg.measure === "requests" ? usd(g.cost_micro_usd) : num(g.requests) + " requests",
    total: m.get(g),
    shown: m.fmt(m.get(g)),
    parts: [{ value: m.get(g), cls: m.cls, tip: [g.group, [{ cls: m.cls, value: m.fmt(m.get(g)), name: m.label }, { value: num(g.requests), name: "requests" }, { value: num(g.total_tokens), name: "tokens" }]] }],
  }));
  return chartCard({
    title: "Top models",
    subtitle: sorted.length > 8 ? "Top 8 of " + sorted.length + " models. See Usage for all." : "Ranked by " + m.label.toLowerCase(),
    chart: rows.length ? hbars(rows, max) : empty("Nothing to show for this measure in this period."),
    twin: table(["Model", m.label, "Requests", "Tokens"], sorted.map((g) => [g.group, m.fmt(m.get(g)), num(g.requests), num(g.total_tokens)]), { numeric: true, empty: "Nothing to show for this measure." }),
  });
}

function gettingStarted(teams, keys) {
  const steps = [
    [teams.length > 0, "Create a team", "keys"],
    [keys.length > 0, "Create a key (it is shown only once)", "keys"],
    [false, "Send a request with that key"],
  ];
  return h(
    "div",
    { class: "card section" },
    h("h3", {}, "Getting started"),
    h("ul", { class: "steps" }, steps.map(([done, label, link]) => h("li", { class: done ? "done" : "" }, h("span", { class: "mark" }, done ? "✓" : "○"), h("span", { class: "label" }, label), !done && link ? h("a", { href: "#" + link }, "Open") : null))),
    h("pre", {}, `curl ${location.origin}/v1/chat/completions \\\n  -H "Authorization: Bearer <your gateway key>" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"fast","messages":[{"role":"user","content":"Hello"}]}'`),
  );
}

async function viewDashboard(root) {
  const cfg = state.dash;
  const range = rangeOf(cfg);
  const [byDay, byModel, byKey, before, teams, keys] = await Promise.all([
    api("GET", usageUrl("day", range)),
    api("GET", usageUrl("model", range)),
    api("GET", usageUrl("key", range)),
    api("GET", usageUrl("model", previousOf(range))),
    api("GET", "/admin/teams"),
    api("GET", "/admin/keys"),
  ]);
  const days = fillDays(byDay.groups, range);

  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Overview"), h("p", { class: "muted" }, rangeText(range))), rangeBar(cfg)));
  if (!teams.length || !keys.length) root.append(gettingStarted(teams, keys));
  root.append(totalsTiles(byDay.totals, before.totals, days));
  root.append(h("div", { class: "grid-2" }, dayCharts(days, cfg)));
  root.append(
    h(
      "div",
      { class: "section-head" },
      h("h2", {}, "Where it goes"),
      h("div", { class: "inline-ctl" }, h("span", { class: "muted" }, "Measure"), segmented(MEASURE_OPTIONS, cfg.measure, (id) => {
        cfg.measure = id;
        render();
      }, "Measure")),
    ),
  );
  root.append(h("div", { class: "grid-main" }, teamKeyCard(teams, keys, byKey, cfg), topModelsCard(byModel, cfg)));
}

/* ---------- Teams and keys ---------- */

function showNewKey(created) {
  const catalog = state.catalog;
  const model = (created.allowed_models && created.allowed_models[0]) || (catalog && catalog.aliases && catalog.aliases[0] && catalog.aliases[0].name) || "fast";
  const command = `curl ${location.origin}/v1/chat/completions \\\n  -H "Authorization: Bearer ${created.key}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"${model}","messages":[{"role":"user","content":"Hello"}]}'`;
  openDialog(
    "Key created",
    h("p", {}, "Copy it now. This is the only time the full key is shown."),
    h("code", { class: "secret" }, created.key),
    h("pre", {}, command),
    h(
      "div",
      { class: "actions" },
      h("button", { type: "button", class: "ghost", onclick: () => copy(created.key) }, "Copy key"),
      h("button", { type: "button", class: "ghost", onclick: () => copy(command) }, "Copy curl"),
      h("button", { type: "button", onclick: closeDialog }, "Done"),
    ),
  );
}

function newKeyDialog(teams, catalog) {
  if (!teams.length) {
    toast("Create a team first", true);
    return;
  }
  const picker = modelPicker(catalog, null);
  const form = h(
    "form",
    {
      class: "form",
      onsubmit: guard(async (event) => {
        event.preventDefault();
        const body = {
          team_id: Number(form.elements.team_id.value),
          name: form.elements.name.value.trim(),
          allowed_models: picker.read(),
          expires_in_days: readNumber(form, "expires_in_days", "Expires in days", true),
          rpm_limit: readNumber(form, "rpm_limit", "Requests per minute", true),
          token_limit: readNumber(form, "token_limit", "Token limit", true),
          token_window_minutes: readNumber(form, "token_window_minutes", "Token window", true),
          monthly_budget_usd: readNumber(form, "monthly_budget_usd", "Monthly budget", false),
          fail_open: form.elements.fail_open.checked,
          cache_enabled: form.elements.cache_enabled.checked,
        };
        const created = await api("POST", "/admin/keys", body);
        showNewKey(created);
        render();
      }),
    },
    field("Team", select("team_id", teams.map((team) => [team.id, team.name]))),
    field("Key name", h("input", { name: "name", type: "text", required: true, maxlength: 100, placeholder: "e.g. rag-app" })),
    h("div", { class: "field wide" }, h("span", {}, "Allowed models"), picker.node, h("small", {}, "Leave empty to allow every model.")),
    field("Requests per minute", numberInput("rpm_limit"), "Empty = no limit"),
    field("Monthly budget (USD)", numberInput("monthly_budget_usd", null, "any"), "Empty = no limit"),
    field("Token limit", numberInput("token_limit"), "Empty = no limit"),
    field("Token window (minutes)", numberInput("token_window_minutes"), "Empty = the gateway default"),
    field("Expires in (days)", numberInput("expires_in_days"), "Empty = never"),
    h("div", {}),
    h("label", { class: "check" }, h("input", { type: "checkbox", name: "fail_open" }), "Keep serving if Redis is down (limits are skipped)"),
    h("label", { class: "check" }, h("input", { type: "checkbox", name: "cache_enabled" }), "Allow answer caching (temperature 0 requests)"),
    h("div", { class: "actions wide" }, h("button", { type: "button", class: "ghost", onclick: closeDialog }, "Cancel"), h("button", { type: "submit" }, "Create key")),
  );
  openDialog("New key", form);
}

function editKeyDialog(key, catalog) {
  const picker = modelPicker(catalog, key.allowed_models);
  const form = h(
    "form",
    {
      class: "form",
      onsubmit: guard(async (event) => {
        event.preventDefault();
        const next = {
          allowed_models: picker.read(),
          rpm_limit: readNumber(form, "rpm_limit", "Requests per minute", true),
          token_limit: readNumber(form, "token_limit", "Token limit", true),
          token_window_minutes: readNumber(form, "token_window_minutes", "Token window", true),
          monthly_budget_usd: readNumber(form, "monthly_budget_usd", "Monthly budget", false),
          fail_open: form.elements.fail_open.checked,
          cache_enabled: form.elements.cache_enabled.checked,
        };
        const changes = {};
        for (const [name, value] of Object.entries(next)) {
          const before = key[name] === undefined ? null : key[name];
          if (JSON.stringify(value) !== JSON.stringify(before)) changes[name] = value;
        }
        if (!Object.keys(changes).length) {
          closeDialog();
          toast("Nothing changed");
          return;
        }
        await api("PATCH", "/admin/keys/" + key.id, changes);
        closeDialog();
        toast("Saved");
        render();
      }),
    },
    h("div", { class: "field wide" }, h("span", {}, "Allowed models"), picker.node, h("small", {}, "Leave empty to allow every model.")),
    field("Requests per minute", numberInput("rpm_limit", key.rpm_limit), "Empty = no limit"),
    field("Monthly budget (USD)", numberInput("monthly_budget_usd", key.monthly_budget_usd, "any"), "Empty = no limit"),
    field("Token limit", numberInput("token_limit", key.token_limit), "Empty = no limit"),
    field("Token window (minutes)", numberInput("token_window_minutes", key.token_window_minutes), "Empty = the gateway default"),
    h("label", { class: "check" }, h("input", { type: "checkbox", name: "fail_open", checked: key.fail_open }), "Keep serving if Redis is down"),
    h("label", { class: "check" }, h("input", { type: "checkbox", name: "cache_enabled", checked: key.cache_enabled }), "Allow answer caching"),
    h("div", { class: "actions wide" }, h("button", { type: "button", class: "ghost", onclick: closeDialog }, "Cancel"), h("button", { type: "submit" }, "Save changes")),
  );
  openDialog("Edit " + key.name, form);
}

async function revokeKey(key) {
  if (!confirm("Revoke '" + key.name + "'? Requests using it fail at once, and this cannot be undone.")) return;
  await api("POST", "/admin/keys/" + key.id + "/revoke");
  toast("Key revoked");
  render();
}

function limitsCell(key) {
  const rows = [];
  if (key.rpm_limit) rows.push(kv("Rate", num(key.rpm_limit) + " requests / min"));
  if (key.token_limit) rows.push(kv("Tokens", num(key.token_limit) + " / " + (key.token_window_minutes || "default") + " min"));
  return rows.length ? h("div", {}, rows) : h("span", { class: "muted" }, "No rate limits");
}

function spendCell(key, spent) {
  const budget = key.monthly_budget_micro_usd;
  if (!budget) return h("div", {}, h("div", { class: "name" }, usd(spent)), h("small", {}, "No budget set"));
  const used = (100 * spent) / budget;
  const meter = h("div", { class: "meter " + (used >= 100 ? "bad" : used >= 75 ? "warn" : "") }, h("i", {}));
  meter.firstChild.style.width = Math.min(100, used) + "%";
  return h("div", {}, h("div", {}, h("span", { class: "name" }, usd(spent)), h("span", { class: "muted" }, " of " + usd(budget) + " · " + Math.round(used) + "%")), meter);
}

function modelsCell(key) {
  if (!key.allowed_models || !key.allowed_models.length) return h("span", { class: "muted" }, "All models");
  const shown = key.allowed_models.slice(0, 2).map((id) => h("span", { class: "chip model" }, id));
  const more = key.allowed_models.length - shown.length;
  return h("div", {}, shown, more > 0 ? chip("+" + more + " more") : null);
}

function activeKeysTable(keys, teamName, spend, catalog) {
  if (!keys.length) return empty("No active keys. Create one with the New key button.");
  const groups = new Map();
  for (const key of keys) {
    if (!groups.has(key.team_id)) groups.set(key.team_id, []);
    groups.get(key.team_id).push(key);
  }
  const names = [...groups.keys()].sort((a, b) => a - b);
  const body = h("tbody", {});
  for (const teamId of names) {
    const list = groups.get(teamId).sort((a, b) => new Date(b.created_at) - new Date(a.created_at));
    body.append(h("tr", { class: "group" }, h("td", { colspan: 7 }, (teamName.get(teamId) || "Team #" + teamId) + " · " + list.length + (list.length === 1 ? " key" : " keys"))));
    for (const key of list) {
      body.append(
        h(
          "tr",
          {},
          h("td", { class: "nowrap" }, h("div", { class: "name" }, key.name), h("div", { class: "mono" }, key.key_prefix + "…")),
          h("td", { class: "spend-col" }, spendCell(key, spend.get(String(key.id)) || 0)),
          h("td", {}, limitsCell(key)),
          h("td", {}, modelsCell(key)),
          h("td", {}, key.cache_enabled ? chip("Cache on", "good") : null, key.fail_open ? chip("Fail-open", "warn") : null, !key.cache_enabled && !key.fail_open ? h("span", { class: "muted" }, "—") : null),
          h("td", { class: "nowrap" }, key.expires_at ? day(key.expires_at) : h("span", { class: "muted" }, "Never"), h("div", {}, h("small", {}, "Created " + day(key.created_at)))),
          h(
            "td",
            {},
            h(
              "div",
              { class: "row-actions" },
              h("button", { type: "button", class: "ghost small", onclick: () => editKeyDialog(key, catalog) }, "Edit"),
              h("button", { type: "button", class: "danger small", onclick: guard(() => revokeKey(key)) }, "Revoke"),
            ),
          ),
        ),
      );
    }
  }
  return h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, ["Key", "Spent this month", "Rate limits", "Models", "Options", "Expires", ""].map((title) => h("th", {}, title)))), body));
}

function inactiveKeysTable(keys, teamName, spend) {
  const rows = [...keys]
    .sort((a, b) => new Date(b.revoked_at || b.expires_at || b.created_at) - new Date(a.revoked_at || a.expires_at || a.created_at))
    .map((key) => [
      h("div", { class: "name" }, key.name),
      teamName.get(key.team_id) || "Team #" + key.team_id,
      h("span", { class: "mono" }, key.key_prefix + "…"),
      h("div", {}, chip(key.status === "revoked" ? "Revoked" : "Expired", "bad"), h("small", {}, key.status === "revoked" ? day(key.revoked_at) : day(key.expires_at))),
      usd(spend.get(String(key.id)) || 0),
      day(key.created_at),
    ]);
  const wrap = table(["Key", "Team", "Prefix", "Status", "Spent this month", "Created"], rows, { empty: "Nothing here." });
  wrap.querySelectorAll("tbody tr").forEach((row) => row.classList.add("dim"));
  return wrap;
}

async function viewKeys(root) {
  const [teams, keys, catalog, spendReport] = await Promise.all([api("GET", "/admin/teams"), api("GET", "/admin/keys"), loadCatalog(), api("GET", "/admin/usage?group_by=key")]);
  const teamName = new Map(teams.map((team) => [team.id, team.name]));
  const spend = new Map(spendReport.groups.map((g) => [g.group, g.cost_micro_usd]));
  const active = keys.filter((key) => key.status === "active");
  const inactive = keys.filter((key) => key.status !== "active");

  const teamForm = h(
    "form",
    {
      class: "rangebar",
      onsubmit: guard(async (event) => {
        event.preventDefault();
        await api("POST", "/admin/teams", { name: teamForm.elements.name.value.trim() });
        toast("Team created");
        render();
      }),
    },
    h("input", { name: "name", type: "text", placeholder: "New team name", required: true, maxlength: 100 }),
    h("button", { type: "submit", class: "ghost" }, "Add team"),
    h("button", { type: "button", onclick: () => newKeyDialog(teams, catalog) }, "+ New key"),
  );
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Teams & keys"), h("p", { class: "muted" }, "Spending is for this month so far")), teamForm));

  if (teams.length) {
    const teamSpend = new Map();
    for (const key of keys) teamSpend.set(key.team_id, (teamSpend.get(key.team_id) || 0) + (spend.get(String(key.id)) || 0));
    root.append(
      h(
        "div",
        { class: "team-cards" },
        [...teams].sort((a, b) => a.id - b.id).map((team, i) => {
          const count = active.filter((key) => key.team_id === team.id).length;
          return h("div", { class: "team-card c" + ((i % 8) + 1) }, h("div", { class: "name" }, team.name), h("p", {}, h("strong", {}, count), count === 1 ? " active key · " : " active keys · ", h("strong", {}, usd(teamSpend.get(team.id) || 0))));
        }),
      ),
    );
  }

  root.append(
    h("div", { class: "section" }, h("div", { class: "section-head" }, h("h2", {}, "Active keys", h("span", { class: "count" }, String(active.length)))), activeKeysTable(active, teamName, spend, catalog)),
  );
  root.append(
    h(
      "div",
      { class: "section" },
      h("div", { class: "section-head" }, h("h2", {}, "Revoked and expired", h("span", { class: "count" }, String(inactive.length))), h("small", {}, "These keys no longer work. Their history stays in the usage reports.")),
      inactive.length ? inactiveKeysTable(inactive, teamName, spend) : h("p", { class: "muted" }, "None yet."),
    ),
  );
}

/* ---------- Usage ---------- */

const GROUPS = [
  ["model", "Model", "one row per model, to see which models cost or run the most"],
  ["team", "Team", "one row per team"],
  ["key", "Key", "one row per key, to see which app is behind the usage"],
  ["day", "Day", "one row per day, to see how usage changes over time"],
];

async function viewUsage(root) {
  const cfg = state.usage;
  const [teams, keys] = await Promise.all([api("GET", "/admin/teams"), api("GET", "/admin/keys")]);
  if (cfg.keyId && cfg.teamId) {
    const picked = keys.find((key) => String(key.id) === cfg.keyId);
    if (!picked || String(picked.team_id) !== cfg.teamId) cfg.keyId = "";
  }
  const range = rangeOf(cfg);
  const report = await api("GET", usageUrl(cfg.groupBy, range, { team_id: cfg.teamId, key_id: cfg.keyId }));

  const teamName = new Map(teams.map((team) => [String(team.id), team.name]));
  const keyById = new Map(keys.map((key) => [String(key.id), key]));
  const groupInfo = GROUPS.find(([id]) => id === cfg.groupBy);
  const labelOf = (g) => {
    if (cfg.groupBy === "team") return { label: teamName.get(g.group) || "Team #" + g.group };
    if (cfg.groupBy === "key") {
      const key = keyById.get(g.group);
      return { label: key ? key.name : "Key #" + g.group, sub: key ? teamName.get(String(key.team_id)) : "" };
    }
    if (cfg.groupBy === "day") return { label: fmtDay(g.group, true), short: fmtDay(g.group) };
    return { label: g.group };
  };

  const pickedKeys = keys.filter((key) => !cfg.teamId || String(key.team_id) === cfg.teamId);
  const filters = h(
    "div",
    { class: "card filters" },
    h("div", { class: "filter-row" }, h("div", { class: "filter-label" }, "Period"), rangeBar(cfg)),
    h(
      "div",
      { class: "filter-row" },
      h("div", { class: "filter-label" }, "Break down by"),
      h("div", {}, segmented(GROUPS.map(([id, text]) => [id, text]), cfg.groupBy, (id) => {
        cfg.groupBy = id;
        render();
      }, "Break down by"), h("p", { class: "muted" }, "Showing " + groupInfo[2] + ".")),
    ),
    h(
      "div",
      { class: "filter-row" },
      h("div", { class: "filter-label" }, "Only include", h("small", {}, "optional")),
      h(
        "div",
        { class: "filter-controls" },
        (() => {
          const el = select("team", [["", "All teams"], ...teams.map((team) => [team.id, team.name])], cfg.teamId);
          el.setAttribute("aria-label", "Team");
          el.addEventListener("change", () => {
            cfg.teamId = el.value;
            render();
          });
          return el;
        })(),
        (() => {
          const el = select("key", [["", "All keys"], ...pickedKeys.map((key) => [key.id, key.name])], cfg.keyId);
          el.setAttribute("aria-label", "Key");
          el.addEventListener("change", () => {
            cfg.keyId = el.value;
            render();
          });
          return el;
        })(),
        h("button", {
          type: "button",
          class: "ghost",
          onclick: () => {
            Object.assign(cfg, { preset: "month", from: "", to: "", groupBy: "model", teamId: "", keyId: "" });
            render();
          },
        }, "Reset filters"),
      ),
    ),
  );

  const strong = (text) => h("strong", {}, text);
  const teamText = cfg.teamId ? [" for team ", strong(teamName.get(cfg.teamId) || cfg.teamId)] : [" for all teams"];
  const keyText = cfg.keyId ? [", key ", strong((keyById.get(cfg.keyId) || { name: cfg.keyId }).name)] : [];
  const summary = h("div", { class: "summary-line" }, "Showing ", strong(rangeText(range)), teamText, keyText, ", grouped by ", strong(groupInfo[1].toLowerCase()), ".");

  // chart
  const m = MEASURES[cfg.measure];
  const measureControl = segmented(MEASURE_OPTIONS, cfg.measure, (id) => {
    cfg.measure = id;
    render();
  }, "Measure");
  let chart;
  let sorted = report.groups;
  if (cfg.groupBy === "day") {
    const days = fillDays(report.groups, range);
    sorted = days;
    chart = columnChart({ items: days.map((g) => ({ label: labelOf(g).short, tipTitle: labelOf(g).label, parts: [m.get(g)] })), series: [{ name: m.label, cls: m.cls }], fmt: m.fmt, axisFmt: m.axis });
  } else {
    sorted = [...report.groups].sort((a, b) => m.get(b) - m.get(a));
    const shown = sorted.filter((g) => m.get(g) > 0).slice(0, 15);
    const max = Math.max(1, ...shown.map((g) => m.get(g)));
    chart = shown.length
      ? hbars(
          shown.map((g) => {
            const info = labelOf(g);
            return { label: info.label, sub: info.sub, total: m.get(g), shown: m.fmt(m.get(g)), parts: [{ value: m.get(g), cls: m.cls, tip: [info.label, [{ cls: m.cls, value: m.fmt(m.get(g)), name: m.label }, { value: num(g.requests), name: "requests" }, { value: usd(g.cost_micro_usd), name: "spend" }]] }] };
          }),
          max,
        )
      : empty("Nothing to show for this measure in this period.");
  }
  const chartTitle = m.label + (cfg.groupBy === "day" ? " per day" : " by " + groupInfo[1].toLowerCase());

  const tableRows = sorted.map((g) => {
    const info = labelOf(g);
    return [info.sub ? h("div", {}, h("span", { class: "name" }, info.label), h("div", {}, h("small", {}, info.sub))) : info.label, num(g.requests), num(g.errors), num(g.total_tokens), usd(g.cost_micro_usd), usd(g.saved_micro_usd), num(g.cache_hits), g.avg_latency_ms === null ? "—" : num(g.avg_latency_ms) + " ms"];
  });

  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Usage"), h("p", { class: "muted" }, "Pick a period and how to split it; the page updates as you click."))));
  root.append(filters, summary, totalsTiles(report.totals, null, null));
  root.append(h("div", { class: "section" }, chartCard({ title: chartTitle, controls: measureControl, chart, twin: null })));
  root.append(h("div", { class: "section" }, h("div", { class: "section-head" }, h("h2", {}, "Details")), table([groupInfo[1], "Requests", "Errors", "Tokens", "Spend", "Saved", "Cache hits", "Avg latency"], tableRows, { numeric: true, empty: "No requests in this period." })));
}

/* ---------- Models (read-only) ---------- */

const KNOWN_MODEL_FIELDS = ["id", "provider", "upstream_model", "input_usd_per_million", "output_usd_per_million", "cached_input_usd_per_million", "fallbacks", "timeout_seconds"];

function extrasOf(item, skip) {
  const lines = Object.entries(item)
    .filter(([name, value]) => !skip.includes(name) && value !== null && value !== undefined && value !== "" && !(Array.isArray(value) && !value.length))
    .map(([name, value]) => kv(name, typeof value === "object" ? JSON.stringify(value) : String(value)));
  return lines.length ? h("div", {}, lines) : null;
}

function describeRule(rule) {
  const conditions = [];
  if (rule.prompt_tokens_over !== null && rule.prompt_tokens_over !== undefined) conditions.push("the prompt is over " + num(rule.prompt_tokens_over) + " tokens");
  if (rule.has_images) conditions.push("it contains images");
  if (rule.has_tools) conditions.push("it uses tools");
  if (rule.wants_json) conditions.push("it asks for JSON");
  const known = ["use", "prompt_tokens_over", "has_images", "has_tools", "wants_json"];
  for (const [name, value] of Object.entries(rule)) if (!known.includes(name) && value !== null && value !== false && value !== undefined) conditions.push(name + " = " + value);
  return conditions.length ? "If " + conditions.join(" and ") : "Always";
}

async function viewModels(root) {
  const catalog = await loadCatalog();
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Models"), h("p", { class: "muted" }, "Read-only. Models and prices live in models.toml, provider keys in the environment; restart the gateway after changing them."))));
  if (!catalog) {
    root.append(h("div", { class: "notice" }, "This gateway does not list its models to the admin page. Models are defined in models.toml; see the README."));
    return;
  }
  const hasExtras = catalog.models.some((m) => extrasOf(m, KNOWN_MODEL_FIELDS));
  const price = (value) => (value === null || value === undefined ? "—" : "$" + value);
  root.append(
    h("div", { class: "section" }, h("div", { class: "section-head" }, h("h2", {}, "Providers")), h("div", {}, catalog.providers.length ? catalog.providers.map((name) => chip(name + " · key found", "good")) : chip("No provider key found", "bad"))),
  );
  root.append(
    h(
      "div",
      { class: "section" },
      h("div", { class: "section-head" }, h("h2", {}, "Models", h("span", { class: "count" }, String(catalog.models.length))), h("small", {}, "Prices are in USD per million tokens")),
      table(
        ["Model", "Sent to the provider as", "Price", "Fallbacks, in order", "Timeout"].concat(hasExtras ? ["Other"] : []),
        catalog.models.map((m) => {
          const cells = [
            h("div", {}, h("div", { class: "name" }, m.id), h("div", {}, chip(m.provider, catalog.providers.includes(m.provider) ? "" : "bad"), catalog.providers.includes(m.provider) ? null : chip("no key", "bad"))),
            h("span", { class: "mono" }, m.upstream_model || "—"),
            h("div", {}, kv("Input", price(m.input_usd_per_million)), kv("Output", price(m.output_usd_per_million)), m.cached_input_usd_per_million !== null && m.cached_input_usd_per_million !== undefined ? kv("Cached in", price(m.cached_input_usd_per_million)) : null),
            m.fallbacks && m.fallbacks.length ? h("div", {}, m.fallbacks.map((id, i) => h("span", {}, i ? h("span", { class: "arrow" }, "→") : null, h("span", { class: "chip model" }, id)))) : h("span", { class: "muted" }, "None"),
            m.timeout_seconds ? m.timeout_seconds + " s" : h("span", { class: "muted" }, "Default"),
          ];
          if (hasExtras) cells.push(extrasOf(m, KNOWN_MODEL_FIELDS) || h("span", { class: "muted" }, "—"));
          return cells;
        }),
        { empty: "No models are defined." },
      ),
    ),
  );
  root.append(
    h(
      "div",
      { class: "section" },
      h("div", { class: "section-head" }, h("h2", {}, "Aliases", h("span", { class: "count" }, String((catalog.aliases || []).length))), h("small", {}, "A request for an alias goes to the first rule that matches, otherwise to the default")),
      table(
        ["Alias", "Default model", "How it chooses"],
        (catalog.aliases || []).map((alias) => {
          const rules = alias.rules || [];
          return [
            h("span", { class: "name" }, alias.name),
            h("span", { class: "chip model" }, alias.default),
            rules.length
              ? h("div", {}, rules.map((rule) => h("div", { class: "rule" }, h("span", { class: "muted" }, describeRule(rule) + " "), h("span", { class: "arrow" }, "→"), h("span", { class: "chip model" }, rule.use))), h("div", { class: "rule" }, h("span", { class: "muted" }, "Otherwise "), h("span", { class: "arrow" }, "→"), h("span", { class: "chip model" }, alias.default)))
              : h("span", { class: "muted" }, "Always uses the default model"),
          ];
        }),
        { empty: "No aliases are defined." },
      ),
    ),
  );
}

/* ---------- Cache ---------- */

async function viewCache(root) {
  const [teams, report] = await Promise.all([api("GET", "/admin/teams"), api("GET", "/admin/usage?group_by=model")]);
  const totals = report.totals;
  const lookups = totals.cache_hits + totals.cache_misses;
  async function purge(teamId) {
    const scope = teamId ? "this team's" : "every team's";
    if (!confirm("Remove " + scope + " cached answers now? The next identical request goes to the provider again.")) return;
    const result = await api("DELETE", "/admin/cache" + (teamId ? "?team_id=" + teamId : ""));
    toast("Removed " + result.deleted + " cached " + (result.deleted === 1 ? "answer" : "answers"));
  }
  const picker = select("team", teams.map((team) => [team.id, team.name]));
  root.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Cache"), h("p", { class: "muted" }, "This month so far"))));
  root.append(
    h(
      "div",
      { class: "tiles" },
      statTile({ label: "Cache hit rate", value: ratio(totals.cache_hits, lookups), cls: "c3", iconName: "cache", note: lookups ? num(totals.cache_hits) + " hits · " + num(totals.cache_misses) + " misses" : "No cacheable requests yet" }),
      statTile({ label: "Saved by cache", value: usd(totals.saved_micro_usd), cls: "c1", iconName: "spend", note: num(totals.cached_prompt_tokens) + " cached prompt tokens" }),
      statTile({ label: "Idempotent replays", value: num(totals.idempotent_replays), cls: "c7", iconName: "requests", note: "Repeats answered from the saved result" }),
    ),
  );
  root.append(
    h(
      "div",
      { class: "card" },
      h("h3", {}, "Clear cached answers"),
      h("p", { class: "muted" }, "Answers are cached only for keys with caching switched on, and only for requests with temperature 0. They expire by themselves; purge them if you need them gone now."),
      h(
        "div",
        { class: "rangebar" },
        h("button", { type: "button", class: "danger", onclick: guard(() => purge(null)) }, "Purge everything"),
        teams.length ? h("span", { class: "muted" }, "or only one team:") : null,
        teams.length ? picker : null,
        teams.length ? h("button", { type: "button", class: "ghost", onclick: guard(() => purge(picker.value)) }, "Purge this team") : null,
      ),
    ),
  );
}

/* ---------- API docs ----------
   The data is in docs.js. Nothing here needs the admin key or the network, so the tab also works
   before the key is entered. Text is drawn with textContent only, like everything else. */

const AUTH_NAME = { gateway: "Gateway key", admin: "Admin key", none: "No key" };

// text with `code` between backticks becomes text and <code> nodes
function rich(text) {
  return String(text)
    .split("`")
    .map((part, index) => (index % 2 ? h("code", {}, part) : part));
}

// the columns listed in codeCols are drawn as code (a lone dash stays plain text)
function docTable(headers, rows, codeCols) {
  const asCode = codeCols || [];
  return h(
    "div",
    { class: "table-wrap doc-table" },
    h(
      "table",
      {},
      h("thead", {}, h("tr", {}, headers.map((title) => h("th", {}, title)))),
      h(
        "tbody",
        {},
        rows.map((row) =>
          h("tr", {}, row.map((cell, index) => h("td", {}, asCode.includes(index) && cell !== "—" && cell !== "" ? h("code", {}, cell) : rich(cell)))),
        ),
      ),
    ),
  );
}

function codeBlock(text, label) {
  const body = text.replaceAll("{{origin}}", location.origin);
  return h(
    "div",
    { class: "codeblock" },
    h("div", { class: "codebar" }, h("span", {}, label), h("button", { type: "button", class: "ghost small", onclick: () => copy(body) }, "Copy")),
    h("pre", {}, body),
  );
}

function docSection(title, ...content) {
  return h("div", { class: "doc-sec" }, h("h4", {}, title), content);
}

function endpointCard(ep) {
  const parts = [];
  if (ep.headers) parts.push(docSection("Headers", docTable(["Name", "Required", "Description"], ep.headers, [0])));
  if (ep.params) parts.push(docSection("Path parameters", docTable(["Name", "Type", "Required", "Description"], ep.params, [0, 1])));
  if (ep.query) parts.push(docSection("Query parameters", docTable(["Name", "Type", "Required", "Description"], ep.query, [0, 1])));
  if (ep.body) parts.push(docSection("Body (JSON)", docTable(["Field", "Type", "Required", "Description"], ep.body, [0, 1])));
  for (const reply of ep.responses || []) {
    parts.push(docSection("Response " + reply.status, h("p", {}, rich(reply.text)), reply.example ? codeBlock(reply.example, "JSON") : null));
  }
  if (ep.errors) parts.push(docSection("Errors", docTable(["Status", "Code", "When"], ep.errors, [1])));
  if (ep.example) parts.push(docSection("Example", codeBlock(ep.example, "curl")));
  return h(
    "article",
    { class: "endpoint", id: "doc-" + ep.id, "data-doc": ep.id },
    h("header", { class: "ep-head" }, h("span", { class: "method m-" + ep.method.toLowerCase() }, ep.method), h("code", { class: "ep-path" }, ep.path), chip(AUTH_NAME[ep.auth])),
    h("h3", {}, ep.title),
    h("p", { class: "ep-summary" }, rich(ep.summary)),
    ep.notes ? h("ul", { class: "ep-notes" }, ep.notes.map((note) => h("li", {}, rich(note)))) : null,
    parts,
  );
}

function scrollToDoc() {
  const id = location.hash.split("/")[1];
  const target = id && document.getElementById("doc-" + id);
  if (target) target.scrollIntoView({ block: "start" });
  else window.scrollTo(0, 0);
}

// shows only the parts of the page that contain the typed words
function filterDocs(root, links, text) {
  const query = text.trim().toLowerCase();
  let visible = 0;
  for (const part of root.querySelectorAll("[data-doc]")) {
    if (!part.dataset.search) part.dataset.search = part.textContent.toLowerCase();
    const match = !query || part.dataset.search.includes(query);
    part.hidden = !match;
    if (links.has(part.dataset.doc)) links.get(part.dataset.doc).hidden = !match;
    if (match) visible += 1;
  }
  for (const group of root.querySelectorAll("[data-group]")) {
    const any = !query || group.querySelector("[data-doc]:not([hidden])");
    group.hidden = !any;
    if (links.has("group:" + group.dataset.group)) links.get("group:" + group.dataset.group).hidden = !any;
  }
  root.querySelector(".doc-none").hidden = visible > 0;
}

function viewDocs(root) {
  const links = new Map(); // what the contents list shows for each part, so a search can hide it
  const toc = h("nav", { class: "doc-toc", "aria-label": "Documentation contents" });
  const body = h("div", { class: "doc-body" });

  function tocLink(id, label, extra, title) {
    const link = h("a", { href: "#docs/" + id, title: title || null }, extra, label);
    links.set(id, link);
    toc.append(link);
  }

  const search = h("input", { type: "text", placeholder: "Search the docs", "aria-label": "Search the docs", autocomplete: "off", spellcheck: "false" });
  search.addEventListener("input", () => filterDocs(root, links, search.value));
  toc.append(search);

  body.append(h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "API documentation"), h("p", { class: "muted" }, "Every route, parameter, header and error of this gateway"))));

  // quick start
  tocLink("start", "Quick start");
  body.append(
    h(
      "section",
      { class: "card doc-block", id: "doc-start", "data-doc": "start" },
      h("h2", {}, "Quick start"),
      DOCS.intro.map((paragraph) => h("p", { class: "doc-intro" }, rich(paragraph))),
      h("h4", {}, "With curl"),
      codeBlock(DOCS.start, "shell"),
      h("h4", {}, "With the OpenAI Python SDK"),
      codeBlock(DOCS.python, "python"),
    ),
  );

  // the routes, by group
  for (const group of DOCS.groups) {
    const heading = h("h4", {}, group.title);
    links.set("group:" + group.id, heading);
    toc.append(heading);
    const wrapper = h("section", { class: "doc-group", id: "doc-" + group.id, "data-group": group.id }, h("h2", {}, group.title), h("p", { class: "muted" }, group.blurb));
    for (const ep of group.endpoints) {
      tocLink(ep.id, h("span", { class: "tp" }, ep.path), h("span", { class: "method m-" + ep.method.toLowerCase() }, ep.method), ep.method + " " + ep.path);
      wrapper.append(endpointCard(ep));
    }
    body.append(wrapper);
  }

  // reference tables
  toc.append(h("h4", {}, "Reference"));
  tocLink("headers", "Response headers");
  body.append(
    h("section", { class: "card doc-block", id: "doc-headers", "data-doc": "headers" }, h("h2", {}, "Response headers"), docTable(["Header", "When", "Meaning"], DOCS.headers, [0])),
  );

  tocLink("errors", "Errors");
  body.append(
    h(
      "section",
      { class: "card doc-block", id: "doc-errors", "data-doc": "errors" },
      h("h2", {}, "Errors"),
      codeBlock(DOCS.errorShape, "JSON"),
      h("ul", { class: "ep-notes" }, DOCS.errorNotes.map((note) => h("li", {}, rich(note)))),
      docTable(["Status", "Type", "Code", "When"], DOCS.errors, [1, 2]),
    ),
  );

  tocLink("config", "Environment variables");
  body.append(
    h(
      "section",
      { class: "card doc-block", id: "doc-config", "data-doc": "config" },
      h("h2", {}, "Environment variables"),
      h("p", { class: "muted" }, "Set in the environment or a .env file. Read once at startup: restart after changing them."),
      h("h4", {}, "Required"),
      docTable(["Variable", "Default", "Description"], DOCS.env.required, [0]),
      h("h4", {}, "Optional"),
      docTable(["Variable", "Default", "Description"], DOCS.env.optional, [0, 1]),
    ),
  );

  tocLink("models", "models.toml");
  const models = DOCS.models;
  body.append(
    h(
      "section",
      { class: "card doc-block", id: "doc-models", "data-doc": "models" },
      h("h2", {}, "models.toml"),
      h("p", { class: "muted" }, rich(models.intro)),
      h("h4", {}, "[[models]]"),
      docTable(["Field", "Type", "Required", "Description"], models.model, [0, 1]),
      h("h4", {}, "[[aliases]]"),
      docTable(["Field", "Type", "Required", "Description"], models.alias, [0, 1]),
      h("h4", {}, "[[aliases.rules]]"),
      docTable(["Field", "Type", "Required", "Description"], models.rule, [0, 1]),
      h("p", { class: "doc-intro" }, rich(models.ruleNote)),
      h("h4", {}, "How cost is worked out"),
      codeBlock(models.cost, "text"),
    ),
  );

  body.append(h("div", { class: "empty doc-none", hidden: true }, "Nothing matches that search."));
  body.append(
    h(
      "p",
      { class: "muted doc-foot" },
      "Longer guides (how limits, caching, retries and the circuit breaker work, operations, and the metrics list) are in the ",
      h("a", { href: DOCS.github, target: "_blank", rel: "noopener noreferrer" }, "docs folder on GitHub"),
      ".",
    ),
  );

  root.append(h("div", { class: "docs" }, toc, body));
}

/* ---------- routing ---------- */

const VIEWS = { dashboard: viewDashboard, keys: viewKeys, usage: viewUsage, models: viewModels, cache: viewCache, docs: viewDocs };

// "#docs/update-key" is the docs page, scrolled to the "update-key" part
function currentView() {
  const name = location.hash.slice(1).split("/")[0];
  return VIEWS[name] ? name : "dashboard";
}

async function render() {
  const name = currentView();
  for (const link of document.querySelectorAll("#tabs a")) {
    link.classList.toggle("active", link.dataset.view === name);
  }
  hideTip();
  const main = $("#main");
  if (name === "docs" && main.querySelector(".docs")) {
    scrollToDoc(); // already showing: just jump to the part named in the address
    return;
  }
  if (!state.key && name !== "docs") {
    main.classList.remove("loading");
    main.replaceChildren(
      h("div", { class: "view" }, h("div", { class: "card" }, h("h2", {}, "Enter the admin key"), h("p", {}, "Paste the gateway's ADMIN_API_KEY into the box at the bottom left and press Unlock. It is kept in this tab only and disappears when you close it."))),
    );
    return;
  }
  const token = ++renderToken;
  main.classList.add("loading");
  const section = h("section", { class: "view" });
  try {
    await VIEWS[name](section);
  } catch (error) {
    if (error.status === 401) return;
    section.replaceChildren(h("div", { class: "error" }, errText(error)));
  }
  if (token === renderToken) {
    main.replaceChildren(section);
    main.classList.remove("loading");
    if (name === "docs") scrollToDoc();
  }
}

$("#unlock").addEventListener("submit", unlock);
$("#clear").addEventListener("click", lock);
window.addEventListener("hashchange", render);
showLock();
render();
checkReady();
setInterval(checkReady, 30000);