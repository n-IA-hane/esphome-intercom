"""A camera toggle preserves the accepted H.264 receive contract on the wire."""

import asyncio
from dataclasses import replace
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack.core import rtp, sdp, video_rtp
from .camera_intent_lab import camera_context, local_description
from .test_browser_video_lifecycle import encoded_picture, outgoing_center
from .test_browser_video_intent import assert_owner, owner_snapshot


pytestmark = pytest.mark.ha


def audio_section(body):
    return body.split("m=audio", 1)[1].split("m=video", 1)[0]


async def verify_h264_picture(lab, frame, *, camera_enabled):
    """Real encoded pixels cross UDP and WS; OFF stops only local transmission."""
    while not lab.video_ws.audio.empty():
        lab.video_ws.audio.get_nowait()
    while True:
        try:
            lab.peer.video.recvfrom(65535)
        except BlockingIOError:
            break
    packets = list(video_rtp.packetize_annex_b(frame,
        payload_type=lab.current.recv_video_format.payload_type,
        sequence=lab.video_sequence, timestamp=lab.video_sequence * 9000, ssrc=0x556677))
    for packet in packets:
        await lab.hass.loop.sock_sendto(lab.peer.video, rtp.build_packet(packet),
            ("127.0.0.1", lab.video.local_rtp_port))
    lab.video_sequence = packets[-1].sequence + 1
    received = await asyncio.wait_for(lab.video_ws.audio.get(), 2)
    center = await asyncio.to_thread(outgoing_center, received, "H264")
    assert center[0] > 200 and center[1] < 30 and center[2] < 30

    lab.video_ws.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
        data=struct.pack("!BBI", 1, 1, lab.video_sequence * 9000) + frame))
    if not camera_enabled:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(.05):
                while True:
                    packet = rtp.parse_packet(await lab.hass.loop.sock_recv(lab.peer.video, 65535))
                    assert not (packet.payload_type == lab.current.send_video_format.payload_type
                        and packet.payload), "Camera OFF must never transmit an H.264 media packet"
        return
    decoder = video_rtp.H264Depacketizer()
    async with asyncio.timeout(2):
        while True:
            packet = rtp.parse_packet(await lab.hass.loop.sock_recv(lab.peer.video, 65535))
            picture = decoder.push(packet)
            if picture is not None:
                center = await asyncio.to_thread(outgoing_center,
                    b"\x01\x01\x00\x00\x00\x00" + picture.data, "H264")
                assert center[0] > 200 and center[1] < 30 and center[2] < 30
                return


@pytest.mark.parametrize("outgoing", [False, True], ids=["incoming", "outgoing"])
async def test_camera_off_on_keeps_h264_profile_payload_audio_and_received_pixels(
        hass, socket_enabled, monkeypatch, tmp_path, outgoing):
    # This profile is supported but differs from the first browser capability.
    # Its peer-chosen PT also differs from both generic H.264 offer payloads.
    video = replace(sdp.CONSTRAINED_BASELINE_H264_FORMAT, payload_type=108)
    frame = await asyncio.to_thread(encoded_picture, "H264", "red")
    async with camera_context(hass, monkeypatch, outgoing=outgoing,
            initial_video_formats=(video,), peer_codec="H264") as lab:
        initial = local_description(lab)
        accepted, = sdp.offered_video_formats(initial)
        assert accepted.payload_type == 108
        assert accepted.profile_level_id == "42c01f"
        owner = owner_snapshot(lab)
        audio = audio_section(initial)
        await lab.duplex_audio()
        await verify_h264_picture(lab, frame, camera_enabled=True)
        initial_offers = len(lab.peer.invites)
        for enabled in (False, True):
            assert await lab.choose(enabled)
            wire = local_description(lab)
            assert len(lab.peer.invites) == initial_offers
            assert wire == initial
            actual, = sdp.offered_video_formats(wire)
            assert actual == accepted and actual.direction == "sendrecv"
            assert audio_section(wire) == audio
            assert_owner(lab, owner)
            assert lab.video.camera_send_enabled is enabled
            assert lab.video_contracts[-1]["can_receive"] is True
            assert lab.video_contracts[-1]["can_send"] is enabled
            assert lab.current.recv_video_format.profile_level_id == "42c01f"
            assert lab.current.recv_video_format.payload_type == 108
            await lab.duplex_audio()
            await verify_h264_picture(lab, frame, camera_enabled=enabled)
        assert not any(message.method == "BYE" for message in lab.peer.messages)


