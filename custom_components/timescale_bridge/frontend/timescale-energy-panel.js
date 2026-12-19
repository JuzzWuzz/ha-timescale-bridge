import { openMeterEditor } from "./meter-editor.js";
import { createCalendar } from "./energy-calendar.js";

// Electricity meters report Wh. All displayed periods use the same 30-minute delta series.
const HALF_HOUR = 1_800_000;
const DAY = 48 * HALF_HOUR;
const ZONE = "Africa/Johannesburg";
const formatNumber = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 });
const formatDay = new Intl.DateTimeFormat(undefined, {
  day: "numeric",
  month: "short",
  year: "numeric",
  timeZone: ZONE,
});
const clock = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
  timeZone: ZONE,
});
const colors = ["#3878bf", "#dc8c37", "#008878", "#ac619d", "#7165ac", "#9a7147"];
function displayEnergy({ wh, complete }) {
  if (wh === null) return "No data";
  const energy = formatNumber.format(wh / 1000) + " kWh";
  return complete ? energy : energy + " · Partial";
}
const isoDay = (time) => new Date(time).toISOString().slice(0, 10);
let calendarZone;
let calendarFormatter;
const today = (zone) => {
  if (calendarZone !== zone) {
    calendarZone = zone;
    calendarFormatter = new Intl.DateTimeFormat("en", {
      timeZone: zone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    });
  }
  const parts = calendarFormatter.formatToParts(Date.now());
  const part = (type) => parts.find((p) => p.type === type).value;
  return [part("year"), part("month"), part("day")].join("-");
};

function dateRange(day, period, offset = 0) {
  // Calendar arithmetic on date-only values. The bridge zone uses UTC+02 throughout its API range.
  const date = new Date(day + "T00:00:00Z");
  if (!Number.isFinite(+date)) throw new Error("Choose a valid date.");
  if (period === "month") {
    date.setUTCDate(1);
    date.setUTCMonth(date.getUTCMonth() + offset);
  } else if (period === "week") {
    date.setUTCDate(date.getUTCDate() - ((date.getUTCDay() + 6) % 7) + 7 * offset);
  } else {
    date.setUTCDate(date.getUTCDate() + offset);
  }
  const first = isoDay(date);
  if (period === "month") date.setUTCMonth(date.getUTCMonth() + 1);
  else date.setUTCDate(date.getUTCDate() + (period === "week" ? 7 : 1));
  const midnight = (day) => Date.parse(day + "T00:00:00+02:00");
  return { first, start: midnight(first), end: midnight(isoDay(date)) };
}

function meterTree(response) {
  if (response?.api_version !== 1 || !Array.isArray(response.meters)) {
    throw new Error("The bridge returned an unsupported meter configuration.");
  }
  const byId = new Map();
  for (const { series_id: id, label, parent_id: parent } of response.meters) {
    if (
      !Number.isSafeInteger(id) ||
      id <= 0 ||
      byId.has(id) ||
      typeof label !== "string" ||
      !label.trim()
    ) {
      throw new Error("Check the configured meter IDs and names in Timescale Bridge.");
    }
    byId.set(id, { id, label, parent, children: [], values: [] });
  }
  const roots = [];
  for (const meter of byId.values()) {
    if (meter.parent === null) roots.push(meter);
    else if (byId.has(meter.parent)) byId.get(meter.parent).children.push(meter);
    else throw new Error("A configured meter is missing its upstream meter.");
  }
  const rows = [];
  const visit = (meter, depth) => {
    rows.push({ meter, depth });
    for (const child of meter.children) visit(child, depth + 1);
  };
  for (const root of roots) visit(root, 0);
  if (rows.length !== byId.size)
    throw new Error("The configured meters contain a circular connection.");
  return { roots, rows, meters: [...byId.values()] };
}

