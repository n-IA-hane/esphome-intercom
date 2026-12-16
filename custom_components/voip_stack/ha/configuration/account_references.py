# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve native and stored HA account references without entering an identity migration."""

from __future__ import annotations


from typing import TYPE_CHECKING
from homeassistant.exceptions import ServiceValidationError

from ...pbx.account.endpoint_registry import EndpointAmbiguousError, EndpointLookup, EndpointRegistry
from ...pbx.account.phone_endpoint import PhoneEndpoint

from homeassistant.helpers import device_registry as dr

from .account_records import ha_reference_origins

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def resolve_ha_endpoint(registry, selector, *, entry=None):
    """Adapt saved HA references without adding aliases to SIP or the directory."""
    identity = str(selector or "").strip()
    if current := registry.by_username(identity) or registry.get(identity):
        return current
    mapping = getattr(entry, "data", {}).get("legacy_phone_references", {})
    return registry.get(mapping[identity]) if _typed_ha_reference(identity, mapping) else None


def _typed_ha_reference(identity, mapping):
    """Recognize saved HA identity fields, never a previous plain SIP login."""
    from .const import LEGACY_INITIAL_ACCOUNT_DEVICE_ID
    return identity in mapping and (identity in {'default', LEGACY_INITIAL_ACCOUNT_DEVICE_ID}
                                    or identity.startswith(('browser:', 'sip:', 'esphome:')))


def ha_account_username(hass, device_id):
    """Read an account selector through its native device and subentry owner."""
    from .entry import config_entry

    if not callable(getattr(getattr(hass, 'config_entries', None), 'async_entries', None)):
        return None
    entry = config_entry(hass)
    if entry is None:
        return None
    device = dr.async_get(hass).async_get(str(device_id))
    if device is None:
        return None
    if device.config_entry_id == entry.entry_id:
        row = entry.subentries.get(device.config_subentry_id)
        return str(row.data.get('username') or '') if row is not None and row.subentry_type == 'phone' else None
    # Existing automations may still select the associated ESPHome hardware.
    rows = [row for row in entry.subentries.values() if row.subentry_type == 'phone'
            and row.data.get('device_id') == device.id]
    return str(rows[0].data.get('username') or '') if len(rows) == 1 else None


def canonical_ha_destination[T](hass: HomeAssistant, value: T, *, device_selector: bool = False) -> T | str:
    """Adapt HA action references without creating a public SIP alias or editing a URI."""
    if not isinstance(value, str):
        return value
    from .entry import config_entry

    if not callable(getattr(getattr(hass, 'config_entries', None), 'async_entries', None)):
        return value
    entry = config_entry(hass)
    if entry is None:
        return value
    text = value.strip()
    usernames = {str(row.data.get('username') or '') for row in entry.subentries.values()
                 if row.subentry_type == 'phone'}
    matching = [username for username in usernames if username and username.casefold() == text.casefold()]
    if len(matching) == 1:
        return matching[0]
    aliases = entry.data.get('legacy_phone_references', {})
    if '@' in text or text.casefold().startswith(('sips:', 'tel:')):
        return value
    if device_selector and text in aliases:
        return aliases[text]
    if '@' in text or text.casefold().startswith(('sip:', 'sips:', 'tel:')):
        return value
    if username := ha_account_username(hass, text):
        return username
    return aliases[text] if _typed_ha_reference(text, aliases) else value


def is_legacy_default_ha_account(hass, endpoint):
    """Retain the singleton HA permission association from its stored provenance."""
    from .entry import config_entry
    if not callable(getattr(getattr(hass, 'config_entries', None), 'async_entries', None)):
        return False
    entry = config_entry(hass)
    if entry is None:
        return False
    identity = endpoint.endpoint_id
    if entry.data.get('legacy_phone_references', {}).get('default') == identity:
        return True
    runtime = getattr(entry, 'runtime_data', None)
    registry = getattr(runtime, 'endpoints', None)
    row = entry.subentries.get(registry.subentry_ids.get(identity)) if registry is not None else None
    return bool(row is not None and ('default' in ha_reference_origins(row.data)
                or (row.data.get('kind') == 'browser' and identity == 'default')))


def resolve_service_phone(
    registry: EndpointRegistry, selector: str, *, allow_internal: bool = False,
    namespace: EndpointLookup = EndpointLookup.DEVICE_ID, hass=None,
) -> PhoneEndpoint | None:
    """Resolve a native HA Device selector, then adapt saved legacy references.

    A Device selector returns a device ID, even when another phone happens to
    publish that text as its name. Older YAML actions also accepted names,
    usernames, extensions and endpoint references; that fallback must be unique
    across those namespaces rather than depending on their lookup order.
    """
    try:
        endpoint = registry.resolve(selector, namespace=namespace)
        if endpoint is not None:
            return endpoint
        if hass is not None:
            from .entry import config_entry
            entry = config_entry(hass)
            if entry is not None:
                if (endpoint := resolve_ha_endpoint(registry, selector, entry=entry)) is not None:
                    return endpoint
        if (account := registry.by_username(selector)) is not None:
            return account
        namespaces = (EndpointLookup.NAME, EndpointLookup.USERNAME,
                      EndpointLookup.EXTENSION, EndpointLookup.ENDPOINT_ID,
                      EndpointLookup.DEVICE_ID)
        if allow_internal:
            namespaces += (EndpointLookup.ENTITY_ID,)
        return registry.resolve(selector, namespace=namespaces)
    except EndpointAmbiguousError as error:
        raise ServiceValidationError(f"Ambiguous phone selector: {selector}") from error


def resolve_public_phone(registry: EndpointRegistry, selector: str, *, directory=None) -> PhoneEndpoint | None:
    """Resolve a manually entered public destination without HA/internal IDs."""
    from ...pbx.plan.phone_directory import PhoneDirectory
    from ...pbx.plan.roster import RosterEntry, RosterError

    if (account := registry.by_username(selector)) is not None:
        return account
    if str(selector).strip().casefold().startswith(('sip:', 'sips:', 'tel:')):
        return None
    rows = [row for row in directory.snapshot()
            if registry.get(row.reference.endpoint_id) is None] if directory is not None else []
    rows.extend(RosterEntry(
        id=endpoint.username, name=endpoint.name, extension=endpoint.extension,
        metadata={"endpoint_id": endpoint.endpoint_id},
    ) for endpoint in registry.endpoints)
    public_directory = PhoneDirectory(rows)
    try:
        row = public_directory.resolve(selector)
    except RosterError as error:
        raise ServiceValidationError(f"Ambiguous phone destination: {selector}") from error
    return registry.get(row.reference.endpoint_id) if row is not None else None


def resolve_service_group_reference(hass, value, kind="queue", *, strict=False):
    """Adapt a matching native service device; retain manual references verbatim."""
    from homeassistant.helpers import device_registry as dr
    from .const import DOMAIN

    device = dr.async_get(hass).async_get(str(value))
    if device is None:
        return value
    entry = hass.config_entries.async_get_entry(device.config_entry_id)
    if entry is None or entry.domain != DOMAIN:
        return value
    row = entry.subentries.get(device.config_subentry_id)
    if row is None:
        return value
    if kind == "paging" and row.subentry_type == "paging":
        return str(row.data.get("paging_group_id") or row.subentry_id)
    if row.subentry_type == "group" and row.data.get("kind") == kind:
        return str(row.data.get("group_id") or row.subentry_id)
    if strict:
        raise ServiceValidationError(f"Select configured {kind} groups")
    return value
