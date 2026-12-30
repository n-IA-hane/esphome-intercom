# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Immutable registration and negotiated-capability declarations imported from a directory row."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from enum import StrEnum
from math import isfinite
import re
import time

from .rtp_capabilities import PeerEvidence
from .audio_format import AudioFormat, parse_audio_format_token
from .sip import SipError, SipUri, parse_sip_uri


# These describe one registered Contact. Account-wide options are retained
# when projecting an individual binding into the version-2 roster format.
_BINDING_FIELDS = frozenset({
    "sip_contacts", "uri", "transport", "q", "user_agent", "sip_transport",
    "sip_capabilities_known", "sip_audio_tx_formats", "sip_audio_rx_formats",
    "sip_audio_receiver_ptime", "sip_audio_receiver_maxptime", "sip_video_codec", "audio_mode",
    "sip_audio_tx_geometry_complete", "sip_audio_rx_geometry_complete",
    "sip_options_evidence", "sip_h264_receive_profiles",
    "tx_formats", "rx_formats",
})


@dataclass(frozen=True, slots=True)
class _Record:
    """A read-only copy of optional v2 fields with their original JSON shapes."""

    fields: tuple[tuple[str, object], ...]

    @classmethod
    def capture(cls, source: Mapping[str, object]) -> _Record:
        return cls(tuple((key, _freeze(value)) for key, value in source.items()))

    def render(self) -> dict[str, object]:
        return {key: _thaw(value) for key, value in self.fields}


@dataclass(frozen=True, slots=True)
class _Array:
    items: tuple[object, ...]


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return _Record.capture(value)
    if isinstance(value, list):
        return _Array(tuple(_freeze(item) for item in value))
    if isinstance(value, tuple):
        return tuple(_freeze(item) for item in value)
    return deepcopy(value)


def _thaw(value: object) -> object:
    if isinstance(value, _Record):
        return value.render()
    if isinstance(value, _Array):
        return [_thaw(item) for item in value.items]
    if isinstance(value, tuple):
        return tuple(_thaw(item) for item in value)
    return deepcopy(value)