async function readEnergy(hass, meters, range, current) {
  // Daily chunks preserve the bridge's historical delta semantics at every display scale.
  // Request batches sequentially to respect both the 8-series and active-request limits.
  const closedEnd = Math.max(
    range.start,
    Math.min(range.end, Math.floor(Date.now() / HALF_HOUR) * HALF_HOUR),
  );
  for (let start = range.start; start < closedEnd; start += DAY) {
    const end = Math.min(start + DAY, closedEnd);
    const length = (end - start) / HALF_HOUR;
    for (let i = 0; i < meters.length; i += 8) {
      if (!current()) return;
      const batch = meters.slice(i, i + 8);
      const data = await hass.callWS({
        type: "timescale_bridge/query",
        series_ids: batch.map((m) => m.id),
        preset: "day",
        start: new Date(start).toISOString(),
        end: new Date(end).toISOString(),
      });
      if (!current()) return;
      if (
        data?.api_version !== 1 ||
        data.resolution !== "30m" ||
        Date.parse(data.start) !== start ||
        Date.parse(data.end) !== end ||
        !Array.isArray(data.series) ||
        data.series.length !== batch.length
      ) {
        throw new Error("The bridge returned an unexpected time window or resolution.");
      }
      for (const meter of batch) {
        const series = data.series.find((row) => row.id === meter.id);
        if (series?.points?.length !== length || series?.coverage?.length !== length) {
          throw new Error("The bridge returned a different set of meter readings.");
        }
        series.points.forEach(([time, value], j) => {
          if (time !== start + j * HALF_HOUR)
            throw new Error("The meter readings are out of alignment.");
          const coverage = series.coverage[j];
          meter.values.push(
            ["observed", "partial"].includes(coverage?.state) &&
              coverage.sample_count > 0 &&
              coverage.live === false &&
              coverage.clipped === false &&
              Number.isFinite(value)
              ? { wh: value, complete: coverage.state === "observed" }
              : null,
          );
        });
      }
    }
  }
  return closedEnd;
}

// Completeness is relative to the full calendar window, including open slots.
function subtotal(readings, expected = readings.length) {
  let wh = null;
  let complete = readings.length === expected && expected > 0;
  for (const reading of readings) {
    if (reading && reading.wh !== null) wh = (wh ?? 0) + reading.wh;
    if (!reading?.complete) complete = false;
  }
  return { wh, complete };
}

