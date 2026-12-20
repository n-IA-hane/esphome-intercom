"""PCMU over loopback during initial conversion, failure and loss of FFmpeg."""

import asyncio
import re
import shutil
import socket
import struct
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.core.media.video_conversion import (
    VideoTranscoderError,
)
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.ws.video_transcoder import (
    FfmpegVideoTranscoder,
)
from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.ha.configuration.const import (
    CONF_SIP_VIDEO,
    CONF_VIDEO_TRANSCODING,
)
from custom_components.voip_stack.ha.directory import peer_snapshot
from custom_components.voip_stack.ha.sip import invite_router
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from tests.terminal_test_inputs import legacy_intent_from
from tests.test_automation_originate_ha import lab as lab
from tests.test_automation_originate_ha import refresh_shared_phone, register_shared_phone
from tests.test_trunk_calls_ha import sip_test_account
from tests.test_udp_outbound_flow_ha import reserve_udp_tcp_sockets

pytestmark = [pytest.mark.ha, pytest.mark.slow]


async def _send_video(caller_video, remote_video, relay):
    """Wait for a complete converted RTP frame before testing process loss."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
        "-frames:v", "15", "-c:v", "libx264", "-threads", "1",
        "-preset", "ultrafast", "-tune", "zerolatency", "-profile:v", "baseline",
        "-level", "3.1", "-x264-params", "aud=1:repeat-headers=1:slice-max-size=950",
        "-f", "h264", "-",
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        raw, _ = await asyncio.wait_for(process.communicate(), 5)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0
    frames = []
    for nal in re.split(b"\x00\x00\x00?\x01", raw):
        if not nal:
            continue
        if nal[0] & 31 == 9:
            frames.append([])
        # Relax the synthetic SPS constraint bit to match the Baseline offer.
        if nal.startswith(b"\x67\x42\xc0\x1f"):
            nal = b"\x67\x42\x80\x1f" + nal[4:]
        assert len(nal) <= 1200
        frames[-1].append(nal)
    assert len(frames) == 15
    seq = 0
    for index, frame in enumerate(frames):
        for i, nal in enumerate(frame):
            seq += 1
            pt = 123 | (0x80 if i == len(frame) - 1 else 0)
            packet = struct.pack("!BBHII", 128, pt, seq, 90000 + index * 6000, 3303) + nal
            await asyncio.get_running_loop().sock_sendto(caller_video, packet, ("127.0.0.1", relay.left_port))
        await asyncio.sleep(1 / 15)
    async with asyncio.timeout(3):
        while True:
            raw = await asyncio.get_running_loop().sock_recv(remote_video, 4096)
            if len(raw) < 12 or raw[0] >> 6 != 2:
                continue
            assert rtp.parse_packet(raw).payload_type == 105
            if raw[1] & 128:
                break
    assert relay.transcoded_output_packets > 0
    return seq


@pytest.mark.parametrize("scenario", ["startup_error", "spawn_error", "pipe_error", "port_error", "both_profiles", "registration", "running", "lost"])
async def test_pcmu_during_video_failure(lab, monkeypatch, scenario):
    startup_failure = scenario in {"startup_error", "spawn_error", "pipe_error", "port_error"}
    if not startup_failure:
        if not shutil.which("ffmpeg"):
            pytest.skip("This scenario requires FFmpeg")
        probe = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-encoders", stdout=asyncio.subprocess.PIPE
        )
        encoders, _ = await probe.communicate()
        assert probe.returncode == 0
        if b"libx264" not in encoders.split():
            pytest.skip("This scenario requires the libx264 encoder")
    failed = []

    async def fail(worker):
        failed.append(worker)
        raise VideoTranscoderError("Synthetic input failure")

    if scenario == "startup_error":
        monkeypatch.setattr(FfmpegVideoTranscoder, "async_start", fail)
    elif startup_failure:
        start = FfmpegVideoTranscoder.async_start

        async def missing_binary(worker):
            failed.append(worker)
            with monkeypatch.context() as patch:
                if scenario == "port_error":
                    from custom_components.voip_stack.drivers.ws import video_transcoder
                    def unavailable():
                        raise OSError("no video socket")
                    patch.setattr(video_transcoder, "_available_udp_port", unavailable)
                else:
                    error = BrokenPipeError if scenario == "pipe_error" else FileNotFoundError
                    patch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=error))
                await start(worker)

        monkeypatch.setattr(FfmpegVideoTranscoder, "async_start", missing_binary)
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    udp, tcp = reserve_udp_tcp_sockets()
    with udp, tcp:
        listener_port = udp.getsockname()[1]
    lab.runtime.transport_config.update(
        {
            "sip_port": listener_port,
            CONF_SIP_VIDEO: True,
            CONF_VIDEO_TRANSCODING: True,
        }
    )
    monkeypatch.setattr(
        "custom_components.voip_stack.ha.configuration.config.async_advertise_host",
        AsyncMock(return_value="127.0.0.1"),
    )
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers",
        lambda *_args: lab.roster,
    )
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    lab.runtime.endpoints.update("bedroom0", availability="available")
    receiver_capabilities = (
        b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Receiver\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        b"m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=ptime:20\r\na=sendrecv\r\n"
        b"m=video 0 RTP/AVP 105\r\na=rtpmap:105 H264/90000\r\n"
        b"a=fmtp:105 packetization-mode=1;profile-level-id=42e01f\r\na=recvonly\r\n"
    )
    if scenario == "both_profiles":
        receiver_capabilities = receiver_capabilities.replace(
            b"AVP 105\r\n", b"AVP 105 121\r\na=rtpmap:121 H264/90000\r\n"
            b"a=fmtp:121 packetization-mode=1;profile-level-id=42801f\r\n")
    await refresh_shared_phone(lab, 0, capabilities=receiver_capabilities)
    phone = lab.phones[0]
    if scenario == "registration":
        phone.auto_answer = False
        phone = lab.phones[1]
        phone.capabilities = receiver_capabilities
    remote_video = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    remote_video.bind(("127.0.0.1", 0))
    remote_video.setblocking(False)
    caller_video = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    caller_video.bind(("127.0.0.2", 0))
    caller_video.setblocking(False)

    def answer():
        request = phone.last_request
        audio = next(
            fmt
            for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "PCMU" and fmt.sample_rate == 8000 and fmt.payload_type == 0
        )
        expected = [123, 105] if scenario == "both_profiles" else [105, 123]
        assert [f.payload_type for f in sdp.offered_video_formats(request.body)] == expected
        body = (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Receiver\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
            f"a=rtpmap:{audio.payload_type} PCMU/8000\r\na=ptime:20\r\na=sendrecv\r\n"
            f"m=video {remote_video.getsockname()[1]} RTP/AVP 105\r\n"
            "a=rtpmap:105 H264/90000\r\n"
            "a=fmtp:105 packetization-mode=1;profile-level-id=42e01f\r\na=recvonly\r\n"
        ).encode()
        phone.respond(request, phone.remote, 200, body)
        phone.answered.set()

    monkeypatch.setattr(phone, "answer", answer)
    source_format = sdp.RtpVideoFormat(
        payload_type=123,
        encoding="H264",
        packetization_mode=1,
        profile_level_id="42801f",
        direction="sendonly",
    )
    source_audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    source_audio.bind(("127.0.0.2", 0))
    source_audio.setblocking(False)
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(
        local_ip="127.0.0.2",
        local_name="Source",
        username=account.username,
        password=account.password,
        local_sip_port=0,
        local_rtp_port=source_audio.getsockname()[1],
        include_common_codecs=True,
        codec_policy=CodecPolicy(audio=("PCMU",)),
        local_video_rtp_port=caller_video.getsockname()[1],
        video_formats=(source_format,),
        video_direction="sendonly",
    )
    try:
        result = await caller.invite(
            target="bedroom0", remote_host="127.0.0.1", remote_sip_port=listener_port, timeout=3
        )
        if scenario == "registration":
            first = lab.phones[0]
            await asyncio.wait_for(first.invited.wait(), 2)
            assert [v.payload_type for v in sdp.offered_video_formats(first.last_request.body)] == [105, 123]
            await register_shared_phone(lab, 0, network=True, peer=phone)
            await asyncio.wait_for(phone.invited.wait(), 2)
            assert first.last_request.header("Call-ID") != phone.last_request.header("Call-ID")
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        call_id = caller.dialog_ids.call_id
        audio_relay = lab.calls.resource_for(call_id, "relay")
        relay = audio_relay.video_relay

        for fmt in (
            caller.dialog.send_format,
            caller.dialog.recv_format,
            audio_relay.left.inbound_rtp_format,
            audio_relay.right.inbound_rtp_format,
            audio_relay.left.outbound_rtp_format,
            audio_relay.right.outbound_rtp_format,
        ):
            assert (fmt.encoding, fmt.sample_rate, fmt.payload_type) == ("PCMU", 8000, 0)
        child = None
        if startup_failure:
            assert failed and all(not worker.ready for worker in failed)
            assert relay is None and caller.dialog.video_format is None
            workers = failed
        else:
            assert relay and caller.dialog.video_format is not None
            worker = relay._transcode.transcoders["left"]
            assert worker.ready
            child = worker.process
            assert child is not None
            workers = [worker]
        assert [(w.input_format.payload_type, w.output_format.payload_type) for w in workers] == [(123, 105)]

        async def duplex(phase):
            for idx, (origin, dest, port) in enumerate(
                (
                    (source_audio, phone.rtp_socket, audio_relay.left_port),
                    (phone.rtp_socket, source_audio, audio_relay.right_port),
                )
            ):
                payload = bytes([0x30 + phase * 8 + idx]) * 160
                for seq in range(3):
                    offset = phase * 3 + seq
                    packet = rtp.RtpPacket(0, offset + 10, offset * 160, 12345 + idx, payload)
                    await lab.hass.loop.sock_sendto(origin, rtp.build_packet(packet), ("127.0.0.1", port))
                async with asyncio.timeout(2):
                    while True:
                        raw = (
                            (await phone.audio.get())[0]
                            if not idx
                            else await lab.hass.loop.sock_recv(dest, 4096)
                        )
                        packet = rtp.parse_packet(raw)
                        if packet.payload == payload:
                            assert packet.payload_type == 0
                            break

        await duplex(0)
        if child is not None:
            seq = await _send_video(caller_video, remote_video, relay)
            await duplex(1)
        if scenario == "lost":
            assert child.returncode is None
            child.kill()
            await asyncio.wait_for(child.wait(), 2)
            assert child.returncode == -9
            assert not worker.ready
            before = relay.dropped
            packet = rtp.RtpPacket(123, seq + 1, 180000, 3303, b"\x09\xf0")
            await lab.hass.loop.sock_sendto(
                caller_video, rtp.build_packet(packet), ("127.0.0.1", relay.left_port)
            )
            async with asyncio.timeout(2):
                while relay.dropped == before:
                    await asyncio.sleep(0.01)
            await duplex(2)
            assert not worker.ready
        if scenario == "running":
            assert worker.ready and child.returncode is None
        assert caller.bye()
        session = lab.calls.get_session(call_id)
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.runtime.media.transcoders
        assert child is None or child.returncode is not None
    finally:
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(
                session.call_id, legacy_intent_from(TerminationIntent, "test_done")
            )
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        remote_video.close()
        caller_video.close()
        source_audio.close()


@pytest.mark.parametrize("phase", ["early_sdp", "answered", "renegotiation", "cancelled"])
async def test_optional_video_failure_preserves_existing_contract(monkeypatch, phase):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.media.media_connections import PreparedMediaConnection
    from custom_components.voip_stack.ha.runtime import entry

    manager = SimpleNamespace(local_sdp_for_call=lambda _: "v=0" if phase == "early_sdp" else "")
    monkeypatch.setattr(entry, "sip_endpoint_manager", lambda _: manager)
    media = SimpleNamespace(hass=None, owner_leg_id="source", initial_offer=phase != "renegotiation")
    source = SimpleNamespace(initial_response_sent=phase == "answered")
    error = asyncio.CancelledError if phase == "cancelled" else VideoTranscoderError
    video = SimpleNamespace(prepare=AsyncMock(side_effect=error), stop=AsyncMock())
    with pytest.raises(error):
        await PreparedMediaConnection._prepare_optional_video(video, media, source)
    video.stop.assert_not_awaited()  # The transaction still owns cleanup.
