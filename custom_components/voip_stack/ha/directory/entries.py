# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Build the HA directory rows from native peers, current registrations and configured services."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

from ...pbx.plan.directory import DirectoryService, GroupDestination, GroupKind, ServiceDestination
from ...pbx.plan.peer_media_profile import peer_video_codec
from ..configuration.config import assist_config
from ..configuration.store import manual_roster_entries
from ..runtime.entry import endpoint_directory, sip_registrar

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...core.sip import SipUri
    from ...pbx.plan.peer import Peer
    from ...pbx.plan.roster import RosterEntry


def registered_roster_entries(hass: HomeAssistant) -> list[RosterEntry]:
    """Return local SIP account roster entries with active Contact bindings."""

    registrar = sip_registrar(hass)
    return list(registrar.registered_roster_entries()) if registrar is not None and registrar.enabled else []


def registered_address(row: RosterEntry) -> SipUri:
    """Reuse the registrar's parsed primary Contact only for that exact address."""
    from ...core.sip import parse_sip_uri

    primary = row.sip_contacts.primary
    if primary is not None and str(primary.uri) == row.sip_uri:
        return primary.uri
    return parse_sip_uri(row.sip_uri)


def merge_registered_entries(entries, registered_entries, endpoint_registry):
    """Overlay current registrar Contacts without making a second phone."""
    entries = list(entries)
    positions = {}
    for index, row in enumerate(entries):
        positions.setdefault(row.reference.endpoint_id, []).append(index)
    for registered in registered_entries:
        endpoint = endpoint_registry.by_username(registered.id)
        reference = registered.reference
        metadata = dict(registered.metadata or {})
        if endpoint is not None:
            # Keep the first declaration's codec, then move its replacement
            # to the end in registration order, including repeated overlays.
            previous = positions.pop(endpoint.endpoint_id, ())
            if previous:
                metadata.setdefault("sip_video_codec", peer_video_codec(None, entries[previous[0]]))
                for index in previous:
                    entries[index] = None
            reference = replace(reference, endpoint_id=endpoint.endpoint_id,
                                endpoint_kind=endpoint.kind.value, device_id=endpoint.device_id or "")
            metadata.update(
                {
                    "device_id": endpoint.device_id,
                    "capabilities": sorted(endpoint.capabilities),
                    "registered": True,
                }
            )
        row = replace(registered, metadata=metadata, reference=reference, account_username=registered.id,
                      name=endpoint.name if endpoint is not None else registered.name,
                      extension=endpoint.extension if endpoint is not None else registered.extension)
        positions.setdefault(row.reference.endpoint_id, []).append(len(entries))
        entries.append(row)
    return [row for row in entries if row is not None]


def directory_candidates(hass: HomeAssistant, peers: list[Peer], registered_entries, endpoint_registry) -> list:
    """Resolve declarations and Contact overlays before applying presentation fields."""
    from ..configuration.assist_profiles import profiles
    from ..configuration.entry import config_entry
    from ..configuration.const import CONF_ASSIST_ENDPOINT_ENABLED, CONF_ASSIST_EXTENSION
    from ...pbx.plan.groups import collect_groups
    from ...pbx.plan.roster import RosterEntry, merge_roster_overrides

    entries: list[RosterEntry] = []
    for peer in peers:
        contacts = (peer.device or {}).get("sip_contacts")
        if contacts is not None and not isinstance(contacts, Iterable):
            raise TypeError("SIP contacts must be iterable")
        entries.append(
            RosterEntry(
                id=peer.sip_uri_user or peer.name,
                account_username=peer.sip_uri_user or peer.name,
                name=peer.name,
                sip_uri=peer.contact_uri,
                address=peer.host,
                extension=peer.extension,
                port=int(peer.sip_port or 0),
                metadata={
                    "local_ha": bool(peer.is_ha),
                    "endpoint_id": peer.endpoint_id,
                    "endpoint_kind": peer.endpoint_kind,
                    "device_id": peer.device_id or "",
                    "capabilities": list(peer.capabilities),
                    "camera_entity_id": str(
                        (peer.device or {}).get("camera_entity_id") or ""
                    ),
                    "sip_transport": (
                        str((peer.device or {}).get("sip_transport") or "tcp").lower()
                        if peer.is_ha or peer.device is not None
                        else ""
                    ),
                    "sip_port": peer.sip_port,
                    "rtp_port": peer.rtp_port,
                    "registered": bool((peer.device or {}).get("registered")),
                    **({"sip_contacts": list(contacts)} if contacts is not None else {}),

                    "conference_group": peer.conference_group,
                    "conference_ring": bool(peer.conference_ring),
                    "ring_group": peer.ring_group,
                },
            )
        )
    manual_entries = manual_roster_entries(hass)
    entries = merge_roster_overrides(entries, manual_entries)
    entries = merge_registered_entries(entries, registered_entries, endpoint_registry)
    assist = assist_config(hass)
    if assist.get(CONF_ASSIST_ENDPOINT_ENABLED) and assist.get(CONF_ASSIST_EXTENSION):
        extension = assist[CONF_ASSIST_EXTENSION]
        name = str(assist.get("name") or "Assist").strip() or "Assist"
        entries.append(
            RosterEntry(
                id=name,
                name=name,
                extension=extension,
                ha_bridge=True,
                service=ServiceDestination(DirectoryService.ASSIST, name),
            )
        )
    entries.extend(profile.roster_entry() for profile in profiles(config_entry(hass)))
    groups = collect_groups(peers, manual_entries, registered_entries, existing_entries=entries)
    for group in groups.values():
        entries.append(
            RosterEntry(
                id=group.name,
                name=group.name,
                ha_bridge=True,
                enabled=bool(group.members),
                group=GroupDestination(GroupKind(group.group_type), tuple(group.members), tuple(group.ring_members)),
                metadata={"auto": bool(group.auto)},
            )
        )
    return entries


def endpoint_route_fields(entry, endpoint):
    """Apply the account policy without changing the address used for negotiation."""
    return (entry.ha_bridge or endpoint.policy.requires_ha_routing,
            {**entry.metadata, "call_policy": endpoint.policy.public_data()})


def assemble_directory_entries(hass: HomeAssistant, peers: list[Peer], registered_entries) -> list:
    """Complete routing rows when no live directory is available for composition."""
    endpoint_registry = endpoint_directory(hass)
    entries = directory_candidates(hass, peers, registered_entries, endpoint_registry)
    for index, entry in enumerate(entries):
        endpoint = endpoint_registry.get(entry.reference.endpoint_id)
        if endpoint is not None:
            bridge, metadata = endpoint_route_fields(entry, endpoint)
            entries[index] = replace(entry, ha_bridge=bridge, metadata=metadata)
    return entries
