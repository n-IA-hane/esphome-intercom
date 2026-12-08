"""Encoded document frames use the real SIP leg's permanent RTP/RTCP pair.

These are deterministic driver/UDP contracts. They do not claim independent
peer interoperability or browser camera/decoder qualification.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import struct

import pytest

from custom_components.voip_stack.core import rtp, sdp, video_rtp
from custom_components.voip_stack.core.transactions import MutationJournal
from functools import partial
from custom_components.voip_stack.ha.media.relay_codecs import RelayCodecs
from custom_components.voip_stack.drivers.ws.video_jpeg_normalizer import BrowserJpegNormalizer
from custom_components.voip_stack.drivers.ws.frame_sip_video import FrameSipVideoConnection
from custom_components.voip_stack.drivers.ws.frame_video_port import FrameVideoPort
from custom_components.voip_stack.pbx.bridge.media_leg import StaleMediaConnection
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import CallSession
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_video_relay import VideoRtpPeer
from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner

from .sip_peer_sockets import bind_media_pair

pytestmark = [pytest.mark.ha, pytest.mark.usefixtures("socket_enabled")]
HEADER = struct.Struct("!BBI")
PICTURE = b"\x00\x9d\x01\x2a" + bytes(range(251)) * 9


@asynccontextmanager
async def video_ports(hass):
    local_rtp, local_rtcp = bind_media_pair()
    remote_rtp, remote_rtcp = bind_media_pair()
    stream = MediaStream(local_rtp.getsockname()[1], rtp_socket=local_rtp, rtcp_socket=local_rtcp)
    frames = FrameVideoPort()
    session = CallSession("native-document-sip-video", 1)
    peer = VideoRtpPeer("127.0.0.1", remote_rtp.getsockname()[1], remote_rtcp.getsockname()[1],
        sdp.RtpVideoFormat(120, encoding="VP8", direction="sendrecv"),
        local_video_format=sdp.RtpVideoFormat(121, encoding="VP8", direction="sendrecv"))
    components = []

    async def connect(*, current=lambda: True, selected=peer, direction="sendrecv", commit=True):
        component = FrameSipVideoConnection(session, frames, stream, selected,
            make_jpeg_normalizer=partial(BrowserJpegNormalizer, RelayCodecs(hass)), is_current=current, document_direction=direction)
        components.append(component)
        await component.prepare()
        if commit:
            component.commit()
            await asyncio.wait_for(component.started.wait(), 1)
            assert component.connected
        return component

    try:
        yield stream, frames, session, peer, remote_rtp, connect
    finally:
        for component in reversed(components):
            await component.stop()
        await frames.close()
        await stream.close()
        remote_rtp.close()
        remote_rtcp.close()
        await asyncio.sleep(0)
        assert not session.tasks, "Every driver worker must be supervised and drained"


async def receive_sip_frame(remote_rtp, *, payload_type):
    depacketizer = video_rtp.Vp8Depacketizer()
    packets = []
    async with asyncio.timeout(2):
        while True:
            raw, _address = await asyncio.get_running_loop().sock_recvfrom(remote_rtp, 65535)
            packet = rtp.parse_packet(raw)
            if not packet.payload:
                continue  # Legitimate symmetric-RTP keepalive, not an access unit.
            assert packet.payload_type == payload_type
            packets.append(packet)
            frame = depacketizer.push(packet)
            if frame is not None:
                return frame, packets


def document(frames):
    return frames.acquire_document(MediaWebSocketOwner(client_id="document", user_id="owner"),
        is_current=lambda: True)


async def test_native_video_round_trip_keeps_independent_payloads_and_permanent_sockets(hass):
    async with video_ports(hass) as (stream, frames, _session, _peer, remote, connect):
        first = await connect()
        lease = document(frames)
        sockets = (stream.rtp_socket, stream.rtcp_socket)
        descriptors = tuple(sock.fileno() for sock in sockets)
        transports = (stream.rtp_transport, stream.rtcp_transport)
        assert lease.send(HEADER.pack(1, 1, 9000) + PICTURE)
        outgoing, packets = await receive_sip_frame(remote, payload_type=120)
        assert outgoing.data == PICTURE and outgoing.key_frame
        assert len(packets) > 1, "The test exercises actual RTP fragmentation"
        source = first.codec.rtp_source
        assert {packet.ssrc for packet in packets} == {source.ssrc}

        incoming = video_rtp.packetize_vp8(PICTURE, payload_type=121, sequence=17,
            timestamp=45000, ssrc=909, max_payload=700)
        for packet in incoming:
            await hass.loop.sock_sendto(remote, rtp.build_packet(packet), ("127.0.0.1", stream.local_port))
        returned = await asyncio.wait_for(lease.receive(), 2)
        assert HEADER.unpack_from(returned) == (1, 1, 45000)
        assert returned[HEADER.size:] == PICTURE

        second = await connect()
        await first.stop()
        assert second.connected and lease.current
        assert second.codec.rtp_source is source
        assert (stream.rtp_transport, stream.rtcp_transport) == transports
        assert (stream.rtp_socket, stream.rtcp_socket) == sockets
        assert tuple(sock.fileno() for sock in sockets) == descriptors
        assert lease.send(HEADER.pack(1, 1, 18000) + PICTURE)
        continued, packets = await receive_sip_frame(remote, payload_type=120)
        assert continued.data == PICTURE
        assert {packet.ssrc for packet in packets} == {source.ssrc}
        assert frames.input_format.encoding == frames.output_format.encoding == "VP8"
        assert "payload_type" not in frames.input_format.payload()


async def test_optional_video_revoked_before_commit_does_not_close_the_sip_transport(hass):
    async with video_ports(hass) as (stream, frames, _session, _peer, _remote, connect):
        admitted = True
        prepared = await connect(current=lambda: admitted, commit=False)
        admitted = False
        with pytest.raises(StaleMediaConnection):
            prepared.commit()
        await prepared.rollback()
        assert frames.attachment is None and stream.attachment is None
        assert stream.rtp_socket.fileno() >= 0 and not stream.rtp_transport.is_closing()
        assert not stream.closed, "A failed optional attachment does not close its permanent leg"


async def test_terminal_call_before_optional_worker_start_drains_without_late_admission(hass, caplog):
    async with video_ports(hass) as (stream, frames, session, _peer, _remote, connect):
        component = await connect(commit=False, current=lambda: session.live)
        sockets = (stream.rtp_socket, stream.rtcp_socket)
        descriptors = tuple(sock.fileno() for sock in sockets)
        transports = (stream.rtp_transport, stream.rtcp_transport)
        component.commit()
        worker = component._worker
        assert worker is not None and not worker.done()
        assert session.claim_termination(TerminationIntent(TerminalReason.LOCAL_HANGUP))

        await asyncio.wait_for(worker, 1)

        assert component.closed.is_set() and component.started.is_set()
        assert not component.connected and not session.tasks
        assert frames.attachment is None and stream.attachment is None
        assert not stream.closed
        assert (stream.rtp_transport, stream.rtcp_transport) == transports
        assert (stream.rtp_socket, stream.rtcp_socket) == sockets
        assert tuple(sock.fileno() for sock in sockets) == descriptors
        assert not any(record.exc_info for record in caplog.records
            if record.name == "custom_components.voip_stack.drivers.ws.frame_sip_video")


async def test_optional_video_outer_publication_failure_restores_old_working_attachment(hass):
    async with video_ports(hass) as (stream, frames, _session, peer, remote, connect):
        original = await connect()
        lease = document(frames)
        before_peer = original.leg.peer
        before_generation = stream.media_generation
        replacement = await connect(commit=False, direction="recvonly", selected=replace(peer,
            video_format=replace(peer.send_format, payload_type=122),
            local_video_format=replace(peer.recv_format, payload_type=123)))
        with pytest.raises(RuntimeError, match="projector failed"):
            with MutationJournal():
                replacement.commit()
                assert replacement.connected
                raise RuntimeError("projector failed")
        await replacement.stop()
        assert original.connected and not replacement.connected
        assert original.leg.peer is before_peer
        assert stream.media_generation == before_generation
        assert frames.direction == "sendrecv" and lease.current
        assert lease.send(HEADER.pack(1, 1, 27000) + PICTURE)
        outgoing, _packets = await receive_sip_frame(remote, payload_type=120)
        assert outgoing.data == PICTURE
