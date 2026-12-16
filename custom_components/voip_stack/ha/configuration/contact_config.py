# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native contact records shared by the config flow and phonebook services."""

from __future__ import annotations

from collections.abc import Mapping


from .const import CONF_PHONEBOOK_CONTACTS
from ...pbx.plan.durations import validate_duration

CONTACT_SUBENTRY_TYPE = "contact"


def contact_subentries(entry):
    return [
        item
        for item in entry.subentries.values()
        if item.subentry_type == CONTACT_SUBENTRY_TYPE
    ]


def contact_subentry_identity(subentry) -> str:
    """Retain the native contact key when an early record only stored its display name."""
    if identity := subentry.data.get("id"):
        return str(identity).strip()
    if subentry.unique_id and subentry.unique_id.startswith("contact:"):
        return subentry.unique_id.removeprefix("contact:")
    return str(subentry.data.get("name") or "").strip()


def contact_dicts(entry) -> list[dict]:
    """Read legacy records only until their one-time migration completes."""
    if CONF_PHONEBOOK_CONTACTS in entry.data:
        return [
            dict(item)
            for item in entry.data[CONF_PHONEBOOK_CONTACTS]
            if isinstance(item, dict)
        ]
    return [{**item.data, "id": contact_subentry_identity(item)} for item in contact_subentries(entry)]


def materialize_contact_timeout(raw: Mapping, timeout) -> dict:
    """Copy an imported contact, seeding only its absent automation duration."""
    if not isinstance(raw, Mapping):
        raise ValueError("A contact record must be a mapping")
    result = dict(raw)
    metadata = dict(raw.get("metadata") or {})
    if raw.get("type") == "automation" or metadata.get("virtual_endpoint") == "automation":
        if "automation_timeout" not in metadata:
            selected = raw["timeout"] if "timeout" in raw else timeout
            metadata["automation_timeout"] = validate_duration(selected, "automation_timeout")
        result["metadata"] = metadata
    elif "metadata" in raw:
        result["metadata"] = metadata
    return result
