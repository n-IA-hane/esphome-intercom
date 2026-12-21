# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Join native contact editors with the PBX's public directory for the admin panel."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from ...pbx.contacts.model import Contact
from ...pbx.plan.directory import DirectoryService, GroupKind
from ...pbx.plan.roster import RosterEntry

DIRECTORY_SOURCE = "directory"


@dataclass(frozen=True, slots=True)
class PanelRow:
    contact: Contact
    kind: str
    shared: bool
    subentry_id: str = ""
    # Published route for resolving an in-scope group member or IVR fallback.
    # This never becomes the row's stable identity or an editor field.
    route: str = ""


def _kind_and_owner(row: RosterEntry, owners: Mapping[tuple[str, str], str]) -> tuple[str, str]:
    """Use the declared owner even if the public name or extension has changed."""
    if row.addressing.managed_account and not row.addressing.application:
        return "sip_account", owners.get(("phone", row.reference.endpoint_id), "")
    if row.service is not None:
        service = row.service
        if service.kind is DirectoryService.QUEUE:
            return "queue", owners.get(("group", service.identity), "")
        if service.kind is DirectoryService.PAGING:
            return "paging", owners.get(("paging", service.identity), "")
        if service.kind is DirectoryService.ASSIST:
            return "assist", ""
        return service.kind.value, ""
    if row.group is not None:
        kind = {GroupKind.RING: "ring_group", GroupKind.CONFERENCE: "conference"}.get(row.group.kind, "group")
        return kind, owners.get(("group", row.group.identity), "")
    if row.addressing.service_label in {"ring_group", "conference"}:
        return row.addressing.service_label, ""
    if row.reference.endpoint_kind == "group":
        return "group", ""
    if row.addressing.service_label or row.reference.endpoint_kind == "service":
        return "service", ""
    return "native", ""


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
        kind, owner = _kind_and_owner(row, owners)
        shared = row.enabled and bool(row.metadata.get("directory_shared", True))
        try:
            uri = directory_uri(row) if row.enabled else ""
        except (KeyError, TypeError, ValueError):
            # Keep the editor reachable if the PBX address is missing or invalid.
            uri = ""
        index = by_id.get(row.id.casefold())
        if index is not None and kind in {"native", "automation", "media"}:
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
        managed.append(PanelRow(contact, kind, shared, owner, row.account_username or row.id))
    managed.sort(key=lambda row: (row.contact.display_name().casefold(), row.contact.id))
    return [*native, *managed]
