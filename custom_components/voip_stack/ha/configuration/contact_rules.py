# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Normalize native contact input and check its public dial routes."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from ...pbx.plan.directory import media_destination
from ...pbx.plan.durations import validate_duration
from ...pbx.plan.roster import RosterEntry
from .config_validation import GROUP_ALIAS_FIELDS, RouteOccupancy, conflicting_route, mapping_route_aliases


def _entry_mapping(entry: RosterEntry) -> dict[str, object]:
    return {
        "id": entry.id,
        "name": entry.name,
        "extension": entry.extension,
        "number": entry.number,
        "metadata": dict(entry.metadata or {}),
    }


class ContactRouteConflict(ValueError):
    """Report the conflicting public value and its owner without returning route data."""

    def __init__(self, field, value, kind, owner):
        self.placeholders = {"field": field, "value": value, "kind": kind, "owner": owner}
        super().__init__(f"Contact {field.lower()} {value!r} conflicts with {kind} {owner!r}")


def _describe_conflict(occupied, conflict):
    index = RouteOccupancy(occupied)
    owner = index.route_conflict(conflict)
    if owner in ("parking", "voicemail") and index.feature_conflict([conflict]):
        return ("Parking" if owner == "parking" else "Voicemail"), owner
    for row in occupied:
        if not isinstance(row, Mapping) or not owner:
            continue
        if str(row.get("name") or row.get("id") or row.get("username") or "").strip() != owner:
            continue
        if RouteOccupancy([row]).route_conflict(conflict) is None:
            continue
        if row.get("username"):
            return "SIP account", owner
        if row.get("group_id") or row.get("paging_group_id"):
            return "Group", owner
        if row.get("id") == "assist" or row.get("assist_profile"):
            return "Assist", owner
        return "Contact", owner
    return "Route", owner or conflict


def validate_contact_namespace(
    entries: Iterable[RosterEntry],
    *,
    existing: Iterable[Mapping[str, object]],
    existing_manual: Iterable[RosterEntry] = (),
) -> None:
    occupied = [*existing, *(_entry_mapping(item) for item in existing_manual)]
    for entry in entries:
        metadata = entry.metadata or {}
        groups = tuple(
            part.strip()
            for field in ("ring_group", "conference_group")
            for part in str(metadata.get(field) or "").split(",")
            if part.strip()
        )
        conflict = conflicting_route(
            candidate_routes=(
                entry.id,
                entry.name,
                entry.extension,
                entry.number,
            ),
            candidate_groups=groups,
            existing=occupied,
        )
        if conflict is not None:
            field = next((key for key in ("extension", "number", "name", "id")
                          if str(getattr(entry, key) or "").strip() == conflict), "group")
            kind, owner = _describe_conflict(occupied, conflict)
            raise ContactRouteConflict(field.title() if field != "id" else "ID", conflict, kind, owner)
        occupied.append(_entry_mapping(entry))


_CONFLICT_FIELDS = ("id", "name", "extension", "number")


def bulk_namespace_conflicts(
    entries: Iterable[RosterEntry],
    *,
    existing: Iterable[Mapping[str, object]],
    existing_manual: Iterable[RosterEntry] = (),
) -> list[tuple[int, str, str]]:
    """Per-entry route conflicts of many contacts, in one linear pass.

    Returns ``(index, field, owner)`` for each entry that shadows a route owned
    by ``existing``, by ``existing_manual`` or by an earlier accepted entry of
    the same batch. A conflicting entry claims nothing, so it never blocks a
    later one. ``field`` is the first of id, name, extension, number that
    conflicts and ``owner`` is the display name of whoever holds the route.
    """
    occupied = RouteOccupancy([*existing, *(_entry_mapping(item) for item in existing_manual)])
    conflicts: list[tuple[int, str, str]] = []
    for index, entry in enumerate(entries):
        mapping = _entry_mapping(entry)
        for field in _CONFLICT_FIELDS:
            value = str(mapping[field] or "").strip()
            if value and (owner := occupied.route_conflict(value)) is not None:
                conflicts.append((index, field, owner))
                break
        else:
            # Later imports only ask route_conflict about accepted contacts.
            # Keep the full registration path for rows that also declare groups.
            if any(field in entry.metadata for field in GROUP_ALIAS_FIELDS):
                occupied.add(mapping)
                continue
            label = entry.display_name.strip()
            for key in mapping_route_aliases(mapping):
                occupied.routes.add(key)
                occupied.owners.setdefault(key, label)
    return conflicts


