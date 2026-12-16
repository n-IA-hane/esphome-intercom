# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native RTP/RTCP socket policies, independent of HA allocation ownership."""

from __future__ import annotations

import socket

_RTP_IP_TOS = 0xB8
_VIDEO_RTP_IP_TOS = 0x88


def bind_sip_audio_socket(port: int) -> socket.socket:
    """Bind the relay's existing audio socket policy before or after signaling."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, _RTP_IP_TOS)
        sock.bind(("0.0.0.0", int(port)))
        return sock
    except BaseException:
        sock.close()
        raise


def bind_sip_rtp_socket(port: int, *, ip_tos: int = _RTP_IP_TOS) -> socket.socket:
    """Pre-bind RTP with audio EF by default and an explicit video policy."""

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, ip_tos)
        sock.setblocking(False)
        sock.bind(("0.0.0.0", int(port)))
        return sock
    except BaseException:
        sock.close()
        raise


def bind_sip_video_sockets(rtp_port: int) -> tuple[socket.socket, socket.socket]:
    """Reserve the advertised RTP/RTCP pair before SIP signaling completes."""

    if not 1 <= int(rtp_port) < 65535:
        raise OSError("invalid video RTP/RTCP port pair")
    rtp_socket = bind_sip_rtp_socket(int(rtp_port), ip_tos=_VIDEO_RTP_IP_TOS)
    try:
        rtcp_socket = bind_sip_rtp_socket(int(rtp_port) + 1, ip_tos=_VIDEO_RTP_IP_TOS)
    except BaseException:
        rtp_socket.close()
        raise
    return rtp_socket, rtcp_socket
