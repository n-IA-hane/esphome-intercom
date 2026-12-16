# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Equivalent INVITE wire forms and the size budget of a trunk signaling flow.

This module does not select codecs, rewrite identities, own transactions or send
requests. The caller must recalculate Digest authentication if compaction changes
the body, then compose and compact again before transmitting the final bytes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import ipaddress
import re

from . import sip
from .sip_transport import SIP_UDP_MAX_REQUEST_BYTES, SIP_UDP_SAFE_REQUEST_BYTES


INVITE_COMPACT_AT = SIP_UDP_SAFE_REQUEST_BYTES
TRUNK_ALLOW_LARGE_INVITE_TCP = "trunk_allow_large_invite_tcp"
TRUNK_PATH_MTU = "trunk_path_mtu"
_DIRECTIONS = {"a=sendrecv", "a=sendonly", "a=recvonly", "a=inactive"}
_STAGES = (
    "token_whitespace", "sdp_session_name", "sdp_connection", "sdp_rtcp",
    "sdp_direction", "opus_mono_defaults", "compact_headers", "static_rtpmap",
)


class InviteSizeError(sip.SipError):
    """The request cannot fit its permitted signaling transport."""


@dataclass(frozen=True, slots=True)
class DigestBudget:
    """Wire lengths only. Never reuse a REGISTER nonce or sign a speculative request."""

    fixed_bytes: int
    uri_count: int

    @classmethod
    def from_registration(cls, values: dict[str, str], uri: str) -> DigestBudget | None:
        if not values:
            return None
        # A registrar can challenge with 401 and the call proxy with 407.
        # Budget the longer field name and the actual UTF-8 Digest parameters.
        fixed = sum(len(value.encode()) + len(b"Proxy-Authorization: \r\n") - len(uri.encode())
                    for value in values.values())
        return cls(fixed, len(values))

    def for_invite(self, uri: str) -> int:
        return self.fixed_bytes + self.uri_count * len(uri.encode())


@dataclass(frozen=True, slots=True)
class InviteSizePolicy:
    """SIP-byte budgets, independent from the negotiated media packet size.

    A known path MTU includes IP and UDP headers. Zero/None means unknown. The
    transport owner supplies the actual IP header size, including known options
    or extensions; ordinary IPv4 and IPv6 use 20 and 40 bytes respectively.
    """

    allow_large_tcp: bool = False
    path_mtu: int | None = None
    ip_header_bytes: int = 20
    digest_budget: DigestBudget | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allow_large_tcp, bool):
            raise ValueError("large INVITE TCP permission must be a boolean")
        if self.path_mtu is not None and (
            isinstance(self.path_mtu, bool)
            or not isinstance(self.path_mtu, int)
            or (self.path_mtu != 0 and not 576 <= self.path_mtu <= 65535)
        ):
            raise ValueError("path MTU must be zero or an integer from 576 to 65535")
        if self.path_mtu == 0:
            object.__setattr__(self, "path_mtu", None)
        if (
            isinstance(self.ip_header_bytes, bool)
            or not isinstance(self.ip_header_bytes, int)
            or self.ip_header_bytes < 20
        ):
            raise ValueError("IP header size must be an integer of at least 20 bytes")
        if self.path_mtu and self.path_mtu <= self.ip_header_bytes + 8:
            raise ValueError("path MTU does not leave room for a UDP payload")

    @property
    def compact_at(self) -> int:
        """Start at the SIP target or one byte beyond a smaller path's UDP capacity."""
        if self.path_mtu:
            return min(INVITE_COMPACT_AT, self.path_mtu - self.ip_header_bytes - 8 + 1)
        return INVITE_COMPACT_AT


@dataclass(frozen=True, slots=True)
class CompactedInvite:
    request: bytes
    body: bytes
    stages: tuple[str, ...]
    original_size: int


def normalized_invite_size_config(data) -> dict:
    """Validate persisted settings without changing omitted legacy values."""
    policy = InviteSizePolicy(
        allow_large_tcp=data.get(TRUNK_ALLOW_LARGE_INVITE_TCP, False),
        path_mtu=data.get(TRUNK_PATH_MTU, 0),
    )
    return {
        TRUNK_ALLOW_LARGE_INVITE_TCP: policy.allow_large_tcp,
        TRUNK_PATH_MTU: policy.path_mtu or 0,
    }