@pytest.mark.parametrize("outgoing", [False, True], ids=["incoming", "outgoing"])
async def test_explicit_video_reoffer_can_change_codec_on_the_existing_dialog(
        hass, socket_enabled, monkeypatch, outgoing):
    """The direction-only policy does not freeze the general negotiation API."""
    from custom_components.voip_stack.core.media.local_offer import LocalOfferStatus

    async with camera_context(hass, monkeypatch, outgoing=outgoing) as lab:
        owner = owner_snapshot(lab)
        original_audio = audio_section(local_description(lab))
        endpoint = lab.client if outgoing else lab.server
        for codec in ("VP8", "JPEG"):
            previous = lab.current
            chosen = next(fmt for fmt in sdp.DEFAULT_VIDEO_FORMATS if fmt.encoding == codec)
            lab.peer.answers.append({"codec": codec})
            options = dict(local_video_rtp_port=lab.video.local_rtp_port,
                video_formats=(chosen,), video_direction="sendrecv", timeout=2)
            outcome = (await endpoint.async_prepare_local_offer(**options) if outgoing else
                await endpoint.async_prepare_local_offer(lab.call_id, **options))
            assert outcome.status is LocalOfferStatus.ACCEPTED
            candidate = outcome.candidate
            assert candidate is not None
            assert candidate.send_video_format.encoding == codec
            assert candidate.recv_video_format.encoding == codec
            wire = lab.peer.invites[-1]
            selected, = sdp.offered_video_formats(wire.body)
            assert selected.encoding == codec
            assert audio_section(wire.body.decode()) == original_audio
            assert wire.header("Call-ID") == lab.call_id
            committed = (endpoint.commit_prepared_reinvite(previous, candidate) if outgoing else
                endpoint.commit_prepared_reinvite(lab.call_id, previous, candidate))
            assert committed and lab.current is candidate
            assert_owner(lab, owner)
        await lab.duplex_audio()
        assert not any(message.method == "BYE" for message in lab.peer.messages)


async def test_enabling_camera_from_h264_mode_zero_negotiates_a_supported_sender(
        hass, socket_enabled, monkeypatch, tmp_path):
    """Receive-only compatibility is not mistaken for browser TX capability."""
    video = replace(sdp.CONSTRAINED_BASELINE_H264_FORMAT, payload_type=108, packetization_mode=0)
    frame = await asyncio.to_thread(encoded_picture, "H264", "red")
    assert all(len(nal) <= 1200 for nal in video_rtp.split_annex_b(frame))
    async with camera_context(hass, monkeypatch, initial_video_formats=(video,),
            peer_codec="H264", initial_camera_enabled=False) as lab:
        owner = owner_snapshot(lab)
        assert lab.current.local_video_direction == "recvonly"
        assert lab.current.recv_video_format.packetization_mode == 0
        assert lab.video_contracts[-1]["can_send"] is False
        await verify_h264_picture(lab, frame, camera_enabled=False)
        assert await lab.choose(True)
        wire = lab.peer.invites[-1].body.decode()
        (tmp_path / "camera-mode-zero-on.sdp").write_text(wire)
        offered = sdp.offered_video_formats(wire)
        assert offered and all(sdp.browser_video_send_supported(fmt) for fmt in offered)
        assert any(fmt.encoding == "H264" and fmt.packetization_mode == 1 for fmt in offered)
        assert lab.current.local_video_direction == "sendrecv"
        assert lab.current.send_video_format.packetization_mode == 1
        assert lab.video_contracts[-1]["can_send"] is True
        assert_owner(lab, owner)
        await lab.duplex_audio()
        await verify_h264_picture(lab, frame, camera_enabled=True)


@pytest.mark.parametrize(("offered", "effective"), [("recvonly", "sendonly"), ("sendonly", "recvonly")])
async def test_incoming_phone_reports_full_video_capability_on_one_way_resume(
        hass, socket_enabled, monkeypatch, offered, effective):
    """The peer's broad answer cannot enable media withheld by the local caller."""
    async with camera_context(hass, monkeypatch, outgoing=False) as lab:
        previous = lab.current
        video = next(fmt for fmt in sdp.DEFAULT_VIDEO_FORMATS if fmt.encoding == "VP8")
        lab.peer.answers.append({"codec": "VP8", "video_direction": "sendrecv"})
        result = await lab.server.async_prepare_local_offer(lab.call_id,
            local_video_rtp_port=lab.video.local_rtp_port,
            video_formats=(video,), video_direction=offered, timeout=2)
        candidate = result.candidate
        assert candidate is not None
        assert sdp.parse_video_sdp(candidate.remote_sdp)["direction"] == "sendrecv"
        assert candidate.send_video_format.direction == candidate.recv_video_format.direction == effective
        assert lab.server.commit_prepared_reinvite(lab.call_id, previous, candidate)
        await lab.duplex_audio()
        assert not any(message.method == "BYE" for message in lab.peer.messages)
