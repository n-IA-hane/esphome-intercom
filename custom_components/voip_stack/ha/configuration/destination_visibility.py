"""Index configurable directory destinations by durable subentry identity."""

from .account_records import phone_subentry_by_endpoint_id, sip_account_subentries
from .contact_config import contact_subentries, contact_subentry_identity
from .group_records import group_subentries


def destination_owners(entry) -> dict[tuple[str, str], str]:
    """Share one identity map between the directory and its admin panel."""
    owners = {("contact", contact_subentry_identity(row).casefold()): row.subentry_id
              for row in contact_subentries(entry)}
    for row in group_subentries(entry):
        owners["group", str(row.data.get("group_id") or row.subentry_id)] = row.subentry_id
    for row in entry.subentries.values():
        if row.subentry_type == "paging":
            owners["paging", str(row.data.get("paging_group_id") or row.subentry_id)] = row.subentry_id
    return owners


def viewer_id(entry, endpoint_id: str) -> str:
    """Resolve the current authenticated phone, never a username or display name."""
    owner = phone_subentry_by_endpoint_id(entry, endpoint_id) if entry and endpoint_id else None
    if owner is None or not owner.data.get("enabled", True):
        return ""
    return owner.subentry_id if owner in sip_account_subentries(entry) else ""


def prune_directory_accounts(entry) -> None:
    store = getattr(getattr(entry, "runtime_data", None), "contacts", None)
    if store is not None and hasattr(store, "prune_directory_accounts"):
        store.prune_directory_accounts({s.subentry_id for s in sip_account_subentries(entry)},
                                       set(destination_owners(entry).values()))
