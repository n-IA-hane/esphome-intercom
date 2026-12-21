# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admit one missing native destination selected by an administrator."""

from __future__ import annotations

from collections.abc import Callable
from types import MappingProxyType

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import ATTR_RESTORED
from homeassistant.core import HomeAssistant, valid_entity_id

from ...pbx.account.identity import identity_text
from ...pbx.plan.directory import DirectoryService
from ...pbx.plan.roster import RosterEntry, parse_roster_json
from .config_validation import entry_route_mappings
from .const import CONF_PHONEBOOK_CONTACTS, DOMAIN
from .contact_config import CONTACT_SUBENTRY_TYPE, contact_dicts
from .contact_devices import async_sync_automation_contact_devices
from .contact_flow import vars_from_contact
from .contact_rules import contact_from_data, validate_contact_namespace

_FIELDS = {"kind", "source", "id", "name", "extension", "enabled", "settings"}
_CONFLICT = "A contact or route already uses this identity"


def _text(data: dict, key: str, limit: int, *, required: bool = True) -> str:
    value = identity_text(data[key], key)
    if value != data[key] or len(value) > limit or (required and not value) or not value.isprintable():
        raise ValueError(f"Invalid {key}")
    return value


def _contact(record: dict) -> RosterEntry:
    if (not isinstance(record, dict) or record.keys() != _FIELDS
            or record["source"] != "subentry" or record["kind"] not in ("media", "automation")
            or not isinstance(record["enabled"], bool) or not isinstance(record["settings"], dict)):
        raise ValueError("Invalid native contact fields")
    settings = record["settings"]
    if record["kind"] == "media":
        if settings.keys() != {"media_player"}:
            raise ValueError("Invalid media contact settings")
        player = _text(settings, "media_player", 255)
        if not player.startswith("media_player.") or not valid_entity_id(player):
            raise ValueError("Invalid media player")
    else:
        if settings.keys() != {"timeout", "fallback_destination"}:
            raise ValueError("Invalid automation contact settings")
        _text(settings, "fallback_destination", 256, required=False)
    # The native editor owns timeout limits, extension rules and the stored service fields.
    return contact_from_data({
        "id": _text(record, "id", 256),
        "name": _text(record, "name", 200),
        "extension": _text(record, "extension", 64, required=False),
        "type": record["kind"],
        "enabled": record["enabled"],
        **settings,
    })


def _check_player(hass: HomeAssistant, contact: RosterEntry) -> None:
    if media := contact.service_identity(DirectoryService.MEDIA):
        state = hass.states.get(media.replace("media.", "media_player.", 1))
        if state is None or state.attributes.get(ATTR_RESTORED):
            raise ValueError("Media player not found on this Home Assistant instance")


def _check_targets(hass: HomeAssistant, entry: ConfigEntry, contact: RosterEntry) -> None:
    runtime = getattr(entry, "runtime_data", None)
    store = getattr(runtime, "contacts", None)
    if (entry.domain != DOMAIN or hass.config_entries.async_get_entry(entry.entry_id) is not entry
            or CONF_PHONEBOOK_CONTACTS in entry.data or (store is not None and not store.manual_readable)):
        raise ValueError("Existing contacts are unavailable")
    directory = getattr(runtime, "directory", None)
    _check_player(hass, contact)
    if directory is not None:
        if any(directory.resolve(key) is not None for key in (contact.id, contact.name, contact.extension) if key):
            raise ValueError(_CONFLICT)
    if fallback := contact.fallback:
        row = directory.resolve(fallback) if directory is not None else None
        # A saved alias to an outside number or SIP URI is not an internal destination.
        if (row is None or not (row.addressing.managed_account or row.service or row.group)
                or not any(directory.dial_users(row, (fallback,)))):
            raise ValueError("Choose an existing internal fallback destination")
        _check_player(hass, row)


def check_destination(hass: HomeAssistant, entry: ConfigEntry, record: dict) -> RosterEntry:
    """Preview using indexed directory lookups. Leave the persisted namespace scan to Add."""
    contact = _contact(record)
    _check_targets(hass, entry, contact)
    return contact


def prepare_destination(hass: HomeAssistant, entry: ConfigEntry, record: dict) -> Callable[[], None]:
    """Validate without writing and recheck ownership before adding this one native contact."""
    contact = check_destination(hass, entry, record)
    data = vars_from_contact(contact)
    unique_id = f"contact:{contact.id}"

    def check_namespace() -> None:
        if any(s.unique_id == unique_id for s in entry.subentries.values()):
            raise ValueError(_CONFLICT)
        try:
            # Device reconciliation reads every native record after the write.
            parse_roster_json([*contact_dicts(entry), data])
            validate_contact_namespace([contact], existing=entry_route_mappings(entry, entry.data))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError("Check existing contacts and conflicting routes") from None

    check_namespace()

    def commit() -> None:
        _check_targets(hass, entry, contact)
        check_namespace()
        subentry = ConfigSubentry(
            subentry_type=CONTACT_SUBENTRY_TYPE,
            unique_id=unique_id,
            title=contact.display_name,
            data=MappingProxyType(data),
        )
        if not hass.config_entries.async_add_subentry(entry, subentry):
            raise ValueError("Could not add the contact")
        if contact.service_identity(DirectoryService.AUTOMATION):
            async_sync_automation_contact_devices(hass, entry)

    return commit