class ContactProfileError(ValueError):
    """A contact's explicit SIP compatibility settings are inconsistent."""


def contact_from_data(data: Mapping[str, object]) -> RosterEntry:
    """Normalize a contact from either the HA editor or a service request."""
    name = str(data["name"]).strip()
    entry_id = str(data.get("id") or name).strip()

    raw_metadata = data.get("metadata")
    if raw_metadata and not isinstance(raw_metadata, Mapping):
        raise ValueError("A contact's metadata must be a mapping")
    metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
    for key in ("transport", "rtp_port", "tx_rate", "rx_rate", "tx_formats", "rx_formats",
                "max_payload_bytes", "conference_group", "conference_ring", "ring_group"):
        value = data.get(key)
        if value is not None and value != "":
            metadata[key] = value
    profile = str(data.get("sip_profile", metadata.get("sip_profile", "auto"))).strip().lower()
    audio = str(data.get("dahua_audio", metadata.get("dahua_audio", "auto"))).strip().lower()
    if profile not in {"auto", "dahua"} or audio not in {"auto", "standard", "pcm", "symmetric"}:
        raise ContactProfileError("Unknown SIP profile or Dahua audio mode")
    if audio != "auto" and profile != "dahua":
        raise ContactProfileError("Select the Dahua SIP profile before choosing its audio compatibility")
    if (data.get("type") == "automation" or metadata.get("virtual_endpoint") == "automation") and (
        profile != "auto" or audio != "auto"
    ):
        raise ContactProfileError("Automation contacts cannot select a SIP device profile")
    for key, value in (("sip_profile", profile), ("dahua_audio", audio)):
        if value == "auto":
            metadata.pop(key, None)
        else:
            metadata[key] = value
    address = str(data.get("address") or "").strip()
    sip_uri = str(data.get("sip_uri") or "").strip()
    extension = str(data.get("extension") or "").strip()
    number = str(data.get("number") or "").strip()
    kind = data.get("type") or metadata.get("virtual_endpoint") or "contact"
    selected = str(data.get("media_player") or "").strip()
    if selected and kind != "media":
        raise ValueError("Select Media to choose a media player")
    shortcuts = [v for v in (number, sip_uri) if v.casefold().startswith(("media.", "media_player.")) and "@" not in v]
    if kind == "media" or shortcuts:
        target = media_destination(selected or (shortcuts[0] if shortcuts else "") or str(metadata.get("media_target") or ""))
        if (not target or not name or kind not in ("media", "contact") or address or data.get("port")
                or sum(bool(v) for v in (selected, number, sip_uri)) > 1
                or (extension and not extension.isdigit()) or profile != "auto" or audio != "auto"):
            raise ValueError("Select one media player and an optional numeric extension")
        metadata.update(virtual_endpoint="media", media_target=target)
        sip_uri = number = ""
    raw_port = data.get("port") or 0
    if not isinstance(raw_port, (str, int, float)):
        raise ValueError("A contact port must be numeric")
    port = int(raw_port)
    if data.get("type") == "automation" or metadata.get("virtual_endpoint") == "automation":
        if not name:
            raise ValueError("An automation contact needs a name")
        if extension and not extension.isdigit():
            raise ValueError("An automation extension must be numeric")
        if address or sip_uri or number or port:
            raise ValueError("An automation contact has no physical address or external number")
        metadata.update(
            virtual_endpoint="automation",
            fallback_destination=str(data.get("fallback_destination", metadata.get("fallback_destination")) or "").strip(),
            automation_timeout=validate_duration(
                data["timeout"] if "timeout" in data else metadata.get("automation_timeout"),
                "automation_timeout",
            ),
        )
    entry = RosterEntry(
        id=entry_id,
        name=name,
        address=address,
        sip_uri=sip_uri,
        extension=extension,
        number=number,
        port=port,
        ha_bridge=bool(data.get("ha_bridge", False) or metadata.get("virtual_endpoint") in ("media", "automation")),
        enabled=bool(data.get("enabled", True)),
        metadata=metadata,
    )
    return entry
