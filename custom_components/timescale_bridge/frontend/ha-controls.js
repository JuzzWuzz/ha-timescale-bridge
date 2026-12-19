// HA frontend components available in the base shell on a direct panel load.
export function button(text, action, appearance = "plain") {
  const node = document.createElement("ha-button");
  node.type = "button";
  node.appearance = appearance;
  node.textContent = text;
  if (action) node.addEventListener("click", action);
  return node;
}

export function iconButton(label, name, action) {
  const node = document.createElement("ha-icon-button");
  node.label = label;
  const icon = document.createElement("ha-icon");
  icon.icon = "mdi:" + name;
  icon.setAttribute("aria-hidden", "true");
  node.append(icon);
  if (action) node.addEventListener("click", action);
  return node;
}

export function select(label, onSelect) {
  const node = document.createElement("ha-select");
  node.label = label;
  node.addEventListener("selected", event => {
    node.value = event.detail.value;
    onSelect?.(node.value);
  });
  return node;
}
