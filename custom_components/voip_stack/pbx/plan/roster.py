# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Canonical JSON roster and SIP routing decisions."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
from ..account.identity import normalize_roster_key
from collections.abc import Iterable, Mapping
from typing import NamedTuple
from urllib.parse import unquote

from .directory import (
    DirectoryAddressing,
    DirectoryReference,
    DirectoryService,
    GroupDestination,
    MailboxDestination,
    ServiceDestination,
)

from .durations import validate_duration
from .ring_settings import InvalidRingSetting, RingSettings
from ...core.sip_contacts import ContactLease, DirectorySipAddress, SipContactCatalog


_UNDECLARED_REFERENCE = DirectoryReference()


class RosterError(ValueError):
    """Invalid roster data."""


@dataclass(frozen=True, slots=True)
class RosterEntry:
    id: str
    name: str = ""
    address: str = ""
    sip_uri: str = ""
    extension: str = ""
    number: str = ""
    port: int = 0
    ha_bridge: bool = False
    enabled: bool = True
    metadata: dict[str, object] = field(default_factory=dict)
    # Configuration/registrar adapters declare an account's public identity.
    # Alias resolution does not infer a transport from free-form metadata.
    account_username: str = ""

    mailbox: MailboxDestination | None = None
    service: ServiceDestination | None = None
    group: GroupDestination | None = None
    ring_settings: RingSettings | InvalidRingSetting | None = field(init=False, default=None)
    fallback: str = field(init=False, default="")

    reference: DirectoryReference = _UNDECLARED_REFERENCE
    contact_leases: tuple[ContactLease, ...] = field(default=(), repr=False)
    sip_contacts: SipContactCatalog = field(init=False, repr=False)
    addressing: DirectoryAddressing = field(init=False, repr=False)
    sip_address: DirectorySipAddress = field(init=False, repr=False)

    application_timeout: float | None = field(default=None, kw_only=True)
    # Private projection only. Never serialize account IDs into a public roster.
    visible_to: tuple[str, ...] = field(default=(), kw_only=True, repr=False)
    name_is_label: bool = field(default=False, kw_only=True, repr=False)
    # Names of the linked phonebook person that call this account.
    person_aliases: tuple[str, ...] = field(default=(), kw_only=True, repr=False)
    # Several public numbers and no default. The name alone cannot select one.
    choose_number: bool = field(default=False, kw_only=True, repr=False)
    linked_contact_id: str = field(default="", kw_only=True, repr=False)
    listing_revision: str = field(default="", kw_only=True, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "sip_contacts", SipContactCatalog.from_record(
            self.id, self.account_username, self.sip_uri, self.metadata, self.contact_leases))
        if self.reference is _UNDECLARED_REFERENCE:
            object.__setattr__(self, "reference", DirectoryReference.from_record(self.metadata))
        else:
            object.__setattr__(self, "metadata", self.reference.project_into(self.metadata))

        # Imported version-2 directory records use the original metadata shape.
        # Decode it once. Runtime routing retains its immutable destination.
        mailbox = MailboxDestination.from_record(self.metadata)
        if self.mailbox is None:
            object.__setattr__(self, "mailbox", mailbox)
        elif self.mailbox != mailbox:
            object.__setattr__(self, "metadata", {**self.metadata, **self.mailbox.projection()})

        service = ServiceDestination.from_record(self.metadata, self.id)
        if self.service is None:
            object.__setattr__(self, "service", service)
        elif self.service != service:
            fields = {key: value for key, value in self.metadata.items()
                      if key not in {"virtual_endpoint", "queue_id", "paging_group_id"}}
            object.__setattr__(self, "metadata", {**fields, **self.service.projection()})

        group = GroupDestination.from_record(self.metadata)
        if self.group is None:
            object.__setattr__(self, "group", group)
        elif self.group != group:
            fields = {key: value for key, value in self.metadata.items()
                      if key not in {"group_id", "group_type", "members", "ring_members"}}
            object.__setattr__(self, "metadata", {**fields, **self.group.projection()})

        addressing = DirectoryAddressing.from_record(self.id, self.account_username, self.reference,
            self.metadata, has_dial_target=bool(self.number or self.address or self.sip_uri))
        object.__setattr__(self, "addressing", addressing)
        object.__setattr__(self, "sip_address", DirectorySipAddress.from_record(
            self.id, self.extension, self.address, self.port, self.sip_uri, self.metadata,
            addressing.sip_mode, self.sip_contacts))

        if self.group is not None or any(key in self.metadata for key in ("ring_policy", "step_timeout", "ring_timeout")):
            object.__setattr__(self, "ring_settings", RingSettings.from_record(self.metadata))
        # Invalid or absent declarations fail only if this contact is used as an
        # application. A copied directory view retains the captured scalar.
        if self.application_timeout is None:
            duration = self.metadata.get("automation_timeout")
            if isinstance(duration, (int, float)):
                object.__setattr__(self, "application_timeout", duration)
        object.__setattr__(self, "fallback", str(self.metadata.get("fallback_destination") or ""))

    def projected_metadata(self) -> dict[str, object]:
        """Render the immutable directory and application facts into the version-2 shape."""
        fields = self.reference.project_into(self.metadata)
        if self.service is not None:
            fields.update(self.service.projection())
        if self.application_timeout is not None:
            fields["automation_timeout"] = self.application_timeout
        return fields

    def require_application_timeout(self) -> float:
        """Validate this contact's acquired duration before opening an application."""
        paging = self.service is not None and self.service.kind is DirectoryService.PAGING
        return validate_duration(self.application_timeout, "announcement_timeout" if paging else "automation_timeout")

    def without_sip_contacts(self) -> RosterEntry:
        """Select only document offers from this account for the current route."""
        return replace(self, contact_leases=(), metadata={**self.metadata, "sip_contacts": []})

    def service_identity(self, kind: DirectoryService) -> str:
        """Return the identity only when the directory admitted the selected service."""
        return self.service.identity if self.service is not None and self.service.kind is kind else ""

    def offered_to(self, viewer: str = "") -> bool:
        """Whether phonebooks may show this row to one account. Without an account, to everybody."""
        if self.visible_to:
            return viewer in self.visible_to
        return bool(self.metadata.get("directory_shared", True))

    @property
    def dial_name(self) -> str:
        """A contact sharing its account login must not shadow the SIP route."""
        return "" if self.name_is_label else self.name

    @property
    def display_name(self) -> str:
        return self.name or self.id


