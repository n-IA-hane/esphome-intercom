# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Public and configured aliases used to identify a directory destination."""

from __future__ import annotations

from collections.abc import Iterable
from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .peer import Peer
    from .roster import RosterEntry


def directory_account_username(entry: RosterEntry | None) -> str:
    """Return the public account identity declared at directory admission."""
    return entry.addressing.account if entry is not None else ""


def directory_account_id(entry: RosterEntry) -> str:
    """Decode the canonical endpoint reference carried by a directory row."""
    return str(entry.reference.endpoint_id or "") if directory_account_username(entry) else ""


def directory_account_matches(entries: Iterable[RosterEntry], target: str) -> list[RosterEntry]:
    """Exact configured identities precede aliases and implicit SIP targets."""
    key = target.casefold()
    return [entry for entry in entries if directory_account_username(entry).casefold() == key]


def service_directory_reference(entry: RosterEntry) -> str:
    """Use the same existing service identity in composition and draft validation."""
    service = entry.addressing.service_label
    if not service:
        raise ValueError("The row has no declared service")
    return entry.reference.endpoint_id or (
        "service:assist_pipeline" if service == "assist_pipeline" else f"service:{service}:{entry.id}")


def contact_key_reference(entry: RosterEntry) -> str | None:
    """A configured contact is callable, but is never a phone/BLF principal."""
    return entry.addressing.physical_contact


def contact_dial_target(entry: RosterEntry) -> str:
    """Recognize the SIP user written by older physical phone provisioning."""
    reference = contact_key_reference(entry)
    if reference is None:
        raise ValueError("invalid_phone_key_target")
    return "contact+" + sha256(reference.casefold().encode()).hexdigest()[:20]


def same_route_name(left: str, right: str) -> bool:
    from ..account.identity import normalize_roster_key

    return bool(left and right and normalize_roster_key(left) == normalize_roster_key(right))


def peer_for_target(target: str, peers: Iterable[Peer]) -> Peer | None:
    """Match peer aliases with the same ambiguity and precedence as the public directory."""
    from .directory import DirectoryReference
    from .roster import RosterEntry, find_entry

    entries = [(RosterEntry(id=peer.sip_uri_user, name=peer.name, extension=peer.extension,
                            reference=DirectoryReference(endpoint_id=peer.endpoint_id or f"peer:{index}")), peer)
               for index, peer in enumerate(peers) if not peer.is_ha]
    selected = find_entry((entry for entry, _ in entries), target, include_number=False)
    return next((peer for entry, peer in entries if entry is selected), None)