def choose_invite_transport(
    request: bytes, *, policy: InviteSizePolicy, transport: str,
    flow_bound: bool = False, reserved_bytes: int = 0,
) -> str:
    """Choose before the first send unless the SIP next hop is already pinned.

    TCP/TLS already selected by configuration remains selected. No permission
    authorizes moving a bound flow, or trying UDP after an oversized TCP send.
    """
    selected = transport.upper()
    if selected in {"TCP", "TLS"}:
        return selected
    if selected != "UDP":
        raise InviteSizeError("unsupported INVITE signaling transport")
    if policy.allow_large_tcp and not flow_bound:
        # RFC 3261 §18.1.1 reserves room for downstream Via headers when the
        # path MTU is known. The operator's compaction target remains 1300.
        threshold = INVITE_COMPACT_AT
        if policy.path_mtu:
            threshold = min(threshold, policy.path_mtu - 200)
        if len(request) >= threshold:
            return "TCP"
        if reserved_bytes and len(request) + reserved_bytes >= threshold:
            # Preview only. Do not change the first SDP or spend a nonce count.
            preview = compact_invite(request, policy=policy, reserved_bytes=reserved_bytes)
            if len(preview.request) + reserved_bytes >= threshold:
                return "TCP"
    # A UDP-only or already used flow can carry a fragmented IP datagram.
    # Keep challenges and in-dialog requests on that flow.
    if len(request) <= SIP_UDP_MAX_REQUEST_BYTES:
        return "UDP"
    raise InviteSizeError(
        f"SIP INVITE is {len(request)} bytes; UDP datagram payload limit is "
        f"{SIP_UDP_MAX_REQUEST_BYTES} bytes"
    )


def _sdp_parts(body: bytes) -> list[list[str]]:
    lines = body.decode("utf-8", errors="strict").replace("\r\n", "\n").splitlines()
    parts: list[list[str]] = [[]]
    for line in lines:
        if line.startswith("m="):
            parts.append([])
        parts[-1].append(line)
    return parts


def _connection(lines: list[str]) -> tuple[str, str] | None:
    values = [line[2:].split() for line in lines if line.startswith("c=")]
    if len(values) != 1 or len(values[0]) != 3:
        return None
    network, family, host = values[0]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if network != "IN" or family != f"IP{address.version}" or address.is_multicast:
        return None
    return family, address.compressed


def _common_connection(parts: list[list[str]]) -> None:
    if len(parts) < 2 or sum(line.startswith("c=") for line in parts[0]) > 1:
        return
    effective = []
    session = _connection(parts[0])
    for media in parts[1:]:
        connections = [line for line in media if line.startswith("c=")]
        if len(connections) > 1:
            return
        effective.append(_connection(media) if connections else session)
    if not effective[0] or any(value != effective[0] for value in effective):
        return
    common = next(
        line for part in parts for line in part
        if line.startswith("c=") and _connection([line]) == effective[0]
    )
    session_lines = [line for line in parts[0] if not line.startswith("c=")]
    index = next(
        (i for i, line in enumerate(session_lines)
         if line.startswith(("b=", "t=", "r=", "z=", "k=", "a="))),
        len(session_lines),
    )
    session_lines.insert(index, common)
    parts[0] = session_lines
    for index in range(1, len(parts)):
        parts[index] = [line for line in parts[index] if not line.startswith("c=")]


def _implicit_rtcp(parts: list[list[str]]) -> None:
    session = _connection(parts[0])
    for media in parts[1:]:
        fields = media[0][2:].split()
        if len(fields) < 3 or "RTP/" not in fields[2] or not fields[1].isdigit():
            continue
        port = int(fields[1])
        if not 0 < port < 65535:
            continue
        if sum(line.startswith("a=rtcp:") for line in media) != 1:
            continue
        connection = _connection(media) if any(line.startswith("c=") for line in media) else session
        if connection is None:
            continue
        retained = []
        for line in media:
            if line.startswith("a=rtcp:"):
                values = line[7:].split()
                if values and values[0].isdigit() and int(values[0]) == port + 1:
                    if len(values) == 1 or (
                        len(values) == 4
                        and _connection(["c=" + " ".join(values[1:])]) == connection
                    ):
                        continue
            retained.append(line)
        media[:] = retained


def _default_direction(parts: list[list[str]]) -> None:
    session_directions = [line for line in parts[0] if line in _DIRECTIONS]
    if len(session_directions) > 1:
        return
    session_direction = session_directions[0] if session_directions else "a=sendrecv"
    parts[0] = [line for line in parts[0] if line != "a=sendrecv"]
    if session_direction == "a=sendrecv":
        for media in parts[1:]:
            if sum(line in _DIRECTIONS for line in media) <= 1:
                media[:] = [line for line in media if line != "a=sendrecv"]


def _static_rtpmap(parts: list[list[str]]) -> None:
    for media in parts[1:]:
        fields = media[0][2:].split()
        if (
            len(fields) < 4 or fields[0] != "audio"
            or fields[2] not in {"RTP/AVP", "RTP/AVPF", "RTP/SAVP", "RTP/SAVPF"}
        ):
            continue
        for payload, codec in (("0", "PCMU"), ("8", "PCMA")):
            prefix = f"a=rtpmap:{payload} "
            mappings = [line for line in media if line.startswith(prefix)]
            if payload in fields[3:] and len(mappings) == 1 and mappings[0] in {
                f"{prefix}{codec}/8000", f"{prefix}{codec}/8000/1",
            }:
                media.remove(mappings[0])