function residual(meter, expected) {
  let over = false;
  const readings = meter.values.map((parent, index) => {
    const children = meter.children.map((child) => child.values[index]);
    if (!parent?.complete || children.some((child) => !child?.complete)) return null;
    const wh = parent.wh - children.reduce((sum, child) => sum + child.wh, 0);
    if (wh < -1e-8) over = true;
    return { wh, complete: true };
  });
  return { ...subtotal(readings, expected), over };
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(label, action, symbol = label) {
  const node = element("button", symbol);
  node.type = "button";
  node.title = label;
  node.setAttribute("aria-label", label);
  node.addEventListener("click", action);
  return node;
}

function select(label, values, selected, onChange) {
  const wrapper = element("label", label);
  const input = element("select");
  input.setAttribute("aria-label", label);
  for (const [value, text] of values) input.add(new Option(text, value));
  input.value = selected;
  input.addEventListener("change", () => onChange(input.value));
  wrapper.append(input);
  return wrapper;
}

class TimescaleEnergyPanel extends HTMLElement {
  constructor() {
    super();
    const shadow = this.attachShadow({ mode: "open" });
    const style = element("link");
    style.rel = "stylesheet";
    style.href = new URL("./timescale-energy.css", import.meta.url).href;
    this.header = element("header");
    this.main = element("main");
    this.footer = element("footer");
    shadow.append(style, this.header, this.main, this.footer);
    this.period = "day";
    this.bucket = 2;
    this.generation = 0;
  }

  get siteToday() {
    return today(this.ha?.config?.time_zone || ZONE);
  }

  get day() {
    return this.selectedDay || this.siteToday;
  }

  connectedCallback() {
    // Keep deliberate selections on reload and browser history entries. A plain
    // sidebar link opens today's Day view in the Home Assistant site timezone.
    const params = new URLSearchParams(location.search);
    const period = params.get("period");
    this.period = ["day", "week", "month"].includes(period) ? period : "day";
    this.bucket = this.period === "day" ? 2 : 48;
    this.controls();
    this.date.value = params.get("date") || "";
    this.selectedDay = this.date.validity.rangeUnderflow ? null : this.date.value || null;
    this.load();
  }

  saveSelection() {
    const url = new URL(location.href);
    if (this.selectedDay) url.searchParams.set("date", this.selectedDay);
    else url.searchParams.delete("date");
    if (this.period === "day") url.searchParams.delete("period");
    else url.searchParams.set("period", this.period);
    history.replaceState(history.state, "", url);
  }

  disconnectedCallback() {
    this.closeMeterEditor?.();
    this.dockEvents?.abort();
    this.generation++;
    this.stopMotion?.();
  }
  set hass(value) {
    const changed =
      this.ha?.connection !== value?.connection ||
      this.ha?.connected !== value?.connected ||
      !this.ha;
    this.ha = value;
    if (this.configureMeters) this.configureMeters.hidden = !value?.user?.is_admin;
    if (this.menu) this.menu.hass = value;
    if (this.isConnected && this.date && (changed || this.date.max !== this.siteToday))
      this.load();
  }
  set narrow(value) {
    this.toggleAttribute("narrow", Boolean(value));
    if (this.menu) this.menu.narrow = Boolean(value);
  }

  controls() {
    this.menu = element("ha-menu-button");
    this.menu.hass = this.ha;
    this.menu.narrow = this.hasAttribute("narrow");
    const title = element("div", undefined, "title");
    title.append(this.menu, element("h1", "Timescale Energy"));
    const controls = element("ha-card", undefined, "controls");
    controls.setAttribute("role", "navigation");
    controls.setAttribute("aria-label", "Energy period navigation");
    const icon = (name) => {
      const node = element("ha-icon");
      node.setAttribute("icon", "mdi:" + name);
      node.setAttribute("aria-hidden", "true");
      return node;
    };
    const changeDay = (direction) => {
      this.selectedDay = dateRange(this.day, this.period, direction).first;
      this.saveSelection();
      this.load();
    };
    const date = element("input");
    this.date = date;
    date.type = "date";
    date.setAttribute("aria-label", "Date");
    date.min = "1970-01-02";
    date.max = this.siteToday;
    date.value = this.day;
    const picker = element("button");
    picker.type = "button";
    picker.className = "date-picker";
    this.picker = picker;
    this.dateTitle = element("span", undefined, "date-title");
    picker.append(icon("calendar-month"), this.dateTitle);
    const calendar = createCalendar(picker, date, () => this.siteToday, (day) => {
      this.selectedDay = day;
      this.saveSelection();
      this.load();
    });
    const goNow = () => {
      this.selectedDay = null;
      this.saveSelection();
      this.load();
    };
    const now = button("Now", goNow);
    now.className = "now";
    const prev = button("Previous period", () => changeDay(-1));
    const next = button("Next period", () => changeDay(1));
    prev.replaceChildren(icon("chevron-left"));
    next.replaceChildren(icon("chevron-right"));
    this.next = next;
    this.prev = prev;

    const more = element("details", undefined, "more");
    const trigger = element("summary");
    trigger.setAttribute("aria-label", "More period options");
    trigger.title = "More period options";
    trigger.append(icon("dots-vertical"));
    const choices = element("fieldset");
    choices.append(element("legend", "Period"));
    const close = () => {
      more.open = false;
      trigger.focus();
    };
    for (const period of ["day", "week", "month"]) {
      const label = element("label");
      const input = element("input");
      input.type = "radio";
      input.name = "period";
      input.checked = period === this.period;
      input.addEventListener("change", () => {
        this.period = period;
        this.bucket = period === "day" ? 2 : 48;
        this.saveSelection();
        this.load();
      });
      label.append(input, period[0].toUpperCase() + period.slice(1));
      choices.append(label);
    }
    const menuNow = button("Now", () => {
      goNow();
      close();
    });
    menuNow.className = "menu-now";
    choices.append(menuNow);
    choices.addEventListener("click", (event) => {
      if (event.target instanceof HTMLInputElement) close();
    });
    more.append(trigger, choices);
    more.addEventListener("keydown", (event) => {
      if (more.open && event.key === "Escape") {
        event.preventDefault();
        close();
      }
    });
    more.addEventListener("focusout", (event) => {
      if (!more.contains(event.relatedTarget)) more.open = false;
    });
    this.dockEvents = new AbortController();
    document.addEventListener("pointerdown", (event) => {
      if (!event.composedPath().includes(more)) more.open = false;
    }, { capture: true, signal: this.dockEvents.signal });
    controls.append(picker, now, prev, next, more, calendar);
    this.configureMeters = button("Configure meters", () => {
      this.closeMeterEditor = openMeterEditor(this, this.configureMeters);
    });
    this.configureMeters.hidden = !this.ha?.user?.is_admin;
    const actions = element("div", undefined, "header-actions");
    actions.append(this.configureMeters, button("Refresh", () => this.load()));
    this.header.replaceChildren(title, actions);
    this.footer.replaceChildren(controls);
  }

  message(title, detail) {
    this.stopMotion?.();
    this.view = null;
    this.data = null;
    const card = element("section", undefined, "card message");
    card.setAttribute("role", "status");
    card.append(element("h2", title), element("p", detail));
    this.main.replaceChildren(card);
  }

  async load() {
    this.date.max = this.siteToday;
    if (this.ha?.config && this.selectedDay > this.date.max) this.selectedDay = null;
    this.date.value = this.day;
    const range = dateRange(this.day, this.period);
    const options = this.period === "month" ? { month: "long" } : { day: "numeric", month: "short" };
    if (this.period === "day") options.weekday = "short";
    if (this.day.slice(0, 4) !== this.siteToday.slice(0, 4)) options.year = "numeric";
    const formatter = new Intl.DateTimeFormat(this.ha?.locale?.language, { ...options, timeZone: ZONE });
    this.dateTitle.textContent = this.period === "week"
      ? formatter.formatRange(range.start, range.end - 1) : formatter.format(range.start);
    this.picker.dataset.day = this.day;
    this.picker.setAttribute("aria-label", "Choose date, " + this.dateTitle.textContent);
    this.next.disabled = dateRange(this.day, this.period, 1).first > this.date.max;
    this.prev.disabled = dateRange(this.day, this.period, -1).first < this.date.min;
    const generation = ++this.generation;
    const current = () => this.isConnected && generation === this.generation;
    if (!this.ha?.connected) {
      this.message("Waiting for Home Assistant", "Readings will load when connected.");
      return;
    }
    if (this.view) {
      const previous = this.data.range;
      const shown = formatDay.formatRange(previous.start, previous.end - 1);
      const requested = formatDay.formatRange(range.start, range.end - 1);
      this.view.caption.textContent = "Showing " + shown + " · Loading " + requested + "…";
      this.view.groupBy.disabled = true;
      this.view.svg.setAttribute("aria-busy", "true");
    } else {
      this.message("Loading electricity usage…", "Reading your configured meters.");
    }
    try {
      const topology = await this.ha.callWS({ type: "timescale_bridge/topology" });
      if (!current()) return;
      const tree = meterTree(topology);
      if (!tree.roots.length) {
        this.message(
          "No electricity meters configured",
          "Open Settings → Devices & services → Timescale Bridge → Configure to add a grid feed.",
        );
        return;
      }
      const closedEnd = await readEnergy(this.ha, tree.meters, range, current);
      if (!current()) return;
      this.data = { tree, range, closedEnd, period: this.period };
      this.renderData();
    } catch (error) {
      if (current())
        this.message(
          "Electricity usage unavailable",
          error instanceof Error
            ? error.message
            : "Check the bridge connection and meter configuration, then select Refresh.",
        );
    }
  }

  renderData() {
    const { tree, range, closedEnd } = this.data;
    const summary = element("section", undefined, "card");
    const bounds = formatDay.formatRange(range.start, range.end - 1);
    summary.append(
      element("div", bounds + " · " + ZONE, "dates"),
      element("h2", "Electricity usage"),
    );
    const expected = (range.end - range.start) / HALF_HOUR;
    const amount = subtotal(tree.roots.map((m) => subtotal(m.values, expected)));
    summary.append(element("strong", displayEnergy(amount), "headline"));
    const captions = ["Total across independent grid feeds."];
    if (closedEnd < range.end)
      captions.push(
        closedEnd > range.start
          ? "Closed intervals through " +
              formatDay.format(closedEnd - 1) +
              " " +
              clock.format(closedEnd) +
              "."
          : "Waiting for the first interval to close.",
      );
    if (!amount.complete && amount.wh !== null)
      captions.push("Partial totals include only measured usage.");
    summary.append(element("p", captions.join(" ")));
    const sources = element("section", undefined, "card");
    sources.append(element("h2", "Meter breakdown"));
    const feedResidual = subtotal(tree.roots.map((m) => residual(m, expected)));
    sources.append(element("p", "Untracked at grid feeds: " + displayEnergy(feedResidual)));
    const table = element("table");
    const head = table.createTHead().insertRow();
    for (const name of ["Meter", "Usage", "Untracked"]) head.append(element("th", name));
    const body = table.createTBody();
    let mismatch = false;
    for (const { meter, depth } of tree.rows) {
      const row = body.insertRow();
      const name = element("th", meter.label);
      name.scope = "row";
      name.style.paddingInlineStart = 0.45 + depth * 0.85 + "rem";
      name.append(
        element(
          "small",
          depth ? "Under " + tree.meters.find((m) => m.id === meter.parent).label : "Grid feed",
        ),
      );
      const remainder = residual(meter, expected);
      row.append(
        name,
        element("td", displayEnergy(subtotal(meter.values, expected))),
        element("td", meter.children.length || !depth ? displayEnergy(remainder) : "—"),
      );
      if (remainder.over) {
        row.className = "warning";
        mismatch = true;
      }
    }
    sources.append(
      table,
      element("p", "Untracked uses intervals with complete readings for the meter and every direct downstream meter."),
    );
    if (mismatch)
      sources.append(
        element("p", "Downstream usage exceeds its parent in one or more intervals.", "warning"),
      );
    if (!this.view) {
      const card = element("section", undefined, "card");
      const head = element("div", undefined, "card-head");
      const group = select("Group by", [[1, "Half hour"], [2, "Hour"], [48, "Day"]],
        this.bucket, (value) => {
          this.bucket = Number(value);
          this.renderData();
        });
      const caption = element("p", undefined, "chart-period");
      caption.setAttribute("role", "status");
      const legend = element("div");
      head.append(element("h2", "Grid usage"), group);
      card.append(head, caption, legend);
      this.view = { card, caption, groupBy: group.querySelector("select"), legend };
      this.main.replaceChildren(summary, card, sources);
    } else {
      this.view.summary.replaceWith(summary);
      this.view.sources.replaceWith(sources);
    }
    const view = this.view;
    view.summary = summary;
    view.sources = sources;
    view.groupBy.disabled = false;
    view.groupBy.value = this.bucket;
    view.caption.textContent = bounds;
    const [next, ...details] = usageChart(tree.roots, range, this.bucket, closedEnd);
    const topology = JSON.stringify(tree.rows.map(({ meter }) => [meter.id, meter.parent]));
    const animate = view.period === "day" && this.data.period === "day" &&
      view.date !== range.first && view.bucket === this.bucket && view.topology === topology &&
      !matchMedia("(prefers-reduced-motion: reduce)").matches;
    this.stopMotion?.();
    if (animate) {
      this.stopMotion = transitionDayChart(view.svg, next);
    } else {
      if (view.svg) view.svg.replaceWith(next);
      else view.legend.before(next);
      view.svg = next;
      this.stopMotion = null;
    }
    view.svg.removeAttribute("aria-busy");
    view.legend.replaceChildren(...details);
    Object.assign(view, { date: range.first, period: this.data.period, bucket: this.bucket, topology });
  }
}

const PLOT_HEIGHT = 120;
const PLOT_BASE = 8 + PLOT_HEIGHT;

function usageChart(roots, range, size, closedEnd) {
  const groups = [];
  const step = size * HALF_HOUR;
  let peak = 0;
  for (let time = range.start, i = 0; time < range.end; time += step, i += size) {
    const values = roots.map((meter) => {
      const readings = meter.values.slice(i, i + size);
      return subtotal(readings.map((r) => (r && r.wh < 0 ? null : r)), size);
    });
    const sum = subtotal(values);
    if (sum.wh !== null) peak = Math.max(peak, sum.wh);
    groups.push({ time, values, sum });
  }
  const width = 600;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const shape = (tag, attributes, text) => {
    const node = document.createElementNS(svg.namespaceURI, tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  svg.setAttribute("viewBox", "0 0 650 155");
  svg.setAttribute("role", "group");
  svg.setAttribute("aria-label", "Stacked grid usage in kilowatt-hours");
  const ceiling = peak || 1000;
  svg.dataset.ceiling = ceiling;
  for (const fraction of [0, 0.5, 1]) {
    const y = 8 + PLOT_HEIGHT * (1 - fraction);
    svg.append(
      shape("line", { x1: 44, x2: 644, y1: y, y2: y, class: "grid" }),
      shape(
        "text",
        { x: 38, y: y + 4, "text-anchor": "end", "data-tick": fraction },
        formatNumber.format((ceiling * fraction) / 1000),
      ),
    );
  }
  const label = (time) => (size === 48 ? formatDay.format(time) : clock.format(time));
  const barWidth = width / groups.length;
  let gaps = false;
  let partial = false;
  groups.forEach(({ time, values, sum }, i) => {
    const x = 44 + i * barWidth;
    const stamp = formatDay.format(time) + " " + clock.format(time);
    const open = time >= closedEnd;
    const status = open ? "Open interval" : displayEnergy(sum);
    const group = shape("g", { "data-slot": i * size, "aria-label": stamp + " · " + status, role: "group" });
    group.append(shape("title", {}, stamp + " · " + status));
    let y = PLOT_BASE;
    values.forEach((reading, j) => {
      if (reading.wh === null) return;
      const h = (PLOT_HEIGHT * reading.wh) / ceiling;
      y -= h;
      const rect = shape("rect", {
        "data-feed": roots[j].id,
        x,
        y,
        width: barWidth * 0.86,
        height: h,
        fill: colors[j % colors.length],
      });
      const description = roots[j].label + " · " + stamp + " · " + displayEnergy(reading);
      rect.append(shape("title", {}, description));
      group.append(rect);
    });
    let marker = "";
    if (sum.wh === null) {
      gaps ||= !open;
      if (!open && size === 48) marker = "×";
    } else {
      if (sum.wh === 0) marker = "0";
      if (!sum.complete) {
        partial = true;
        marker += "*";
      }
    }
    if (marker) {
      group.append(shape("text", {
        x: x + barWidth * 0.43,
        y: Math.max(8, y - 3),
        "text-anchor": "middle",
      }, marker));
    }
    svg.append(group);
  });
  svg.append(
    shape("text", { x: 44, y: 149, "data-bound": "start" }, label(range.start)),
    shape("text", { x: 644, y: 149, "data-bound": "end", "text-anchor": "end" }, label(range.end - step)),
  );
  const legend = element("ul");
  roots.forEach((m, i) => {
    const item = element("li", m.label);
    item.style.setProperty("--feed-color", colors[i % colors.length]);
    legend.append(item);
  });
  const result = [svg, legend];
  if (partial)
    result.push(element("p", "* Partial — measured usage for the available feeds and intervals."));
  if (gaps) {
    const detail = size === 48 ? "× No usable readings for this day." : "Gaps show intervals without usable readings.";
    result.push(element("p", detail));
  }
  return result;
}

// Slot and feed identify a visual bar only. All values, timestamps, coverage and
// accessible labels come from the newly completed query before any frame is drawn.
function transitionDayChart(svg, next) {
  const slots = new Map([...svg.querySelectorAll("g")].map(g => [g.dataset.slot, g]));
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  const startScale = Number(svg.dataset.ceiling);
  const endScale = Number(next.dataset.ceiling);
  const segments = [];
  const markers = [];
  let instantPeak = 0;
  let hasMatch = false;
  for (const target of next.querySelectorAll("g")) {
    const group = slots.get(target.dataset.slot);
    const bars = new Map([...group.querySelectorAll("rect")].map(r => [r.dataset.feed, r]));
    const finalBars = [...target.querySelectorAll("rect")];
    const sameCoverage = bars.size === finalBars.length && finalBars.every(r => bars.has(r.dataset.feed));
    group.setAttribute("aria-label", target.getAttribute("aria-label"));
    group.querySelector("title").textContent = target.querySelector("title").textContent;
    group.querySelector("text")?.remove();
    let top;
    for (const end of finalBars) {
      const key = end.dataset.feed;
      const bar = bars.get(key) || end;
      bars.delete(key);
      const endY = Number(end.getAttribute("y"));
      const endH = Number(end.getAttribute("height"));
      // Interpolate in a common unit (screen units times axis maximum), then
      // project onto the moving axis. Adjacent stack boundaries stay aligned.
      const finalTop = (PLOT_BASE - endY) * endScale;
      const finalHeight = endH * endScale;
      const fromTop = sameCoverage ? (PLOT_BASE - Number(bar.getAttribute("y"))) * startScale : finalTop;
      const fromHeight = sameCoverage ? Number(bar.getAttribute("height")) * startScale : finalHeight;
      if (sameCoverage) hasMatch = true;
      else {
        // Switch the entire slot to its measured stack when feed coverage changes.
        // Keep it on scale from the first frame, without inventing an earlier value.
        instantPeak = Math.max(instantPeak, finalTop / PLOT_HEIGHT);
        group.append(bar);
      }
      bar.firstChild.textContent = end.firstChild.textContent;
      segments.push({ bar, fromTop, fromHeight, finalTop, finalHeight, endY, endH });
      top = bar;
    }
    for (const missing of bars.values()) missing.remove();
    const marker = target.querySelector("text");
    if (marker) {
      group.append(marker);
      if (top) markers.push({ marker, top });
    }
  }
  const endLabels = next.querySelectorAll("text[data-bound]");
  svg.querySelectorAll("text[data-bound]").forEach((label, i) => {
    label.textContent = endLabels[i].textContent;
  });
  const ticks = [...svg.querySelectorAll("[data-tick]")];
  const start = performance.now();
  let frame;
  function paint(now) {
    const fraction = motion.matches ? 1 : Math.min(1, Math.max(0, (now - start) / 500));
    const t = fraction * fraction * (3 - 2 * fraction);
    const scale = fraction === 1 ? endScale : Math.max(instantPeak, startScale + (endScale - startScale) * t);
    svg.dataset.ceiling = scale;
    for (const tick of ticks)
      tick.textContent = formatNumber.format(scale * Number(tick.dataset.tick) / 1000);
    for (const { bar, fromTop, fromHeight, finalTop, finalHeight, endY, endH } of segments) {
      bar.setAttribute("y", fraction === 1 ? endY : PLOT_BASE - (fromTop + (finalTop - fromTop) * t) / scale);
      bar.setAttribute("height", fraction === 1 ? endH : (fromHeight + (finalHeight - fromHeight) * t) / scale);
    }
    for (const { marker, top } of markers)
      marker.setAttribute("y", Math.max(8, Number(top.getAttribute("y")) - 3));
    if (fraction < 1) frame = requestAnimationFrame(paint);
  }
  paint(hasMatch ? start : start + 500);
  return () => cancelAnimationFrame(frame);
}

// An existing standalone resource may already provide this custom element.
if (!customElements.get("timescale-energy-panel")) {
  customElements.define("timescale-energy-panel", TimescaleEnergyPanel);
}
