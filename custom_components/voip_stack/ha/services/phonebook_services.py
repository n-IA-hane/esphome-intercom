# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA service handlers for the central VoIP phonebook."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, replace
import logging
from typing import Any

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..configuration.config import assist_config
from ..configuration.contact_rules import contact_from_data, validate_contact_namespace
from ..configuration.const import (
    CONF_ASSIST_ENDPOINT_ENABLED,
    CONF_ASSIST_EXTENSION,
)
from ..directory.directory_runtime import async_refresh_directory
from ..configuration.duration_policy import resolve_service_timeout
from ..runtime.entry import endpoint_directory
from ...pbx.contacts.documents import replacement_records
from ...pbx.plan.roster import dump_roster_json, parse_roster_json
from ...pbx.account.identity import normalize_roster_key
from ..configuration.store import manual_roster_entries, store_manual_roster_entries

_LOGGER = logging.getLogger(__name__)


async def _async_directory_json(hass: Any) -> str:
    entries = await async_refresh_directory(hass)
    if entries is None:
        raise ServiceValidationError("The VoIP phone directory is unavailable")
    return dump_roster_json(entries)


def _exported_contacts(hass: Any) -> list[dict[str, Any]]:
    """Manual and synced contacts with source and share fields, never credentials.

    Kept apart from ``roster_json``: ``set_contacts`` restores that roster, and
    a restore must not turn synced contacts into manual ones.
    """
    from ..runtime.entry import runtime_data

    store = getattr(runtime_data(hass), "contacts", None)
    if store is None:
        return []
    from ..configuration.entry import config_entry
    from ..contacts.runtime import export_contacts

    entry = config_entry(hass)
    return export_contacts(entry, store) if entry is not None else []


def _runtime_route_mappings(hass: Any) -> list[Mapping[str, Any]]:
    from ..configuration.mailbox_config import mailbox_settings

    mappings: list[Mapping[str, Any]] = []
    from ..configuration.parking_config import parking_settings
    parking = parking_settings(hass)
    if parking.get("enabled"):
        mappings.append({"parking_feature_routes": parking})
    from ..configuration.voicemail_config import mailbox_codes
    mappings.append({"mailbox_feature_routes": mailbox_codes(hass)})
    registry = endpoint_directory(hass)
    mappings.extend(
        {
            "id": endpoint.endpoint_id,
            "name": endpoint.name,
            "extension": endpoint.extension,
            "username": endpoint.username,
            "ring_group": endpoint.ring_group,
            "conference_group": endpoint.conference_group,
            "voicemail": mailbox_settings(hass, endpoint.endpoint_id),
        }
        for endpoint in registry.endpoints
    )
    assist = assist_config(hass)
    assist_extension = str(assist.get(CONF_ASSIST_EXTENSION) or "").strip()
    if assist.get(CONF_ASSIST_ENDPOINT_ENABLED) and assist_extension:
        mappings.append(
            {
                "id": "assist",
                "name": str(assist.get("name") or "Assist"),
                "extension": assist_extension,
            }
        )
    from ..configuration.entry import config_entry
    from ..configuration.group_config import group_records
    from ..configuration.paging_config import paging_group_configs
    entry = config_entry(hass)
    if entry is not None:
        from ..configuration.assist_profiles import profiles
        mappings.extend({"name": profile.name, "extension": profile.extension, "assist_profile": True}
                        for profile in profiles(entry))
        mappings.extend(group_records(entry).values())
        mappings.extend(paging_group_configs(entry).values())
    return mappings


def _validate_contact_namespace(hass, entries, *, existing_manual=()):
    validate_contact_namespace(entries, existing=_runtime_route_mappings(hass), existing_manual=existing_manual)


def _store_administrator_contacts(hass, entries, *, group_commands=(), preserve_profiles=False, removed_name=""):
    """Consume import membership commands into native groups before storing contacts."""
    from ..configuration.entry import config_entry
    from ..configuration.group_config import contact_group_destination, prepare_contact_group_commands

    entry = config_entry(hass)
    if entry is None:
        raise ServiceValidationError('VoIP Stack configuration is unavailable')
    commands = list(group_commands)
    incoming_ids = {contact.id for contact in entries}
    commands.extend(("conference", contact.id, ()) for contact in manual_roster_entries(hass)
                    if contact.id not in incoming_ids)
    cleaned = []
    for contact in entries:
        if 'ring_group' in contact.metadata:
            commands.append((contact_group_destination(asdict(contact)), contact.metadata['ring_group']))
        if 'conference_group' in contact.metadata:
            commands.append(("conference", contact.id, contact.metadata['conference_group']))
        cleaned.append(replace(contact, metadata={key: value for key, value in contact.metadata.items() if key != 'ring_group'}))
    commit = prepare_contact_group_commands(hass, entry, commands, contacts=[asdict(contact) for contact in cleaned])
    store_manual_roster_entries(hass, cleaned, preserve_profiles=preserve_profiles, removed_name=removed_name)
    commit()


