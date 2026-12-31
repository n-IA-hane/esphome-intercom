"""Index configurable directory destinations by durable subentry identity."""

from functools import partial

from .account_records import (PhoneIdentityConflict, is_sip_account, phone_endpoint_id,
                              phone_subentries, phone_subentry_by_endpoint_id, sip_account_subentries)
from .contact_config import contact_subentries, contact_subentry_identity
from .group_records import group_subentries


def destination_owners(entry) -> dict[tuple[str, str], str]:
    """Share one identity map between the directory and its admin panel."""
    owners = {("contact", contact_subentry_identity(row).casefold()): row.subentry_id
              for row in contact_subentries(entry)}
    from .assist_profiles import ASSIST_REFERENCE, profiles

    # The built-in assistant belongs to the entry, not a phone subentry.
    owners["assist", ASSIST_REFERENCE] = ASSIST_REFERENCE
    for profile in profiles(entry):
        ref = ASSIST_REFERENCE + ":" + profile.identity
        owners["assist", ref] = ref
    for row in group_subentries(entry):
        owners["group", str(row.data.get("group_id") or row.subentry_id)] = row.subentry_id
    for row in entry.subentries.values():
        if row.subentry_type == "paging":
            owners["paging", str(row.data.get("paging_group_id") or row.subentry_id)] = row.subentry_id
    for row in phone_subentries(entry):
        try:
            owners["phone", phone_endpoint_id(row)] = row.subentry_id
        except PhoneIdentityConflict:
            # Keep the directory readable while the administrator repairs this account.
            continue
    return owners


def viewer_id(entry, endpoint_id: str) -> str:
    """Resolve the current authenticated phone, never a username or display name."""
    owner = phone_subentry_by_endpoint_id(entry, endpoint_id) if entry and endpoint_id else None
    if owner is None or not owner.data.get("enabled", True):
        return ""
    return owner.subentry_id if is_sip_account(owner) else ""


def contact_lookup(hass, source_endpoint_id: str = ""):
    """Bind phonebook names to the contacts the calling account may see."""
    from ..runtime.entry import runtime_data
    from .entry import config_entry

    directory = getattr(runtime_data(hass), "directory", None)
    if directory is None or directory.closed:
        return None
    return partial(directory.contact_destination, viewer=viewer_id(config_entry(hass), source_endpoint_id))


def prune_directory_accounts(entry) -> None:
    store = getattr(getattr(entry, "runtime_data", None), "contacts", None)
    if store is not None and hasattr(store, "prune_directory_accounts"):
        store.prune_directory_accounts({s.subentry_id for s in sip_account_subentries(entry)},
                                       set(destination_owners(entry).values()))