@dataclass(frozen=True, slots=True)
class ContactOptionsEvidence:
    """One short-lived OPTIONS observation, fenced by its registrar lease."""

    username: str
    uri: str
    generation: str
    flow_key: tuple[object, ...]
    user_agent: str
    observed_at: float
    valid_until: float
    observation_id: str = ""

    def fresh(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return self.observed_at <= now < self.valid_until

    @classmethod
    def from_record(cls, record: Mapping[str, object], lease: ContactLease | None) -> ContactOptionsEvidence | None:
        raw = record.get("sip_options_evidence")
        if lease is None or not isinstance(raw, Mapping) or record.get("registered") is not True:
            return None
        try:
            observed, deadline = float(raw["observed_at"]), float(raw["valid_until"])
            if (not isfinite(observed) or not isfinite(deadline)
                    or not 0 < deadline - observed <= 300.000001
                    or raw["source"] != "contact_options"
                    or raw["username"].casefold() != lease.account_username.casefold()
                    or raw["uri"] != lease.uri or raw["generation"] != lease.generation
                    or raw["user_agent"] != str(record.get("user_agent") or "")
                    or not isinstance(raw["observation_id"], str) or not raw["observation_id"]
                    or not isinstance(raw["flow_key"], (tuple, list))):
                return None
            return cls(lease.account_username, lease.uri, lease.generation,
                       tuple(raw["flow_key"]), raw["user_agent"], observed, deadline, raw["observation_id"])
        except (KeyError, TypeError, ValueError, AttributeError):
            return None


@dataclass(frozen=True, slots=True)
class ContactMedia:
    known: bool = False
    audio: PeerEvidence = PeerEvidence()
    video_codec: str | None = None
    user_agent: str = ""
    profile: str = "auto"
    dahua_audio: str = "auto"
    registered: bool = False
    options: ContactOptionsEvidence | None = None
    send_preference: tuple[AudioFormat, ...] = ()
    receive_preference: tuple[AudioFormat, ...] = ()

    h264_receive_profiles: tuple[str, ...] = ()

    def initial_offer_evidence(self) -> PeerEvidence:
        """OPTIONS restriction is client policy, not a standards-level guarantee."""
        return replace(self.audio, complete=True) if self.options is not None and self.options.fresh() else self.audio

    @classmethod
    def from_record(cls, record: Mapping[str, object], lease: ContactLease | None = None,
                    *, declared_preferences: bool = False) -> ContactMedia:
        known = bool(record.get("sip_capabilities_known"))
        video = record.get("sip_video_codec")
        codec = str(video).strip().lower() if video is not None else None
        def formats(key: str) -> tuple[AudioFormat, ...]:
            if not declared_preferences:
                return ()
            raw = record.get(key)
            if isinstance(raw, str):
                raw = [raw]
            if not isinstance(raw, (tuple, list)):
                return ()
            try:
                return tuple(parse_audio_format_token(value) for value in raw)
            except (TypeError, ValueError, AttributeError):
                return ()

        profiles = record.get("sip_h264_receive_profiles")
        return cls(
            known, PeerEvidence.from_options(record) if known else PeerEvidence(),
            codec if codec in {"", "h264", "jpeg"} else None,
            str(record.get("user_agent") or "").strip(),
            str(record.get("sip_profile") or "auto").strip().casefold(),
            str(record.get("dahua_audio") or "auto").strip().casefold(),
            bool(record.get("registered")),
            ContactOptionsEvidence.from_record(record, lease),
            formats("tx_formats"), formats("rx_formats"),
            tuple(p for p in profiles if isinstance(p, str)) if isinstance(profiles, (list, tuple)) else (),
        )


@dataclass(frozen=True, slots=True)
class ContactLease:
    account_username: str
    uri: str
    generation: str


@dataclass(frozen=True, slots=True)
class SipContact:
    uri: SipUri
    transport: str
    q: float
    media: ContactMedia
    _projection: _Record = field(repr=False, hash=False)
    lease: ContactLease | None = None

    def roster_fields(self) -> dict[str, object]:
        """Render a fresh version-2 view independent of subsequent registration changes."""
        return self._projection.render()


@dataclass(frozen=True, slots=True)
class SipContactCatalog:
    """A missing declaration permits a static URI. An explicit empty list has no bindings."""

    account_username: str
    registered: bool
    declared: tuple[SipContact, ...] | None
    primary: SipContact | None
    media: ContactMedia
    error: str = ""

    def contacts(self) -> tuple[SipContact, ...]:
        if self.error:
            raise ValueError(self.error)
        if self.declared is not None:
            return self.declared
        return (self.primary,) if self.primary is not None else ()

    @classmethod
    def from_record(
        cls, identity: str, username: str, uri: str, record: Mapping[str, object],
        leases: tuple[ContactLease, ...] = (),
    ) -> SipContactCatalog:
        account = username or identity
        bindings = {lease.uri: lease for lease in leases if lease.account_username.casefold() == account.casefold()}
        rows = record.get("sip_contacts")
        registered = bool(record.get("registered"))

        def account_media() -> ContactMedia:
            return ContactMedia.from_record(record, bindings.get(uri),
                declared_preferences=record.get("registered") is not True)

        try:
            if rows is None:
                media = account_media()
                primary = None
                if uri:
                    address = parse_sip_uri(uri)
                    primary = SipContact(address, _transport(address), 1.0, media,
                                         _Record.capture(record), bindings.get(str(address)))
                return cls(account, media.registered, None, primary, media)
            if not isinstance(rows, list):
                raise ValueError(f"sip_contacts for {identity!r} must be a list")
            # A registration row projects the best binding at its top level.
            # No sibling can inherit that binding's receive ceiling, codecs or UA.
            inherited = {key: value for key, value in record.items() if key not in _BINDING_FIELDS}
            if registered:
                inherited.pop("sip_profile", None)
            elif not record.get("sip_capabilities_known") and "sip_video_codec" in record:
                inherited["sip_video_codec"] = record["sip_video_codec"]
            unique: dict[str, SipContact] = {}
            for row in rows:
                if not isinstance(row, Mapping):
                    raise ValueError(f"invalid SIP Contact for {identity!r}")
                address_text = str(row.get("uri") or "").strip()
                priority = row.get("q", 1.0)
                if not isinstance(priority, (int, float, str, bytes)):
                    raise ValueError(f"invalid SIP Contact for {identity!r}")
                q = float(priority)
                if not address_text or not 0 <= q <= 1:
                    raise ValueError(f"invalid SIP Contact for {identity!r}")
                address = parse_sip_uri(address_text)
                transport = str(row.get("transport") or "").strip().lower()
                if transport not in {"udp", "tcp", "tls"}:
                    transport = _transport(address)
                if transport not in {"udp", "tcp", "tls"}:
                    raise ValueError(f"unsupported SIP transport for {identity!r}")
                fields = {**inherited, **row, "sip_transport": transport}
                if record.get("configured_video_enabled") is False:
                    fields.update(configured_video_enabled=False, sip_video_codec="")
                key = str(address).lower()
                if key not in unique:
                    unique[key] = SipContact(address, transport, q, ContactMedia.from_record(
                        fields, bindings.get(str(address)), declared_preferences=True),
                                              _Record.capture(fields), bindings.get(str(address)))
            declared = tuple(sorted(unique.values(), key=lambda contact: (-contact.q, str(contact.uri))))
            primary = unique.get(uri.lower()) if uri else None
            if primary is None and declared:
                primary = declared[0]
            # The primary binding already carries the account's effective media.
            return cls(account, registered, declared, primary,
                       primary.media if primary is not None else ContactMedia.from_record(inherited))
        except (TypeError, ValueError) as error:
            # Import/export also handles old malformed rows. Refusal belongs to
            # the operation that attempts to dial them, before allocating ports.
            return cls(account, registered, () if rows is not None else None, None, account_media(), str(error))


def _transport(uri: SipUri) -> str:
    return next((str(value).lower() for key, value in uri.params if key.lower() == "transport"),
                "tls" if uri.scheme == "sips" else "udp")


def discovered_contact_uri(
    contact: str, user: str, host: str, port: int, transport: object,
) -> SipUri:
    """Preserve the registrar's Contact, or address the advertised native SIP listener."""
    if contact:
        return parse_sip_uri(contact)
    protocol = str(transport or "tcp").lower()
    if protocol not in {"tcp", "udp", "tls"}:
        protocol = "tcp"
    return SipUri(user, host, port, (("transport", protocol),), "sips" if protocol == "tls" else "sip")


class DirectorySipMode(StrEnum):
    """Address rules imported from the public directory declaration."""

    STATIC = "static"
    NATIVE_USER = "native_user"
    REGISTERED_USER = "registered_user"


@dataclass(frozen=True, slots=True)
class DirectorySipAddress:
    """The address and originating identity advertised for one directory entry."""

    user: str
    local_from: str
    trunk_from: str
    host: str
    port: int
    transport: str
    configured_uri: str
    requires_contact: bool
    catalog: SipContactCatalog

    @classmethod
    def from_record(
        cls, public_id: str, extension: str, host: str, port: int, uri: str,
        record: Mapping[str, object], mode: DirectorySipMode, catalog: SipContactCatalog,
    ) -> DirectorySipAddress:
        user = (re.sub(r"[^A-Za-z0-9_.!~*'()-]+", "_", public_id.strip()).strip("_")
                if mode is DirectorySipMode.STATIC else public_id)
        transport = str(record.get("transport") or record.get("sip_transport") or "").strip().lower()
        raw_port = port or record.get("port") or record.get("sip_port")
        try:
            explicit_port = int(raw_port) if isinstance(raw_port, (str, bytes, bytearray, int, float)) else 0
        except (ValueError, TypeError):
            explicit_port = 0
        local_from = extension or public_id
        registered_user = mode is DirectorySipMode.REGISTERED_USER
        return cls(user, local_from, public_id if registered_user else local_from,
                   host, explicit_port, transport if transport in {"udp", "tcp", "tls"} else "",
                   uri, registered_user, catalog)

    @property
    def unavailable(self) -> bool:
        if self.catalog.declared is not None:
            return self.catalog.primary is None
        return self.requires_contact and not self.configured_uri

    def request_uri(self) -> str:
        """Prefer the selected live Contact and never resurrect an explicit empty list."""
        if self.catalog.declared is not None:
            return str(self.catalog.primary.uri) if self.catalog.primary is not None else ""
        return "" if self.unavailable else self._static_request_uri()

    def _static_request_uri(self) -> str:
        if self.configured_uri or not self.host:
            return self.configured_uri
        return _directory_uri(self.user, self.host, self.port, self.transport)

    def member_uri(self, user: str, *, default_port: int, local_delivery: bool) -> SipUri | None:
        """Resolve the SIP binding of a dial member after discovery has been considered."""
        if self.catalog.declared is not None or self.configured_uri:
            self.catalog.contacts()
            return self.catalog.primary.uri if self.catalog.primary is not None else None
        if self.host and not local_delivery and not self.requires_contact:
            return SipUri(user, self.host, self.port or default_port)
        return None

    def matches_uri(self, target: str) -> bool:
        """Keep the saved full address subject to its account even when the Contact retired."""
        if self._static_request_uri() == target:
            return True
        primary = self.catalog.primary
        return bool(primary is not None and str(primary.uri) == target)

    def from_user(self, *, trunk: bool = False) -> str:
        return self.trunk_from if trunk else self.local_from


def explicit_sip_target(target: str) -> str:
    raw = (target or "").strip()
    if raw.lower().startswith(("sip:", "sips:")) or "@" not in raw:
        return raw
    return f"sip:{raw}"


def _directory_uri(user: str, host: str, port: int, transport: str, *, scheme: str = "sip") -> str:
    if transport == "tls":
        scheme = "sips"
    params = (("transport", transport),) if transport else ()
    default_port = 5061 if scheme == "sips" else 5060
    return str(SipUri(user or "voip", host, port if port and port != default_port else None, params, scheme=scheme))


def local_directory_uri(target: str, declared: DirectorySipAddress | None, fallback_uri: str) -> str:
    """Render a dialed user on the declared local gateway and its configured binding."""
    fallback = None
    if fallback_uri:
        try:
            fallback = parse_sip_uri(explicit_sip_target(fallback_uri))
        except SipError:
            pass
    if declared is not None:
        host, user, port, transport = declared.host, declared.user, declared.port, declared.transport
    elif fallback is not None:
        host, user, port, transport = fallback.host, fallback.user, 0, ""
    else:
        return fallback_uri
    scheme = "sip"
    if fallback is not None:
        scheme = fallback.scheme
        if not transport:
            parameter = next((str(value or "").lower() for name, value in fallback.params
                              if name.lower() == "transport"), "")
            transport = parameter if parameter in {"udp", "tcp", "tls"} else ""
        if port in {0, 5060} and fallback.port is not None:
            port = fallback.port
    return _directory_uri(target or user or "HA", host, port, transport, scheme=scheme)