def _current_manual_entries(hass):
    """Read the manual contacts that add/remove rewrite, failing closed.

    A rewrite writes back everything it read. If the saved set does not parse,
    reading it as empty would delete every stored contact, so refuse instead.
    """
    from homeassistant.exceptions import HomeAssistantError
    from ..configuration.store import manual_roster_entries_strict

    try:
        return manual_roster_entries_strict(hass)
    except (ValueError, TypeError) as err:
        raise HomeAssistantError(
            "The saved contacts cannot be read, so they were left unchanged. "
            "Correct or remove the invalid contact first, or replace them with set_contacts."
        ) from err


def _new_contact_data(hass, data):
    """Materialize a missing duration at the administrator input boundary."""
    metadata = dict(data.get("metadata") or {})
    if (
        (data.get("type") == "automation" or metadata.get("virtual_endpoint") == "automation")
        and "timeout" not in data
        and "automation_timeout" not in metadata
    ):
        from ..configuration.contact_config import materialize_contact_timeout

        return materialize_contact_timeout(
            data, resolve_service_timeout(hass, "automation_timeout")
        )
    return data


def build_phonebook_service_handlers(
    refresh_and_push_phonebook: Callable[[object], Awaitable[None]],
) -> dict[str, Callable[[ServiceCall], Awaitable[Any]]]:
    """Build phonebook service handlers with refresh behavior injected."""

    async def add_contact(call: ServiceCall) -> None:
        hass = call.hass
        try:
            entry = contact_from_data(_new_contact_data(hass, call.data))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        entry_keys = {
            normalize_roster_key(entry.id),
            normalize_roster_key(entry.name),
        }
        entry_keys.discard("")
        entries = [
            item
            for item in _current_manual_entries(hass)
            if not entry_keys
            & {
                normalize_roster_key(getattr(item, "id", "")),
                normalize_roster_key(getattr(item, "name", "")),
            }
        ]
        _validate_contact_namespace(hass, [entry], existing_manual=entries)
        entries.append(entry)
        commands = ()
        if 'ring_group' in call.data:
            from ..configuration.group_config import contact_group_destination
            commands = ((contact_group_destination(asdict(entry)), call.data['ring_group']),)
            entries[-1] = replace(entry, metadata={key: value for key, value in entry.metadata.items() if key != 'ring_group'})
        from ..configuration.quick_contacts import star_new_contact
        from ..runtime.entry import runtime_data

        # The action also works while the PBX itself is not running.
        store = getattr(runtime_data(hass), "contacts", None)
        known = store is None or store.manual_contact(entry.id) is not None
        _store_administrator_contacts(hass, entries, group_commands=commands, preserve_profiles=True)
        if not known and (added := store.manual_contact(entry.id)) is not None:
            star_new_contact(hass, added)
        await refresh_and_push_phonebook(hass)
        _LOGGER.info("Phonebook contact added: %s", entry.id)

    async def remove_contact(call: ServiceCall) -> None:
        hass = call.hass
        name = str(call.data["name"]).strip()
        wanted = name.lower()
        entries = _current_manual_entries(hass)
        before = len(entries)
        entries = [
            item
            for item in entries
            if getattr(item, "id", "").lower() != wanted
            and getattr(item, "name", "").lower() != wanted
            and getattr(item, "extension", "").lower() != wanted
            and getattr(item, "number", "").lower() != wanted
        ]
        _store_administrator_contacts(hass, entries, preserve_profiles=True,
                                      removed_name=wanted if before == len(entries) else "")
        await refresh_and_push_phonebook(hass)
        _LOGGER.info("Phonebook contact removed: %s (%d removed)", name, before - len(entries))

    async def set_contacts(call: ServiceCall) -> None:
        hass = call.hass
        try:
            raw = replacement_records(str(call.data.get("roster_json") or ""))
            entries = parse_roster_json([_new_contact_data(hass, item) for item in raw])
        except (ValueError, TypeError) as error:
            raise ServiceValidationError(str(error)) from error
        _validate_contact_namespace(hass, entries)
        _store_administrator_contacts(hass, entries)
        await refresh_and_push_phonebook(hass)
        _LOGGER.info("Phonebook manual contacts replaced: %d entries", len(entries))

    async def clear_contacts(call: ServiceCall) -> None:
        hass = call.hass
        _store_administrator_contacts(hass, [])
        await refresh_and_push_phonebook(hass)
        _LOGGER.info("Phonebook manual contacts cleared")

    async def export_phonebook(call: ServiceCall) -> dict[str, Any]:
        roster_json = await _async_directory_json(call.hass)
        _LOGGER.info("Phonebook exported (%d bytes)", len(roster_json))
        result: dict[str, Any] = {"roster_json": str(roster_json)}
        if call.data.get("include_contacts", False):
            result["contacts"] = _exported_contacts(call.hass)
        return result

    async def push_phonebook(call: ServiceCall) -> None:
        hass = call.hass
        await refresh_and_push_phonebook(hass)
        _LOGGER.info("LDAP phone directory refresh requested")

    return {
        "add_contact": add_contact,
        "set_contacts": set_contacts,
        "remove_contact": remove_contact,
        "clear_contacts": clear_contacts,
        "export_phonebook": export_phonebook,
        "push_phonebook": push_phonebook,
    }
