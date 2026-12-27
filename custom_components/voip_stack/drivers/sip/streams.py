# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One permanent stream owner for each allocated RTP/RTCP pair."""

from __future__ import annotations

from collections.abc import Mapping
import socket
from types import MappingProxyType

from ...core.media.ports import RtpPortPool, RtpPortReservation
from .media_stream import MediaStream


class PermanentMediaStreams:
    """Own exact stream identities and the allocator namespace they retain."""

    def __init__(self, *, dual_stack: bool = False) -> None:
        self.engine = None
        self._streams: dict[int, MediaStream] = {}
        self._pool = RtpPortPool(MappingProxyType(self._streams), dual_stack=dual_stack)

    @property
    def pool(self) -> RtpPortPool:
        """Return the allocator captured by every stream and reservation."""
        return self._pool

    def snapshot(self) -> Mapping[int, MediaStream]:
        """Copy the installed stream identities without exposing the table."""
        return MappingProxyType(dict(self._streams))

    def acquire(
        self,
        local_port: int,
        *,
        reservation: RtpPortReservation | None = None,
        rtp_socket: socket.socket | None = None,
        rtcp_socket: socket.socket | None = None,
    ) -> MediaStream:
        """Resolve the permanent owner or promote exact initial socket objects."""
        port = int(local_port)
        if reservation is not None and reservation.pool is not self._pool:
            raise RuntimeError("The media reservation belongs to another port pool")
        current = self._streams.get(port)
        if current is not None and not current.closed:
            for supplied, existing in (
                (rtp_socket, current.rtp_socket),
                (rtcp_socket, current.rtcp_socket),
            ):
                if supplied is not None and supplied is not existing:
                    raise RuntimeError("Another socket already owns this media leg")
            return current
        captured_sockets: tuple[socket.socket, ...] = ()
        if reservation is not None:
            if reservation.released or port not in reservation.ports:
                raise RuntimeError("The media reservation no longer owns this leg")
            reserved_rtp = reservation.audio_socket(port)
            reserved_rtcp = reservation.audio_socket(port + 1)
            for supplied, reserved in (
                (rtp_socket, reserved_rtp),
                (rtcp_socket, reserved_rtcp),
            ):
                if (
                    supplied is not None
                    and reserved is not None
                    and supplied is not reserved
                ):
                    raise RuntimeError("The leg allocation names different UDP sockets")
            captured_sockets = tuple(
                sock for sock in (reserved_rtp, reserved_rtcp) if sock is not None
            )
            if rtp_socket is None:
                rtp_socket = reserved_rtp
            if rtcp_socket is None:
                rtcp_socket = reserved_rtcp
        lease = self._pool.retain(port)
        try:
            stream = MediaStream(
                port,
                lease=lease,
                bind_audio_socket=self._pool.bind_audio_socket,
                rtp_socket=rtp_socket,
                rtcp_socket=rtcp_socket,
            )
            stream.engine = self.engine
            if reservation is not None:
                reservation.take_audio_sockets(captured_sockets)
        except BaseException:
            lease.release()
            raise
        self._streams[port] = stream

        def forget() -> None:
            if self._streams.get(port) is stream:
                self._streams.pop(port)

        stream.add_resource("registry", stream, forget)
        return stream


async def discard_provisional_video(
    registry, call_id: str, leg_id: str, owner, stream: MediaStream, *, release_empty_owner: bool = False,
) -> None:
    """Withdraw exactly this unpublished video stream before draining its sockets."""
    if registry.get_leg_media(call_id, leg_id) is not owner or owner.video is not stream or stream.attachment is not None:
        return
    owner.video = None
    retire = False
    if release_empty_owner and owner.audio is None:
        session_id = registry.resolve_session_id(call_id)
        session = registry.get_session(session_id)
        leg = session.legs.get(leg_id) if session is not None else None
        if leg is not None and leg.media is owner:
            leg.media = None
        retire = registry.release_empty_leg_media(session_id, leg_id, owner)
        if retire and session is not None:
            session.release_resource(f"media_leg:{owner.identity}", value=owner)
    try:
        await stream.close()
    finally:
        if retire:
            await owner.close()