def roster_field_allowed(key: str, value: str) -> bool:
    """One text limit for dial choices and the published phonebook."""
    budget = 2048 if key in {"address", "host", "sip_uri"} else 1024
    return len(value.encode("utf-8")) <= budget and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _entry_from_mapping(raw: dict[str, object]) -> RosterEntry:
    for key in ("id", "name", "extension", "number", "account_username", "address", "host", "sip_uri"):
        value = str(raw.get(key) or "")
        if not roster_field_allowed(key, value):
            raise RosterError(f"Invalid {key}: control characters or excessive UTF-8 length")
    entry_id = str(raw.get("id") or raw.get("name") or "").strip()
    if not entry_id:
        raise RosterError("roster entry missing id")
    address = str(raw.get("address") or raw.get("host") or "").strip()
    sip_uri = str(raw.get("sip_uri") or "").strip()
    if sip_uri:
        from ...core.sip import SipError, parse_sip_uri

        try:
            sip_uri = str(parse_sip_uri(sip_uri))
        except SipError:
            raise RosterError("Invalid SIP URI") from None
        if len(sip_uri.encode("utf-8")) > 2048:
            raise RosterError("Encoded SIP URI exceeds its wire byte budget")
    extension = str(raw.get("extension") or "").strip()
    number = str(raw.get("number") or "").strip()
    fields = raw.get("metadata") or {}
    if not isinstance(fields, (Mapping, list, tuple)):
        raise RosterError("roster metadata must contain key and value pairs")
    metadata = dict(fields)
    if metadata.get("virtual_endpoint") == "automation":
        if extension and not extension.isdigit():
            raise RosterError("An automation extension must be numeric")
        if address or sip_uri or number or raw.get("port") or raw.get("sip_port"):
            raise RosterError("An automation contact cannot declare a physical address or trunk number")
        try:
            metadata["automation_timeout"] = validate_duration(
                metadata.get("automation_timeout"), "automation_timeout"
            )
        except ValueError as error:
            raise RosterError(str(error)) from error
    port = _parse_port(raw.get("port") or raw.get("sip_port") or metadata.get("port") or metadata.get("sip_port"))
    return RosterEntry(
        id=entry_id,
        name=str(raw.get("name") or entry_id).strip(),
        address=address,
        sip_uri=sip_uri,
        extension=extension,
        number=number,
        port=port,
        ha_bridge=bool(raw.get("ha_bridge", False) or metadata.get("virtual_endpoint") == "automation"),
        enabled=bool(raw.get("enabled", True)),
        metadata=metadata,
        account_username=str(raw.get("account_username") or "").strip(),
    )


def _parse_port(value: object) -> int:
    try:
        port = int(value) if isinstance(value, (str, bytes, int, float)) else 0
    except (TypeError, ValueError):
        return 0
    return port if 1 <= port <= 65535 else 0


