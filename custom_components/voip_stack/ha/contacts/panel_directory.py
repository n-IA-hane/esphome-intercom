# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Join native contact editors with the PBX's public directory for the admin panel."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from ...pbx.contacts.model import Contact
from ...pbx.plan.directory import DirectoryService
from ...pbx.plan.directory_aliases import directory_account_id, service_directory_reference
from ...pbx.plan.phone_directory import directory_destination_kind
from ...pbx.plan.roster import RosterEntry

DIRECTORY_SOURCE = "directory"

# Navigation labels for the admin panel, independent of call policy and delivery.
_PANEL_CATEGORIES = {
    "sip_account": "extensions",
    "sip_device": "extensions",
    "address_book": "phonebook",
    "native": "phonebook",
    "automation": "automations",
    "group": "groups",
    "ring_group": "groups",
    "conference": "groups",
    "paging": "groups",
    "queue": "groups",
}


@dataclass(frozen=True, slots=True)
class PanelRow:
    contact: Contact
    kind: str
    shared: bool
    subentry_id: str = ""
    # Published route for resolving an in-scope group member or IVR fallback.
    # This never becomes the row's stable identity or an editor field.
    route: str = ""
    photo_key: tuple[str, str] | None = None

    @property
    def category(self) -> str:
        if self.contact.account_links and not self.contact.has_directory_target():
            return "extensions"
        return _PANEL_CATEGORIES.get(self.kind, "services")


def destination_owner(row: RosterEntry, owners: Mapping[tuple[str, str], str]) -> str:
    """Resolve the native editor by durable identity even after a rename."""
    if account := directory_account_id(row):
        return owners.get(("phone", account), "")
    if row.service_identity(DirectoryService.ASSIST):
        return owners.get(("assist", service_directory_reference(row)), "")
    if queue := row.service_identity(DirectoryService.QUEUE):
        return owners.get(("group", queue), "")
    if paging := row.service_identity(DirectoryService.PAGING):
        return owners.get(("paging", paging), "")
    if row.group:
        return owners.get(("group", row.group.identity), "")
    return owners.get(("contact", row.id.casefold()), "")


def internal_rows(
    native: list[PanelRow],
    snapshot: Iterable[RosterEntry],
    owners: Mapping[tuple[str, str], str],
    directory_uri: Callable[[RosterEntry], str],
) -> list[PanelRow]:
    """Preserve native contact fields and append destinations owned by the PBX."""
    by_id = {row.contact.id.casefold(): index for index, row in enumerate(native)}
    managed = []
    for row in snapshot:
        # Manual and synced contacts belong to the store, including during a
        # pending refresh after a deletion or a sharing change.
        if row.metadata.get("contact_source"):
            continue
        kind = directory_destination_kind(row)
        shared = row.enabled and bool(row.metadata.get("directory_shared", True))
        try:
            uri = directory_uri(row) if row.enabled else ""
        except (KeyError, TypeError, ValueError):
            # Keep the editor reachable if the PBX address is missing or invalid.
            uri = ""
        index = by_id.get(row.id.casefold())
        if index is not None and kind in {"contact", "automation", "media"}:
            existing = native[index]
            contact = existing.contact
            if existing.kind == "sip_device" or (uri and not contact.sip_uris):
                contact = replace(contact, sip_uris=(uri,) if uri else ())
            native[index] = replace(existing, contact=contact, shared=shared and existing.shared)
            continue
        # Registration addresses, device data and service configuration never
        # enter the panel. Only expose the SIP address routed through HA.
        contact = Contact(
            id=row.reference.endpoint_id or row.id,
            source_id=DIRECTORY_SOURCE,
            name=row.display_name,
            extension=row.extension,
            enabled=row.enabled,
            sip_uris=(uri,) if uri else (),
        )
        account = directory_account_id(row)
        managed.append(PanelRow(
            contact, "native" if kind == "contact" else kind, shared, destination_owner(row, owners),
            route=row.account_username or row.id, photo_key=("sip_account", account) if account else None,
        ))
    managed.sort(key=lambda row: (row.contact.display_name().casefold(), row.contact.id))
    return [*native, *managed]
