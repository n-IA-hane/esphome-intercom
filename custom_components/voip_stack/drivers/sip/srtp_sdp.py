"""SDES offer/answer admission before the ordinary codec SDP boundary.

RFC 4568 keys describe the transmitter of the SDP, including SRTCP. Only
AES_CM_128_HMAC_SHA1_80, a single inline key and authenticated SIP/TLS are
admitted. Raw key-bearing SDP must never enter codec snapshots or logs.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
import re

from ...core.media.srtp import PreparedSrtp, SrtpError, SrtpKey, SrtpWire, SUITE
from ...core.sdp_document import SdpDocument

SECURE_PROTOCOLS = frozenset({"RTP/SAVP", "RTP/SAVPF"})
_TAG = re.compile(r"(?:0|[1-9][0-9]{0,8})\Z")
_LIFETIME = re.compile(r"(?:2\^(?:0|[1-9][0-9]*)|[1-9][0-9]*)\Z")


class SdesError(SrtpError):
    """The required secure media description was not admitted."""


@dataclass(frozen=True, slots=True)
class SdesMedia:
    index: int
    kind: str
    port: int
    protocol: str
    tag: int | None = None
    suite: str | None = None


@dataclass(frozen=True, slots=True)
class _Crypto:
    tag: int
    key: SrtpKey = field(repr=False)

    def attribute(self) -> str:
        value = base64.b64encode(self.key.export()).decode("ascii")
        lifetime = f"|{self.key.lifetime}" if self.key.lifetime != 2**48 else ""
        return f"a=crypto:{self.tag} {SUITE} inline:{value}{lifetime}"


@dataclass(frozen=True, slots=True)
class _Section:
    index: int
    kind: str
    port: int
    protocol: str
    lines: tuple[str, ...]
    crypto: tuple[_Crypto, ...] = field(repr=False)
    tags: tuple[tuple[int, str], ...] = ()


def _require_tls(signaling_transport: str, tls_verified: bool) -> None:
    if not isinstance(signaling_transport, str) or signaling_transport.casefold() != "tls" or tls_verified is not True:
        raise SdesError("SDES requires authenticated and verified SIP/TLS")


def _text(value: str | bytes | SdpDocument) -> str:
    if isinstance(value, SdpDocument):
        value = value.text
    try:
        text = value.decode("utf-8", errors="strict") if isinstance(value, bytes) else value
    except UnicodeError:
        raise SdesError("Invalid secure SDP encoding") from None
    if not isinstance(text, str) or len(text) > 65536:
        raise SdesError("Invalid secure SDP size")
    return text


def redact_sdes(value: str | bytes | SdpDocument) -> str:
    """A diagnostic-only view; never return inline keys to a logger."""
    text = value.text if isinstance(value, SdpDocument) else value
    text = text.decode("utf-8", errors="replace") if isinstance(text, bytes) else text
    return "\r\n".join("a=crypto:[redacted]" if line.strip().casefold().startswith(
        ("a=crypto:", "k=", "a=key-mgmt:")) else line
        for line in text.replace("\r\n", "\n").splitlines()) + "\r\n"


def _crypto(line: str) -> tuple[int, str, _Crypto | None]:
    pieces = line[len("a=crypto:"):].split()
    if len(pieces) < 3 or not _TAG.fullmatch(pieces[0]):
        raise SdesError("Invalid SDES crypto attribute")
    tag, suite = int(pieces[0]), pieces[1].upper()
    if suite != SUITE:
        return tag, suite, None
    if len(pieces) != 3 or not pieces[2][:7].casefold() == "inline:":
        raise SdesError("Unsupported SDES key or session parameters")
    values = pieces[2][len("inline:"):].split("|")
    if not 1 <= len(values) <= 2 or any(";" in value or ":" in value for value in values):
        raise SdesError("SDES MKI and multiple master keys are not supported")
    lifetime = 2**48
    if len(values) == 2:
        number = values[1]
        if len(number) > 18 or not _LIFETIME.fullmatch(number):
            raise SdesError("Invalid SDES key lifetime")
        exponent = number.startswith("2^")
        count = int(number[2:] if exponent else number)
        if exponent and count > 48:
            raise SdesError("Invalid SDES key lifetime")
        lifetime = 2**count if exponent else count
        if not 1 <= lifetime <= 2**48:
            raise SdesError("Invalid SDES key lifetime")
    try:
        material = base64.b64decode(values[0].encode("ascii"), validate=True)
        key = SrtpKey(material, lifetime=lifetime)
    except (UnicodeError, ValueError, binascii.Error):
        raise SdesError("Invalid SDES inline master key") from None
    return tag, suite, _Crypto(tag, key)


def _parse(value, *, secure: bool) -> tuple[tuple[str, ...], tuple[_Section, ...]]:
    lines = tuple(line.strip() for line in _text(value).replace("\r\n", "\n").splitlines() if line.strip())
    session: list[str] = []
    groups: list[list[str]] = []
    for line in lines:
        if line.startswith("m="):
            groups.append([line])
        elif groups:
            groups[-1].append(line)
        else:
            if line.startswith(("a=crypto:", "k=", "a=key-mgmt:")):
                raise SdesError("SDES crypto attributes must be media scoped")
            session.append(line)
    if not groups or len(groups) > 16 or any(line.startswith("a=group:BUNDLE") for line in session):
        raise SdesError("Unsupported secure media grouping")
    sections, keys = [], []
    for index, group in enumerate(groups):
        fields = group[0][2:].split()
        if len(fields) < 4 or fields[0] not in {"audio", "video"}:
            raise SdesError("Unsupported SDES media section")
        try:
            if "/" in fields[1] or not fields[1].isdigit():
                raise ValueError
            port = int(fields[1])
            if not 0 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise SdesError("Invalid SDES media port") from None
        protocol = fields[2]
        if port and protocol not in (SECURE_PROTOCOLS if secure else {"RTP/AVP", "RTP/AVPF"}):
            raise SdesError("Required SRTP transport was not negotiated")
        attributes, tags, clean = [], [], []
        for line in group:
            if line.startswith("a=crypto:"):
                if not secure:
                    raise SdesError("Codec SDP cannot contain SDES keys")
                if not port:
                    continue
                tag, suite, attribute = _crypto(line)
                if any(old_tag == tag for old_tag, _suite in tags):
                    raise SdesError("Duplicate SDES crypto tag")
                tags.append((tag, suite))
                if attribute is not None:
                    if any(previous.matches(attribute.key) for previous in keys):
                        raise SdesError("SDES master keys must be distinct across media")
                    keys.append(attribute.key)
                    attributes.append(attribute)
            elif line.startswith(("k=", "a=key-mgmt:", "a=fingerprint:", "a=setup:")):
                raise SdesError("Unsupported media key management")
            else:
                clean.append(line)
        if secure and port and not attributes:
            raise SdesError("No supported SDES crypto suite was offered")
        sections.append(_Section(index, fields[0], port, protocol,
            tuple(clean), tuple(attributes), tuple(tags)))
    return tuple(session), tuple(sections)


def _codec_sdp(session, sections) -> str:
    lines = list(session)
    for section in sections:
        fields = section.lines[0].split()
        fields[2] = "RTP/AVP"
        lines.extend((" ".join(fields), *section.lines[1:]))
    return "\r\n".join(lines) + "\r\n"


def _render(session, sections, selected, protocols) -> str:
    lines = list(session)
    for section in sections:
        fields = section.lines[0].split()
        fields[2] = protocols[section.index]
        lines.append(" ".join(fields))
        if section.port:
            lines.append(selected[section.index].attribute())
        lines.extend(section.lines[1:])
    return "\r\n".join(lines) + "\r\n"


class _Description:
    __slots__ = ("_owner", "revision", "codec_sdp", "media")

    def __init__(self, owner, revision, codec_sdp, sections, choices) -> None:
        self._owner, self.revision, self.codec_sdp = owner, revision, codec_sdp
        self.media = tuple(SdesMedia(section.index, section.kind, section.port, section.protocol,
            choices[section.index].tag if section.port else None, SUITE if section.port else None)
            for section in sections)

    def index_for(self, kind: str) -> int:
        indices = [media.index for media in self.media if media.kind == kind]
        if len(indices) != 1:
            raise SdesError("The secure media kind is absent or ambiguous")
        return indices[0]

    def __repr__(self) -> str:
        return f"<{type(self).__name__} media={len(self.media)} redacted>"


class SdesOffer(_Description):
    __slots__ = ("_keys", "_wire_sdp")

    def __init__(self, owner, revision, codec_sdp, sections, keys, wire_sdp) -> None:
        super().__init__(owner, revision, codec_sdp, sections, keys)
        self._keys, self._wire_sdp = keys, wire_sdp

    @property
    def wire_sdp(self) -> str:
        self._owner._require_open()
        return self._wire_sdp


class RemoteSdesOffer(_Description):
    __slots__ = ("_sections", "_keys")

    def __init__(self, owner, revision, codec_sdp, sections, keys) -> None:
        super().__init__(owner, revision, codec_sdp, sections, keys)
        self._sections, self._keys = sections, keys


class SdesNegotiator:
    """One dialog's key-exchange owner; never a transport or codec negotiator."""

    __slots__ = ("_wires", "_keys", "_kinds", "revision", "_closed")

    def __init__(self) -> None:
        self._wires: dict[int, SrtpWire] = {}
        self._keys: dict[int, tuple[SrtpKey, SrtpKey]] = {}
        self._kinds: tuple[str, ...] = ()
        self.revision = 0
        self._closed = False

    def _require_open(self) -> None:
        if self._closed:
            raise SdesError("The SDES dialog is closed")

    def wire_for(self, index: int) -> SrtpWire:
        self._require_open()
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < 16:
            raise SdesError("Invalid SDES media index")
        if index not in self._wires:
            self._wires[index] = SrtpWire(index)
        return self._wires[index]

    def media(self, index: int) -> SrtpWire:
        return self.wire_for(index)

    def _shape(self, sections) -> None:
        kinds = tuple(section.kind for section in sections)
        if len(kinds) < len(self._kinds) or kinds[:len(self._kinds)] != self._kinds:
            raise SdesError("The existing secure media indices changed")

    def _local(self, index, excluded, *, rekey=False) -> SrtpKey:
        if not rekey and index in self._keys:
            key = self._keys[index][0]
            if any(key.matches(other) for other in excluded):
                raise SdesError("SDES directions require distinct master keys")
            return key
        for _attempt in range(8):
            key = SrtpKey.generate()
            if not any(key.matches(other) for other in (
                    *excluded, *(value for pair in self._keys.values() for value in pair))):
                return key
        raise SdesError("Distinct SDES master keys could not be generated")

    def offer(self, codec_sdp, *, signaling_transport: str, tls_verified: bool,
              protocol: str = "RTP/SAVP", rekey: bool = False) -> SdesOffer:
        _require_tls(signaling_transport, tls_verified)
        self._require_open()
        if protocol not in SECURE_PROTOCOLS:
            raise SdesError("Unsupported SDES media transport")
        session, sections = _parse(codec_sdp, secure=False)
        self._shape(sections)
        choices, used = {}, [pair[1] for pair in self._keys.values()]
        for section in sections:
            if section.port:
                key = self._local(section.index, used, rekey=rekey)
                choices[section.index] = _Crypto(1, key)
                used.append(key)
        protocols = {section.index: protocol for section in sections}
        public = tuple(_Section(s.index, s.kind, s.port, protocol, s.lines, (), ()) for s in sections)
        return SdesOffer(self, self.revision, _codec_sdp(session, sections), public, choices,
            _render(session, sections, choices, protocols))

    def receive_offer(self, wire_sdp, *, signaling_transport: str, tls_verified: bool) -> RemoteSdesOffer:
        _require_tls(signaling_transport, tls_verified)
        self._require_open()
        session, sections = _parse(wire_sdp, secure=True)
        self._shape(sections)
        selected = {section.index: section.crypto[0] for section in sections if section.port}
        return RemoteSdesOffer(self, self.revision, _codec_sdp(session, sections), sections, selected)

    def _description_current(self, description) -> None:
        self._require_open()
        if description._owner is not self or description.revision != self.revision:
            raise SdesError("The SDES proposal belongs to a stale dialog occurrence")

    def _prepare(self, session, sections, local_keys, remote_keys, codec_sdp, wire_sdp):
        self._shape(sections)
        used, pairs, updates = [], {}, []
        for section in sections:
            if section.port:
                tx, rx = local_keys[section.index].key, remote_keys[section.index].key
                for key in (tx, rx):
                    if any(key.matches(other) for other in used):
                        raise SdesError("SDES keys must be distinct per media and direction")
                    used.append(key)
                pairs[section.index] = tx, rx
        try:
            for section in sections:
                updates.append(self.wire_for(section.index).stage(*pairs.get(section.index, (None, None))))
        except SrtpError:
            for update in updates:
                update.rollback()
            raise
        return PreparedSdes(self, self.revision, codec_sdp, sections, local_keys,
            wire_sdp, pairs, updates)

    def prepare_answer(self, remote_offer: RemoteSdesOffer, codec_answer, *, rekey=False) -> PreparedSdes:
        self._description_current(remote_offer)
        session, sections = _parse(codec_answer, secure=False)
        if len(sections) != len(remote_offer.media):
            raise SdesError("The SDES answer changed its media section count")
        choices, excluded, protocols = {}, [value.key for section in remote_offer._sections
            for value in section.crypto], {}
        for section, offered in zip(sections, remote_offer.media, strict=True):
            if section.kind != offered.kind or section.port and not offered.port:
                raise SdesError("The SDES answer changed an offered media identity")
            protocols[section.index] = offered.protocol if offered.protocol in SECURE_PROTOCOLS else "RTP/SAVP"
            if section.port:
                key = self._local(section.index, excluded, rekey=rekey)
                choices[section.index] = _Crypto(offered.tag, key)
                excluded.append(key)
        public = tuple(_Section(s.index, s.kind, s.port, protocols[s.index], s.lines, (), ()) for s in sections)
        return self._prepare(session, public, choices, remote_offer._keys,
            _codec_sdp(session, sections), _render(session, sections, choices, protocols))

    def receive_answer(self, local_offer: SdesOffer, wire_answer, *,
                       signaling_transport: str, tls_verified: bool) -> PreparedSdes:
        _require_tls(signaling_transport, tls_verified)
        self._description_current(local_offer)
        session, sections = _parse(wire_answer, secure=True)
        if len(sections) != len(local_offer.media):
            raise SdesError("The SDES answer changed its media section count")
        remote = {}
        for section, offered in zip(sections, local_offer.media, strict=True):
            if section.kind != offered.kind or section.port and not offered.port:
                raise SdesError("The SDES answer changed an offered media identity")
            if section.port:
                if (section.protocol != offered.protocol or len(section.tags) != 1
                        or len(section.crypto) != 1 or section.crypto[0].tag != offered.tag):
                    raise SdesError("The answer did not select the offered SDES tag and suite")
                remote[section.index] = section.crypto[0]
        return self._prepare(session, sections, local_offer._keys, remote,
            _codec_sdp(session, sections), None)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.revision += 1
            for wire in self._wires.values():
                wire.close()
            self._keys.clear()