def parse_roster_json(value: str | bytes | dict[str, object] | list[dict[str, object]]) -> list[RosterEntry]:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="strict")
    if isinstance(value, str):
        loaded = json.loads(value or "[]")
    else:
        loaded = value
    if isinstance(loaded, dict):
        entries = loaded.get("contacts") or loaded.get("entries") or []
    else:
        entries = loaded
    if not isinstance(entries, list):
        raise RosterError("roster JSON must contain a list of contacts")
    out = [_entry_from_mapping(item) for item in entries if isinstance(item, dict)]
    ids = [entry.id.lower() for entry in out]
    if len(ids) != len(set(ids)):
        raise RosterError("duplicate roster id")
    return out


def roster_contacts(entries: list[RosterEntry]) -> list[dict[str, object]]:
    return [
        {
            "id": entry.id,
            "name": entry.name,
            "address": entry.address,
            "sip_uri": entry.sip_uri,
            "extension": entry.extension,
            "number": entry.number,
            "port": entry.port,
            "ha_bridge": entry.ha_bridge,
            "enabled": entry.enabled,
            "metadata": entry.projected_metadata(),
            **({"account_username": entry.account_username} if entry.account_username else {}),
        }
        for entry in entries
    ]


def dump_roster_json(entries: list[RosterEntry], *, account_directory: str = "") -> str:
    payload = {
        "version": 2,
        **({"account_directory": account_directory} if account_directory else {}),
        "capabilities": ["extension", "ring_group", "conference_group", "conference_ring"],
        "contacts": roster_contacts(entries),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)



def _dial_alias_key(value: str) -> str:
    """Keep compatible spacing and punctuation without changing the dialed prefix."""
    key = normalize_roster_key(value)
    if key.isdecimal() and unquote(value).lstrip(" (").startswith("+"):
        return "+" + key
    return key


def entry_matches_extension(entry: RosterEntry, target: str) -> bool:
    return bool(entry.extension) and _dial_alias_key(entry.extension) == _dial_alias_key(target)


def duplicate_numeric_extensions(entries: list[RosterEntry]) -> dict[str, tuple[str, ...]]:
    """Find numeric extensions claimed by distinct logical destinations."""
    claims: dict[str, dict[str, str]] = {}
    for entry in entries:
        extension = str(entry.extension or "").strip()
        if not extension.isdigit():
            continue
        identity = str(entry.reference.endpoint_id or entry.id).casefold()
        claims.setdefault(extension, {})[identity] = entry.display_name
    return {
        extension: tuple(sorted(owners.values()))
        for extension, owners in claims.items() if len(owners) > 1
    }


class PeerAliases(NamedTuple):
    """The public aliases of a discovered peer, without directory or media state."""

    id: str
    name: str
    extension: str
    reference: DirectoryReference
    account_username: str = ""
    number: str = ""
    person_aliases: tuple[str, ...] = ()
    name_is_label: bool = False

    @property
    def dial_name(self) -> str:
        return self.name


def _is_contact(row: RosterEntry | PeerAliases) -> bool:
    return isinstance(row, RosterEntry) and bool(row.addressing.physical_contact)


def _one_outside_number(rows: Iterable[RosterEntry | PeerAliases], target: str) -> bool:
    """A number listed for several people, like a shared landline, is still one destination."""
    return all(isinstance(row, RosterEntry) and row.addressing.physical_contact
               and row.number and _dial_alias_key(row.number) == _dial_alias_key(target)
               and not row.extension and not row.sip_address.request_uri()
               for row in rows)


