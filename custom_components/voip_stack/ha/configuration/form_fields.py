# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native field helpers shared by the entry and subentry editors."""

import json
from collections.abc import Mapping

import voluptuous as vol
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import NumberSelector, NumberSelectorConfig, SelectSelector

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

    def __init__(self, schema, sections, *, errors=None, error_key="invalid_section"):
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
                    "collapsed": not any(key in (errors or {}) for key in fields | {name}),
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


def phone_route_value(destination, own_targets=(), *, choices=None):
    """Keep editor actions distinct from literal directory names and numbers."""
    if destination is None:
        value = _ROUTE_PREFIX + "none"
    elif destination.kind == "hangup":
        value = _ROUTE_PREFIX + "hangup"
    elif destination.kind == "voicemail" and destination.target in own_targets:
        value = _ROUTE_PREFIX + "voicemail"
    else:
        value = _ROUTE_PREFIX + json.dumps([destination.kind.value, destination.target], separators=(",", ":"))
    if choices is not None:
        return next(label for label, canonical in choices.items() if canonical == value)
    return value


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


def phone_route_options(destinations, own_targets, labels, mobiles, mailboxes):
    """Build the four forwarding menus' shared options once per form."""
    options = [{"value": _ROUTE_PREFIX + action, "label": labels[action]}
               for action in ("none", "voicemail", "hangup")]
    for key, label in (mobiles or {}).items():
        options.append({"value": phone_route_value(PhoneDestination("mobile", key.removeprefix("mobile:"))),
                        "label": label, "mobile": True})
    if mobiles == {}:
        options.append({"value": _ROUTE_PREFIX + "add_mobile", "label": labels["missing_mobile"]})
    for identity, label in (mailboxes or {}).items():
        if identity not in own_targets:
            options.append({"value": phone_route_value(PhoneDestination("voicemail", identity)), "label": label})
    for row in destinations:
        options.append({"value": phone_route_value(PhoneDestination("contact", row["value"])),
                        "label": row["label"]})
    return options


def phone_route_selector(options, current, own_targets, labels, *, selected_label=None, choices=None,
                         prior_mobile_labels=None):
    selected = phone_route_value(current, own_targets)
    if current is not None:
        if current.kind == "mobile":
            options = [row for row in options if row["value"] != _ROUTE_PREFIX + "add_mobile"]
        else:
            options = list(options)
        label = selected_label or current.target
        if current.kind == "voicemail":
            label = labels["mailbox_for"].format(name=label)
        if current.kind == "mobile":
            label = labels.get("missing_mobile", "Mobile (update in Contacts)")
        options.append({"value": selected, "label": label, "mobile": current.kind == "mobile"})
    # HA's custom-value SelectSelector displays the value verbatim, without
    # resolving its option label. Keep readable values in the form and translate
    # through this form generation's choices before the existing policy decoder.
    choices = choices if choices is not None else {}
    reserved = {row["label"].casefold() for row in options[:3]}
    counts = {}
    for row in options[3:]:
        label = row["label"].casefold()
        counts[label] = counts.get(label, 0) + 1
    seen = set()
    for index, row in enumerate(options):
        if row["value"] in seen:
            continue
        seen.add(row["value"])
        label = row["label"]
        if (index >= 3 and row["value"] != _ROUTE_PREFIX + "add_mobile"
                and (label.casefold() in reserved or counts[label.casefold()] > 1)):
            decoded = phone_route_destination(row["value"], "")
            if decoded.kind != "mobile":
                label = f"{label} ({decoded.target})"
        base, suffix = label, 2
        while label in choices or (prior_mobile_labels is not None
                and label in prior_mobile_labels and prior_mobile_labels[label] != row["value"]):
            label = f"{base} ({suffix})"
            suffix += 1
        choices[label] = row["value"]
        if prior_mobile_labels is not None and row.get("mobile"):
            prior_mobile_labels[label] = row["value"]
    return SelectSelector({"options": [{"value": label, "label": label} for label in choices],
                           "custom_value": True, "mode": "dropdown"})


def _group_route_values(*values: object) -> list[str]:
    return [
        part.strip()
        for value in values
        for part in str(value or "").split(",")
        if part.strip()
    ]


def _port_selector():
    return NumberSelector(NumberSelectorConfig(min=1, max=65535, step=1, mode="box"))
