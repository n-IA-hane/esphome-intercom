"""Remote cameras on UDP phones share the browser's original duplex audio connection."""

import asyncio
import logging
import struct
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType

from custom_components.voip_stack.core import rtp, sdp, video_rtp
from .camera_intent_lab import camera_context
from .test_browser_video_lifecycle import encoded_picture, outgoing_center

pytestmark = pytest.mark.ha


async def verify_picture(lab, encoding, send):
    """Check a decoded remote picture and the actual reverse RTP or its suppression."""
    if encoding == "JPEG":
        await lab.jpeg_video(camera_enabled=send)
        return
    packetize, decoder = {
        "VP8": (video_rtp.packetize_vp8, video_rtp.Vp8Depacketizer),
        "H264": (video_rtp.packetize_annex_b, video_rtp.H264Depacketizer),
    }[encoding]
    picture = await asyncio.to_thread(encoded_picture, encoding, "red")
    for packet in packetize(
        picture,
        payload_type=lab.video.recv_video_format.payload_type,
        sequence=lab.video_sequence,
        timestamp=90000,
        ssrc=0x4567,
    ):
        await lab.hass.loop.sock_sendto(
            lab.peer.video, rtp.build_packet(packet), ("127.0.0.1", lab.video.local_rtp_port)
        )
        lab.video_sequence = rtp.next_sequence(packet.sequence)
    frame = await asyncio.wait_for(lab.video_ws.audio.get(), 2)
    red, green, blue = await asyncio.to_thread(outgoing_center, frame, encoding)
    assert red > 200 and green < 30 and blue < 30

    # Simulate a browser that attempts to send even without permission.
    before = lab.video_port.suppressed_frames
    lab.video_ws.messages.put_nowait(
        SimpleNamespace(type=WSMsgType.BINARY, data=struct.pack("!BBI", 1, 1, 90000) + picture)
    )
    if not send:
        async with asyncio.timeout(2):
            while lab.video_port.suppressed_frames == before:
                await asyncio.sleep(0.005)
        assert not lab.video_port.rx_frames
        return
    unpack = decoder()
    async with asyncio.timeout(2):
        while True:
            packet = rtp.parse_packet(await lab.hass.loop.sock_recv(lab.peer.video, 65535))
            if packet.payload_type == lab.video.send_video_format.payload_type and (
                received := unpack.push(packet)
            ):
                break
    assert received.key_frame
    red, green, blue = await asyncio.to_thread(outgoing_center, bytes(6) + received.data, encoding)
    assert red > 200 and green < 30 and blue < 30


@pytest.mark.parametrize("outgoing", [False, True], ids=["phone-calls", "browser-calls"])
@pytest.mark.parametrize("initial", [False, True], ids=["audio-then-video", "immediate-video"])
@pytest.mark.parametrize("send", [False, True], ids=["camera-off", "camera-on"])
@pytest.mark.parametrize("encoding", ["VP8", "H264", "JPEG"])
async def test_phone_video_does_not_replace_audio(
    hass, socket_enabled, monkeypatch, outgoing, initial, send, encoding
):
    formats = tuple(f for f in sdp.DEFAULT_VIDEO_FORMATS if f.encoding == encoding)
    async with camera_context(
        hass,
        monkeypatch,
        outgoing=outgoing,
        initial_video=initial,
        initial_camera_enabled=send,
        peer_video_formats=formats,
    ) as lab:
        audio = lab.sip_audio
        if not initial:
            assert lab.current.video_format is None and lab.video_ws is None
            await lab.duplex_audio()
            answer = await lab.peer.offer(lab, codec=encoding)
            assert answer.status_code == 200
            assert sdp.parse_video_sdp(answer.body)["direction"] == ("sendrecv" if send else "recvonly")
            await lab.attach_video()
        assert lab.video_contracts[-1]["can_receive"]
        assert lab.video_contracts[-1]["can_send"] is send
        assert lab.video_contracts[-1]["receive"]["encoding"] == encoding
        await verify_picture(lab, encoding, send)
        assert lab.registry.get_leg_media(lab.call_id, lab.call_id).audio is audio
        await lab.duplex_audio()


@pytest.mark.parametrize("outgoing", [False, True], ids=["phone-calls", "browser-calls"])
async def test_remote_one_way_video_survives_refused_camera_and_switches(
    hass, socket_enabled, monkeypatch, outgoing, caplog
):
    caplog.set_level(logging.INFO, logger="custom_components.voip_stack")
    async with camera_context(hass, monkeypatch, outgoing=outgoing, initial_video=False) as lab:
        offer = await lab.peer.offer(lab, codec="JPEG", direction="sendonly")
        assert offer.status_code == 200 and sdp.parse_video_sdp(offer.body)["direction"] == "recvonly"
        await lab.attach_video()
        port, audio = lab.video_port, lab.sip_audio
        await lab.jpeg_video(camera_enabled=False)
        lab.peer.answers.append({"status": 488})
        assert not await lab.choose(True)
        assert [row for row in caplog.messages if "Video re-INVITE refused" in row] == [
            f"[{lab.session.generation:03d}] Enable camera | Video re-INVITE refused (SIP 488)"]
        assert not lab.video_contracts[-1]["can_send"] and lab.video_contracts[-1]["can_receive"]
        assert lab.video_port is port and lab.sip_audio is audio
        await lab.jpeg_video(camera_enabled=False)
        await lab.duplex_audio()
        lab.peer.answers.append({"video": True})
        for enabled in (True, False, True):
            assert await lab.choose(enabled)
            assert lab.video_contracts[-1]["can_send"] is enabled
            assert lab.video_contracts[-1]["can_receive"]
            assert lab.video_port is port and lab.sip_audio is audio
            await lab.jpeg_video(camera_enabled=enabled)
            await lab.duplex_audio()

    assert not any("No incoming RTP accepted" in row for row in caplog.messages)


async def test_silent_video_reports_missing_packets_once_after_duplex_audio(
    hass, socket_enabled, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="custom_components.voip_stack")
    async with camera_context(hass, monkeypatch, initial_camera_enabled=False) as lab:
        assert lab.video.can_receive and not lab.video.can_send
        await lab.duplex_audio()
        assert not any("No incoming RTP accepted" in row for row in caplog.messages)
    rows = [row for row in caplog.messages if "No incoming RTP accepted" in row]
    assert len(rows) == 1
    assert rows[0].startswith(f"[{lab.session.generation:03d}] Video ended")
    assert "JPEG recvonly" in rows[0]