def find_entry[T: (RosterEntry, PeerAliases)](
    entries: Iterable[T], target: str, *, include_extension: bool = True,
    include_number: bool = True, literal_only: bool = False, include_internal_ids: bool = False,
) -> T | None:
    """Resolve exact public aliases first, then the shared legacy spelling.

    Internal references are an explicit adapter for persisted membership,
    never an implicit public destination namespace. Every selected tier
    rejects aliases owned by different destinations.
    """
    raw = str(target or "").strip().casefold()
    if not raw:
        return None

    def aliases(entry: T, *, internal: bool, contact_number: bool = True) -> list[str]:
        # An ID derived from the name goes with it to the linked account.
        derived = entry.name_is_label and _dial_alias_key(entry.id) == _dial_alias_key(entry.name)
        values = [entry.account_username, "" if derived else entry.id, entry.dial_name, *entry.person_aliases]
        if include_extension:
            values.append(entry.extension)
        if include_number and contact_number:
            values.append(entry.number)
        if internal and include_internal_ids:
            values.extend((entry.reference.endpoint_id, entry.reference.device_id))
        return [str(value).strip() for value in values if value]

    rows = tuple(entries)
    # Configured dial identities precede presentation-only phone aliases.
    # A group's public name can match another phone's display label.
    primary, people = {}, {}
    for entry in rows:
        if any(alias.strip().casefold() == raw for alias in entry.person_aliases):
            people[str(entry.reference.endpoint_id or entry.id).casefold()] = entry
        values = [entry.account_username] if entry.account_username else [entry.dial_name]
        if include_extension:
            values.append(entry.extension)
        if include_number:
            values.append(entry.number)
        if any(str(value or "").strip().casefold() == raw for value in values if value):
            identity = str(entry.reference.endpoint_id or entry.id).casefold()
            primary[identity] = entry
    # Two people with one name are ambiguous. A login, extension, group or service keeps its own.
    if people and all(_is_contact(entry) for entry in primary.values()):
        primary.update(people)
    if len(primary) > 1 and raw.isdecimal() and any(str(row.extension).strip().casefold() == raw for row in primary.values()):
        primary = {identity: entry for identity, entry in primary.items()
                   if (entry.account_username
                       or str(entry.extension).strip().casefold() == raw
                       or str(entry.name).strip().casefold() == raw
                       or str(entry.number).strip().casefold() != raw)}
    if include_internal_ids:
        references = dict(primary)
        for entry in rows:
            reference = entry.reference
            if any(value.strip().casefold() == raw for value in (reference.endpoint_id, reference.device_id)):
                references[(reference.endpoint_id or entry.id).casefold()] = entry
        if len(references) > 1:
            raise RosterError('Ambiguous directory reference')
        if references:
            return next(iter(references.values()))
    if len(primary) > 1 and not _one_outside_number(primary.values(), raw):
        raise RosterError("The configured dial destination is ambiguous")
    if primary:
        return next(iter(primary.values()))
    for internal, normalize in ((True, lambda value: value.casefold()), (False, _dial_alias_key)):
        wanted = normalize(raw)
        matches = {}
        for entry in rows:
            if wanted and any(normalize(value) == wanted for value in aliases(entry, internal=internal)):
                identity = str(entry.reference.endpoint_id or entry.id).casefold()
                matches[identity] = entry
        if len(matches) > 1 and raw.isdecimal() and any(
            str(entry.extension).strip() == raw for entry in matches.values()
        ):
            # An internal extension wins over a contact's external number.
            # Another account that explicitly owns the same public name
            # remains ambiguous; never choose the first destination.
            matches = {identity: entry for identity, entry in matches.items()
                       if any(normalize(value) == wanted
                              for value in aliases(entry, internal=internal, contact_number=False))}
        if len(matches) > 1 and not _one_outside_number(matches.values(), raw):
            raise RosterError("Ambiguous directory destination")
        if matches:
            return next(iter(matches.values()))
        if literal_only:
            break
    return None


def merge_roster_overrides(entries: list[RosterEntry], overrides: list[RosterEntry]) -> list[RosterEntry]:
    """Apply manual phonebook overlays without duplicating discovered endpoints."""

    merged = list(entries)
    if not overrides:
        return merged

    def keys(row: RosterEntry) -> Iterable[tuple[str, str]]:
        for alias in {normalize_roster_key(row.id), normalize_roster_key(row.dial_name)}:
            if alias:
                yield "alias", alias
        if row.reference.device_id:
            yield "device", row.reference.device_id
        if row.reference.endpoint_id:
            yield "endpoint", row.reference.endpoint_id

    positions: dict[tuple[str, str], set[int]] = {}

    def remember(index: int, row: RosterEntry) -> None:
        for key in keys(row):
            positions.setdefault(key, set()).add(index)

    for index, row in enumerate(merged):
        remember(index, row)
    for override in overrides:
        # Keep the first eligible row across every key. An address-book label
        # can match an account, but only an explicit id can override that peer.
        candidates = (pos for key in keys(override) for pos in positions.get(key, ())
                      if key[0] != "alias" or not (override.metadata.get("contact_source")
                                                  and merged[pos].addressing.managed_account))
        index = min(candidates, default=-1)
        if index < 0:
            remember(len(merged), override)
            merged.append(override)
            continue
        current = merged[index]
        # An overlay can replace names and ids. Retire only this row's keys.
        for key in keys(current):
            positions[key].remove(index)
        metadata = dict(current.metadata)
        metadata.update({key: value for key, value in override.metadata.items() if value not in (None, "")})
        merged[index] = RosterEntry(
            id=override.id or current.id,
            name=override.name or current.name,
            address=override.address or current.address,
            sip_uri=override.sip_uri or current.sip_uri,
            extension=override.extension or current.extension,
            number=override.number or current.number,
            port=override.port or current.port,
            ha_bridge=bool(override.ha_bridge or current.ha_bridge),
            enabled=bool(override.enabled and current.enabled),
            metadata=metadata,
            contact_leases=override.contact_leases or current.contact_leases,
            account_username=override.account_username or current.account_username,
            reference=DirectoryReference(
                override.reference.endpoint_id or current.reference.endpoint_id,
                override.reference.endpoint_kind or current.reference.endpoint_kind,
                override.reference.device_id or current.reference.device_id,
            ),
        )
        remember(index, merged[index])
    return merged
