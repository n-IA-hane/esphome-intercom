# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Counted RTP allocations and their exact, independently releasable leases.

The allocator owns port claims and sockets that have not been promoted to a
permanent media stream. Host configuration and Call attachment stay outside
this module. A lease always releases the pool that issued it.
"""

from __future__ import annotations

from builtins import BaseExceptionGroup
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
import socket
from types import MappingProxyType
from typing import Literal, Protocol

from . import sockets as media_sockets


DEFAULT_RTP_PORT = 40000


class LiveRtpPair(Protocol):
    """Physical port facts needed to avoid rebinding a permanent stream."""

    @property
    def local_port(self) -> int: ...

    @property
    def closed(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class RtpPortRange:
    """An even, bounded range of RTP bases; each base owns its next RTCP port."""

    base: int
    end: int

    def __post_init__(self) -> None:
        if not 0 < self.base < self.end <= 65535:
            raise ValueError("Invalid RTP port range")
        if self.base % 2 or self.end % 2 or self.end - self.base < 4:
            raise ValueError("RTP port range needs at least two even bases")

    def wrap(self, port: int) -> int:
        """Return the next even base inside this range."""
        width = self.end - self.base
        offset = (int(port) - self.base) % width
        if offset % 2:
            offset += 1
        return self.base + offset % width


@dataclass(frozen=True, slots=True)
class RtpPoolSnapshot:
    """Immutable allocator facts for diagnostics and resource assertions."""

    next_port: int | None
    used_ports: frozenset[int]
    lease_counts: Mapping[int, int]


def rtp_port_available(port: int, *, dual_stack: bool = False) -> bool:
    """Check both UDP ports without retaining or advertising their sockets."""
    if not 1 <= int(port) < 65535:
        return False
    host = "::" if dual_stack else "0.0.0.0"
    try:
        with (
            media_sockets.media_socket(dual_stack=dual_stack) as rtp_socket,
            media_sockets.media_socket(dual_stack=dual_stack) as rtcp_socket,
        ):
            rtp_socket.bind((host, int(port)))
            rtcp_socket.bind((host, int(port) + 1))
            return True
    except (OSError, OverflowError):
        return False


class RtpPortPool:
    """One allocation namespace, independent of host or runtime replacement."""

    def __init__(
        self,
        live_pairs: Mapping[int, LiveRtpPair] | None = None,
        *,
        dual_stack: bool = False,
        port_available: Callable[[int], bool] | None = None,
    ) -> None:
        self._live_pairs = live_pairs if live_pairs is not None else {}
        self.dual_stack = dual_stack
        self._port_available = port_available or (
            partial(rtp_port_available, dual_stack=True) if dual_stack else None
        )
        self._next: int | None = None
        self._used: set[int] = set()
        self._leases: dict[int, int] = {}

    def snapshot(self) -> RtpPoolSnapshot:
        """Copy the current facts without exposing mutable claim inventory."""
        return RtpPoolSnapshot(
            self._next,
            frozenset(self._used),
            MappingProxyType(dict(self._leases)),
        )

    def retain(self, port: int) -> RtpPortLease:
        """Issue an independent lease for an already chosen physical pair."""
        port = int(port)
        if not 0 < port < 65535:
            raise ValueError("Invalid media port")
        self._leases[port] = self._leases.get(port, 0) + 1
        self._used.add(port)
        return RtpPortLease(self, port)

    def admit(self, ports: tuple[int, ...]) -> RtpPortReservation:
        """Retain exact externally chosen bases without allocating substitutes.

        This also represents an empty native-frame allocation. The caller owns
        the physical admission of externally chosen sockets; this method only
        records the independent initial inventory.
        """
        return RtpPortReservation(self, ports)

    def reserve(
        self,
        port_range: RtpPortRange,
        *,
        count: Literal[1, 2] = 2,
    ) -> RtpPortReservation:
        """Choose bounded available bases and claim them in one synchronous step."""
        if count not in {1, 2}:
            raise ValueError("RTP reservation needs one or two media ports")
        available = self._port_available or rtp_port_available
        candidate = port_range.wrap(
            self._next if self._next is not None else port_range.base
        )
        attempts = (port_range.end - port_range.base) // 2
        for _ in range(attempts):
            ports = tuple(
                port_range.wrap(candidate + index * 2) for index in range(count)
            )
            if all(port not in self._used and available(port) for port in ports):
                reservation = self.admit(ports)
                self._next = port_range.wrap(candidate + count * 2)
                return reservation
            candidate = port_range.wrap(candidate + 2)
        raise RuntimeError("SIP RTP relay port pool exhausted")

    def reserve_video(
        self,
        port_range: RtpPortRange,
        *,
        count: Literal[1, 2] = 2,
        attempts: int = 64,
    ) -> tuple[RtpPortReservation, socket.socket, socket.socket]:
        """Reserve bases and bind the final video pair with bounded retries.

        The returned sockets belong to the caller until stream promotion;
        they are not part of the reservation's unpromoted audio inventory.
        """
        last_error: OSError | None = None
        for _ in range(max(1, int(attempts))):
            reservation = self.reserve(port_range, count=count)
            try:
                rtp_socket, rtcp_socket = media_sockets.bind_sip_video_sockets(
                    reservation.ports[-1], dual_stack=self.dual_stack
                )
            except OSError as error:
                last_error = error
                reservation.release()
                continue
            return reservation, rtp_socket, rtcp_socket
        raise OSError("SIP video RTP/RTCP port allocation exhausted") from last_error

    def bind_audio_socket(self, port: int) -> socket.socket:
        """Use the same address families for reservation and late binding."""
        if self.dual_stack:
            return media_sockets.bind_sip_audio_socket(port, dual_stack=True)
        return media_sockets.bind_sip_audio_socket(port)

    def owns_bound_port(self, port: int) -> bool:
        """Report whether this namespace already has a live permanent pair."""
        owner = self._live_pairs.get(port) or self._live_pairs.get(port - 1)
        return (
            owner is not None
            and not owner.closed
            and port in (owner.local_port, owner.local_port + 1)
        )

    def _release(self, port: int) -> None:
        remaining = self._leases[port] - 1
        if remaining:
            self._leases[port] = remaining
        else:
            self._leases.pop(port)
            self._used.remove(port)


class RtpPortLease:
    """One exact pool's RTP/RTCP pair, retained independently of consumers."""

    __slots__ = ("_pool", "_port", "_released")

    def __init__(self, pool: RtpPortPool, port: int) -> None:
        self._pool = pool
        self._port = port
        self._released = False

    @property
    def pool(self) -> RtpPortPool:
        """Return the issuing namespace, even after runtime replacement."""
        return self._pool

    @property
    def port(self) -> int:
        """Return the retained RTP base."""
        return self._port

    @property
    def released(self) -> bool:
        """Report whether this exact lease has already retired."""
        return self._released

    def release(self) -> None:
        """Retire this lease once without looking up any current runtime."""
        if self._released:
            return
        self._released = True
        self._pool._release(self._port)