def _opus_mono_defaults(parts: list[list[str]]) -> None:
    """Omitted stereo and sprop-stereo both mean zero under RFC 7587 §6.1."""
    for media in parts[1:]:
        fields = media[0].split()
        if fields[0] != "m=audio":
            continue
        for payload in fields[3:]:
            prefix = f"a=rtpmap:{payload} "
            mappings = [line[len(prefix):].lower() for line in media if line.startswith(prefix)]
            if mappings != ["opus/48000/2"]:
                continue
            prefix = f"a=fmtp:{payload} "
            lines = [line for line in media if line.startswith(prefix)]
            if len(lines) != 1:
                continue
            line = lines[0]
            params = line[len(prefix):].split(";")
            keys = [param.partition("=")[0].strip().lower() for param in params]
            if len(set(keys)) != len(keys) or '"' in line:
                continue
            retained = [param for param in params if param.strip().lower() not in {"stereo=0", "sprop-stereo=0"}]
            if len(retained) < len(params):
                index = media.index(line)
                media[index:index + 1] = [prefix + ";".join(retained)] if retained else []


def _compact_sdp(body: bytes, stage: str) -> bytes:
    parts = _sdp_parts(body)
    if not parts[0] or parts[0][0] != "v=0":
        return body
    before = [list(part) for part in parts]
    if stage == "sdp_session_name":
        parts[0] = ["s=-" if line.startswith("s=") else line for line in parts[0]]
    elif stage == "sdp_connection":
        _common_connection(parts)
    elif stage == "sdp_rtcp":
        _implicit_rtcp(parts)
    elif stage == "sdp_direction":
        _default_direction(parts)
    elif stage == "opus_mono_defaults":
        _opus_mono_defaults(parts)
    elif stage == "static_rtpmap":
        _static_rtpmap(parts)
    if parts == before:
        return body
    return ("\r\n".join(line for part in parts for line in part) + "\r\n").encode("utf-8")


def compact_invite(
    request: bytes, *, policy: InviteSizePolicy = InviteSizePolicy(), reserved_bytes: int = 0,
) -> CompactedInvite:
    """Try equivalent forms in order, stopping as soon as the target is met.

    Short header names are RFC 3261 compact forms, never shortened caller names.
    URI, routing, Contact, tags, payload order and every media section survive.
    Returning a different body requires the caller to refresh authentication;
    this function cannot sign the message or authorize its transmission.
    """
    message = sip.parse_message(request)
    if message.method != "INVITE":
        raise sip.SipError("INVITE compaction requires an INVITE request")
    if len(request) + reserved_bytes < policy.compact_at:
        return CompactedInvite(request, message.body, (), len(request))
    headers = list(message.headers)
    body = message.body
    compact_headers = False
    stages = []
    is_sdp = (
        message.header("Content-Type").split(";", 1)[0].strip().lower() == "application/sdp"
        and not message.header("Content-Encoding")
    )
    current = request
    for stage in _STAGES:
        previous_body = body
        if stage == "token_whitespace":
            headers = [
                (key, re.sub(r"[ \t]*,[ \t]*", ",", value)
                 if key.lower() in {"allow", "supported", "k"} else value)
                for key, value in headers
            ]
        elif stage == "compact_headers":
            compact_headers = True
        elif is_sdp:
            body = _compact_sdp(body, stage)
        candidate = sip.build_request(
            "INVITE", message.uri, headers, body, compact_headers=compact_headers,
        )
        # Equivalent rewrites must not grow a request, even with unusual SDP.
        if len(candidate) < len(current):
            current = candidate
            stages.append(stage)
        else:
            body = previous_body
        if len(current) + reserved_bytes < policy.compact_at:
            break
    return CompactedInvite(current, body, tuple(stages), len(request))


def fit_invite(
    request: bytes, body: bytes, *, policy: InviteSizePolicy,
    rebuild: Callable[[bytes], tuple[bytes, bytes]],
) -> CompactedInvite:
    """Keep the request and its signed description in the same SIP transaction.

    The transaction owner can update its SDP version and sign the chosen bytes
    before the size is checked again. No CSeq, branch or nonce count is spent
    on a representation that has not been sent.
    """
    original_size = len(request)
    if original_size < policy.compact_at:
        return CompactedInvite(request, body, (), original_size)
    applied: list[str] = []
    for _ in range(len(_STAGES) + 1):
        candidate = compact_invite(request, policy=policy)
        applied.extend(stage for stage in candidate.stages if stage not in applied)
        if candidate.body == body:
            return CompactedInvite(candidate.request, body, tuple(applied), original_size)
        request, body = rebuild(candidate.body)
    raise InviteSizeError("INVITE body did not stabilize before authentication")
