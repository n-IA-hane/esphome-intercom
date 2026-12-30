# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare NAT bindings on the existing trunk call's owned media sockets."""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Address, ip_address
import logging
from weakref import ref

from ...core.media_address import MediaDiscoveryError, MediaEndpoint, advertise_local_sdp, apply_media_endpoints
from .media_address import local_ipv4_mapping

_LOGGER = logging.getLogger(__name__)


def media_nat_mode(config) -> str:
    """Preserve explicitly configured legacy overrides during migration."""
    return getattr(config, "media_nat_mode", "") or (
        "manual" if config.outbound_media_address else "auto"
    )


def borrow_pending_media(client, reservation, video_relay=None, *, video_stream=None) -> None:
    """Keep descriptor ownership with the existing bridge reservation/relay."""
    def sockets():
        reservation.bind_audio_sockets(ports=(client.local_rtp_port,))
        result = {"audio": reservation.audio_socket(client.local_rtp_port)}
        if client.audio_rtcp_min_interval > 0:
            result["audio_rtcp"] = reservation.audio_socket(client.local_rtp_port + 1)
        if video_relay is not None:
            result.update(video_relay.pending_media_sockets("right"))
        elif video_stream is not None:
            result.update(video=video_stream.rtp_socket, video_rtcp=video_stream.rtcp_socket)
        return result
    client.media_socket_provider = sockets


def _registered_host(trunk) -> str:
    """Only the live public UDP registration can supply a fallback IP."""
    binding = getattr(trunk, "public_signaling_address", None)
    if not binding:
        return ""
    try:
        host = IPv4Address(binding[0])
    except ValueError:
        return ""
    return str(host) if host.is_global and not host.is_multicast else ""


async def discover_pending_media(sockets, get_servers, *, trunk=None):
    """Prefer each socket's STUN result, then try port-preserving NAT."""
    from ...core.media_stun import discover_media_endpoints

    # Leave room to apply partial results under the 3 s INVITE preparation
    # deadline. STUN still has time to transmit at 0, 0.5 and 1.5 seconds.
    discovered = await discover_media_endpoints(sockets, get_servers() if get_servers else (), timeout=2)
    mapped = {key: pair for key, pair in discovered.items() if not local_ipv4_mapping(pair[0])}
    if missing := sockets.keys() - mapped.keys():
        # SIP and media may leave on different public addresses. Prefer the
        # other member of the same RTP/RTCP pair. Never borrow its port.
        host = _registered_host(trunk)
        names = ", ".join(sorted(missing))
        for key in missing:
            paired = mapped.get(key.removesuffix("_rtcp") if key.endswith("_rtcp") else key + "_rtcp")
            address = paired[0] if paired else host
            if not address:
                _LOGGER.warning("Trunk media unavailable | STUN failed for %s | Check Home Assistant STUN servers "
                                "or configure a reachable media address on the SIP line", names)
                raise MediaDiscoveryError("Unable to discover public RTP/RTCP destinations for this trunk")
            mapped[key] = (address, sockets[key].getsockname()[1])
        _LOGGER.warning("STUN failed for %s | Trying local media ports on the known public address. "
                        "A NAT that changes these ports may prevent incoming media", names)
    return {key: MediaEndpoint(sock.getsockname()[1], *mapped[key]) for key, sock in sockets.items()}


def needs_media_discovery(remote_host):
    """Local, VPN and native IPv6 paths don't need a public IPv4 binding."""
    remote = ip_address(remote_host)
    return remote.version == 4 and remote.is_global


