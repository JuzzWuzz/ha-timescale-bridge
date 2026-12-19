"""Administrator setup and meter topology editor."""

import asyncio
from collections import Counter

import asyncpg
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from . import CONFIG_SCHEMA, DOMAIN
from .database import Database
from .model import BridgeError

CONNECTION_ERRORS = (
    BridgeError,
    OSError,
    TimeoutError,
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
)


class SetupFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return MeterOptions()

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        yaml = self.hass.data.get("timescale_bridge_yaml")
        if yaml:
            return await self.async_step_adopt()
        return await self._connection_form("user", user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._connection_form("reconfigure", user_input)

    async def _connection_form(self, step, user_input):
        entry = self._get_reconfigure_entry() if step == "reconfigure" else None
        defaults = entry.data if entry else {}
        error = {}
        if user_input is not None:
            try:
                settings = CONFIG_SCHEMA({DOMAIN: user_input})[DOMAIN]
                probe = await Database.open(settings)
                await probe.close()
            except vol.Invalid:
                error["base"] = "invalid_settings"
            except CONNECTION_ERRORS:
                error["base"] = "cannot_connect"
            else:
                if entry:
                    return self.async_update_reload_and_abort(entry, data=settings)
                return self.async_create_entry(title="Timescale Bridge", data=settings)
        return self.async_show_form(
            step_id=step,
            errors=error,
            data_schema=vol.Schema(
                {
                    vol.Required("host", default=defaults.get("host", "")): str,
                    vol.Required("port", default=defaults.get("port", 5432)): int,
                    vol.Required("database", default=defaults.get("database", "")): str,
                    vol.Required("username", default=defaults.get("username", "")): str,
                    vol.Required("password"): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                    vol.Required("sslmode", default=defaults.get("sslmode", "verify-full")): vol.In(
                        ["verify-full", "disable"]
                    ),
                }
            ),
        )

    async def async_step_adopt(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(
                title="Timescale Bridge", data=dict(self.hass.data["timescale_bridge_yaml"])
            )
        return self.async_show_form(step_id="adopt", data_schema=vol.Schema({}))


def _select(choices):
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[{"value": value, "label": text} for value, text in choices.items()],
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _meter_paths(nodes, exclude=None):
    """Build parent-before-child choices, omitting the entire excluded subtree."""
    children = {}
    for node in nodes:
        children.setdefault(node["parent_id"], []).append(node)
    duplicates = Counter((n["parent_id"], n["label"]) for n in nodes)
    paths = {}
    stack = [(None, "")]
    while stack:
        parent, prefix = stack.pop()
        if parent is not None:
            paths[str(parent)] = prefix
        for node in sorted(
            children.get(parent, []),
            key=lambda n: (n["label"].casefold(), n["series_id"]),
            reverse=True,
        ):
            sid = node["series_id"]
            if sid != exclude and str(sid) not in paths:
                name = node["label"]
                if duplicates[parent, name] > 1:
                    name = f"{name} (#{sid})"
                stack.append((sid, f"{prefix} › {name}" if prefix else name))
    return paths


def _humanize(text):
    """Capitalize word initials without losing acronyms or mixed-case names."""
    words = text.replace("_", " ").replace("-", " ").split()
    return " ".join(word[0].upper() + word[1:] for word in words)


async def _energy_choices(bridge, assigned):
    """Read catalog metadata in keyset pages; never fetch historical samples."""
    choices = {}
    after = 0
    while after is not None:
        page = await bridge.request({"type": DOMAIN + "/catalog", "after_id": after, "limit": 500})
        for row in page["series"]:
            sid = row["id"]
            if sid in assigned or row["metric"] != "energy":
                continue
            device = _humanize(row["device"]) or f"Series #{sid}"
            subtype = _humanize(row["subtype"] or "")
            choices[sid] = (device, f"{device} · {subtype}" if subtype else device)
        after = page["next_after_id"]
    return dict(sorted(choices.items(), key=lambda item: (item[1][1].casefold(), item[0])))


def _replace_meter(meters, previous, series, label, parent, *, automatic):
    """Swap one catalog binding and its direct children's series-based links together."""
    nodes = {n["series_id"]: n for n in meters}
    old = nodes.get(previous, {})
    node = {**old, "series_id": series, "label": label, "parent_id": parent}
    # Retain a resolved label for the topology API and earlier versions.
    if automatic:
        node["auto_label"] = True
    else:
        node.pop("auto_label", None)
    # Legacy rows have an implicit logical ID equal to their original series.
    # A freed series can be assigned again, but its old meter keeps its identity.
    if old:
        logical_id = old.get("meter_id", previous)
    else:
        used = {n.get("meter_id", n["series_id"]) for n in meters}
        logical_id = max(used) + 1 if series in used else series
    if logical_id != series:
        node["meter_id"] = logical_id
    nodes[previous if old else series] = node
    if old and previous != series:
        for key, child in nodes.items():
            if child["parent_id"] == previous:
                nodes[key] = {**child, "parent_id": series}
    return list(nodes.values())


class MeterOptions(config_entries.OptionsFlow):
    """Edit one config-entry topology atomically using HA's admin options endpoint."""

    selected = None
    catalog = None

    @property
    def meters(self):
        return self.config_entry.options.get("meters", [])

    async def async_step_init(self, user_input=None):
        self.initial = list(self.meters)
        return self.async_show_menu(step_id="init", menu_options=["add", "edit", "remove"])

    async def async_step_add(self, user_input=None):
        return await self._details("add", user_input)

    async def async_step_edit(self, user_input=None):
        return await self._choose("edit", user_input)

    async def async_step_remove(self, user_input=None):
        return await self._choose("remove", user_input)

    async def _choose(self, step, user_input):
        choices = _meter_paths(self.initial)
        if not choices:
            return self.async_abort(reason="no_meters")
        if user_input is not None:
            if self.meters != self.initial or user_input["series"] not in choices:
                return self.async_abort(reason="stale")
            self.selected = int(user_input["series"])
            if step == "edit":
                return await self.async_step_meter()
            return await self.async_step_confirm_remove()
        return self.async_show_form(
            step_id=step, data_schema=vol.Schema({vol.Required("series"): _select(choices)})
        )

    async def async_step_confirm_remove(self, user_input=None):
        if self.initial != self.meters:
            return self.async_abort(reason="stale")
        if any(n["parent_id"] == self.selected for n in self.meters):
            return self.async_abort(reason="has_children")
        if user_input is not None:
            return self._save([n for n in self.meters if n["series_id"] != self.selected])
        return self.async_show_form(
            step_id="confirm_remove",
            description_placeholders={"meter": _meter_paths(self.initial)[str(self.selected)]},
            data_schema=vol.Schema({}),
        )

    def _save(self, nodes):
        return self.async_create_entry(
            title="", data={**self.config_entry.options, "meters": nodes}
        )

    async def async_step_meter(self, user_input=None):
        return await self._details("meter", user_input)

    async def async_step_confirm_grid(self, user_input=None):
        if self.meters != self.initial:
            return self.async_abort(reason="stale")
        if user_input is None:
            return self.async_show_form(step_id="confirm_grid", data_schema=vol.Schema({}))
        return await self._details("meter", self.pending, confirmed=True)

    async def _details(self, step, user_input, *, confirmed=False):
        bridge = self.hass.data.get(DOMAIN)
        if bridge is None:
            return self.async_abort(reason="cannot_connect")
        nodes = {n["series_id"]: n for n in self.initial}
        old = nodes.get(self.selected, {})
        try:
            if self.catalog is None:
                async with asyncio.timeout(30):
                    self.catalog = await _energy_choices(bridge, nodes.keys() - {self.selected})
        except CONNECTION_ERRORS:
            return self.async_abort(reason="cannot_connect")
        # Pass the plain default separately from the selector's subtype and ID.
        names = {str(sid): name for sid, (name, _) in self.catalog.items()}
        choices = {str(sid): f"{name} (#{sid})" for sid, (_, name) in self.catalog.items()}
        if old and str(self.selected) not in choices:
            choices[str(self.selected)] = f"{old['label']} (#{self.selected}, unavailable)"
            if old.get("auto_label"):
                names[str(self.selected)] = old["label"]
        if not choices:
            return self.async_abort(reason="no_series")
        parents = {
            "grid": "None — independent grid feed",
            **_meter_paths(self.initial, self.selected),
        }
        errors = {}
        if user_input is not None:
            if user_input["series"] not in choices or user_input["parent"] not in parents:
                return self.async_abort(reason="stale")
            sid = int(user_input["series"])
            if sid != self.selected:
                try:
                    rows = await bridge.database.lookup([sid])
                except CONNECTION_ERRORS:
                    return self.async_abort(reason="cannot_connect")
                if not any(r["id"] == sid and r["metric"] == "energy" for r in rows):
                    return self.async_abort(reason="stale")
            if self.meters != self.initial:
                return self.async_abort(reason="stale")
            label = user_input.get("label", "").strip()
            automatic = not label
            if automatic:
                label = names.get(str(sid))
            if label:
                parent = user_input["parent"]
                if old.get("parent_id") is not None and parent == "grid" and not confirmed:
                    self.pending = dict(user_input)
                    return await self.async_step_confirm_grid()
                updated = _replace_meter(
                    self.initial,
                    self.selected,
                    sid,
                    label,
                    None if parent == "grid" else int(parent),
                    automatic=automatic,
                )
                return self._save(updated)
            errors["label"] = "empty_label"
        series = (
            vol.Required("series", default=str(self.selected)) if old else vol.Required("series")
        )
        parent_field = vol.Required("parent")
        if old or not nodes:
            parent_field = vol.Required("parent", default=str(old.get("parent_id") or "grid"))
        return self.async_show_form(
            step_id=step,
            errors=errors,
            description_placeholders=names,
            data_schema=vol.Schema(
                {
                    series: _select(choices),
                    vol.Optional(
                        "label", default="" if old.get("auto_label") else old.get("label", "")
                    ): str,
                    parent_field: _select(parents),
                }
            ),
        )
