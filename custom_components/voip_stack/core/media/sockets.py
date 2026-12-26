# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native RTP/RTCP socket policies, independent of HA allocation ownership."""

from __future__ import annotations

import asyncio
import socket

_RTP_IP_TOS = 0xB8
_VIDEO_RTP_IP_TOS = 0x88


def media_socket(*, dual_stack: bool) -> socket.socket:
    """Create one descriptor for both families only when IPv6 was enabled."""
    if not dual_stack:
        return socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        return sock
    except BaseException:
        sock.close()
        raise


def media_source(address: tuple) -> tuple[str, int]:
    """Keep the original IPv4 peer identity across a dual-stack receive."""
    host, port = address[:2]
    if host.startswith("::ffff:") and "." in host:
        host = host[7:]
    return host, port


def dual_stack_destination(address: tuple[str, int]) -> tuple[str, int]:
    """Adapt numeric media destinations to a dual-stack UDP descriptor."""
    host, port = address
    return address if ":" in host else (f"::ffff:{host}", port)


class DualStackTransport:
    """Translate IPv4 destinations for every sender sharing this transport."""

    def __init__(self, transport: asyncio.DatagramTransport) -> None:
        self._transport = transport

    def sendto(self, data: bytes, address: tuple[str, int]) -> None:
        self._transport.sendto(data, dual_stack_destination(address))

    def __getattr__(self, name: str):
        return getattr(self._transport, name)


def _bind(port: int, *, dual_stack: bool, ip_tos: int, reuse: bool) -> socket.socket:
    sock = media_socket(dual_stack=dual_stack)
    try:
        sock.setblocking(False)
        if reuse:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, ip_tos)
        if dual_stack:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_TCLASS, ip_tos)
        sock.bind(("::" if dual_stack else "0.0.0.0", int(port)))
        return sock
    except BaseException:
        sock.close()
        raise


def bind_sip_audio_socket(port: int, *, dual_stack: bool = False) -> socket.socket:
    """Bind the relay's existing audio socket policy before or after signaling."""
    return _bind(port, dual_stack=dual_stack, ip_tos=_RTP_IP_TOS, reuse=True)


def bind_sip_rtp_socket(
    port: int, *, ip_tos: int = _RTP_IP_TOS, dual_stack: bool = False,
) -> socket.socket:
    """Pre-bind RTP with audio EF by default and an explicit video policy."""
    return _bind(port, dual_stack=dual_stack, ip_tos=ip_tos, reuse=False)


def bind_sip_video_sockets(rtp_port: int, *, dual_stack: bool = False) -> tuple[socket.socket, socket.socket]:
    """Reserve the advertised RTP/RTCP pair before SIP signaling completes."""

    if not 1 <= int(rtp_port) < 65535:
        raise OSError("invalid video RTP/RTCP port pair")
    rtp_socket = bind_sip_rtp_socket(int(rtp_port), ip_tos=_VIDEO_RTP_IP_TOS, dual_stack=dual_stack)
    try:
        rtcp_socket = bind_sip_rtp_socket(int(rtp_port) + 1, ip_tos=_VIDEO_RTP_IP_TOS, dual_stack=dual_stack)
    except BaseException:
        rtp_socket.close()
        raise
    return rtp_socket, rtcp_socket
