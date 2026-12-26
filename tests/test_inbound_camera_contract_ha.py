"""A camera-only choice retains the accepted inbound H264 receive contract."""

import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.core import rtp, sdp, video_rtp
from .camera_intent_lab import camera_context
from .test_browser_video_intent import assert_owner, owner_snapshot

pytestmark = pytest.mark.ha


async def ffmpeg(*args, data=None):
    process = await asyncio.create_subprocess_exec('ffmpeg', '-nostdin', '-v', 'error', *args,
        stdin=asyncio.subprocess.PIPE if data is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    output, error = await asyncio.wait_for(process.communicate(data), 5)
    assert process.returncode == 0, error.decode()
    return output


@pytest.mark.parametrize("dual_offer", [True, False], ids=["mode0-mode1-offer", "selected-only-offer"])
async def test_inbound_camera_off_preserves_peer_h264_and_duplex_audio(hass, socket_enabled, monkeypatch, dual_offer):
    accepted = replace(sdp.DEFAULT_VIDEO_FORMATS[1], payload_type=97,
        profile_level_id='42e01f', level_asymmetry_allowed=False)
    offered = (replace(accepted, payload_type=96, packetization_mode=0), accepted) if dual_offer else (accepted,)
    async with camera_context(hass, monkeypatch, outgoing=False, peer_video_formats=offered) as lab:
        owner = owner_snapshot(lab)
        assert lab.current.video_format.profile_level_id == '42e01f'
        assert lab.current.remote_video_payload_types == (97,), 'The local answer accepts mode1 only'
        frame = await ffmpeg('-f', 'lavfi', '-i', 'color=red:s=160x120:r=1', '-frames:v', '1',
            '-c:v', 'libx264', '-profile:v', 'baseline', '-level:v', '3.1',
            '-tune', 'zerolatency', '-threads', '1', '-f', 'h264', 'pipe:1')
        # The independent peer repeats its actual encoder profile, as Baresip
        # does on the preserved incoming-call witness. The parser stays strict.
        lab.peer.answers.append({'codec': 'H264', 'profile_level_id': '42e01f'})
        # Establish the peer reference chain before the local camera choice.
        for packet in video_rtp.packetize_annex_b(frame, payload_type=97, sequence=900,
                timestamp=9000, ssrc=0x556677):
            await hass.loop.sock_sendto(lab.peer.video, rtp.build_packet(packet),
                ('127.0.0.1', lab.video.local_rtp_port))
        await asyncio.wait_for(lab.video_ws.audio.get(), 3)
        receiver = lab.video.generation_updates.state.depacketizer
        assert await lab.choose(False)
        assert lab.video.generation_updates.state.depacketizer is receiver
        assert lab.current.video_format is not None
        assert lab.current.video_format.payload_type == 97
        assert lab.current.video_format.profile_level_id == '42e01f'
        assert lab.video.camera_send_enabled is False
        assert lab.video_contracts[-1]['can_receive'] is True
        assert lab.video_contracts[-1]['can_send'] is False
        assert_owner(lab, owner)
        await lab.duplex_audio()
        while not lab.video_ws.audio.empty():
            lab.video_ws.audio.get_nowait()
        sequence = 1000
        for index in range(3):
            packets = video_rtp.packetize_annex_b(frame, payload_type=97, sequence=sequence,
                timestamp=9000 * (index + 1), ssrc=0x556677)
            sequence += len(packets)
            for packet in packets:
                await hass.loop.sock_sendto(lab.peer.video, rtp.build_packet(packet),
                    ('127.0.0.1', lab.video.local_rtp_port))
        packet = await asyncio.wait_for(lab.video_ws.audio.get(), 3)
        pixels = await ffmpeg('-f', 'h264', '-i', 'pipe:0', '-frames:v', '1',
            '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1', data=packet[6:])
        assert len(pixels) == 160 * 120 * 3
        assert sum(pixels[::3]) > 5 * max(1, sum(pixels[2::3]))
        lab.peer.answers.append({'codec': 'H264', 'profile_level_id': '42e01f'})
        assert await lab.choose(True)
        assert lab.video.camera_send_enabled is True
        assert lab.video_contracts[-1]['can_receive'] is True
        assert lab.video_contracts[-1]['can_send'] is True
        assert_owner(lab, owner)
        await lab.duplex_audio()


@pytest.mark.parametrize(("profile", "encoder"), [("4d401f", "main"), ("64001f", "high")])
async def test_door_camera_reaches_document_without_conversion(hass, socket_enabled, monkeypatch, profile, encoder):
    camera = replace(sdp.DEFAULT_H264_FORMAT, payload_type=110,
                     profile_level_id=profile, level_asymmetry_allowed=False, direction="sendonly")
    async with camera_context(hass, monkeypatch, outgoing=False, peer_video_formats=(camera,),
                              initial_camera_enabled=False) as lab:
        assert lab.current.recv_video_format.profile_level_id == profile
        await lab.duplex_audio()
        frame = await ffmpeg('-f', 'lavfi', '-i', 'color=red:s=160x120:r=10', '-frames:v', '1',
            '-c:v', 'libx264', '-profile:v', encoder, '-level:v', '3.1',
            '-tune', 'zerolatency', '-threads', '1', '-f', 'h264', 'pipe:1')
        sps = next(nal for nal in video_rtp.split_annex_b(frame) if nal[0] & 31 == 7)
        assert sps[1] == int(profile[:2], 16)
        for packet in video_rtp.packetize_annex_b(frame, payload_type=110, sequence=1000,
                timestamp=9000, ssrc=0x556677, max_payload=70):
            await hass.loop.sock_sendto(lab.peer.video, rtp.build_packet(packet),
                ("127.0.0.1", lab.video.local_rtp_port))
        packet = await asyncio.wait_for(lab.video_ws.audio.get(), 3)
        assert list(video_rtp.split_annex_b(packet[6:])) == list(video_rtp.split_annex_b(frame))
        pixels = await ffmpeg('-f', 'h264', '-i', 'pipe:0', '-frames:v', '1',
            '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1', data=packet[6:])
        assert len(pixels) == 160 * 120 * 3 and min(pixels[::3]) > 200
        await lab.duplex_audio()
