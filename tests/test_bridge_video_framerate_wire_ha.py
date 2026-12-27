"""A bridged re-offer retains the current receiver's frame-rate budget."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import replace
import inspect
import json
import os
from pathlib import Path
import secrets
import socket
import struct
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.ha.sip import invite_router
from custom_components.voip_stack.ha.directory import peer_snapshot
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.core import rtp, sdp, video_rtp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from tests.test_udp_outbound_flow_ha import sip_listener_port
from tests.test_automation_originate_ha import lab as lab
from tests.test_trunk_calls_ha import sip_test_account


pytestmark = pytest.mark.ha


async def _jpeg_frame(size, *, quality=None):
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        f"color=c=red:size={size[0]}x{size[1]}:rate=10", "-frames:v", "1", "-an",
        "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-threads", "1", "-huffman", "default",
        "-force_duplicated_matrix", "1", *(["-q:v", str(quality)] if quality is not None else []),
        "-f", "image2pipe", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        frame, error = await asyncio.wait_for(process.communicate(), 5)
        assert process.returncode == 0, error.decode()
        assert video_rtp.jpeg_dimensions(frame) == size
        return frame
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.parametrize("caller_fps", [2, 15])
@pytest.mark.parametrize("receiver_hint,transcoding,peer_attributes,source_calls,expected_resize", [
    pytest.param("26 recv [x=[8:8:320],y=[8:8:240]]", True, True, False, True, id="receiver-originates"),
    pytest.param("26 recv [x=800,y=800]", True, True, False, False, id="matching-size"),
    pytest.param("26 recv [x=[8:8:320],y=[8:8:240]]", False, True, False, False, id="transcoder-disabled"),
    pytest.param("26 recv *", True, True, False, False, id="wildcard-receiver"),
    pytest.param(None, True, True, False, False, id="unknown-receiver"),
    pytest.param("26 recv [x=[8:8:320],y=[8:8:240]]", True, False, False, False, id="legacy-source"),
    pytest.param("26 recv [x=[8:8:320],y=[8:8:240]]", True, True, True, True, id="source-originates"),
])
async def test_receive_only_bridge_negotiates_camera_geometry_before_resizing(
    lab, monkeypatch, receiver_hint, transcoding, peer_attributes, source_calls, expected_resize, caller_fps,
    *, frame_size=(800, 800), source_claim=(800, 800), runtime_resize=None, expected_output=None,
    wire_phases=None, reuse_quantization=False, evidence_path=None,
):
    """A receiver-originated real SIP call must resize the opposite RTP path."""
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    # Match the laboratory fixtures: both transports need the same free port,
    # outside the peer media and OS ephemeral ranges.
    for _ in range(128):
        listener_port = 10000 + secrets.randbelow(2000)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, socket.socket() as tcp:
                udp.bind(("127.0.0.1", listener_port))
                tcp.bind(("127.0.0.1", listener_port))
        except OSError:
            continue
        break
    else:
        raise RuntimeError("No free UDP/TCP SIP laboratory port")
    lab.runtime.transport_config.update({
        "sip_port": listener_port, CONF_SIP_VIDEO: True, CONF_VIDEO_TRANSCODING: transcoding,
    })
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    lab.runtime.endpoints.update("bedroom0", availability="available")
    from .test_automation_originate_ha import PHONE_CAPABILITIES, refresh_shared_phone
    camera_capabilities = PHONE_CAPABILITIES.replace(b"a=ptime:20", b"a=ptime:10") + (
        b"m=video 0 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n"
        b"a=framerate:10\r\na=sendrecv\r\n"
    )
    await refresh_shared_phone(lab, 0, capabilities=camera_capabilities)
    camera = lab.phones[0]
    remote_video = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    remote_video.bind(("127.0.0.1", 0))
    remote_video.setblocking(False)
    caller_video = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    caller_video.bind(("127.0.0.2", 0))
    caller_video.setblocking(False)

    def answer():
        request = camera.last_request
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000)
        offered = sdp.offered_video_formats(request.body)[0]
        # Independent fixed-source peer: invalid/absent imageattr is omitted
        # from its answer, as RFC 6236 requires for an unoffered mechanism.
        attrs = offered.image_attributes
        accepted = peer_attributes and attrs is not None
        if source_calls:
            imageattr = f"a=imageattr:{receiver_hint}\r\n" if accepted else ""
        else:
            accepted = accepted and attrs.recv is not None and attrs.recv.wildcard
            imageattr = (f"a=imageattr:26 send [x={source_claim[0]},y={source_claim[1]},sar=1.0] "
                         "recv [x=[8:8:800],y=[8:8:800],sar=1.0]\r\n") if accepted else ""
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Fixed JPEG source\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {camera.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
            f"a=rtpmap:{audio.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n"
            f"m=video {remote_video.getsockname()[1]} RTP/AVP 26\r\n"
            "a=rtpmap:26 JPEG/90000\r\na=framerate:10\r\n"
            f"{imageattr}a={'recvonly' if source_calls else 'sendonly'}\r\n").encode()
        camera.respond(request, camera.remote, 200, body)
        camera.answered.set()

    monkeypatch.setattr(camera, "answer", answer)
    caller_hint = ("26 send [x=800,y=800] recv [x=[8:8:800],y=[8:8:800]]"
        if source_calls else receiver_hint)
    receiver = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", max_framerate=caller_fps,
        image_attributes=sdp.parse_imageattr(caller_hint)[1] if caller_hint else None)
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Bounded JPEG receiver",
        username=account.username, password=account.password,
        local_sip_port=0, local_rtp_port=35000, supported_formats=[AudioFormat(16000, frame_ms=10)],
        local_video_rtp_port=caller_video.getsockname()[1], video_formats=(receiver,),
        video_direction="sendrecv" if source_calls else "recvonly")
    sender = video_receiver = None
    try:
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=listener_port, timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        call_id = caller.dialog_ids.call_id
        audio_relay = lab.calls.resource_for(call_id, "relay")
        relay = audio_relay.video_relay
        expected_source = os.environ.get("VOIP_EXPECT_PRODUCTION_ROOT")
        if expected_source:
            assert Path(endpoint_runtime.__file__).resolve().parent == Path(expected_source).resolve()
            assert Path(inspect.getfile(type(relay))).resolve().parent == Path(expected_source).resolve()
        hints = {
            side: {
                "send_image_attributes": repr(peer.send_format.image_attributes)
                    if peer.send_format.image_attributes is not None else None,
                "recv_image_attributes": repr(peer.recv_format.image_attributes)
                    if peer.recv_format.image_attributes is not None else None,
            }
            for side, peer in (("left", relay.left), ("right", relay.right))
        }
        evidence = {
            "call_id": call_id, "receiver_hint": receiver_hint,
            "source_declares_imageattr": peer_attributes,
            "transcoding_opt_in": transcoding,
            "transcoder_hass_configured": relay._codecs is not None,
            "leg_contracts": hints,
            "loaded_relay_owner": inspect.getfile(type(relay)),
        }
        if evidence_path is not None:
            evidence_path.write_text(json.dumps(evidence, indent=2) + "\n")
        if receiver_hint == "26 recv [x=[8:8:320],y=[8:8:240]]":
            receiving_peer = relay.right if source_calls else relay.left
            receiving = receiving_peer.send_format.image_attributes
            assert receiving is not None and receiving.recv is not None, evidence
            assert not receiving.recv.wildcard, evidence
            assert all(item.x.maximum <= 320 and item.y.maximum <= 240
                       for item in receiving.recv.sets), evidence
        original_audio = (caller.dialog.send_format, caller.dialog.recv_format)
        # The actual bridge must negotiate the camera's send envelope before
        # comparing it with the caller's separately retained receive bounds.
        assert b"a=imageattr:26\r\n" not in camera.invites[0].body
        if not source_calls:
            if transcoding and receiver_hint is not None:
                assert b"a=imageattr:26 send * recv *\r\n" in camera.invites[0].body
            else:
                assert b"a=imageattr:" not in camera.invites[0].body
        assert relay.transcodes_from("left") == (expected_resize and source_calls)
        assert relay.transcodes_from("right") == (expected_resize and not source_calls)
        assert relay.left.send_format.max_framerate == relay.right.recv_format.max_framerate == caller_fps
        assert relay.right.send_format.max_framerate == 10
        if source_calls and not expected_resize:
            assert relay.left.recv_format.max_framerate == 10
        jpeg = await _jpeg_frame(frame_size)
        bounded_receiver = receiver_hint == "26 recv [x=[8:8:320],y=[8:8:240]]"
        if runtime_resize is None:
            runtime_resize = (transcoding and bounded_receiver
                              and (frame_size[0] > 320 or frame_size[1] > 240))
        actual_resize = expected_resize or runtime_resize
        drop_oversize = (not transcoding and bounded_receiver
                         and (frame_size[0] > 320 or frame_size[1] > 240))
        if wire_phases is not None:
            input_socket = remote_video
            output_socket = caller_video
            relay_port = relay.right_port
            initial_dialog = caller.dialog_ids.call_id
            initial_ports = (relay.left_port, relay.right_port)
            source_side = "right"
            sequence, picture = 0, 0
            reference_tables = None
            expected_payloads = {}
            completed = asyncio.Queue()
            bootstrap_reinjections = 0
            receiver_sources = []

            async def receive_continuously():
                decoder = video_rtp.JpegDepacketizer()
                source_ssrc = None
                by_timestamp = {}
                try:
                    while True:
                        raw = await lab.hass.loop.sock_recv(output_socket, 65535)
                        if len(raw) == 20 and raw[:8] == b"\x00\x11\x00\x00\x21\x12\xa4\x42":
                            continue
                        packet = rtp.parse_packet(raw)
                        if packet.ssrc != source_ssrc:
                            # Real ESP reset_session discards quantizers when a
                            # converted SSRC replaces rawA, then rawA returns.
                            source_ssrc = packet.ssrc
                            receiver_sources.append(source_ssrc)
                            decoder = video_rtp.JpegDepacketizer()
                            by_timestamp.clear()
                        by_timestamp.setdefault(packet.timestamp, []).append(packet.payload)
                        frame = decoder.push(packet)
                        if frame is not None:
                            width, height = video_rtp.jpeg_dimensions(frame.data)
                            assert width <= 320 and height <= 240
                            await completed.put((frame, packet, by_timestamp.pop(packet.timestamp)))
                except Exception as error:
                    await completed.put(error)
                    raise

            video_receiver = asyncio.create_task(receive_continuously())
            for phase, (size, output_size, converted) in enumerate(wire_phases):
                image = await _jpeg_frame(size, quality=5 if reuse_quantization else None)
                phase_first_timestamp = picture * 9000
                # The receiver already consumed every packet and updated its
                # source-aware cache; only old completed pictures are discarded.
                while not completed.empty():
                    old = completed.get_nowait()
                    if isinstance(old, Exception):
                        raise old

                async def feed_phase():
                    nonlocal sequence, picture, reference_tables
                    for _ in range(50):
                        packets = video_rtp.packetize_jpeg(image, payload_type=26, sequence=sequence,
                            timestamp=picture * 9000, ssrc=0x11223344)
                        if reuse_quantization:
                            rewritten = []
                            for packet in packets:
                                payload = bytearray(packet.payload)
                                assert payload[5] == 255 and payload[4] in (0, 1)
                                payload[5] = 128
                                if int.from_bytes(payload[1:4], "big") == 0:
                                    length = int.from_bytes(payload[10:12], "big")
                                    tables = bytes(payload[12:12 + length])
                                    if reference_tables is None:
                                        reference_tables = tables
                                    assert tables == reference_tables
                                    if picture != 0:
                                        payload[10:12] = b"\x00\x00"
                                        del payload[12:12 + length]
                                rewritten.append(replace(packet, payload=bytes(payload)))
                            packets = rewritten
                        expected_payloads[picture * 9000] = [packet.payload for packet in packets]
                        picture += 1
                        sequence = (sequence + len(packets)) & 0xffff
                        for packet in packets:
                            await lab.hass.loop.sock_sendto(input_socket, rtp.build_packet(packet),
                                ("127.0.0.1", relay_port))
                        await asyncio.sleep(0.1)

                sender = asyncio.create_task(feed_phase())
                async with asyncio.timeout(8):
                    while not (relay.processing_known_from(source_side)
                               and relay.transcodes_from(source_side) is converted):
                        await asyncio.sleep(0.01)
                frames = []
                async with asyncio.timeout(8):
                    while len(frames) < 3:
                        item = await completed.get()
                        if isinstance(item, Exception):
                            raise item
                        frame, packet, payloads = item
                        if video_rtp.jpeg_dimensions(frame.data) != output_size:
                            continue  # An already delivered preceding-mode picture.
                        if not converted:
                            assert packet.ssrc == 0x11223344
                            if packet.timestamp < phase_first_timestamp:
                                continue
                            wanted = expected_payloads[packet.timestamp]
                            if payloads != wanted:
                                # Exactly one standard DQT bootstrap may repair
                                # rawA/Length0 after the converted source reset.
                                assert reuse_quantization and phase == 2
                                assert len(payloads) == len(wanted)
                                changed = 0
                                for actual, original in zip(payloads, wanted):
                                    if actual == original:
                                        continue
                                    changed += 1
                                    assert int.from_bytes(original[1:4], "big") == 0
                                    assert original[5] == actual[5] == 128
                                    assert original[10:12] == b"\x00\x00"
                                    length = int.from_bytes(actual[10:12], "big")
                                    assert length == len(reference_tables)
                                    assert actual[:10] == original[:10]
                                    assert actual[12:12 + length] == reference_tables
                                    assert actual[12 + length:] == original[12:]
                                assert changed == 1
                                bootstrap_reinjections += 1
                                assert bootstrap_reinjections == 1
                        frames.append(frame)
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                sender = None
                assert caller.dialog_ids.call_id == initial_dialog
                assert (relay.left_port, relay.right_port) == initial_ports
                assert lab.calls.resource_for(call_id, "relay") is audio_relay
                assert (caller.dialog.send_format, caller.dialog.recv_format) == original_audio
            assert receiver_sources[0] == receiver_sources[-1] == 0x11223344
            assert any(value != 0x11223344 for value in receiver_sources)
            if reuse_quantization:
                assert bootstrap_reinjections == 1
            video_receiver.cancel()
            await asyncio.gather(video_receiver, return_exceptions=True)
            video_receiver = None
            assert not relay.transcoding and not lab.runtime.media.transcoders
        elif drop_oversize:
            input_socket = caller_video if source_calls else remote_video
            output_socket = remote_video if source_calls else caller_video
            relay_port = relay.left_port if source_calls else relay.right_port
            before = relay.dropped
            for packet in video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=13,
                    timestamp=90000, ssrc=0x11223344):
                await lab.hass.loop.sock_sendto(input_socket, rtp.build_packet(packet), ("127.0.0.1", relay_port))
            async with asyncio.timeout(2):
                while relay.dropped == before:
                    await asyncio.sleep(0.01)
            # STUN is not video. Every actual RTP/JPEG output would violate bounds.
            while True:
                try:
                    raw = output_socket.recvfrom(65535)[0]
                except BlockingIOError:
                    break
                assert len(raw) == 20 and raw[:8] == b"\x00\x11\x00\x00\x21\x12\xa4\x42"
            assert not relay.transcoding and not lab.runtime.media.transcoders
            assert caller.dialog_ids.call_id == call_id
            assert (caller.dialog.send_format, caller.dialog.recv_format) == original_audio
        elif actual_resize:
            destination = relay.right if source_calls else relay.left
            plan = sdp.jpeg_image_plan(destination.send_format, *frame_size)
            wanted = expected_output or (plan.width, plan.height)
            if bounded_receiver:
                assert wanted[0] <= 320 and wanted[1] <= 240
            input_socket = caller_video if source_calls else remote_video
            output_socket = remote_video if source_calls else caller_video
            relay_port = relay.left_port if source_calls else relay.right_port

            async def send_frames():
                sequence = 0
                for frame in range(40):
                    packets = video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=sequence,
                        timestamp=frame * 9000, ssrc=0x11223344)
                    for packet in packets:
                        await lab.hass.loop.sock_sendto(input_socket, rtp.build_packet(packet),
                            ("127.0.0.1", relay_port))
                    sequence += len(packets)
                    await asyncio.sleep(0.1)

            sender = asyncio.create_task(send_frames())
            decoder = video_rtp.JpegDepacketizer()
            frames = []
            async with asyncio.timeout(8):
                while len(frames) < 3:
                    raw = await lab.hass.loop.sock_recv(output_socket, 65535)
                    # The real relay sends this RFC 5389 binding indication
                    # on the same media socket before RTP (RFC 7983 demux).
                    if len(raw) == 20 and raw[:8] == b"\x00\x11\x00\x00\x21\x12\xa4\x42":
                        continue
                    frame = decoder.push(rtp.parse_packet(raw))
                    if frame is not None:
                        frames.append(frame)
            actual_sizes = [video_rtp.jpeg_dimensions(frame.data) for frame in frames]
            evidence["actual_output_sizes"] = actual_sizes
            evidence["expected_output_size"] = wanted
            evidence["source_JPEG_size"] = frame_size
            evidence["transcoded_input_packets"] = relay.transcoded_input_packets
            evidence["transcoded_output_packets"] = relay.transcoded_output_packets
            if evidence_path is not None:
                evidence_path.write_text(json.dumps(evidence, indent=2) + "\n")
                for index, frame in enumerate(frames):
                    evidence_path.with_name(f"jpeg-output-{index}.jpg").write_bytes(frame.data)
            assert all(size == wanted for size in actual_sizes), evidence
            assert relay.transcoded_output_packets > 0
            assert lab.calls.resource_for(call_id, "relay") is audio_relay
            assert (caller.dialog.send_format, caller.dialog.recv_format) == original_audio
        else:
            assert not relay.transcoding and not lab.runtime.media.transcoders
            input_socket = caller_video if source_calls else remote_video
            output_socket = remote_video if source_calls else caller_video
            relay_port = relay.left_port if source_calls else relay.right_port
            sent = video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=13,
                timestamp=90000, ssrc=0x11223344)
            for packet in sent:
                await lab.hass.loop.sock_sendto(input_socket, rtp.build_packet(packet), ("127.0.0.1", relay_port))
            received = []
            decoder = video_rtp.JpegDepacketizer()
            frame = None
            async with asyncio.timeout(2):
                while len(received) < len(sent):
                    raw = await lab.hass.loop.sock_recv(output_socket, 65535)
                    if len(raw) == 20 and raw[:8] == b"\x00\x11\x00\x00\x21\x12\xa4\x42":
                        continue
                    packet = rtp.parse_packet(raw)
                    received.append(packet.payload)
                    decoded = decoder.push(packet)
                    if decoded is not None:
                        frame = decoded
            assert received == [packet.payload for packet in sent]
            assert frame is not None and video_rtp.jpeg_dimensions(frame.data) == frame_size
            assert relay.transcoded_output_packets == 0
        assert caller.bye()
        session = lab.calls.get_session(call_id)
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.runtime.media.transcoders
    finally:
        if sender is not None:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        if video_receiver is not None:
            video_receiver.cancel()
            await asyncio.gather(video_receiver, return_exceptions=True)
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        remote_video.close()
        caller_video.close()



@pytest.mark.parametrize("claim,size,output,receiver,runtime_resize", [
    pytest.param(None, (400, 704), (136, 240), "26 recv [x=[8:8:320],y=[8:8:240]]", True,
                 id="unknown-source-portrait"),
    pytest.param((320, 240), (400, 704), (136, 240), "26 recv [x=[8:8:320],y=[8:8:240]]", True,
                 id="inaccurate-source-portrait"),
    pytest.param(None, (320, 240), (320, 240), "26 recv [x=[8:8:320],y=[8:8:240]]", False,
                 id="compatible-unknown-source"),
    pytest.param(None, (400, 704), (400, 704), None, False, id="unconstrained-receiver"),
])
async def test_actual_jpeg_header_obeys_receiver_when_source_sdp_is_not_authoritative(
    lab, monkeypatch, tmp_path, claim, size, output, receiver, runtime_resize,
):
    # CC: negotiated receiver bounds constrain actual media, not just source SDP.
    # Wire400x704 is distinct from the original JPEG400x700 probe. Independent
    # scale=-2:240 plus8-pixelpadding and Pillow both prove136x240 for this wire.
    # Receiver bounds are also asserted independently of the production planner.
    await test_receive_only_bridge_negotiates_camera_geometry_before_resizing(
        lab, monkeypatch, receiver, True, claim is not None, False, False, 10,
        frame_size=size, source_claim=claim, runtime_resize=runtime_resize,
        expected_output=output,
        evidence_path=tmp_path / "jpeg-leg-contracts.json",
    )


@pytest.mark.parametrize("reuse_quantization", [False, True], ids=["Q255", "cached-Q128"])
async def test_unknown_jpeg_size_changes_keep_one_dialog_and_restore_passthrough(
    lab, monkeypatch, tmp_path, reuse_quantization,
):
    await test_receive_only_bridge_negotiates_camera_geometry_before_resizing(
        lab, monkeypatch, "26 recv [x=[8:8:320],y=[8:8:240]]", True, False, False, False, 10,
        frame_size=(320, 240), source_claim=None,
        wire_phases=[((320, 240), (320, 240), False), ((800, 800), (240, 240), True),
                     ((320, 240), (320, 240), False)],
        reuse_quantization=reuse_quantization,
        evidence_path=tmp_path / "jpeg-leg-contracts.json",
    )


@pytest.mark.parametrize("transport", [socket.SOCK_STREAM, socket.SOCK_DGRAM], ids=["tcp", "udp"])
def test_sip_listener_avoids_a_port_used_on_just_one_transport(socket_enabled, monkeypatch, transport):
    # Start both searches at the same candidate. A free UDP port alone is
    # insufficient because the actual SIP listener also binds TCP.
    monkeypatch.setattr(secrets, "randbelow", lambda limit: 0)
    occupied = sip_listener_port()
    with socket.socket(socket.AF_INET, transport) as busy:
        busy.bind(("127.0.0.1", occupied))
        selected = sip_listener_port()
        assert selected != occupied
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, socket.socket() as tcp:
            udp.bind(("0.0.0.0", selected))
            tcp.bind(("0.0.0.0", selected))


async def _start_video_bridge(lab, monkeypatch):
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    listener_port = sip_listener_port()
    lab.runtime.transport_config.update(sip_port=listener_port)
    lab.runtime.transport_config[CONF_SIP_VIDEO] = True
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    lab.runtime.endpoints.update("bedroom0", availability="available")
    return listener_port


@pytest.mark.parametrize("caller_fps", [10, 2])
@pytest.mark.parametrize("direction,receiver_limit,expected_invites", [
    pytest.param("sendrecv", 2, 2, id="direction-only-unchanged-receiver"),
    pytest.param("sendonly", 2, 1, id="unchanged-direction"),
    pytest.param("sendrecv", 5, 2, id="fresh-receiver-budget"),
    pytest.param("sendrecv", None, 2, id="removed-receiver-budget"),
])
async def test_bridge_reoffer_answers_current_receiver_budget(lab, monkeypatch, direction, receiver_limit, expected_invites, caller_fps):
    listener_port = await _start_video_bridge(lab, monkeypatch)
    from .test_automation_originate_ha import PHONE_CAPABILITIES, refresh_shared_phone
    await refresh_shared_phone(lab, 0, capabilities=PHONE_CAPABILITIES + (
        b"m=video 0 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n"
        b"a=sendrecv\r\n"
    ))
    receiver = lab.phones[0]
    sockets = []
    for host in ("127.0.0.2", "127.0.0.2", "127.0.0.1"):
        media_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        media_socket.bind((host, 0))
        media_socket.setblocking(False)
        sockets.append(media_socket)
    caller_audio, caller_video, receiver_video = sockets

    def answer():
        request = receiver.last_request
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000)
        video = sdp.offered_video_formats(request.body)[0]
        assert video.max_framerate == caller_fps
        limit = 2 if len(receiver.invites) == 1 else receiver_limit
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1",
            receiver.rtp_socket.getsockname()[1], audio, audio, remote_sdp=request.body,
            video_port=receiver_video.getsockname()[1], video_format=replace(video, max_framerate=limit),
            video_direction="recvonly").encode()
        receiver.respond(request, receiver.remote, 200, body)
        receiver.answered.set()

    monkeypatch.setattr(receiver, "answer", answer)
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Independent camera caller",
        username=account.username, password=account.password,
        local_sip_port=0, local_rtp_port=caller_audio.getsockname()[1],
        supported_formats=[AudioFormat(16000, frame_ms=10)],
        local_video_rtp_port=caller_video.getsockname()[1],
        video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", max_framerate=caller_fps),))
    answers = []
    read_response = caller._read_response

    async def observe_response(*args, **kwargs):
        response = await read_response(*args, **kwargs)
        if response is not None:
            message, _address = response
            if message.status_code == 200 and message.header("CSeq").endswith(" INVITE"):
                answers.append(message)
        return response

    monkeypatch.setattr(caller, "_read_response", observe_response)
    try:
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=listener_port, timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        initial = caller.dialog
        assert initial.local_video_direction == "sendonly"
        assert sdp.offered_video_formats(answers[-1].body)[0].max_framerate == 2
        call_id = caller.dialog_ids.call_id
        relay = lab.calls.resource_for(call_id, "relay")
        destination = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_for(call_id)[1])
        # This is the actual asymmetric contract: the decoder answer is 2,
        # while the distinct local receive contract still comes from our offer.
        assert destination.dialog.send_video_format.max_framerate == 2
        assert destination.dialog.recv_video_format.max_framerate == caller_fps
        audio_contract = (caller.dialog.send_format, caller.dialog.recv_format,
                          destination.dialog.send_format, destination.dialog.recv_format)
        ports = (relay.left_port, relay.right_port,
                 relay.video_relay.left_port, relay.video_relay.right_port)
        picture = await _jpeg_frame((160, 120))

        async def assert_media(phase):
            # Independent native sources exercise both audio directions. The
            # fixture's receiver already owns its UDP read loop; consume its
            # queue rather than starting a second reader on the same socket.
            markers = {"left": 1234 + phase, "right": -2345 - phase}
            for side, sock in (("left", caller_audio), ("right", receiver.rtp_socket)):
                fmt = getattr(relay, side).rtp_format
                assert fmt.encoding == "L16" and fmt.sample_rate == 16000
                samples = int(fmt.sample_rate * fmt.frame_ms / 1000)
                for index in range(4):
                    packet = rtp.RtpPacket(payload_type=fmt.payload_type,
                        sequence=phase * 4 + index, timestamp=(phase * 4 + index) * samples,
                        ssrc=0x11220000 + (side == "right"),
                        payload=struct.pack(">h", markers[side]) * samples)
                    await lab.hass.loop.sock_sendto(sock, rtp.build_packet(packet),
                        ("127.0.0.1", getattr(relay, f"{side}_port")))
            for side in ("left", "right"):
                fmt = getattr(relay, side).outbound_rtp_format
                wanted = markers["right" if side == "left" else "left"]
                async with asyncio.timeout(2):
                    while True:
                        raw = ((await receiver.audio.get())[0] if side == "right"
                               else await lab.hass.loop.sock_recv(caller_audio, 8192))
                        if len(raw) < 12 or raw[0] >> 6 != 2:
                            continue
                        packet = rtp.parse_packet(raw)
                        if (packet.payload_type == fmt.payload_type and packet.payload
                                and packet.payload == struct.pack(">h", wanted) * (len(packet.payload) // 2)):
                            break
            # The peer remains receive-only. Its real RTP/JPEG input must
            # survive both the old and newly acknowledged receive budget.
            sent = video_rtp.packetize_jpeg(picture, payload_type=26, sequence=phase * 100,
                timestamp=(phase + 1) * 90000, ssrc=0x55667788)
            for packet in sent:
                await lab.hass.loop.sock_sendto(caller_video, rtp.build_packet(packet),
                    ("127.0.0.1", relay.video_relay.left_port))
            decoder = video_rtp.JpegDepacketizer()
            received = []
            async with asyncio.timeout(2):
                while True:
                    raw = await lab.hass.loop.sock_recv(receiver_video, 65535)
                    if len(raw) < 12 or raw[0] >> 6 != 2:
                        continue
                    packet = rtp.parse_packet(raw)
                    received.append(packet.payload)
                    frame = decoder.push(packet)
                    if frame is not None:
                        assert video_rtp.jpeg_dimensions(frame.data) == (160, 120)
                        assert received == [packet.payload for packet in sent]
                        break

        await assert_media(0)

        candidate = await caller.async_prepare_video_reinvite(local_video_rtp_port=caller_video.getsockname()[1],
            video_formats=caller.video_formats, video_direction=direction)
        assert candidate is not None
        assert len(answers) == 2
        answer_format = sdp.offered_video_formats(answers[-1].body)[0]
        assert answer_format.max_framerate == receiver_limit
        assert answer_format.direction == "recvonly"
        assert answer_format.encoding == "JPEG" and answer_format.payload_type == 26
        assert caller.commit_prepared_reinvite(initial, candidate)
        async with asyncio.timeout(3):
            while relay.video_relay.left.recv_format.max_framerate != receiver_limit:
                await asyncio.sleep(0)
        assert destination.dialog.send_video_format.max_framerate == receiver_limit
        assert destination.dialog.recv_video_format.max_framerate == caller_fps
        assert len(receiver.invites) == expected_invites
        assert (caller.dialog.send_format, caller.dialog.recv_format,
                destination.dialog.send_format, destination.dialog.recv_format) == audio_contract
        assert (relay.left_port, relay.right_port,
                relay.video_relay.left_port, relay.video_relay.right_port) == ports
        assert relay.video_relay.left.send_format.max_framerate == caller_fps
        assert relay.video_relay.right.recv_format.max_framerate == caller_fps
        await assert_media(1)
        assert caller.bye()
        session = lab.calls.get_session(call_id)
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        for media_socket in sockets:
            media_socket.close()


@pytest.mark.parametrize("selection", ["both", "vp8", "h264"])
async def test_two_sip_phones_negotiate_only_shared_direct_video(lab, monkeypatch, selection):
    """Use actual UAS and UAC dialogs and the receiver's own payload numbers."""
    from .test_automation_originate_ha import PHONE_CAPABILITIES, refresh_shared_phone
    from .test_browser_video_lifecycle import encoded_picture
    from .sip_peer_sockets import bind_media_pair

    lab.runtime.transport_config[CONF_VIDEO_TRANSCODING] = False
    listener_port = await _start_video_bridge(lab, monkeypatch)
    h264 = sdp.RtpVideoFormat(payload_type=105, encoding="H264", profile_level_id="42c01f")
    vp8 = sdp.RtpVideoFormat(payload_type=104, encoding="VP8")
    h264_sdp = ("a=rtpmap:105 H264/90000\r\n"
                "a=fmtp:105 profile-level-id=42c01f;packetization-mode=1;level-asymmetry-allowed=1\r\n")
    await refresh_shared_phone(lab, 0, capabilities=PHONE_CAPABILITIES + (
        f"m=video 0 RTP/AVP 105 116\r\n{h264_sdp}a=rtpmap:116 VP8/90000\r\na=sendrecv\r\n").encode())
    receiver = lab.phones[0]
    audio_pair, sender_pair, receiver_pair = (bind_media_pair() for _ in range(3))
    expected = {"both": ["H264", "VP8"], "vp8": ["VP8"], "h264": ["H264"]}[selection]
    answer_pts = {"H264": 105, "VP8": 116}
    offered = []

    def answer():
        request = receiver.last_request
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000)
        offered[:] = sdp.offered_video_formats(request.body)
        selected = [name for name in expected if name in {fmt.encoding for fmt in offered}]
        payloads = " ".join(str(answer_pts[name]) for name in selected) or "105"
        port = receiver_pair[0].getsockname()[1] if selected else 0
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Independent camera\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {receiver.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
            f"a=rtpmap:{audio.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n"
            f"m=video {port} RTP/AVP {payloads}\r\n")
        if "H264" in selected:
            body += h264_sdp
        if "VP8" in selected:
            body += "a=rtpmap:116 VP8/90000\r\n"
        receiver.respond(request, receiver.remote, 200, (body + "a=sendrecv\r\n").encode())
        receiver.answered.set()

    monkeypatch.setattr(receiver, "answer", answer)
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.1", local_name="Multi-codec camera",
        username=account.username, password=account.password,
        local_sip_port=0, local_rtp_port=audio_pair[0].getsockname()[1],
        supported_formats=[AudioFormat(16000, frame_ms=10)],
        local_video_rtp_port=sender_pair[0].getsockname()[1], video_formats=(h264, vp8))
    answers = []
    read = caller._read_response

    async def observe(*args, **kwargs):
        response = await read(*args, **kwargs)
        if response and response[0].status_code == 200 and response[0].header("CSeq").endswith(" INVITE"):
            answers.append(sdp.offered_video_formats(response[0].body))
        return response

    monkeypatch.setattr(caller, "_read_response", observe)
    try:
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=listener_port, timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert [fmt.encoding for fmt in offered] == ["H264", "VP8"]
        assert result == "in_call"
        assert [fmt.encoding for fmt in answers[0]] == expected
        call_id = caller.dialog_ids.call_id
        relay = lab.calls.resource_for(call_id, "relay").video_relay
        assert relay is not None and not relay.transcoding
        outbound = {fmt.encoding: fmt.payload_type for fmt in offered}
        inbound = {"H264": 105, "VP8": 104}
        assert {fmt.encoding: fmt.payload_type for fmt in answers[0]} == {k: inbound[k] for k in expected}
        packets = {
            "H264": await asyncio.to_thread(encoded_picture, "H264", "red"),
            "VP8": await asyncio.to_thread(encoded_picture, "VP8", "lime"),
        }

        async def verify(accepted, phase):
            active = lab.runtime.services.get("udp_listener").invite_for_call(call_id)
            assert not active.video_offer_alternatives
            assert [fmt.encoding for fmt in (active.send_video_formats or (active.send_video_format,))] == accepted
            assert [fmt.encoding for fmt in (active.recv_video_formats or (active.recv_video_format,))] == accepted
            for side, source, destination, rx, tx, ssrc in (
                    ("left", sender_pair[0], receiver_pair[0], inbound, answer_pts, 0x12121212),
                    ("right", receiver_pair[0], sender_pair[0], outbound, inbound, 0x34343434)):
                seq = 1 + phase * 300
                for index, codec in enumerate(("H264", "VP8", "H264", accepted[0])):
                    packetizer = video_rtp.packetize_vp8 if codec == "VP8" else video_rtp.packetize_annex_b
                    chunks = packetizer(packets[codec], payload_type=rx[codec], sequence=seq,
                        timestamp=9000 * (index + 1 + phase * 4), ssrc=ssrc, max_payload=110)
                    seq += len(chunks)
                    for chunk in chunks:
                        await lab.hass.loop.sock_sendto(source, rtp.build_packet(chunk),
                            ("127.0.0.1", getattr(relay, f"{side}_port")))
                    if codec not in accepted:
                        continue
                    async with asyncio.timeout(1):
                        for chunk in chunks:
                            while True:
                                raw = await lab.hass.loop.sock_recv(destination, 65535)
                                if raw[0] >> 6 == 2:
                                    break
                            assert rtp.parse_packet(raw) == replace(chunk, payload_type=tx[codec])

        await verify(expected, 0)
        revisions = [(h264, vp8)]
        if selection == "both":
            revisions.append((h264,))
        for phase, formats in enumerate(revisions, 1):
            initial = caller.dialog
            candidate = await caller.async_prepare_video_reinvite(
                local_video_rtp_port=sender_pair[0].getsockname()[1],
                video_formats=formats, video_direction="sendrecv", session_refresh=phase == 1)
            assert candidate is not None and caller.commit_prepared_reinvite(initial, candidate)
            accepted = [fmt.encoding for fmt in formats if fmt.encoding in expected]
            assert len(answers) == phase + 1
            assert [fmt.encoding for fmt in answers[-1]] == accepted
            async with asyncio.timeout(2):
                while len(relay.left.recv_formats or (relay.left.recv_format,)) != len(accepted):
                    await asyncio.sleep(.01)
            await verify(accepted, phase)
        session = lab.calls.get_session(call_id)
        assert caller.bye()
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        for pair in (audio_pair, sender_pair, receiver_pair):
            for sock in pair:
                sock.close()


