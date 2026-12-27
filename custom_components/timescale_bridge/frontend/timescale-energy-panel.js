import { button, iconButton, select } from "./ha-controls.js";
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
    byId.set(id, { id, label, parent, children: [], values: [], held: null, reset: false, suspect: false });
  }
  const roots = [];
  for (const meter of byId.values()) {
    if (meter.parent === null) roots.push(meter);
    else if (byId.has(meter.parent)) byId.get(meter.parent).children.push(meter);
    else throw new Error("A configured meter is missing its upstream meter.");
  }
  const rows = [];
  // One flag per ancestor column. Continue its line through this subtree
  // only when a sibling still follows at that level.
  const visit = (meter, branches) => {
    rows.push({ meter, branches, parentLabel: byId.get(meter.parent)?.label });
    meter.children.forEach((child, i) =>
      visit(child, [...branches, i < meter.children.length - 1]),
    );
  };
  for (const root of roots) visit(root, []);
  if (rows.length !== byId.size)
    throw new Error("The configured meters contain a circular connection.");
  return { roots, rows, meters: [...byId.values()] };
}

function closedBoundary(range) {
  return Math.max(
    range.start,
    Math.min(range.end, Math.floor(Date.now() / HALF_HOUR) * HALF_HOUR),
  );
}

async function readEnergy(hass, meters, range, current) {
  // Keep Day's 30-minute deltas at every scale. Bound each sequential read to
  // 336 buckets per meter and eight meters, including the final short window.
  const closedEnd = closedBoundary(range);
  const chunk = 7 * DAY;
  let semantics;
  for (let start = range.start; start < closedEnd; start += chunk) {
    const end = Math.min(start + chunk, closedEnd);
    const length = (end - start) / HALF_HOUR;
    for (let i = 0; i < meters.length; i += 8) {
      if (!current()) return;
      const batch = meters.slice(i, i + 8);
      const data = await hass.callWS({
        type: "timescale_bridge/query",
        series_ids: batch.map((m) => m.id),
        preset: end - start <= DAY ? "day" : "week",
        resolution: "30m",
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
      semantics ??= data.energy_semantics;
      if (semantics !== data.energy_semantics)
        throw new Error("Energy data changed format. Refresh to reload this period.");
      for (const meter of batch) {
        const series = data.series.find((row) => row.id === meter.id);
        if (series?.points?.length !== length || series?.coverage?.length !== length) {
          throw new Error("The bridge returned a different set of meter readings.");
        }
        if (semantics === "energy_read") {
          // An interval belongs to the batch receiving its later reading. Only
          // include a seam gap if both endpoints are inside the displayed range.
          const { unallocated_wh: held, leading_gap: gap } = series.energy;
          if (held !== null) meter.held = (meter.held ?? 0) + held;
          if (gap && Date.parse(gap.from) >= range.start)
            meter.held = (meter.held ?? 0) + gap.wh;
        }
        series.points.forEach(([time, value], j) => {
          if (time !== start + j * HALF_HOUR)
            throw new Error("The meter readings are out of alignment.");
          const coverage = series.coverage[j];
          if (coverage?.reset) meter.reset = true;
          if (coverage?.suspect_drop) meter.suspect = true;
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

// Only closed slots are due. A missing closed reading still counts against coverage.
function closedSlots(start, end, closedEnd) {
  return Math.max(0, Math.min(end, closedEnd) - start) / HALF_HOUR;
}

function subtotal(readings, expected = readings.length) {
  let wh = null;
  let complete = readings.length === expected && expected > 0;
  for (const reading of readings) {
    if (reading && reading.wh !== null) wh = (wh ?? 0) + reading.wh;
    if (!reading?.complete) complete = false;
  }
  return { wh, complete };
}

// Never put an outage amount into a bar or use it to infer downstream usage.
function meterTotal(meter, expected) {
  const result = subtotal(meter.values, expected);
  if (meter.held === null) return result;
  return { wh: (result.wh ?? 0) + meter.held, complete: false };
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

const intervals = [
  { size: 1, key: "half-hour", label: "Half hour" },
  { size: 2, key: "hour", label: "Hour" },
  { size: 48, key: "day", label: "Day" },
];
const defaultBucket = period => period === "day" ? 2 : 48;
const allowedIntervals = period => period === "day" ? intervals.slice(0, 2) : intervals;

function bucketFor(period, value) {
  return allowedIntervals(period).find(i => i.key === value || String(i.size) === String(value))?.size
    ?? defaultBucket(period);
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
    this.buckets = new Map();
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
    const stored = params.get("group") ?? params.get("bucket") ?? params.get("group_by");
    this.bucket = bucketFor(this.period, stored);
    this.buckets.set(this.period, this.bucket);
    if (stored !== null) {
      const url = new URL(location.href);
      this.saveGrouping(url);
      history.replaceState(history.state, "", url);
    }
    this.controls();
    const parsed = element("input");
    parsed.type = "date";
    parsed.value = params.get("date") || "";
    this.selectedDay = parsed.value >= this.date.min ? parsed.value : null;
    this.load();
  }

  saveGrouping(url) {
    url.searchParams.delete("bucket");
    url.searchParams.delete("group_by");
    if (this.bucket === defaultBucket(this.period)) url.searchParams.delete("group");
    else url.searchParams.set("group", intervals.find(i => i.size === this.bucket).key);
  }

  saveSelection() {
    const url = new URL(location.href);
    this.saveGrouping(url);
    if (this.selectedDay) url.searchParams.set("date", this.selectedDay);
    else url.searchParams.delete("date");
    if (this.period === "day") url.searchParams.delete("period");
    else url.searchParams.set("period", this.period);
    history.replaceState(history.state, "", url);
  }

  disconnectedCallback() {
    this.closeMeterEditor?.();
    this.view?.observer.disconnect();
    this.dockResize?.disconnect();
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

  setPeriod(period) {
    this.period = period;
    this.bucket = bucketFor(period, this.buckets.get(period));
    for (const item of this.periodItems) {
      item.selected = item.value === period;
      if (item.selected) item.setAttribute("aria-current", "true");
      else item.removeAttribute("aria-current");
    }
    this.saveSelection();
    this.load();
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
    const date = element("ha-input");
    this.date = date;
    date.type = "date";
    date.label = "Date";
    date.min = "1970-01-02";
    date.max = this.siteToday;
    date.value = this.day;
    const picker = button("");
    picker.variant = "neutral";
    picker.className = "date-picker";
    this.picker = picker;
    this.dateTitle = element("span", undefined, "date-title");
    const dateIcon = icon("calendar-month");
    dateIcon.slot = "start";
    picker.append(dateIcon, this.dateTitle);
    const calendar = createCalendar(picker, date, () => this.siteToday, (day) => {
      this.selectedDay = day;
      this.saveSelection();
      this.load(true);
    });
    const goNow = () => {
      this.selectedDay = null;
      this.saveSelection();
      this.load();
    };
    const now = button("Now", goNow, "filled");
    now.size = "s";
    now.className = "now";
    const rtl = document.documentElement.dir === "rtl";
    this.prev = iconButton("Previous period", rtl ? "chevron-right" : "chevron-left", () => changeDay(-1));
    this.next = iconButton("Next period", rtl ? "chevron-left" : "chevron-right", () => changeDay(1));

    const more = element("ha-dropdown", undefined, "more");
    more.placement = "top-end";
    const trigger = iconButton("More period options", "dots-vertical");
    trigger.slot = "trigger";
    more.append(trigger);
    more.addEventListener("click", event => event.stopPropagation());
    const option = (value, label, name) => {
      const item = element("ha-dropdown-item", label);
      const image = icon(name);
      image.slot = "icon";
      item.prepend(image);
      item.value = value;
      return item;
    };
    this.periodItems = ["day", "week", "month"].map(period => {
      const item = option(period, period[0].toUpperCase() + period.slice(1),
        period === "day" ? "calendar-today" : "calendar-" + period);
      item.selected = period === this.period;
      if (item.selected) item.setAttribute("aria-current", "true");
      return item;
    });
    more.append(...this.periodItems);
    const menuNow = option("now", "Now", "home-clock");
    // Keyboard activation emits wa-select without a click on the item.
    more.addEventListener("wa-select", event => {
      const item = event.detail.item;
      if (item === menuNow) goNow();
      else if (this.periodItems.includes(item) && item.value !== this.period) this.setPeriod(item.value);
    });
    // Keep hidden actions out of the dropdown's keyboard navigation.
    this.dockResize = new ResizeObserver(([entry]) => {
      const narrow = entry.contentRect.width <= 400;
      now.hidden = narrow;
      if (narrow && !menuNow.isConnected) more.append(menuNow);
      else if (!narrow) menuNow.remove();
    });
    this.dockResize.observe(controls);
    controls.append(picker, now, this.prev, this.next, more, calendar);
    const configure = () => {
      this.closeMeterEditor = openMeterEditor(this, () => {
        // The viewport can change while the editor is open.
        const active = [...this.configureMeters.children].find(node => node.getClientRects().length);
        active?.focus();
      });
    };
    this.configureMeters = element("div", undefined, "configure");
    const configureText = button("Configure meters", configure);
    configureText.size = "s";
    this.configureMeters.append(configureText, iconButton("Configure meters", "cog", configure));
    this.configureMeters.hidden = !this.ha?.user?.is_admin;
    const actions = element("div", undefined, "header-actions");
    actions.append(this.configureMeters, iconButton("Refresh", "refresh", () => this.load()));
    this.header.replaceChildren(title, actions);
    this.footer.replaceChildren(controls);
  }

  message(title, detail) {
    this.stopMotion?.();
    this.view?.observer.disconnect();
    this.view = null;
    this.data = null;
    const card = element("ha-card", undefined, "card message");
    card.setAttribute("role", "status");
    card.append(element("h2", title), element("p", detail));
    this.main.replaceChildren(card);
  }

  async load(calendarPick = false) {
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
    this.picker.accessibleLabel = "Choose date, " + this.dateTitle.textContent;
    this.next.disabled = dateRange(this.day, this.period, 1).first > this.date.max;
    this.prev.disabled = dateRange(this.day, this.period, -1).first < this.date.min;
    const generation = ++this.generation;
    const current = () => this.isConnected && generation === this.generation;
    if (!this.ha?.connected) {
      this.message("Waiting for Home Assistant", "Readings will load when connected.");
      return;
    }
    // A date inside an already loaded week or month changes the focus only.
    // Refresh and a newly closed half hour still require a fresh read.
    if (calendarPick && this.period !== "day" && this.data?.period === this.period &&
        range.start === this.data.range.start && !this.view.groupBy.disabled &&
        this.data.closedEnd === closedBoundary(range)) {
      this.positionPlot();
      return;
    }
    if (this.view) {
      const detail = this.view.card.querySelector(".reading-detail");
      if (detail) detail.open = false;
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
    const summary = element("ha-card", undefined, "card");
    const bounds = formatDay.formatRange(range.start, range.end - 1);
    summary.append(
      element("div", bounds + " · " + ZONE, "dates"),
      element("h2", "Electricity usage"),
    );
    const expected = closedSlots(range.start, range.end, closedEnd);
    const amount = subtotal(tree.roots.map((m) => meterTotal(m, expected)));
    summary.append(element("strong", displayEnergy(amount), "headline"));
    const sources = element("ha-card", undefined, "card");
    sources.append(element("h2", "Meter breakdown"));
    const feedResidual = subtotal(tree.roots.map((m) => residual(m, expected)));
    sources.append(element("p", "Untracked at grid feeds: " + displayEnergy(feedResidual)));
    const table = element("table", undefined, "meter-breakdown");
    const levels = tree.rows.reduce((max, row) => Math.max(max, row.branches.length), 1);
    table.style.setProperty("--meter-levels", levels);
    const head = table.createTHead().insertRow();
    for (const name of ["Meter", "Usage", "Untracked"]) head.append(element("th", name));
    const body = table.createTBody();
    let mismatch = false;
    for (const { meter, branches, parentLabel } of tree.rows) {
      const row = body.insertRow();
      const name = element("th", undefined, "meter-label");
      name.scope = "row";
      name.setAttribute("aria-label", meter.label + (parentLabel ? " Under " + parentLabel : " Grid feed"));
      if (branches.length) {
        name.style.setProperty("--meter-depth", branches.length);
        branches.forEach((continues, column) => {
          const elbow = column === branches.length - 1;
          if (!continues && !elbow) return;
          const guide = element("span", undefined, "meter-guide");
          guide.style.setProperty("--guide-column", column);
          if (elbow) guide.classList.add("elbow");
          if (!continues) guide.classList.add("end");
          guide.setAttribute("aria-hidden", "true");
          name.append(guide);
        });
      } else {
        const icon = element("ha-icon", undefined, "grid-feed-icon");
        icon.icon = "mdi:transmission-tower";
        icon.setAttribute("aria-hidden", "true");
        name.append(icon);
      }
      name.append(element("span", meter.label));
      const remainder = residual(meter, expected);
      const usage = element("td", displayEnergy(meterTotal(meter, expected)));
      const notes = [];
      if (meter.held !== null)
        notes.push(formatNumber.format(meter.held / 1000) + " kWh unallocated");
      if (meter.reset) notes.push("Reset · lower bound");
      if (meter.suspect) notes.push("Uncertain counter drop");
      if (notes.length) {
        usage.title = notes.join(" · ");
        usage.setAttribute("aria-label", usage.textContent + " · " + usage.title);
      }
      row.append(
        name,
        usage,
        element("td", meter.children.length || !branches.length ? displayEnergy(remainder) : "—"),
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
    const held = tree.roots.filter(m => m.held !== null);
    if (held.length) {
      const kwh = formatNumber.format(held.reduce((sum, m) => sum + m.held, 0) / 1000);
      sources.append(element("p", "Included in grid total · " + kwh + " kWh unallocated during gaps"));
    }
    if (tree.meters.some(m => m.reset))
      sources.append(element("p", "Counter reset · affected readings are lower bounds.", "warning"));
    if (tree.meters.some(m => m.suspect))
      sources.append(element("p", "Unconfirmed counter drop · affected readings are uncertain.", "warning"));
    if (mismatch)
      sources.append(
        element("p", "Downstream usage exceeds its parent in one or more intervals.", "warning"),
      );
    if (!this.view) {
      const card = element("ha-card", undefined, "card");
      const head = element("div", undefined, "card-head");
      const groupBy = select("Group by", value => {
        this.bucket = bucketFor(this.period, value);
        this.buckets.set(this.period, this.bucket);
        this.saveSelection();
        this.renderData();
      });
      const caption = element("p", undefined, "chart-period");
      caption.setAttribute("role", "status");
      const legend = element("div");
      head.append(element("h2", "Grid usage"), groupBy);
      const frame = element("div", undefined, "chart-frame");
      const axis = element("div", undefined, "chart-axis");
      axis.setAttribute("aria-hidden", "true");
      const plot = element("div", undefined, "chart-plot");
      frame.append(axis, plot);
      card.append(head, caption, frame, legend);
      const observer = new ResizeObserver(() => {
        if (this.view?.plot === plot && !groupBy.disabled && this.view.bucket === 48 &&
            plot.clientWidth !== this.view.width) this.renderChart();
      });
      observer.observe(plot);
      const openDay = day => {
        this.selectedDay = day;
        this.setPeriod("day");
        this.picker.focus({ preventScroll: true });
      };
      this.view = { card, caption, groupBy, legend, frame, axis, plot, observer, openDay };
      this.main.replaceChildren(summary, card, sources);
    } else {
      this.view.summary.replaceWith(summary);
      this.view.sources.replaceWith(sources);
    }
    const view = this.view;
    view.summary = summary;
    view.sources = sources;
    if (view.period !== this.data.period) {
      view.groupBy.options = allowedIntervals(this.data.period).map(
        i => ({ label: i.label, value: String(i.size) }),
      );
    }
    view.groupBy.disabled = false;
    view.groupBy.value = String(this.bucket);
    view.caption.textContent = bounds;
    this.renderChart();
  }

  positionPlot() {
    const { plot } = this.view;
    if (this.period === "day" || this.bucket === 48) {
      plot.scrollLeft = 0;
      return;
    }
    const { range, closedEnd } = this.data;
    const offset = Date.parse(this.day) - Date.parse(range.first);
    // For today, center the elapsed part of the day rather than future slots.
    const elapsed = Math.max(0, Math.min(DAY, closedEnd - range.start - offset));
    const slot = (offset + elapsed / 2) / (this.bucket * HALF_HOUR);
    plot.scrollLeft = slot * SLOT_WIDTH - plot.clientWidth / 2;
  }

  renderChart() {
    const { tree, range, closedEnd, period } = this.data;
    const view = this.view;
    const multi = period !== "day";
    view.frame.classList.toggle("multi", multi);
    const [next, legend] = usageChart(tree.roots, range, this.bucket, closedEnd, view);
    const moved = view.date !== range.first || view.bucket !== this.bucket || view.period !== period;
    const topology = JSON.stringify(tree.rows.map(({ meter }) => [meter.id, meter.parent]));
    const animate = view.period === "day" && this.data.period === "day" &&
      view.date !== range.first && view.bucket === this.bucket && view.topology === topology &&
      !matchMedia("(prefers-reduced-motion: reduce)").matches;
    this.stopMotion?.();
    if (animate) {
      this.stopMotion = transitionDayChart(view.svg, next);
    } else {
      view.plot.replaceChildren(next);
      view.svg = next;
      if (moved) this.positionPlot();
      this.stopMotion = null;
    }
    view.svg.removeAttribute("aria-busy");
    view.legend.replaceChildren(legend);
    Object.assign(view, { date: range.first, period: this.data.period, bucket: this.bucket, topology });
  }
}

const PLOT_HEIGHT = 120;
const PLOT_BASE = 8 + PLOT_HEIGHT;

const SLOT_WIDTH = 10;
const weekday = new Intl.DateTimeFormat(undefined, { weekday: "short", timeZone: ZONE });
const shortDate = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", timeZone: ZONE });

function usageChart(roots, range, size, closedEnd, view) {
  const groups = [];
  const step = size * HALF_HOUR;
  let peak = 0;
  for (let time = range.start, i = 0; time < range.end; time += step, i += size) {
    const expected = closedSlots(time, time + step, closedEnd);
    const values = roots.map((meter) => {
      const readings = meter.values.slice(i, i + expected);
      return subtotal(readings.map((r) => (r && r.wh < 0 ? null : r)), expected);
    });
    const sum = subtotal(values);
    if (sum.wh !== null) peak = Math.max(peak, sum.wh);
    groups.push({ time, values, sum });
  }
  const multi = range.end - range.start > DAY;
  const left = multi ? 0 : 44;
  const height = multi ? 180 : PLOT_HEIGHT;
  const base = multi ? 196 : PLOT_BASE;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const shape = (tag, attributes, text) => {
    const node = document.createElementNS(svg.namespaceURI, tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const ceiling = peak || 1000;
  view.axis.replaceChildren();
  if (multi) {
    for (const fraction of [0, 0.5, 1]) {
      const tick = element("span", formatNumber.format(ceiling * fraction / 1000));
      tick.style.top = base - height * fraction + "px";
      view.axis.append(tick);
    }
  }
  view.width = view.plot.clientWidth;
  const width = !multi ? 600 : size === 48 ? Math.max(1, view.width) : SLOT_WIDTH * groups.length;
  svg.setAttribute("viewBox", multi ? `0 0 ${width} 240` : "0 0 650 155");
  if (multi) svg.style.width = width + "px";
  svg.setAttribute("role", "group");
  svg.setAttribute("aria-label", "Stacked grid usage in kilowatt-hours");
  svg.dataset.ceiling = ceiling;
  for (const fraction of [0, 0.5, 1]) {
    const y = base - height * fraction;
    svg.append(shape("line", { x1: left, x2: left + width, y1: y, y2: y, class: "grid" }));
    if (!multi) {
      const text = formatNumber.format(ceiling * fraction / 1000);
      svg.append(shape("text", { x: 38, y: y + 4, "text-anchor": "end", "data-tick": fraction }, text));
    }
  }
  const barWidth = width / groups.length;
  const stride = [1, 2, 5, 10].find(n => n * barWidth >= 24) ?? 10;
  groups.forEach(({ time, values, sum }, i) => {
    const slot = left + i * barWidth;
    const x = multi ? slot + barWidth * 0.07 : slot;
    if (multi) {
      const center = { x: slot + barWidth / 2, y: 214, "text-anchor": "middle", class: "slot-label" };
      if (size !== 48) {
        const halfHours = (i * size) % 48;
        if (halfHours === 0) {
          svg.append(shape("line", { x1: slot, x2: slot, y1: 16, y2: base, class: "grid" }));
        }
        if (i % 12 === 0) {
          const tick = { ...center, x: Math.max(22, center.x) };
          svg.append(shape("text", tick, clock.format(time)));
          svg.append(shape("text", { ...tick, y: 231 }, shortDate.format(time)));
        }
      } else if (groups.length === 7) {
        svg.append(shape("text", center, weekday.format(time)));
        svg.append(shape("text", { ...center, y: 231 }, new Date(Date.parse(range.first) + i * DAY).getUTCDate()));
      } else if (!i || (i + 1) % stride === 0) {
        const x = Math.min(width - 8, Math.max(5, center.x));
        svg.append(shape("text", { ...center, x }, i + 1));
      }
    }
    const stamp = formatDay.format(time) + " " + clock.format(time);
    const open = time >= closedEnd;
    const status = open ? "Open interval" : displayEnergy(sum);
    const group = shape("g", { "data-slot": i * size, "aria-label": stamp + " · " + status, role: "group" });
    group.append(shape("title", {}, stamp + " · " + status));
    if (multi && !open) {
      group.setAttribute("role", "button");
      group.setAttribute("tabindex", i ? "-1" : "0");
      group.append(shape("path", { d: `M${slot} 0h${barWidth}v${base}h-${barWidth}Z`, fill: "transparent" }));
    }
    let y = base;
    values.forEach((reading, j) => {
      if (reading.wh === null) return;
      const h = (height * reading.wh) / ceiling;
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
      if (!open && size === 48) marker = "×";
    } else {
      if (sum.wh === 0) marker = "0";
      if (!sum.complete) marker += "*";
    }
    if (marker) {
      group.append(shape("text", {
        x: x + barWidth * 0.43,
        y: Math.max(multi ? 11 : 8, y - 3),
        "text-anchor": "middle",
      }, marker));
    }
    svg.append(group);
  });
  if (multi) {
    bindInspection(svg, groups, roots, size, range, view);
  } else {
    svg.append(
      shape("text", { x: 44, y: 149, "data-bound": "start" }, clock.format(range.start)),
      shape("text", { x: 644, y: 149, "data-bound": "end", "text-anchor": "end" }, clock.format(range.end - step)),
    );
  }
  const legend = element("ul");
  roots.forEach((m, i) => {
    const item = element("li", m.label);
    item.style.setProperty("--feed-color", colors[i % colors.length]);
    legend.append(item);
  });
  return [svg, legend];
}

// One tab stop for the whole plot, including days with zero or missing readings.
function bindInspection(svg, groups, roots, size, range, view) {
  const slots = svg.querySelectorAll('g[role="button"]');
  if (!slots.length) return;
  function focusSlot(index) {
    svg.querySelector('[tabindex="0"]').setAttribute("tabindex", "-1");
    slots[index].setAttribute("tabindex", "0");
    slots[index].focus({ preventScroll: true });
    slots[index].scrollIntoView({ inline: "nearest", block: "nearest" });
  }
  function inspect(event) {
    const slot = event.target.closest('g[role="button"]');
    if (!slot || view.groupBy.disabled) return;
    let index = Number(slot.dataset.slot) / size;
    if (event.type === "keydown") {
      const target = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: slots.length - 1 }[event.key];
      if (target !== undefined) {
        event.preventDefault();
        if (slots[target]) focusSlot(target);
        return;
      }
      if (!["Enter", " "].includes(event.key)) return;
      event.preventDefault();
    }
    focusSlot(index);
    const dialog = element("ha-dialog", undefined, "reading-detail");
    dialog.accessibleLabel = "Grid usage details";
    dialog.width = "small";
    const header = element("div", undefined, "card-head");
    header.slot = "header";
    const title = element("h2");
    const previous = iconButton("Previous reading", "chevron-left", () => show(index - 1));
    const next = iconButton("Next reading", "chevron-right", () => show(index + 1));
    header.append(previous, title, next);
    const amount = element("strong");
    const list = element("ul");
    const actions = element("div", undefined, "calendar-actions");
    const open = button("Open day", () => {
      dialog.open = false;
      view.openDay(isoDay(Date.parse(range.first) + Math.floor(index * size / 48) * DAY));
    });
    open.appearance = "accent";
    actions.slot = "footer";
    actions.append(button("Close", () => { dialog.open = false; }), open);
    dialog.append(header, amount, list, actions);
    dialog.setAttribute("aria-live", "polite");
    function show(i) {
      if (!slots[i]) return;
      index = i;
      const { time, values, sum } = groups[i];
      title.textContent = weekday.format(time) + " " + formatDay.format(time);
      if (size !== 48) title.append(" · " + clock.format(time));
      previous.disabled = !i;
      next.disabled = i === slots.length - 1;
      amount.textContent = displayEnergy(sum);
      list.replaceChildren(...roots.map((meter, j) => {
        const row = element("li");
        row.style.setProperty("--feed-color", colors[j % colors.length]);
        row.append(element("span", meter.label), element("span", displayEnergy(values[j])));
        return row;
      }));
    }
    dialog.addEventListener("keydown", event => {
      if (event.key === "ArrowLeft") show(index - 1);
      if (event.key === "ArrowRight") show(index + 1);
    });
    dialog.addEventListener("closed", () => {
      dialog.remove();
      if (svg.isConnected && !view.groupBy.disabled) focusSlot(index);
    }, { once: true });
    show(index);
    view.card.append(dialog);
    dialog.open = true;
  }
  svg.addEventListener("click", inspect);
  svg.addEventListener("keydown", inspect);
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
