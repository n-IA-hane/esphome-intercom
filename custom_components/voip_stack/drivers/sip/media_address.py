# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve remote media once before a SIP contract becomes observable."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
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


@dataclass(frozen=True, slots=True)
class MediaAddressSnapshot:
    """One preparation's selected destinations, without shared DNS state."""

    hosts: tuple[tuple[str, str], ...]

    def apply(self, contract: Contract) -> Contract:
        changes = {
            field: selected
            for field, port in _MEDIA_HOSTS
            if int(getattr(contract, port, 0)) > 0
            for advertised, selected in self.hosts
            if getattr(contract, field, "") == advertised and advertised != selected
        }
        return replace(contract, **changes) if changes else contract


async def async_normalize_media_contract(
    candidate: Contract, *, timeout: float = 8.0
) -> Contract:
    """Publish numeric destinations from one bounded IPv4 DNS snapshot.

    The existing media sockets use IPv4. Literal addresses, including IPv6 and
    hold addresses, retain their previous behavior. One DNS result is selected
    for both transmission and source admission; other answers do not authorize
    additional packet sources. Raw SDP and signaling identities are untouched.
    The caller retains ownership and must recheck its generation after awaiting.
    """
    selected: dict[str, str] = {}
    resolved: dict[str, str] = {}
    try:
        async with asyncio.timeout(timeout):
            for field, port in _MEDIA_HOSTS:
                host = str(getattr(candidate, field, ""))
                if not host or int(getattr(candidate, port, 0)) <= 0 or host in selected:
                    continue
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    # Keep a final dot: relative resolver search and absolute
                    # names are distinct inputs even when localhost agrees.
                    key = host.casefold()
                    if key not in resolved:
                        answers = await asyncio.get_running_loop().getaddrinfo(
                            host, None, family=socket.AF_INET,
                            type=socket.SOCK_DGRAM, proto=socket.IPPROTO_UDP,
                        )
                        address = next((str(answer[4][0]) for answer in answers
                                        if answer[0] == socket.AF_INET), "")
                        if not address:
                            raise MediaAddressError("Remote media hostname has no IPv4 address")
                        resolved[key] = address
                    selected[host] = resolved[key]
                else:
                    selected[host] = host
    except (OSError, TimeoutError, UnicodeError) as error:
        raise MediaAddressError("Remote media hostname resolution failed") from error
    return MediaAddressSnapshot(tuple(selected.items())).apply(candidate)
