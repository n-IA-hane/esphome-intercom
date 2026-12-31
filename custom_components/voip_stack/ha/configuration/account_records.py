# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read logical-phone subentries and enforce their canonical account identity."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ...pbx.account.phone_endpoint import EndpointKind
from ...pbx.contacts.numbers import dialable
from ...pbx.plan.feature_address import PersonRoute

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry, ConfigSubentry

PHONE_SUBENTRY_TYPE = "phone"
CONF_PHONE_ENDPOINT_ID = "endpoint_id"


class PhoneIdentityConflict(ValueError):
    """Keep inconsistent persisted identities unchanged for explicit repair."""

    def __init__(self, phone: str, canonical: str, legacy: str, *, subentry_id: str = ""):
        super().__init__("phone_identity_conflict")
        self.phone, self.canonical, self.legacy = phone, canonical, legacy
        self.subentry_id = subentry_id


class PhoneRouteConflict(ValueError):
    """An account would take a route that is already in use."""

    def __init__(self, phone: str, route: str):
        self.phone, self.route = phone, route
        super().__init__(f"SIP account {phone!r} conflicts with route {route!r}. "
                         "Assign distinct names, SIP usernames or extensions and retry.")


def legacy_account_source(subentry: ConfigSubentry) -> EndpointKind | None:
    """Identify native declarations that predate a dedicated SIP account record."""
    kind = subentry.data.get("kind")
    if kind == EndpointKind.BROWSER.value:
        return EndpointKind.BROWSER
    if kind == EndpointKind.ESPHOME.value:
        return EndpointKind.ESPHOME
    return None


def ha_reference_origins(data) -> tuple[str, ...]:
    return tuple(binding['reference'].removeprefix('legacy_ha_phone:')
        for binding in data.get('ha_bindings') or () if isinstance(binding, Mapping)
        and binding.get('source') == 'migration' and isinstance(binding.get('reference'), str)
        and binding['reference'].startswith('legacy_ha_phone:'))


def phone_subentries(entry: ConfigEntry) -> list[ConfigSubentry]:
    """Return every logical-phone subentry owned by the integration entry."""
    return [
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == PHONE_SUBENTRY_TYPE and subentry.data.get("kind") != EndpointKind.ESPHOME.value
    ]


def is_sip_account(row) -> bool:
    return row.subentry_type == PHONE_SUBENTRY_TYPE and row.data.get("kind") == EndpointKind.SIP_ACCOUNT.value


def sip_account_subentries(entry: ConfigEntry) -> list[ConfigSubentry]:
    """Only configured SIP accounts can opt into native client delivery."""
    return [sub for sub in entry.subentries.values() if is_sip_account(sub)]


def validate_account_person(hass, value, *, current=None) -> str:
    """Validate an optional HA identity independently of its photo, user or trackers."""
    from homeassistant.core import valid_entity_id
    from homeassistant.helpers import entity_registry as er

    if value is None or value == "":
        return ""
    if (not isinstance(value, str) or not value.startswith("person.") or not valid_entity_id(value)
            or (value != current and hass.states.get(value) is None and er.async_get(hass).async_get(value) is None)):
        raise ValueError("invalid_account_person")
    return value


def account_owns_name(entry, contact):
    """Only an explicit link can reserve this label for its own SIP login."""
    if not contact or not contact.name or not entry:
        return False
    for link in contact.account_links:
        account = entry.subentries.get(link.subentry_id)
        if (link.entry_id == entry.entry_id and account and is_sip_account(account)
                and str(account.data.get("username") or "").strip().casefold() == contact.name.strip().casefold()):
            return True
    return False


def person_account(entry, contact) -> tuple[str, bool]:
    """The account a linked person answers on, and whether the name alone calls it."""
    accounts = [(link.subentry_id, account.data) for link in contact.account_links if entry is not None
                and link.entry_id == entry.entry_id and (account := entry.subentries.get(link.subentry_id))
                and is_sip_account(account) and account.data.get("enabled", True)]
    if not contact.name or not accounts:
        return "", False
    name = contact.name.strip().casefold()
    # A login always means its own account. Otherwise the first link is the main one.
    named = next((row for row, data in accounts if str(data.get("username") or "").strip().casefold() == name), "")
    chosen = next((dialable(n.raw) for n in contact.numbers if n.preferred and not n.private), "")
    preferred = next((row for row, data in accounts if chosen and chosen in (data.get("username"), data.get("extension"))), "")
    return named or preferred or accounts[0][0], bool(named or preferred or not chosen)


def name_calls(entry, contact, public) -> tuple[str, str]:
    """The type and exact number the name alone calls. Both are empty when it must be chosen.

    ``public`` is the same contact without private numbers.
    """
    account, by_name = person_account(entry, contact)
    if by_name:
        data = entry.subentries[account].data
        return PersonRoute.EXTENSION.value, str(data.get("extension") or data.get("username") or "")
    if (chosen := public.default_number()) is None:
        return "", ""
    return PersonRoute.of(chosen.label).value, dialable(chosen.raw)