class RtpPortReservation:
    """Initial inventory; permanent streams retain their own independent leases."""

    __slots__ = ("_pool", "_ports", "_released", "_audio_sockets", "_leases")

    def __init__(self, pool: RtpPortPool, ports: tuple[int, ...]) -> None:
        normalized = tuple(int(port) for port in ports)
        if len(set(normalized)) != len(normalized):
            raise ValueError("A media reservation cannot contain the same leg twice")
        if any(not 0 < port < 65535 for port in normalized):
            raise ValueError("Invalid media port")
        self._pool = pool
        self._ports = normalized
        self._released = False
        self._audio_sockets: tuple[socket.socket, ...] | None = None
        self._leases = tuple(pool.retain(port) for port in normalized)

    @property
    def pool(self) -> RtpPortPool:
        """Return the namespace captured when this inventory was admitted."""
        return self._pool

    @property
    def ports(self) -> tuple[int, ...]:
        """Return the exact retained RTP bases."""
        return self._ports

    @property
    def released(self) -> bool:
        """Report whether the initial inventory has retired."""
        return self._released

    def release(self) -> None:
        """Close only unpromoted sockets and retire this inventory's leases."""
        if self._released:
            return
        self._released = True
        sockets, self._audio_sockets = self._audio_sockets, None
        errors: list[BaseException] = []
        for sock in sockets or ():
            try:
                sock.close()
            except BaseException as error:
                errors.append(error)
        for lease in self._leases:
            try:
                lease.release()
            except BaseException as error:
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("RTP reservation cleanup failed", errors)

    def bind_audio_sockets(self, *, ports: tuple[int, ...] | None = None) -> None:
        """Own advertised sockets before signaling without starting media."""
        if self._released:
            raise RuntimeError("RTP reservation has already been released")
        requested = self._ports if ports is None else ports
        if not set(requested) <= set(self._ports):
            raise ValueError("RTP socket is outside the reservation")
        required = tuple(value for port in requested for value in (port, port + 1))
        if self._audio_sockets is not None and all(
            any(sock.getsockname()[1] == port for sock in self._audio_sockets)
            for port in required
        ):
            return
        sockets = list(self._audio_sockets or ())
        try:
            for port in required:
                if self._pool.owns_bound_port(port):
                    continue
                if any(sock.getsockname()[1] == port for sock in sockets):
                    continue
                sockets.append(self._pool.bind_audio_socket(port))
        except BaseException:
            self._audio_sockets = tuple(sockets) or None
            self.release()
            raise
        self._audio_sockets = tuple(sockets)

    def audio_socket(self, port: int) -> socket.socket | None:
        """Borrow a reserved socket; a borrower must remove its reader first."""
        return next(
            (
                sock
                for sock in self._audio_sockets or ()
                if sock.getsockname()[1] == port
            ),
            None,
        )

    def take_audio_socket(self, port: int) -> socket.socket | None:
        """Promote an exact socket once without closing or rebinding it."""
        sock = self.audio_socket(port)
        if sock is not None:
            self.take_audio_sockets((sock,))
        return sock

    def take_audio_sockets(self, sockets: tuple[socket.socket, ...]) -> None:
        """Promote captured socket identities together after owner preparation."""
        if self._released:
            raise RuntimeError("RTP reservation has already been released")
        captured = {id(sock) for sock in sockets}
        if len(captured) != len(sockets):
            raise ValueError("A socket cannot be promoted twice")
        current = self._audio_sockets or ()
        if not captured <= {id(sock) for sock in current}:
            raise RuntimeError("The reservation no longer owns a captured socket")
        self._audio_sockets = (
            tuple(sock for sock in current if id(sock) not in captured) or None
        )
