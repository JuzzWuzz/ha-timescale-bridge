// The calendar uses date-only UTC arithmetic. Its caller supplies the site's local today.
export function createCalendar(trigger, input, getToday, choose) {
  const dialog = document.createElement("dialog");
  dialog.className = "energy-calendar";
  dialog.setAttribute("aria-label", "Choose energy date");
  trigger.setAttribute("aria-haspopup", "dialog");
  trigger.setAttribute("aria-expanded", "false");
  const makeButton = (text, action, label = text) => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.setAttribute("aria-label", label);
    button.addEventListener("click", action);
    return button;
  };
  const iso = (day) => day.toISOString().slice(0, 10);
  const utc = (value) => new Date(value + "T00:00:00Z");
  let modal = false;
  const restoreFocus = () => {
    input.value = trigger.dataset.day;
    trigger.setAttribute("aria-expanded", "false");
    trigger.focus();
  };
  const close = () => {
    if (modal) dialog.close();
    else {
      trigger.parentElement.append(dialog);
      dialog.removeAttribute("open");
      restoreFocus();
    }
  };
  const select = (value) => {
    choose(value);
    close();
  };
  let cursor;
  let selected;
  const moveMonth = (delta) => {
    const day = utc(cursor);
    day.setUTCDate(1);
    day.setUTCMonth(day.getUTCMonth() + delta);
    cursor = iso(day) < input.min ? input.min : iso(day);
    render();
  };
  const header = document.createElement("div");
  header.className = "calendar-heading";
  const title = document.createElement("strong");
  title.setAttribute("aria-live", "polite");
  const prev = makeButton("‹", () => moveMonth(-1), "Previous month");
  const next = makeButton("›", () => moveMonth(1), "Next month");
  header.append(prev, title, next);
  const grid = document.createElement("div");
  grid.className = "calendar-days";
  const format = (date, options) => date.toLocaleDateString(
    document.documentElement.lang || undefined, { ...options, timeZone: "UTC" },
  );

  function render(focusDay = false) {
    const day = utc(cursor);
    const month = cursor.slice(0, 7);
    title.textContent = format(day, { month: "long", year: "numeric" });
    prev.disabled = month <= input.min.slice(0, 7);
    next.disabled = month >= input.max.slice(0, 7);
    grid.replaceChildren();
    for (let i = 0; i < 7; i++) {
      const label = document.createElement("span");
      label.textContent = format(new Date(Date.UTC(2024, 0, 1 + i)), { weekday: "short" });
      grid.append(label);
    }
    day.setUTCDate(1);
    const today = getToday();
    const startColumn = (day.getUTCDay() + 6) % 7 + 1;
    while (iso(day).startsWith(month)) {
      const value = iso(day);
      const name = format(day, { weekday: "long", year: "numeric", month: "long", day: "numeric" });
      const button = makeButton(String(day.getUTCDate()), () => select(value), name);
      button.dataset.day = value;
      button.disabled = value < input.min || value > input.max;
      button.tabIndex = value === cursor ? 0 : -1;
      button.setAttribute("aria-pressed", String(value === selected));
      if (value === today) button.setAttribute("aria-current", "date");
      if (day.getUTCDate() === 1) button.style.gridColumnStart = startColumn;
      grid.append(button);
      if (focusDay && value === cursor) button.focus();
      day.setUTCDate(day.getUTCDate() + 1);
    }
  }
  grid.addEventListener("keydown", (event) => {
    const offset = { ArrowUp: -7, ArrowDown: 7, ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!offset || !event.target.dataset.day) return;
    event.preventDefault();
    const day = utc(event.target.dataset.day);
    day.setUTCDate(day.getUTCDate() + offset);
    const target = iso(day);
    if (target < input.min || target > input.max) return;
    cursor = target;
    render(true);
  });

  const form = document.createElement("form");
  const label = document.createElement("label");
  label.append("Date ", input);
  input.required = true;
  const apply = document.createElement("button");
  apply.textContent = "Apply";
  form.append(label, apply);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (input.reportValidity()) select(input.value);
  });
  const actions = document.createElement("div");
  actions.className = "calendar-actions";
  actions.append(makeButton("Today", () => select(null)), makeButton("Cancel", close));
  dialog.append(header, grid, form, actions);
  trigger.addEventListener("click", () => {
    selected = cursor = input.value;
    render();
    try {
      dialog.showModal();
      modal = true;
    } catch {
      // An embedded browser without modal dialogs can still use the day
      // buttons or enter a date directly and apply it.
      modal = false;
      trigger.getRootNode().append(dialog);
      dialog.setAttribute("open", "");
    }
    trigger.setAttribute("aria-expanded", "true");
    grid.querySelector('[tabindex="0"]').focus();
  });
  dialog.addEventListener("close", restoreFocus);
  dialog.addEventListener("keydown", (event) => {
    if (!modal && event.key === "Escape") {
      event.preventDefault();
      close();
    }
  });
  dialog.addEventListener("click", (event) => {
    if (event.target !== dialog) return;
    const box = dialog.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right ||
        event.clientY < box.top || event.clientY > box.bottom) close();
  });
  return dialog;
}
