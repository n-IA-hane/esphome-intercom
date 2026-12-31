# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native field helpers shared by the entry and subentry editors."""

import json
from collections.abc import Mapping

import voluptuous as vol
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import ChooseSelector, NumberSelector, NumberSelectorConfig

from ...pbx.account.phone_policy import PhoneDestination

_ROUTE_PREFIX = "voip_stack:route:"


def flatten_form_sections(values, sections):
    """Native sections change presentation while persisted field names stay flat."""
    result = dict(values)
    for name, allowed in sections.items():
        nested = result.pop(name, {})
        if not isinstance(nested, Mapping) or set(nested) - set(allowed):
            raise ValueError(name)
        result.update(nested)
    return result


class SectionedSchema(vol.Schema):
    """Present native sections while one existing flat schema validates input."""

    def __init__(self, schema, sections, *, errors=None, opened=(), error_key="invalid_section"):
        self.flat_schema = schema
        self.sections = {name: set(fields) for name, fields in sections.items()}
        self.error_key = error_key
        grouped = {}
        remaining = dict(schema.schema)
        for name, fields in self.sections.items():
            children = {key: value for key, value in remaining.items()
                        if (key.schema if isinstance(key, vol.Marker) else key) in fields}
            for key in children:
                remaining.pop(key)
            if children:
                grouped[vol.Optional(name)] = section(vol.Schema(children), {
                    "collapsed": name not in opened and not any(key in (errors or {}) for key in fields | {name}),
                })
        super().__init__({**remaining, **grouped})

    def __call__(self, data):
        if not isinstance(data, Mapping):
            return self.flat_schema(data)
        try:
            values = flatten_form_sections(data, self.sections)
        except ValueError as error:
            raise vol.Invalid(self.error_key, path=[str(error)]) from error
        return self.flat_schema(values)


def phone_route_value(destination, own_targets=()):
    """Keep editor actions distinct from literal directory names and numbers."""
    if destination is None:
        return _ROUTE_PREFIX + "none"
    if destination.kind == "hangup":
        return _ROUTE_PREFIX + "hangup"
    if destination.kind == "voicemail" and destination.target in own_targets:
        return _ROUTE_PREFIX + "voicemail"
    return _ROUTE_PREFIX + json.dumps([destination.kind.value, destination.target], separators=(",", ":"))


def phone_route_destination(value, own_target):
    """Decode only form values; persisted policies keep their existing shape."""
    if value == _ROUTE_PREFIX + "none":
        return None
    if value == _ROUTE_PREFIX + "hangup":
        return PhoneDestination("hangup")
    if value == _ROUTE_PREFIX + "voicemail":
        return PhoneDestination("voicemail", own_target)
    if value.startswith(_ROUTE_PREFIX):
        raw = json.loads(value.removeprefix(_ROUTE_PREFIX))
        if not isinstance(raw, list) or len(raw) != 2 or raw[0] not in {"contact", "voicemail", "mobile"}:
            raise ValueError("Select a call destination")
        return PhoneDestination(raw[0], raw[1])
    return PhoneDestination("contact", value)


def phone_route_menus(choices, labels):
    """Group the shared destinations by the categories of the native choose selector."""
    menus = {"action": [{"value": _ROUTE_PREFIX + action, "label": labels[action]}
                        for action in ("none", "voicemail", "hangup")],
             "accounts": [], "numbers": [], "phonebook": []}
    for row in choices:
        if row.get("own"):
            continue
        section = "action" if row["section"] == "voicemail" else row["section"]
        menus[section].append({"value": row["id"], "label": phone_route_label(row, labels)})
    return menus


def phone_route_label(row, labels):
    name = row["name"] or labels.get(row["kind"]) or row["kind"]
    label = f"{name} ({row['detail']})" if row["detail"] and row["detail"] != name else name
    return labels["mailbox_for"].format(name=label) if row["kind"] == "voicemail" else label


class RouteSelector(ChooseSelector):
    """Let the account form explain a category without a destination.

    The native validation rejects it before the flow runs, and shows no reason.
    """

    def __call__(self, data):
        if isinstance(data, dict) and not data.get(data.get("active_choice")):
            return ""
        return super().__call__(data)


def phone_route_selector(menus, value, label):
    """Return one rule's field. Its current value stays selectable in every state.

    Home Assistant opens a choose selector on its first choice and gives that
    choice the default, so the first menu always contains the current value.
    """
    if all(option["value"] != value for option in menus["action"]):
        menus = {**menus, "action": [{"value": value, "label": label}, *menus["action"]]}
    config = {name: {"selector": {"select": {"options": options, "mode": "dropdown"}}}
              for name, options in menus.items() if options}
    config["manual"] = {"selector": {"text": {}}}
    return RouteSelector({"choices": config, "translation_key": "phone_route"})


def _group_route_values(*values: object) -> list[str]:
    return [
        part.strip()
        for value in values
        for part in str(value or "").split(",")
        if part.strip()
    ]


def _port_selector():
    return NumberSelector(NumberSelectorConfig(min=1, max=65535, step=1, mode="box"))