async def test_camera_baseline_answer_reaches_receive_only_jpeg_phone(lab, monkeypatch):
    """A JPEG-only caller must see a real frame from a send-only H.264 camera."""
    from .test_automation_originate_ha import PHONE_CAPABILITIES, refresh_shared_phone
    from .test_browser_video_lifecycle import encoded_picture
    from .sip_peer_sockets import bind_media_pair

    lab.runtime.transport_config[CONF_VIDEO_TRANSCODING] = True
    listener_port = await _start_video_bridge(lab, monkeypatch)
    await refresh_shared_phone(lab, 0, capabilities=PHONE_CAPABILITIES)
    camera = lab.phones[0]
    media, rtcp = bind_media_pair()
    output, output_rtcp = bind_media_pair()
    offered = []

    def answer():
        request = camera.last_request
        audio = next(f for f in sdp.offered_pcm_formats(request.body) if f.encoding == "L16" and f.sample_rate == 16000)
        offered[:] = sdp.offered_video_formats(request.body)
        pt = next(f.payload_type for f in offered if f.encoding == "H264")
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Camera\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                f"m=audio {camera.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
                f"a=rtpmap:{audio.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n"
                f"m=video {media.getsockname()[1]} RTP/AVP {pt}\r\na=sendonly\r\na=rtpmap:{pt} H264/90000\r\n"
                f"a=fmtp:{pt} profile-level-id=42800d;packetization-mode=1;level-asymmetry-allowed=1\r\n")
        camera.respond(request, camera.remote, 200, body.encode())
        camera.answered.set()

    monkeypatch.setattr(camera, "answer", answer)
    account = sip_test_account(lab, "bedroom1")
    jpeg = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", max_framerate=10,
        image_attributes=sdp.parse_imageattr("26 recv [x=[8:8:240],y=[8:8:240],sar=1.0,q=1.0]")[1])
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Receiver", username=account.username,
        password=account.password, local_sip_port=0, local_rtp_port=35000,
        supported_formats=[AudioFormat(16000, frame_ms=10)], local_video_rtp_port=output.getsockname()[1],
        video_formats=(jpeg,), video_direction="recvonly")
    try:
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1", remote_sip_port=listener_port, timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        relay = lab.calls.resource_for(caller.dialog_ids.call_id, "relay").video_relay
        assert relay is not None and relay.transcoding
        h264, = [f for f in offered if f.encoding == "H264"]
        picture = await asyncio.to_thread(encoded_picture, "H264", "red")
        decoder = video_rtp.JpegDepacketizer()
        seq = 1
        frame = None
        async with asyncio.timeout(6):
            while frame is None:
                for packet in video_rtp.packetize_annex_b(picture, payload_type=h264.payload_type,
                        sequence=seq, timestamp=seq*9000, ssrc=42, max_payload=1100):
                    media.sendto(rtp.build_packet(packet), ("127.0.0.1", relay.right_port))
                    seq += 1
                try:
                    async with asyncio.timeout(.1):
                        while frame is None:
                            data = await lab.hass.loop.sock_recv(output, 65535)
                            if len(data) != 20:
                                frame = decoder.push(rtp.parse_packet(data))
                except TimeoutError:
                    pass
        assert all(0 < n <= 240 for n in video_rtp.jpeg_dimensions(frame.data))
    finally:
        caller.bye()
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        for sock in (media, rtcp, output, output_rtcp):
            sock.close()
    assert not lab.runtime.media.transcoders
