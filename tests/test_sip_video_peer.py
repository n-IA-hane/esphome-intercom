"""Contracts for the deterministic SIP media qualification peer."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import signal
import socket
import subprocess
import sys
import types
import pytest


ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "sip_video_peer.py"
SOFTPHONE_MATRIX = ROOT / "tools" / "browser_phone_matrix.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("sip_video_peer", TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load SIP media qualification peer")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bye_retry_preserves_transaction_and_stops_after_response():
    peer = _load_tool()

    async def scenario():
        loop = asyncio.get_running_loop()
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender.setblocking(False)
        receiver.setblocking(False)
        receiver.bind(("127.0.0.1", 0))
        request = b"BYE sip:test@localhost SIP/2.0\r\nCSeq: 2 BYE\r\n\r\n"
        retry = None
        try:
            await loop.sock_sendto(sender, request, receiver.getsockname())
            first, _ = await loop.sock_recvfrom(receiver, 4096)
            # Simulate loss of the first response, not a failure to send BYE.
            retry = asyncio.create_task(peer._repeat_udp_bye(
                sender, request, receiver.getsockname(), t1=0.01, t2=0.02
            ))
            repeated, address = await asyncio.wait_for(
                loop.sock_recvfrom(receiver, 4096), 1
            )
            assert repeated == first == request
            response = b"SIP/2.0 200 OK\r\nCSeq: 2 BYE\r\n\r\n"
            await loop.sock_sendto(receiver, response, address)
            received, _ = await loop.sock_recvfrom(sender, 4096)
            assert received == response
            retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(loop.sock_recvfrom(receiver, 4096), 0.05)
        finally:
            if retry is not None:
                retry.cancel()
                await asyncio.gather(retry, return_exceptions=True)
            sender.close()
            receiver.close()

    asyncio.run(scenario())


def test_audio_offer_can_express_hold_and_resume_directions() -> None:
    peer = _load_tool()
    common = {
        "local_ip": "127.0.0.1",
        "audio_port": 40000,
        "video_port": 0,
        "codec": "audio",
        "direction": "sendrecv",
        "video_profile": "RTP/AVP",
    }

    held = peer._offer(**common, audio_direction="sendonly")
    resumed = peer._offer(**common, audio_direction="sendrecv")

    assert b"a=sendonly\r\n" in held
    assert b"a=sendrecv\r\n" not in held
    assert b"a=sendrecv\r\n" in resumed


def test_video_removal_offer_keeps_rejected_media_without_rtcp_port() -> None:
    peer = _load_tool()

    offer = peer._offer(
        local_ip="127.0.0.1",
        audio_port=40000,
        video_port=0,
        codec="vp8",
        direction="inactive",
        video_profile="RTP/AVP",
    )

    assert b"m=video 0 RTP/AVP 103\r\n" in offer
    assert b"a=inactive\r\n" in offer
    assert b"a=rtcp:1\r\n" not in offer


@pytest.mark.parametrize("rate", [16000, 24000, 32000, 48000])
def test_pcm_ten_ms_fixture_matches_its_wire_payload(rate):
    peer = _load_tool()
    name = f"l16-{rate // 1000}k-10"
    profile = peer.AUDIO_PROFILES[name]
    offer = peer._offer(local_ip="127.0.0.1", audio_port=40000, video_port=0,
                        codec="audio", direction="sendrecv", video_profile="RTP/AVP",
                        audio_codec=name)
    parsed = peer.sdp.parse_sdp(offer)
    assert parsed["rtpmap"][96] == ("L16", rate, 1)
    assert parsed["ptime"] == 10
    assert profile["frame_bytes"] == len(profile["silence"]) == rate // 100 * 2
    assert profile["frame_bytes"] <= 1200


def test_bidirectional_video_cannot_pass_with_only_audio_and_panel_packets():
    peer = _load_tool()
    result = {"audio_tx_packets": 2000, "audio_rx_packets": 2000,
              "video_tx_required": True, "video_rx_required": True,
              "video_tx_packets": 2000, "video_rx_packets": 0,
              "video_rx_capture_backend": "rfc2435", "video_rx_frames": 0}
    with pytest.raises(RuntimeError, match="video rx carried no RTP"):
        peer._validate_media_flow(result)
    result["video_rx_packets"] = 100
    with pytest.raises(RuntimeError, match="no complete frame"):
        peer._validate_media_flow(result)
    result["video_rx_frames"] = 10
    peer._validate_media_flow(result)


def test_camera_direction_answer_preserves_media_and_advances_origin() -> None:
    peer = _load_tool()
    local = dict(local_ip="127.0.0.1", audio_port=40000, video_port=40002,
                 codec="jpeg", video_profile="RTP/AVP", audio_codec="l16-16k")
    previous = peer._offer(**local, direction="sendrecv")
    for direction, expected in (("recvonly", "sendonly"), ("sendrecv", "sendrecv")):
        offered = peer._offer(**local, direction=direction)
        answer = peer._camera_direction_answer(offered, previous, version=2, **local)
        assert peer.sdp.parse_video_sdp(answer)["direction"] == expected
        assert peer.sdp.parse_sdp(answer) == peer.sdp.parse_sdp(previous)
        assert b"o=- 1 2 IN IP4" in answer
    changed_audio = peer._offer(**{**local, "audio_codec": "pcma"}, direction="recvonly")
    with pytest.raises(ValueError, match="audio stream"):
        peer._camera_direction_answer(changed_audio, previous, version=2, **local)
    changed_port = peer._offer(**{**local, "video_port": 40004}, direction="recvonly")
    with pytest.raises(ValueError, match="unchanged video format"):
        peer._camera_direction_answer(changed_port, previous, version=2, **local)


def test_dahua_profile_offer_uses_vendor_pcm_and_keeps_video() -> None:
    peer = _load_tool()

    offer = peer._offer(
        local_ip="127.0.0.1",
        audio_port=40000,
        video_port=40002,
        codec="h264",
        direction="sendrecv",
        video_profile="RTP/AVP",
        audio_codec="dahua-pcm",
    )

    assert b"m=audio 40000 RTP/AVP 97 101\r\n" in offer
    assert b"a=rtpmap:97 PCM/16000\r\n" in offer
    assert b"a=ptime:20\r\n" in offer
    assert b"PCMA/8000" not in offer
    assert b"L16/" not in offer
    assert b"m=video 40002 RTP/AVP 102\r\n" in offer
    assert b"a=rtpmap:102 H264/90000\r\n" in offer


def test_dahua_profile_request_identity_is_explicit() -> None:
    peer = _load_tool()

    headers = peer._request_headers(
        method="INVITE",
        local_ip="127.0.0.1",
        local_port=5062,
        local_user="100",
        local_display_name="Front Desk",
        remote_uri="sip:9901@127.0.0.1:5060",
        call_id="dahua-sim",
        local_tag="from-tag",
        cseq=1,
        branch="z9hG4bKdahua",
        user_agent="Dahua UAC/3.0",
    )

    assert ("User-Agent", "Dahua UAC/3.0") in headers
    assert (
        "From",
        '"Front Desk" <sip:100@127.0.0.1:5062>;tag=from-tag',
    ) in headers
    assert ("Supported", "from-change") in headers
    assert any(name == "Allow" and "UPDATE" in value for name, value in headers)


def test_remote_uri_percent_encodes_endpoint_names_with_spaces() -> None:
    peer = _load_tool()

    assert peer._remote_uri("Waveshare P4 Touch", "192.0.2.1", 5060) == (
        "sip:Waveshare%20P4%20Touch@192.0.2.1:5060;transport=udp"
    )


def test_p4_l16_profile_matches_firmware_packet_cadence() -> None:
    peer = _load_tool()

    offer = peer._offer(
        local_ip="127.0.0.1",
        audio_port=40000,
        video_port=40002,
        codec="h264",
        direction="sendrecv",
        video_profile="RTP/AVP",
        audio_codec="l16-16k",
    )

    assert b"a=rtpmap:96 L16/16000/1\r\n" in offer
    assert b"a=ptime:16\r\n" in offer
    assert peer.AUDIO_PROFILES["l16-16k"]["frame_samples"] == 256
    assert peer.AUDIO_PROFILES["l16-16k"]["frame_bytes"] == 512
    assert peer.AUDIO_PROFILES["l16-16k"]["ffmpeg_codec"] == "pcm_s16be"
    assert peer.AUDIO_PROFILES["l16-16k"]["ffmpeg_format"] == "s16be"


def test_h264_peer_repeats_parameter_sets_at_random_access_points() -> None:
    peer = _load_tool()

    encoder_args = peer.VIDEO_PROFILES["h264"]["args"]

    assert "-x264-params" in encoder_args
    assert any("repeat-headers=1" in value for value in encoder_args)


def test_audio_hold_mode_rejects_video_qualification() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            str(TOOL),
            "--codec",
            "vp8",
            "--audio-hold-after",
            "1",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=3,
    )

    assert completed.returncode == 2
    assert "audio hold qualification requires --codec audio" in completed.stderr


def test_opus_audio_file_fails_closed_instead_of_sending_silence() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            str(TOOL),
            "--codec",
            "audio",
            "--audio-codec",
            "opus",
            "--audio-file",
            "tone.wav",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 2
    assert "Opus silence profile" in completed.stderr


def test_softphone_matrix_uses_the_public_device_selector() -> None:
    source = SOFTPHONE_MATRIX.read_text()

    assert '"device_id": phone_device_id' in source
    assert '"endpoint_id": "default"' not in source


def test_media_peer_requires_bye_acknowledgement() -> None:
    source = TOOL.read_text()

    assert '"bye_response_status": None' in source
    assert 'raise TimeoutError("SIP BYE was not acknowledged")' in source


def test_media_peer_acks_non_successful_invite_finals() -> None:
    source = TOOL.read_text()
    failure = source[
        source.index("if message.status_code >= 300:") :
        source.index('raise RuntimeError(', source.index("if message.status_code >= 300:"))
    ]

    assert 'sip.build_request(' in failure
    assert '"ACK"' in failure
    assert "branch=invite_branch" in failure
    assert 'result["failure_ack_sent"] = True' in failure


def test_media_peer_cleans_up_after_rejected_initial_invite(
    tmp_path: Path,
) -> None:
    peer = _load_tool()

    async def run_rejection() -> tuple[str, dict]:
        loop = asyncio.get_running_loop()
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.setblocking(False)
        server.bind(("127.0.0.1", 0))
        output = tmp_path / "rejected.json"
        args = types.SimpleNamespace(
            host="127.0.0.1",
            port=server.getsockname()[1],
            target="rejected",
            user="caller",
            display_name="Rejected caller",
            expect_connected_name="",
            user_agent="VoIP-Stack-Test",
            local_ip="127.0.0.1",
            audio_codec="pcma",
            codec="audio",
            direction="sendrecv",
            video_profile="RTP/AVP",
            answer_timeout=1.0,
            allow_audio_only=False,
            add_video_after=-1,
            activate_video_after=-1,
            expect_reinvite_status=0,
            remove_video_after=-1,
            readd_video_after=-1,
            audio_hold_after=-1,
            audio_hold_seconds=2,
            duration=1.0,
            audio_file="",
            video_file="",
            video_rx_file="",
            out=str(output),
        )

        async def reject() -> str:
            raw, address = await loop.sock_recvfrom(server, 65535)
            request = peer.sip.parse_message(raw)
            await loop.sock_sendto(
                server,
                peer.sip.build_response(
                    403,
                    "Forbidden",
                    peer._response_headers(request),
                ),
                address,
            )
            ack, _address = await loop.sock_recvfrom(server, 65535)
            return peer.sip.parse_message(ack).method or ""

        try:
            server_task = asyncio.create_task(reject())
            try:
                await peer.async_main(args)
            except RuntimeError as err:
                assert "403 Forbidden" in str(err)
            else:
                raise AssertionError("rejected INVITE unexpectedly succeeded")
            return await server_task, json.loads(output.read_text())
        finally:
            server.close()

    ack_method, result = asyncio.run(run_rejection())

    assert ack_method == "ACK"
    assert result["failure_ack_sent"] is True
    assert result["error"].startswith("RuntimeError: SIP call failed")


def test_media_peer_completes_cancel_transaction_and_acks_invite_final() -> None:
    peer = _load_tool()

    async def run_transaction() -> tuple[dict, str]:
        loop = asyncio.get_running_loop()
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for sock in (client, server):
            sock.setblocking(False)
            sock.bind(("127.0.0.1", 0))
        call_id = "cancel-transaction@127.0.0.1"
        result: dict = {}

        async def answer_cancel() -> str:
            raw, address = await loop.sock_recvfrom(server, 65535)
            request = peer.sip.parse_message(raw)
            assert request.method == "CANCEL"
            headers = peer._response_headers(request)
            await loop.sock_sendto(
                server,
                peer.sip.build_response(200, "OK", headers),
                address,
            )
            invite_headers = [
                (name, "1 INVITE" if name == "CSeq" else value)
                for name, value in headers
            ]
            await loop.sock_sendto(
                server,
                peer.sip.build_response(
                    487,
                    "Request Terminated",
                    invite_headers,
                ),
                address,
            )
            ack, _address = await loop.sock_recvfrom(server, 65535)
            return peer.sip.parse_message(ack).method or ""

        try:
            server_task = asyncio.create_task(answer_cancel())
            await peer._cancel_pending_invite(
                client,
                server.getsockname(),
                local_ip="127.0.0.1",
                local_port=client.getsockname()[1],
                local_user="caller",
                local_display_name="Caller Name",
                remote_uri=f"sip:2600@127.0.0.1:{server.getsockname()[1]}",
                call_id=call_id,
                local_tag="from-tag",
                invite_branch="z9hG4bKcancel",
                user_agent="VoIP-Stack-Test",
                result=result,
            )
            return result, await server_task
        finally:
            client.close()
            server.close()

    result, ack_method = asyncio.run(run_transaction())

    assert result["cancel_response_status"] == 200
    assert result["cancel_invite_status"] == 487
    assert result["cancel_ack_sent"] is True
    assert result["cancel_transaction_complete"] is True
    assert ack_method == "ACK"


def test_jpeg_capture_records_complete_rfc2435_frames_without_ffmpeg(
    tmp_path: Path,
) -> None:
    peer = _load_tool()
    quantizers = bytes(range(1, 129))
    frame = (
        peer.video_rtp._jpeg_interchange_header(
            jpeg_type=1,
            width_blocks=40,
            height_blocks=30,
            quantizers=quantizers,
            dri=0,
        )
        + (b"\x11\x22\x33\x44" * 400)
        + b"\xff\xd9"
    )
    packets = peer.video_rtp.packetize_jpeg(
        frame,
        payload_type=26,
        sequence=65534,
        timestamp=9000,
        ssrc=7,
        max_payload=220,
    )
    output = tmp_path / "capture.mjpeg"
    counters = {
        "video_rx_frames": 0,
        "video_rx_frame_bytes": 0,
        "video_rx_marker_packets": 0,
        "video_rx_dropped_access_units": 0,
        "video_rx_capture_invalid_payloads": 0,
    }

    recorder = peer._JpegRtpRecorder(str(output))
    for packet in packets:
        recorder.push(packet, counters)
    recorder.close(counters)

    assert output.read_bytes() == frame
    assert counters["video_rx_frames"] == 1
    assert counters["video_rx_frame_bytes"] == len(frame)
    assert counters["video_rx_marker_packets"] == 1
    assert counters["video_rx_dropped_access_units"] == 0
    assert counters["video_rx_capture_invalid_payloads"] == 0


def test_jpeg_capture_rejects_wrong_payload_type(tmp_path: Path) -> None:
    peer = _load_tool()
    output = tmp_path / "capture.mjpeg"
    counters = {
        "video_rx_frames": 0,
        "video_rx_frame_bytes": 0,
        "video_rx_marker_packets": 0,
        "video_rx_dropped_access_units": 0,
        "video_rx_capture_invalid_payloads": 0,
    }
    recorder = peer._JpegRtpRecorder(str(output))

    recorder.push(
        peer.rtp.RtpPacket(103, 1, 9000, 7, b"not-jpeg", marker=True),
        counters,
    )
    recorder.close(counters)

    assert output.read_bytes() == b""
    assert counters["video_rx_frames"] == 0
    assert counters["video_rx_marker_packets"] == 0
    assert counters["video_rx_capture_invalid_payloads"] == 1


def test_jpeg_capture_path_does_not_start_ffmpeg_receiver() -> None:
    source = TOOL.read_text()

    assert 'if args.codec == "jpeg":' in source
    assert 'result["video_rx_capture_backend"] = "rfc2435"' in source


def test_video_recorder_gets_interrupt_to_finalize_container() -> None:
    peer = _load_tool()

    class Process:
        returncode = None

        def __init__(self) -> None:
            self.signals: list[int] = []

        def send_signal(self, value: int) -> None:
            self.signals.append(value)

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            raise AssertionError("graceful recorder shutdown timed out")

    process = Process()
    asyncio.run(peer._stop_process(process, finalize_output=True))

    assert process.signals == [signal.SIGINT]


@pytest.mark.parametrize("direction", ["sendonly", "inactive", "sendrecv"])
def test_audio_reoffer_preserves_active_jpeg_media_contract(direction):
    peer = _load_tool()
    local = dict(local_ip="192.0.2.1", audio_port=40000, video_port=40002,
                 codec="jpeg", direction="sendrecv", video_profile="RTP/AVP", audio_codec="pcma")
    initial = peer._offer(**local)
    changed = peer._audio_direction_offer(**local, audio_direction=direction, version=2)
    assert peer.sdp.parse_video_sdp(changed) == peer.sdp.parse_video_sdp(initial)
    audio = peer.sdp.parse_sdp(changed)
    assert audio["direction"] == direction and audio["media_port"] == 40000
    assert peer.sdp.offered_pcm_formats(changed) == peer.sdp.offered_pcm_formats(initial)
    assert b"o=- 1 2 IN IP4 192.0.2.1" in changed
    wire = peer.sip.build_request("INVITE", "sip:peer@192.0.2.2", [("Content-Type", "application/sdp")], changed)
    assert peer.sip.parse_message(wire).body == changed


@pytest.mark.parametrize("enabled", [True, False])
def test_peer_audio_publication_obeys_committed_inactive_direction(monkeypatch, enabled):
    peer = _load_tool()
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(bytes(640))
        reader.feed_eof()
        sent = []
        async def publish(sock, packet, address):
            sent.append(packet)
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_sendto", publish)
        counters = {"audio_tx_packets": 0, "audio_send_enabled": enabled}
        await peer._send_audio_process(types.SimpleNamespace(stdout=reader), object(),
            ("192.0.2.1", 40000), asyncio.Event(), counters,
            payload_type=96, frame_samples=160, frame_bytes=320, frame_ms=10)
        assert len(sent) == counters["audio_tx_packets"] == (2 if enabled else 0)
    asyncio.run(scenario())


def test_video_relay_ignores_stun_binding_indication_before_rtp(monkeypatch):
    peer = _load_tool()

    async def scenario():
        loop = asyncio.get_running_loop()
        stopped = asyncio.Event()
        remote = ("192.0.2.1", 40000)
        capture = ("127.0.0.1", 42000)
        indication = bytes.fromhex("00110000 2112a442 000102030405060708090a0b")
        media = peer.rtp.build_packet(peer.rtp.RtpPacket(26, 42, 9000, 1, b"frame", marker=True))
        packets = iter([indication, media])
        sent = []

        async def receive(sock, size):
            raw = next(packets)
            if raw == media:
                stopped.set()
            return raw, remote

        async def send(sock, raw, address):
            sent.append((raw, address))

        monkeypatch.setattr(loop, "sock_recvfrom", receive)
        monkeypatch.setattr(loop, "sock_sendto", send)
        counters = {"video_rx_packets": 0, "video_rx_bytes": 0, "video_rx_marker_packets": 0}
        await peer._relay_video(
            object(), remote, stopped, counters, send_enabled=True, capture_destination=capture
        )
        assert sent == [(media, capture)]
        assert counters == {
            "video_rx_packets": 1,
            "video_rx_bytes": len(media),
            "video_rx_marker_packets": 1,
            "video_rx_last_sequence": 42,
        }

    asyncio.run(scenario())


def test_video_rtcp_ignores_stun_but_counts_truncated_reports(monkeypatch):
    peer = _load_tool()

    async def scenario():
        stopped = asyncio.Event()
        indication = bytes.fromhex("00110000 2112a442 000102030405060708090a0b")
        report = bytes.fromhex("80c90001 01020304")
        packets = iter([indication, report[:4], report])

        async def receive(sock, size):
            raw = next(packets)
            if raw == report:
                stopped.set()
            return raw, ("192.0.2.1", 40001)

        monkeypatch.setattr(asyncio.get_running_loop(), "sock_recvfrom", receive)
        counters = {
            "video_rtcp_rx_packets": 0,
            "video_rtcp_invalid_packets": 0,
            "video_rtcp_packet_types": [],
        }
        await peer._receive_rtcp(object(), stopped, counters)
        assert counters["video_rtcp_rx_packets"] == 2
        assert counters["video_rtcp_invalid_packets"] == 1
        assert counters["video_rtcp_packet_types"] == [[[201, 0]]]

    asyncio.run(scenario())