class PreparedSdes(_Description):
    __slots__ = ("_wire_sdp", "_pairs", "_updates", "_before", "_kinds", "_state")

    def __init__(self, owner, revision, codec_sdp, sections, choices, wire_sdp, pairs, updates) -> None:
        super().__init__(owner, revision, codec_sdp, sections, choices)
        self._wire_sdp, self._pairs, self._updates = wire_sdp, pairs, updates
        self._before, self._kinds = owner._keys, owner._kinds
        self._state = "prepared"

    @property
    def wire_sdp(self) -> str | None:
        self._owner._require_open()
        return self._wire_sdp

    def validate(self) -> None:
        self._owner._description_current(self)
        if self._state != "prepared":
            raise SdesError("The SDES key transaction is no longer prepared")
        for update in self._updates:
            update.validate()

    def commit(self) -> None:
        self.validate()
        committed = []
        try:
            for update in self._updates:
                update.commit()
                committed.append(update)
        except SrtpError:
            for update in reversed(committed):
                update.rollback()
            raise
        self._owner._keys = self._pairs
        self._owner._kinds = tuple(media.kind for media in self.media)
        self._owner.revision += 1
        self._state = "committed"

    def rollback(self) -> None:
        if self._state in {"rolled_back", "finished"}:
            return
        if self._state == "committed" and not self._owner._closed:
            if self._owner.revision != self.revision + 1:
                raise SdesError("A successor owns the SDES dialog")
            self._owner._keys, self._owner._kinds = self._before, self._kinds
            self._owner.revision += 1
        for update in reversed(self._updates):
            update.rollback()
        self._state = "rolled_back"
        self._pairs = self._before = {}
        self._updates = []

    def finish(self) -> None:
        if self._state == "finished":
            return
        if self._state != "committed":
            raise SdesError("The SDES key transaction has not committed")
        for update in self._updates:
            update.finish()
        self._state = "finished"
        self._pairs = self._before = {}
        self._updates = []
