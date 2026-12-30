# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve remote media once before a SIP contract becomes observable."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import ipaddress
import socket
from typing import TypeVar


Contract = TypeVar("Contract")
_MEDIA_HOSTS = (
    ("remote_rtp_host", "remote_rtp_port"),
    ("remote_audio_rtcp_host", "remote_rtp_port"),
    ("remote_video_rtp_host", "remote_video_rtp_port"),
    ("remote_video_rtcp_host", "remote_video_rtp_port"),
)


class MediaAddressError(ValueError):
    """The negotiated media destination has no usable address."""


def _ipv6_sections(body: str | bytes) -> set[str]:
    """Read the offered family of SDP hostnames, including inherited addresses."""
    from ...core.sdp_document import SdpDocument

    session6 = False
    media = ""
    result = set()
    for line in SdpDocument.parse(body).lines:
        if line.startswith("m="):
            media = line[2:].partition(" ")[0].lower()
            if session6:
                result.add(media)
        elif line.startswith("c="):
            ipv6 = line.split()[1:2] == ["IP6"]
            if not media:
                session6 = ipv6
            elif ipv6:
                result.add(media)
            else:
                result.discard(media)
    return result


async def async_normalize_media_contract(
    candidate: Contract, *, timeout: float = 8.0
) -> Contract:
    """Publish numeric destinations from one bounded DNS snapshot.

    Literal addresses, including IPv6 and
    hold addresses, retain their previous behavior. One DNS result is selected
    for both transmission and source admission; other answers do not authorize
    additional packet sources. Raw SDP and signaling identities are untouched.
    The caller retains ownership and must recheck its generation after awaiting.
    """
    selected: dict[str, str] = {}
    resolved: dict[tuple[str, int], str] = {}
    ipv6_sections = None
    try:
        async with asyncio.timeout(timeout):
            for field, port in _MEDIA_HOSTS:
                host = str(getattr(candidate, field, ""))
                if not host or int(getattr(candidate, port, 0)) <= 0:
                    continue
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    # Keep a final dot: relative resolver search and absolute
                    # names are distinct inputs even when localhost agrees.
                    if ipv6_sections is None:
                        ipv6_sections = _ipv6_sections(getattr(candidate, "remote_sdp", b"") or b"")
                    media = "video" if "video" in field else "audio"
                    family = socket.AF_INET6 if media in ipv6_sections else socket.AF_INET
                    key = (host.casefold(), family)
                    if key not in resolved:
                        answers = await asyncio.get_running_loop().getaddrinfo(
                            host, None, family=family,
                            type=socket.SOCK_DGRAM, proto=socket.IPPROTO_UDP,
                        )
                        address = next((str(answer[4][0]) for answer in answers
                                        if answer[0] == family), "")
                        if not address:
                            raise MediaAddressError("Remote media hostname has no address in the advertised family")
                        resolved[key] = address
                    selected[field] = resolved[key]
    except (OSError, TimeoutError, UnicodeError) as error:
        raise MediaAddressError("Remote media hostname resolution failed") from error
    return replace(candidate, **selected) if selected else candidate


def inbound_media_source(request, invite):
    """Allow a single LAN return path for a dual-stack phone behind hairpin NAT.

    Via is never a transmit destination. Only an authenticated TCP endpoint
    whose Contact matches the translated flow can supply a private source hint.
    The existing RTP receiver validates the packet before learning its tuple.
    """
    from ...core import sip

    if (not invite.authenticated_username or invite.received_via_trunk
            or invite.signaling_transport.upper() != "TCP"):
        return ""
    try:
        via, = request.header_values("Via")
        sent = sip.parse_via(via)
        contact = sip.parse_sip_uri(sip.contact_target_uri(request))
        if (sent.transport.upper() != "TCP" or contact.host != invite.source_host
                or contact.port != invite.source_port):
            return ""
        peer = ipaddress.IPv4Address(invite.source_host)
        phone = ipaddress.IPv4Address(sent.host)
    except (ValueError, sip.SipError):
        return ""
    if any(peer in block and phone in block for block in _PRIVATE_LANS):
        return str(phone)
    return ""


_PRIVATE_LANS = tuple(ipaddress.IPv4Network(prefix) for prefix in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_SHARED_IPV4 = ipaddress.IPv4Network("100.64.0.0/10")


def local_ipv4_mapping(host: str) -> bool:
    """A STUN server inside the LAN or carrier NAT can report an internal address."""
    address = ipaddress.IPv4Address(host)
    return (address.is_loopback or address.is_link_local or address in _SHARED_IPV4
            or any(address in block for block in _PRIVATE_LANS))


def paired_phone_rtcp(invite) -> bool:
    """Only a remote authenticated phone's private RTP/RTCP pair follows NAT."""
    if (not invite.authenticated_username or invite.received_via_trunk
            or invite.remote_audio_rtcp_host != invite.remote_rtp_host
            or invite.remote_audio_rtcp_port != invite.remote_rtp_port + 1):
        return False
    try:
        peer = ipaddress.IPv4Address(invite.source_host)
        media = ipaddress.IPv4Address(invite.remote_rtp_host)
    except ValueError:
        return False
    return peer.is_global and not peer.is_multicast and any(media in block for block in _PRIVATE_LANS)


def ipv4_phone_media(invite, request):
    """Select the actual signaling peer for an IPv4 socket with an IPv6 offer."""
    if not invite.authenticated_username or invite.received_via_trunk:
        return invite
    try:
        peer = ipaddress.IPv4Address(invite.source_host)
    except ValueError:
        return invite
    changes = {}
    for field, port in _MEDIA_HOSTS:
        host = getattr(invite, field, "")
        if ":" not in host or not getattr(invite, port, 0):
            continue
        try:
            address = ipaddress.IPv6Address(host)
        except ValueError:
            continue
        if not (address.is_unspecified or address.is_multicast or address.is_loopback):
            changes[field] = str(peer)
    if not changes:
        return invite
    hint = inbound_media_source(request, invite)
    if "remote_rtp_host" in changes:
        changes["audio_source_hint"] = hint or str(peer)
    if "remote_video_rtp_host" in changes:
        changes["video_source_hint"] = hint
    return replace(invite, **changes)
