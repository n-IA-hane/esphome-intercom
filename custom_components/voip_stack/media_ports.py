"""RTP port allocation helpers."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import socket
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant

from .config import transport_config
from .runtime_data import require_runtime_data

if TYPE_CHECKING:
    from .pbx_runtime import SipEndpointRuntime
from .media_reservation import (
    release_media_reservation as release_media_reservation,
    release_video_media_reservation as release_video_media_reservation,
)

RTP_RELAY_POOL_WIDTH = 400
_RTP_IP_TOS = 0xB8
_VIDEO_RTP_IP_TOS = 0x88


@dataclass(slots=True)
class RtpPortLease:
    """One RTP/RTCP pair retained independently of every connection."""

    hass: HomeAssistant
    port: int
    released: bool = False

    @classmethod
    def acquire(cls, hass: HomeAssistant, port: int) -> "RtpPortLease":
        port = int(port)
        if not 0 < port < 65535:
            raise ValueError("Invalid media port")
        pool = require_runtime_data(hass).rtp_port_pool
        claims = pool.setdefault("leases", {})
        claims[port] = claims.get(port, 0) + 1
        pool.setdefault("used", set()).add(port)
        return cls(hass, port)

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        pool = require_runtime_data(self.hass).rtp_port_pool
        claims = pool.get("leases", {})
        remaining = claims.get(self.port, 0) - 1
        if remaining > 0:
            claims[self.port] = remaining
        else:
            claims.pop(self.port, None)
            pool.get("used", set()).discard(self.port)


@dataclass(slots=True)
class RtpPortReservation:
    """Initial allocation inventory; each published leg retains its own lease."""

    hass: HomeAssistant
    ports: tuple[int, ...]
    released: bool = False
    _audio_sockets: tuple[socket.socket, ...] | None = field(default=None, repr=False)
    _leases: tuple[RtpPortLease, ...] = field(default=(), init=False, repr=False)

    def __post_init__(self) -> None:
        if len(set(self.ports)) != len(self.ports):
            raise ValueError("A media reservation cannot contain the same leg twice")
        if not self.released:
            self._leases = tuple(RtpPortLease.acquire(self.hass, port) for port in self.ports)

    @classmethod
    def allocate(cls, hass: HomeAssistant) -> "RtpPortReservation":
        return cls(hass=hass, ports=allocate_sip_rtp_port_pair(hass))

    def release(self) -> None:
        self._close_audio_sockets()
        if self.released:
            return
        for lease in self._leases:
            lease.release()
        self.released = True

    def bind_audio_sockets(self, *, ports: tuple[int, ...] | None = None) -> None:
        """Own the advertised ports before signaling, without starting media."""
        if self.released:
            raise RuntimeError("RTP reservation has already been released")
        requested = self.ports if ports is None else ports
        if not set(requested) <= set(self.ports):
            raise ValueError("RTP socket is outside the reservation")
        required = tuple(value for port in requested for value in (port, port + 1))
        if self._audio_sockets is not None and all(
                any(sock.getsockname()[1] == port for sock in self._audio_sockets) for port in required):
            return
        sockets = list(self._audio_sockets or ())
        try:
            for port in required:
                streams = require_runtime_data(self.hass).rtp_port_pool.get("streams", {})
                owned = streams.get(port) or streams.get(port - 1)
                if owned is not None and not owned.closed and port in (owned.local_port, owned.local_port + 1):
                    continue
                if any(sock.getsockname()[1] == port for sock in sockets):
                    continue
                sock = bind_sip_audio_socket(port)
                sockets.append(sock)
        except BaseException:
            for sock in sockets:
                with contextlib.suppress(OSError):
                    sock.close()
            self.release()
            raise
        self._audio_sockets = tuple(sockets)

    def audio_socket(self, port: int) -> socket.socket | None:
        """Borrow a reserved fd; the borrower must remove its reader first."""
        return next((sock for sock in self._audio_sockets or () if sock.getsockname()[1] == port), None)

    def take_audio_socket(self, port: int) -> socket.socket | None:
        """Promote an initial allocation into its permanent leg without rebinding."""
        sock = self.audio_socket(port)
        if sock is not None:
            self._audio_sockets = tuple(item for item in self._audio_sockets if item is not sock) or None
        return sock

    def _close_audio_sockets(self) -> None:
        sockets, self._audio_sockets = self._audio_sockets, None
        for sock in sockets or ():
            with contextlib.suppress(OSError):
                sock.close()


def reserve_delayed_offer_ports(
    hass: HomeAssistant,
    runtime: SipEndpointRuntime,
    call_id: str,
) -> RtpPortReservation:
    """Reserve the media pair advertised by one initial delayed offer."""

    artifacts = runtime.artifacts_for(call_id)
    if artifacts is None:
        raise RuntimeError("SIP call session is unavailable")
    if artifacts.delayed_offer_ports is not None:
        raise RuntimeError("SIP delayed offer already owns media ports")
    reservation = RtpPortReservation.allocate(hass)
    reservation.bind_audio_sockets()
    artifacts.delayed_offer_ports = reservation
    return reservation


def take_delayed_offer_ports(
    runtime: SipEndpointRuntime,
    call_id: str,
) -> RtpPortReservation | None:
    """Transfer the advertised media pair to the canonical route owner."""

    artifacts = runtime.artifacts_for(call_id)
    if artifacts is None:
        return None
    reservation = artifacts.delayed_offer_ports
    artifacts.delayed_offer_ports = None
    return reservation


def rtp_port_available(port: int) -> bool:
    if not 1 <= int(port) < 65535:
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rtcp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("0.0.0.0", int(port)))
        rtcp_socket.bind(("0.0.0.0", int(port) + 1))
        return True
    except (OSError, OverflowError):
        return False
    finally:
        sock.close()
        rtcp_socket.close()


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


def reserve_sip_video_media(
    hass: HomeAssistant,
    *,
    attempts: int = 64,
    video_only: bool = False,
) -> tuple[RtpPortReservation, socket.socket, socket.socket]:
    """Allocate media ports and pre-bind the video's RTP/RTCP pair.

    An established audio owner needs only one additional video reservation.

    A single occupied RTCP port must not silently downgrade an otherwise
    valid call to audio-only while the bounded media pool still has room.
    """

    last_error: OSError | None = None
    for _ in range(max(1, int(attempts))):
        reservation = (RtpPortReservation(hass, allocate_sip_rtp_port_pair(hass, count=1))
                       if video_only else RtpPortReservation.allocate(hass))
        try:
            rtp_socket, rtcp_socket = bind_sip_video_sockets(reservation.ports[-1])
        except OSError as err:
            last_error = err
            reservation.release()
            continue
        return reservation, rtp_socket, rtcp_socket
    raise OSError("SIP video RTP/RTCP port allocation exhausted") from last_error


def allocate_sip_rtp_port(hass: HomeAssistant, *, step: int = 2) -> int:
    cfg = transport_config(hass)
    runtime = require_runtime_data(hass)
    base_port = int(cfg["rtp_port"])
    if rtp_port_available(base_port):
        runtime.next_rtp_port = base_port + int(step)
        return base_port
    candidate = int(
        runtime.next_rtp_port or base_port + int(step)
    )
    for _ in range(64):
        if candidate == base_port:
            candidate += int(step)
            continue
        if rtp_port_available(candidate):
            runtime.next_rtp_port = candidate + int(step)
            return candidate
        candidate += int(step)
    raise RuntimeError("SIP RTP port allocation exhausted")


def _relay_pool(hass: HomeAssistant, step: int) -> tuple[dict, int, int, int]:
    cfg = transport_config(hass)
    runtime = require_runtime_data(hass)
    base = int(cfg["rtp_port"]) + 2
    if base % 2:
        base += 1
    width = min(RTP_RELAY_POOL_WIDTH, max(0, 65534 - base + 1))
    width -= width % 2
    if width < 4:
        raise RuntimeError("SIP RTP relay port pool is too small")
    pool = runtime.rtp_port_pool
    pool.setdefault("next", base)
    pool.setdefault("used", set())
    return pool, base, base + width, int(step)


def _wrap_pool_port(port: int, base: int, end: int, step: int) -> int:
    width = end - base
    if width <= 0:
        return base
    offset = (int(port) - base) % width
    if offset % step:
        offset += step - (offset % step)
    return base + (offset % width)


def allocate_sip_rtp_port_pair(hass: HomeAssistant, *, step: int = 2, count: int = 2) -> tuple[int, ...]:
    """Allocate bounded RTP bases; existing relay callers retain two ports."""
    if count not in {1, 2}:
        raise ValueError("RTP reservation needs one or two media ports")
    pool, base, end, step = _relay_pool(hass, step)
    used: set[int] = pool["used"]
    candidate = _wrap_pool_port(int(pool.get("next", base)), base, end, step)
    attempts = max(1, (end - base) // step)
    for _ in range(attempts):
        ports = tuple(_wrap_pool_port(candidate + index * step, base, end, step) for index in range(count))
        if all(port not in used and rtp_port_available(port) for port in ports):
            used.update(ports)
            pool["next"] = _wrap_pool_port(candidate + count * step, base, end, step)
            return ports
        candidate = _wrap_pool_port(candidate + step, base, end, step)
    raise RuntimeError("SIP RTP relay port pool exhausted")


def release_sip_rtp_port_pair(hass: HomeAssistant, ports: tuple[int, ...] | list[int]) -> None:
    pool = require_runtime_data(hass).rtp_port_pool
    if not isinstance(pool, dict):
        return
    used = pool.get("used")
    if not isinstance(used, set):
        return
    for port in ports:
        if not pool.get("leases", {}).get(int(port), 0):
            used.discard(int(port))


def acquire_media_stream(hass: HomeAssistant, local_port: int, *,
                         reservation: RtpPortReservation | None = None,
                         rtp_socket=None, rtcp_socket=None):
    """Resolve the permanent transport for an already allocated media leg.

    This is an allocation boundary, not a way to transfer sockets between
    consumers. Repeated lookups return the same live owner. Explicit sockets
    must identify that owner; another descriptor cannot silently replace it.
    """
    from .media_leg import MediaStream

    port = int(local_port)
    pool = require_runtime_data(hass).rtp_port_pool
    streams = pool.setdefault("streams", {})
    current = streams.get(port)
    if current is not None and not current.closed:
        for supplied, existing in ((rtp_socket, current.rtp_socket),
                                   (rtcp_socket, current.rtcp_socket)):
            if supplied is not None and supplied is not existing:
                raise RuntimeError("Another socket already owns this media leg")
        return current
    if reservation is not None:
        if reservation.released or reservation.hass is not hass or port not in reservation.ports:
            raise RuntimeError("The media reservation no longer owns this leg")
        for supplied, number in ((rtp_socket, port), (rtcp_socket, port + 1)):
            reserved = reservation.audio_socket(number)
            if supplied is not None and reserved is not None and supplied is not reserved:
                raise RuntimeError("The leg allocation names different UDP sockets")
        reserved_rtp, reserved_rtcp = reservation.take_audio_socket(port), reservation.take_audio_socket(port + 1)
        if rtp_socket is None:
            rtp_socket = reserved_rtp
        if rtcp_socket is None:
            rtcp_socket = reserved_rtcp
    stream = MediaStream(port, lease=RtpPortLease.acquire(hass, port),
        rtp_socket=rtp_socket, rtcp_socket=rtcp_socket)
    streams[port] = stream
    def forget():
        if streams.get(port) is stream:
            streams.pop(port)
    stream.add_resource("registry", stream, forget)
    return stream


def attach_leg_media(hass: HomeAssistant, call_id: str, leg_id: str,
                     kind: str, stream):
    """Promote one stream to its signaling leg through the canonical registry."""
    registry = require_runtime_data(hass).sip
    if registry is None:
        raise RuntimeError("The SIP runtime is unavailable")
    return registry.attach_leg_media(call_id, leg_id, kind, stream)