def linked_contact(entry, row):
    store = getattr(getattr(entry, "runtime_data", None), "contacts", None)
    if store is not None and getattr(row, "subentry_id", None):
        return store.contact_for_account(entry.entry_id, row.subentry_id)
    return None


def account_identity(entry, row) -> str:
    """Resolve the assigned person from its one current owner."""
    # An explicit SIP assignment remains authoritative until migration succeeds.
    if person := row.data.get("person"):
        return person
    if contact := linked_contact(entry, row):
        return entry.runtime_data.contacts.person_for(contact.id)
    return ""


def route_account_identity(entry, row, data):
    """Move a validated account edit to its contact before storing the account."""
    person = data.get("person") or ""
    if contact := linked_contact(entry, row):
        if row.data.get("person") and row.data["person"] == person:
            return
        entry.runtime_data.contacts.upsert_manual(
            [contact], person=person, resolve_assignments=bool(row.data.get("person")),
        )
        data.pop("person", None)


def update_person_references(hass, entry: ConfigEntry, previous: str, replacement: str | None) -> None:
    """Keep SIP assignments on entity rename and drop them on permanent removal."""
    for row in sip_account_subentries(entry):
        if row.data.get("person") != previous:
            continue
        data = dict(row.data)
        if replacement:
            data["person"] = replacement
        else:
            data.pop("person")
        hass.config_entries.async_update_subentry(entry, row, data=data)


def phone_endpoint_id(subentry: ConfigSubentry) -> str:
    """Read the native unique identity, with compatibility for legacy records."""
    unique_id = str(getattr(subentry, "unique_id", None) or "")
    legacy = str(subentry.data.get(CONF_PHONE_ENDPOINT_ID) or "").strip()
    if unique_id:
        identity = unique_id.removeprefix("phone:").strip()
        if not identity or (legacy and legacy != identity):
            raise PhoneIdentityConflict(subentry.title, identity, legacy, subentry_id=getattr(subentry, "subentry_id", ""))
        return identity
    if not legacy:
        raise PhoneIdentityConflict(subentry.title, unique_id, legacy, subentry_id=getattr(subentry, "subentry_id", ""))
    return legacy


def account_number_exceptions(entry: ConfigEntry | None) -> dict[str, tuple[str, ...]]:
    """Project exceptions from the owning account. A deleted login cannot donate them to a new one."""
    from ...pbx.plan.trunk_policy import EXTERNAL_CALL_ALLOWED_NUMBERS, validate_external_numbers

    limits = {}
    if entry is not None:
        for row in phone_subentries(entry):
            if values := row.data.get(EXTERNAL_CALL_ALLOWED_NUMBERS):
                limits[phone_endpoint_id(row)] = validate_external_numbers(values)
    return limits


def phone_subentry_data(subentry: ConfigSubentry) -> dict[str, Any]:
    """Project the canonical identity into the existing public data contract."""
    return {**subentry.data, CONF_PHONE_ENDPOINT_ID: phone_endpoint_id(subentry)}


def phone_subentry_storage_data(subentry: ConfigSubentry, data: Mapping[str, Any]) -> dict[str, Any]:
    """Keep compatibility IDs in DTOs, not duplicated in canonical storage."""
    identity = phone_endpoint_id(subentry)
    result = dict(data)
    supplied = str(result.get(CONF_PHONE_ENDPOINT_ID) or "").strip()
    if supplied and supplied != identity:
        raise PhoneIdentityConflict(subentry.title, identity, supplied, subentry_id=getattr(subentry, "subentry_id", ""))
    if getattr(subentry, "unique_id", None):
        result.pop(CONF_PHONE_ENDPOINT_ID, None)
    return result


def phone_subentry_by_endpoint_id(
    entry: ConfigEntry, endpoint_id: str
) -> ConfigSubentry | None:
    wanted = str(endpoint_id or "").strip().casefold()
    runtime = getattr(entry, "runtime_data", None)
    registry = getattr(runtime, "endpoints", None)
    if registry is not None:
        endpoint = registry.get(endpoint_id)
        canonical_id = endpoint.endpoint_id if endpoint is not None else endpoint_id
        subentry_id = registry.subentry_ids.get(canonical_id)
        subentry = entry.subentries.get(subentry_id)
        if (
            subentry is not None
            and subentry.subentry_type == PHONE_SUBENTRY_TYPE
            and phone_endpoint_id(subentry).casefold() == wanted
        ):
            return subentry
    # Draft configuration and setup can precede the runtime index. Read the
    # canonical subentries in that case, including edits awaiting registry sync.
    return next(
        (
            subentry
            for subentry in phone_subentries(entry)
            if phone_endpoint_id(subentry).casefold() == wanted
        ),
        None,
    )
