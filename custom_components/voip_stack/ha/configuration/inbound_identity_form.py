# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native trunk form fields for explicit called-number extraction."""

from ...drivers.sip.inbound_identity import DID_SOURCES, normalized_did_config
from ...pbx.plan.inbound_numbers import BLOCKS, EXACT, UNASSIGNED, number_plan


def did_form_fields(existing, destinations=()):
    """Return schema fields for the existing trunk form, with no extra lifecycle."""
    import voluptuous as vol
    from homeassistant.helpers.selector import (
        BooleanSelector, NumberSelector, ObjectSelector, SelectSelector, SelectSelectorConfig, TextSelector,
    )

    defaults = normalized_did_config(existing)
    routes = number_plan(existing)
    choices = {"options": list(destinations), "custom_value": True, "mode": "dropdown"}
    return {
        vol.Optional("trunk_did_source", default=defaults["trunk_did_source"]):
            SelectSelector(SelectSelectorConfig(options=list(DID_SOURCES), translation_key="trunk_did_source")),
        vol.Optional("trunk_did_header", default=defaults["trunk_did_header"]): TextSelector(),
        vol.Optional("trunk_did_fixed", default=defaults["trunk_did_fixed"]): TextSelector(),
        vol.Optional("trunk_did_fallbacks", default=defaults["trunk_did_fallbacks"]):
            SelectSelector(SelectSelectorConfig(options=list(DID_SOURCES), multiple=True, translation_key="trunk_did_source")),
        vol.Optional("trunk_did_prefix_rules", default=defaults["trunk_did_prefix_rules"]): ObjectSelector(),
        vol.Optional(EXACT, default=routes[EXACT]): ObjectSelector({
            "multiple": True, "translation_key": "did_exceptions", "fields": {
                "number": {"selector": TextSelector(), "required": True},
                "destination": {"selector": SelectSelector(choices)},
                "reject": {"selector": BooleanSelector()},
            }}),
        vol.Optional(BLOCKS, default=routes[BLOCKS]): ObjectSelector({
            "multiple": True, "translation_key": "did_blocks", "fields": {
                "prefix": {"selector": TextSelector(), "required": True},
                "digits": {"selector": NumberSelector({"min": 1, "max": 16, "mode": "box", "step": 1}),
                           "required": True},
                "extension_prefix": {"selector": TextSelector()},
            }}),
        vol.Optional(UNASSIGNED, default=routes[UNASSIGNED]): SelectSelector(choices),
        vol.Optional("preview_dids", default=False): BooleanSelector(),
    }


def validate_did_form(user_input, existing):
    """Preserve omitted fields during reconfigure and return one precise error."""
    try:
        user_input.update(normalized_did_config({**existing, **user_input}))
    except ValueError:
        return {"trunk_did_source": "trunk_did_invalid"}
    try:
        user_input.update(number_plan({**existing, **user_input}))
    except ValueError:
        return {BLOCKS: "trunk_number_plan_invalid"}
    return {}


def did_preview(data, entries, sample, *, resolve, mailboxes, unassigned, offline, unavailable, unchanged, rejected):
    """Render a small bounded preview using the same scoped matching rules as admission."""
    from ...pbx.plan.inbound_numbers import match_number
    from ...pbx.plan.directory import MailboxMode
    from ...pbx.plan.routing import RouteAction, RouteReason
    import re

    def label(value):
        return "".join(c if c.isalnum() or c in " +.-_()" else " " for c in value)[:80]

    examples = []
    if sample:
        if not re.fullmatch(r"\+?[0-9]{1,32}", sample):
            raise ValueError("Invalid preview number")
        examples.append(sample)
    examples.extend(row["number"] for row in data[EXACT][:8])
    for row in data[BLOCKS][:6]:
        examples.extend(row["prefix"] + digit * row["digits"] for digit in ("0", "9"))
        examples.extend(row["prefix"] + entry.extension[len(row["extension_prefix"]):]
                        for entry in entries if entry.extension.startswith(row["extension_prefix"])
                        and len(entry.extension) == len(row["extension_prefix"]) + row["digits"]
                        and entry.extension.isascii() and entry.extension.isdecimal())
    lines = []
    for number in dict.fromkeys(examples):
        match = match_number(data, number, entries)
        if match is None:
            target = unchanged
        elif match.rejected:
            target = rejected
        elif not match.destination:
            target = unassigned
        else:
            decision = resolve(match.destination)
            target = label(match.destination)
            details = []
            if decision.entry is None:
                details.append(unassigned)
            elif (decision.action is RouteAction.VOICEMAIL
                  and (mailbox := decision.entry.mailbox) is not None
                  and mailbox.mode is MailboxMode.DEPOSIT):
                target = label(mailboxes.get(mailbox.endpoint_id, decision.entry.display_name))
            else:
                name = label(decision.entry.display_name).strip()
                if name and name.casefold() != target.casefold():
                    details.append(name)
                if decision.action is RouteAction.REJECT:
                    details.append(offline if decision.reason is RouteReason.TARGET_UNREACHABLE else unavailable)
            if details:
                target += f" ({', '.join(details)})"
        lines.append(f"`{number}` → {target}")
        if len(lines) == 24:
            break
    return "\n\n".join(lines) or unchanged
