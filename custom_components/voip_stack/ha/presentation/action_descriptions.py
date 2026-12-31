# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Project the loaded phone directory and duration defaults into HA action descriptions."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from homeassistant.const import EVENT_SERVICE_REGISTERED
from homeassistant.helpers.service import async_get_all_descriptions, async_set_service_schema

from ...pbx.plan.durations import configured_service_timeout
from ..configuration import entry as native_entry
from ..configuration.const import DOMAIN
from ..runtime.entry import runtime_data

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.config_entries import ConfigEntry
    from ...pbx.plan.phone_directory import PhoneDirectory

ACTION_DURATION_FIELDS = {
    "tts_say": ("timeout", "media_timeout"),
    "play_media": ("timeout", "media_timeout"),
    "wait_for_dtmf": ("timeout", "dtmf_timeout"),
    "add_contact": ("timeout", "automation_timeout"),
    "announce": ("timeout", "announcement_timeout"),
    "wait_unanswered": ("duration", "unanswered_wait"),
    "transcribe_voicemail": ("timeout", "transcription_timeout"),
    "start_recording": ("max_seconds", "recording_timeout"),
}


def _populate_duration_prefill(entry: ConfigEntry | None, name: str, fields) -> None:
    """Show the live stored policy as the editor prefill, including nested fields."""
    selected = ACTION_DURATION_FIELDS.get(name)
    if selected is None or entry is None:
        return
    field_name, setting_name = selected
    try:
        duration = configured_service_timeout(entry.data, setting_name)
    except ValueError:
        # An invalid owner must not present the shipped initial value as current.
        duration = None

    def populate(nested):
        for key, field in nested.items():
            if "fields" in field:
                populate(field["fields"])
            if key == field_name:
                if duration is None:
                    field.pop("default", None)
                else:
                    field["default"] = duration

    populate(fields)


async def async_update_duration_service_defaults(hass: HomeAssistant) -> None:
    """Refresh native action-editor prefills after a live PBX policy edit."""
    if not hass.services.has_service(DOMAIN, "call"):
        return

    descriptions = (await async_get_all_descriptions(hass)).get(DOMAIN, {})
    entry = native_entry.config_entry(hass)
    changed = False
    for name in ACTION_DURATION_FIELDS:
        description = descriptions.get(name)
        if description is None:
            continue
        updated = deepcopy(description)
        _populate_duration_prefill(entry, name, updated.get("fields", {}))
        if updated != description:
            async_set_service_schema(hass, DOMAIN, name, updated)
            changed = True
    if changed:
        hass.bus.async_fire(EVENT_SERVICE_REGISTERED, {"domain": DOMAIN, "service": "call"})


async def async_update_phone_service_selectors(hass: HomeAssistant, directory: PhoneDirectory | None) -> None:
    """Populate dial destinations while preserving native device control selectors."""
    if not hass.services.has_service(DOMAIN, "call") or directory is None or directory.closed:
        return

    generation = directory.generation
    rows = directory.snapshot()
    descriptions = (await async_get_all_descriptions(hass)).get(DOMAIN, {})
    runtime = runtime_data(hass)
    if (runtime is None or runtime.directory is not directory or directory.closed
            or directory.generation != generation):
        return
    from ..contacts.projection import quick_destination, starred_file_numbers
    from ..configuration.mailbox_config import mailbox_options
    from ..configuration.quick_contacts import list_filter
    from ..configuration.voicemail_config import mailbox_routes_available

    entry = native_entry.config_entry(hass)
    mailboxes = await mailbox_options(hass, entry, hass.config.language)
    if runtime.directory is not directory or directory.closed or directory.generation != generation:
        return
    deposits = {item["value"]: item["label"] for item in mailboxes} if mailboxes and mailbox_routes_available(hass) else {}
    choices = []
    destinations = {}
    offered = list_filter(runtime)
    for row in rows:
        if not row.enabled or not offered(row.id, row.metadata) or not row.metadata.get("directory_shared", True):
            continue
        target = row.id if row.addressing.managed_account else quick_destination(row)
        if target:
            destinations.setdefault(target, row.display_name)
        if row.addressing.managed_account and not row.visible_to:
            key = "voicemail." + row.reference.endpoint_id
            if key in deposits:
                choices.append({"value": "voicemail." + row.id, "label": deposits[key]})
    for target, label in starred_file_numbers(directory, offered):
        destinations.setdefault(target, label)
    destination_options = [{"value": target, "label": label}
                           for target, label in sorted(destinations.items(), key=lambda item: (item[1].casefold(), item[0].casefold()))]

    def populate(fields, action):
        for key, field in fields.items():
            if "fields" in field:
                populate(field["fields"], action)
            if key not in {"destination", "fallback_destination", "return_destination", "forward_to",
                           "busy_to", "unavailable_to", "no_answer_to", "fallback", "fallback_full",
                           "fallback_timeout", "fallback_no_agents", "fallback_disabled", "fallback_removed",
                           "fallback_join_empty", "fallback_key", "targets"}:
                continue
            options = destination_options
            if ((key == "destination" and action in {"call", "forward", "transfer"})
                    or (action == "select_inbound_destination" and key in {"destination", "fallback_destination"})):
                options = [*options, *choices]
            field["selector"] = {"select": {"options": options, "custom_value": True,
                                             "mode": "dropdown", "multiple": key == "targets"}}

    changed = False
    for name, description in descriptions.items():
        updated = deepcopy(description)
        populate(updated.get("fields", {}), name)
        _populate_duration_prefill(entry, name, updated.get("fields", {}))
        if updated != description:
            async_set_service_schema(hass, DOMAIN, name, updated)
            changed = True
    if changed:
        # The native frontend refreshes its cached action descriptions on this event.
        hass.bus.async_fire(EVENT_SERVICE_REGISTERED, {"domain": DOMAIN, "service": "call"})
