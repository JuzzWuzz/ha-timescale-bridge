import { button as actionButton, iconButton, select } from "./ha-controls.js";
// The sidebar renders the same admin options flow as Settings → Devices & services.
const endpoint = "config/config_entries/options/flow";
const el = (tag, text, cls) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
};
const button = (text, fn, cls) => {
  const node = actionButton(text, fn, ["meter-primary", "meter-danger"].includes(cls) ? "accent" : "plain");
  if (cls === "meter-remove" || cls === "meter-danger") node.variant = "danger";
  return node;
};
const reasons = {
  has_children: "Move each downstream meter to its intended upstream meter before removing this one.",
  stale: "The meter setup changed. Go back to see the current hierarchy.",
  no_series: "There are no unassigned energy series in the Timescale catalog.",
  cannot_connect: "The bridge could not read the energy catalog. Try again when the replica is available.",
  no_meters: "There are no configured meters.",
};

export function openMeterEditor(panel, restoreFocus) {
  const hass = panel.ha;
  if (!hass.user?.is_admin) return;
  const dialog = el("ha-dialog", undefined, "meter-editor");
  dialog.accessibleLabel = "Configure meters";
  const title = el("h2", "Configure meters");
  title.slot = "headerTitle";
  title.tabIndex = -1;
  const close = iconButton("Close meter configuration", "close", () => {
    if (!saving) dialog.open = false;
  });
  close.slot = "headerNavigationIcon";
  const body = el("div", undefined, "meter-body");
  const feedback = el("p", "", "meter-feedback");
  feedback.setAttribute("role", "status");
  let entryId, flowId;
  let saving = false;
  dialog.append(title, close, feedback, body);
  panel.shadowRoot.append(dialog);
  dialog.open = true;
  const dropFlow = (id = flowId) => {
    if (id === flowId) flowId = null;
    if (id) hass.callApi("DELETE", endpoint + "/" + id).catch(() => {});
  };
  const dispose = () => {
    dialog.open = false;
    dropFlow();
    dialog.remove();
    if (panel.isConnected) restoreFocus();
  };
  dialog.addEventListener("closed", dispose, { once: true });
  const run = async (fn) => {
    if (body.inert) return;
    body.inert = true;
    feedback.textContent = "";
    body.setAttribute("aria-busy", "true");
    try {
      await fn();
    } catch {
      if (dialog.open) {
        feedback.textContent = "Could not complete that action. Check your connection and reopen the meter list.";
        body.replaceChildren(button("Back to meters", () => run(list)));
        dropFlow();
      }
    } finally {
      body.inert = false;
      body.removeAttribute("aria-busy");
      if (dialog.open && !dialog.contains(dialog.getRootNode().activeElement)) title.focus();
    }
  };
  async function step(data) {
    return hass.callApi("POST", endpoint + "/" + flowId, data);
  }
  async function submitStep(data, meter) {
    saving = dialog.preventScrimClose = close.disabled = true;
    try {
      const result = await step(data);
      if (dialog.open) {
        if (result.errors?.length) feedback.textContent = "Check the meter name and selections.";
        else await show(result, meter);
      }
    } finally {
      saving = dialog.preventScrimClose = close.disabled = false;
    }
  }
  async function start(action, meter) {
    dropFlow();
    const menu = await hass.callApi("POST", endpoint, { handler: entryId });
    if (!dialog.open) { dropFlow(menu.flow_id); return; }
    flowId = menu.flow_id;
    let result = await step({ next_step_id: action });
    if (!dialog.open) return;
    if (meter && result.type === "form") {
      const chosen = result.data_schema.find(f => f.name === "series").selector.select.options;
      // A reassigned series must not silently open a different row from a stale list.
      if (!chosen.some(o => o.value === String(meter.series_id) && o.label === meter.path)) {
        dropFlow();
        await list();
        feedback.textContent = reasons.stale;
        return;
      }
      result = await step({ series: String(meter.series_id) });
    }
    if (dialog.open) await show(result, meter);
  }
  function actions(...items) {
    const row = el("div", undefined, "meter-actions");
    row.append(...items);
    return row;
  }
  const back = () => button("Back to meters", () => run(list));
  async function list() {
    dropFlow();
    const [entries, topology] = await Promise.all([
      hass.callWS({ type: "config_entries/get", domain: "timescale_bridge" }),
      hass.callWS({ type: "timescale_bridge/topology" }),
    ]);
    if (!dialog.open) return;
    title.textContent = "Configure meters";
    body.replaceChildren();
    if (!entries.length) {
      const link = el("a", "Open integration settings");
      link.href = "/config/integrations/integration/timescale_bridge";
      body.append(el("p", "Adopt the existing YAML connection in integration settings to save a meter hierarchy."), link);
      return;
    }
    entryId = entries[0].entry_id;
    const children = new Map();
    for (const m of topology.meters) {
      if (!children.has(m.parent_id)) children.set(m.parent_id, []);
      children.get(m.parent_id).push(m);
    }
    for (const group of children.values()) group.sort((a, b) => a.label.localeCompare(b.label) || a.series_id - b.series_id);
    const add = button("Add meter", () => run(() => start("add")), "meter-primary");
    const intro = el("div", undefined, "meter-section-head");
    intro.append(el("h3", "Grid feeds and downstream meters"), add);
    body.append(intro);
    if (!children.size) {
      body.append(el("p", "Add an independent grid feed first. You can then place devices under the meter that measures them."));
    }
    function rows(parent, parentName, prefix = "") {
      const ul = el("ul", undefined, "meter-list");
      const siblings = children.get(parent) || [];
      const counts = new Map();
      for (const {label} of siblings) counts.set(label, (counts.get(label) || 0) + 1);
      for (const meter of siblings) {
        const name = counts.get(meter.label) > 1 ? meter.label + " (#" + meter.series_id + ")" : meter.label;
        meter.path = prefix ? prefix + " › " + name : name;
        const li = el("li");
        const row = actionButton("", () => run(() => start("edit", meter)), "outlined");
        row.variant = "neutral";
        row.className = "meter-row";
        row.accessibleLabel = "Edit " + name;
        const icon = el("ha-icon");
        icon.setAttribute("icon", parent === null ? "mdi:transmission-tower" : "mdi:meter-electric");
        icon.setAttribute("aria-hidden", "true");
        const copy = el("span");
        copy.append(el("strong", name), el("small", parent === null ? "Independent grid feed" : "Under " + parentName));
        icon.slot = "start";
        const chevron = el("ha-icon");
        chevron.icon = "mdi:chevron-right";
        chevron.slot = "end";
        chevron.setAttribute("aria-hidden", "true");
        row.append(icon, copy, chevron);
        li.append(row);
        if (children.has(meter.series_id)) li.append(rows(meter.series_id, name, meter.path));
        ul.append(li);
      }
      return ul;
    }
    body.append(rows(null, ""));
    if (children.size) body.append(el("p", "Historical views use this hierarchy. Editing a meter keeps its Timescale readings intact.", "meter-note"));
  }
  async function show(result, meter) {
    if (result.type === "create_entry") {
      flowId = null;
      if (panel.isConnected) panel.load();
      await list();
      feedback.textContent = "Meter configuration saved.";
      return;
    }
    body.replaceChildren();
    if (result.type === "abort") {
      flowId = null;
      feedback.textContent = reasons[result.reason] || "Reopen the editor to continue.";
      body.append(back());
      return;
    }
    if (result.step_id === "confirm_grid") {
      title.textContent = "Count as an independent grid feed?";
      body.append(el("p", "This meter and its branch will move to grid level. Its measured usage will count separately in totals, including for past dates. Only promote it if its usage is independent of the other grid feeds."),
        actions(back(), button("Make independent grid feed", () => run(() => submitStep({}, meter)), "meter-primary")));
      return;
    }
    if (result.step_id === "confirm_remove") {
      title.textContent = "Remove meter";
      body.append(el("p", "Remove " + result.description_placeholders.meter + " from this hierarchy? Its Timescale readings will be kept."),
        actions(back(), button("Confirm removal", () => run(() => submitStep({}, meter)), "meter-danger")));
      return;
    }
    title.textContent = meter ? "Edit meter" : "Add meter";
    const fields = Object.fromEntries(result.data_schema.map(f => [f.name, f]));
    const form = el("form");
    const label = el("ha-input");
    label.label = "Display name";
    label.value = fields.label.default || "";
    label.className = "meter-name";
    let automatic = !label.value;
    const names = result.description_placeholders;
    const series = select("Energy series", value => {
      selected = value;
      syncName();
    });
    series.required = true;
    const options = fields.series.selector.select.options;
    const search = el("ha-input");
    search.label = "Search energy series";
    search.type = "search";
    search.placeholder = "Search by name or series ID";
    search.value = "";
    let selected = fields.series.default || "";
    const counts = new Map();
    for (const option of options) {
      const name = names[option.value];
      counts.set(name, (counts.get(name) || 0) + 1);
    }
    function syncName() {
      const name = names[series.value];
      label.placeholder = name || "Use the series name";
      label.classList.toggle("automatic", automatic);
      if (automatic) label.value = name || "";
    }
    label.addEventListener("input", () => {
      automatic = !label.value?.trim();
      label.classList.toggle("automatic", automatic);
    });
    // Allow clearing and retyping without inserting text under the caret.
    label.addEventListener("blur", syncName);
    function filter() {
      const term = (search.value || "").trim().replace(/[_\s-]+/g, " ").toLocaleLowerCase();
      const hits = options.filter(o => o.label.toLocaleLowerCase().includes(term));
      series.options = hits.map(option => {
        const name = names[option.value];
        return { value: option.value, label: name && counts.get(name) === 1 ? name : option.label };
      });
      series.disabled = !hits.length;
      series.helper = hits.length ? "" : "No matches";
      series.value = hits.some(o => o.value === selected) ? selected : "";
      syncName();
    }
    filter();
    search.addEventListener("input", filter);
    const parent = select("Upstream meter");
    parent.required = true;
    parent.options = fields.parent.selector.select.options;
    parent.value = fields.parent.default || "";
    const save = button("Save meter", () => form.requestSubmit(), "meter-primary");
    form.append(label, search, series, parent, actions(back(), save));
    form.addEventListener("keydown", event => {
      if (event.key === "Enter" && event.target === label) {
        event.preventDefault();
        form.requestSubmit();
      }
    });
    form.addEventListener("submit", event => {
      event.preventDefault();
      if (!series.value || !parent.value) {
        feedback.textContent = !series.value ? "Choose an energy series." : "Choose an upstream meter or grid level.";
        return;
      }
      // An omitted field would reapply the old options-flow default on edit.
      const data = { series: series.value, parent: parent.value, label: automatic ? "" : label.value };
      run(() => submitStep(data, meter));
    });
    body.append(form);
    if (meter) body.append(button("Remove meter", () => run(() => start("remove", meter)), "meter-remove"));
  }
  run(list);
  // If HA unmounts the route, dispose of the unsaved native flow as well.
  return dispose;
}