class InboundTrunkMedia:
    """One advertised media address set for the lifetime of an incoming dialog."""

    def __init__(self, address, servers, *, trunk=None):
        self.address = address
        self.servers = servers
        self.trunk = trunk
        self.endpoints = {}
        self._video = None

    def bind_video(self, stream):
        """Borrow the leg's pending video stream without extending its lifetime."""
        # A replacement socket can reuse the same local port after a refusal.
        self.endpoints.pop("video", None)
        self.endpoints.pop("video_rtcp", None)
        self._video = ref(stream)
        stream.inbound_media = self

    async def prepare_video_offer(self):
        # A local re-INVITE needs the mapping before the relay starts.
        stream = self._video() if self._video is not None else None
        if not self.address and stream is not None:
            await self.prepare("video", stream.rtp_socket, stream.rtcp_socket)

    @classmethod
    def for_peer(cls, trunk, peer):
        mode = media_nat_mode(trunk.config)
        if mode == "manual":
            return cls(trunk.config.outbound_media_address, None)
        if mode == "auto" and needs_media_discovery(peer):
            return cls("", getattr(trunk, "media_stun_urls", None), trunk=trunk)
        return None

    async def prepare(self, kind, rtp, rtcp):
        """Discover the actual pair before giving either socket to its reader."""
        if self.address:
            return
        current = self.endpoints.get(kind)
        if current is not None and current.local_port == rtp.getsockname()[1]:
            return
        sockets = {kind: rtp}
        if rtcp is not None:
            sockets[kind + "_rtcp"] = rtcp
        self.endpoints.update(await discover_pending_media(sockets, self.servers, trunk=self.trunk))

    def describe(self, body, local_ip):
        audio = self.endpoints.get("audio")
        address = self.address or (audio.host if audio else "")
        return apply_media_endpoints(advertise_local_sdp(body, local_ip, address), self.endpoints)


async def prepare_trunk_media(client, config, remote_host: str, get_servers, *, trunk=None) -> None:
    client.media_endpoints = {}
    mode = media_nat_mode(config)
    if mode == "manual":
        if not config.outbound_media_address:
            raise ValueError("Manual trunk media requires an advertised IP address")
        client.media_ip = config.outbound_media_address
        return
    client.media_ip = getattr(client, "advertised_ip", client.local_ip)
    if mode == "direct":
        return
    try:
        remote = ip_address(remote_host)
    except ValueError:
        loop = asyncio.get_running_loop()
        import socket
        resolved = await asyncio.wait_for(loop.getaddrinfo(remote_host, None, family=socket.AF_UNSPEC), 3)
        remote = ip_address(resolved[0][4][0])
    # Routed local/VPN peers keep their existing host destinations. No
    # internet service participates in an entirely private call path.
    if not needs_media_discovery(remote):
        return
    from ...core.media import sockets as media_sockets

    dual_stack = bool(client.local_ipv6)
    if client.media_socket_provider is not None:
        sockets = client.media_socket_provider()
    else:
        sockets = {}
    if "audio" not in sockets and client.audio_rtp_socket is None:
        reservation = client.media_reservation
        if reservation is not None and client.local_rtp_port in reservation.ports:
            reservation.bind_audio_sockets(ports=(client.local_rtp_port,))
            client.audio_rtp_socket = reservation.take_audio_socket(client.local_rtp_port)
        else:
            client.audio_rtp_socket = media_sockets.bind_sip_audio_socket(client.local_rtp_port, dual_stack=dual_stack)
    sockets.setdefault("audio", client.audio_rtp_socket)
    if client.audio_rtcp_min_interval > 0 and "audio_rtcp" not in sockets:
        if client.audio_rtcp_socket is None:
            reservation = client.media_reservation
            client.audio_rtcp_socket = (reservation.take_audio_socket(client.local_rtp_port + 1)
                if reservation is not None else None)
            if client.audio_rtcp_socket is None:
                client.audio_rtcp_socket = media_sockets.bind_sip_audio_socket(client.local_rtp_port + 1, dual_stack=dual_stack)
        sockets["audio_rtcp"] = client.audio_rtcp_socket
    if "video" not in sockets and client.local_video_rtp_port and client.video_formats:
        if client.video_rtp_socket is None:
            client.video_rtp_socket, client.video_rtcp_socket = media_sockets.bind_sip_video_sockets(client.local_video_rtp_port, dual_stack=dual_stack)
        sockets["video"] = client.video_rtp_socket
        sockets["video_rtcp"] = client.video_rtcp_socket
    client.media_endpoints = await discover_pending_media(sockets, get_servers, trunk=trunk)
