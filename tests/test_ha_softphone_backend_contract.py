#!/usr/bin/env python3
"""Backend contract checks for the HA SIP softphone."""

from __future__ import annotations

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from pathlib import Path
import unittest

import pytest


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"
pytestmark = pytest.mark.architecture


class HaSoftphoneBackendContractTest(unittest.TestCase):

    def test_softphone_rtp_latches_source_port_and_ssrc(self) -> None:
        from collections import defaultdict
        from types import SimpleNamespace
        from .voip_phase1_support import _load_intercom_module, rtp, sdp

        frames = _load_intercom_module("drivers.ws.audio_ws_frames")
        audio = _load_intercom_module("core.media.rtp_audio_receiver")
        payload = _load_intercom_module("rtp_payload")
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        decoder, encoder = audio.RtpAudioReceiver(fmt), payload.RtpPayloadEncoder(fmt)
        receiver = frames.BrowserAudioReceiver("192.0.2.10", 40000)
        session = SimpleNamespace(call_id="source-latching", recv_format=fmt,
            remote_rtp_host="192.0.2.10", signaling_host="192.0.2.10",
            local_audio_direction="sendrecv", on_dtmf=None)
        counters = defaultdict(int)
        lock = SimpleNamespace(locked=lambda: False)

        def receive(sequence, ssrc, port, host="192.0.2.10"):
            raw = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 320, ssrc, bytes(640)))
            return receiver.decode(raw, (host, port), session, decoder=decoder,
                encoder=encoder, dtmf_decoder=None, dtmf_send_lock=lock, counters=counters)

        try:
            self.assertIsNone(receive(1, 7, 45000, "192.0.2.99"))
            self.assertEqual(counters["drop_addr"], 1)
            self.assertIsNotNone(receive(1, 7, 45000))
            self.assertEqual((receiver.source, receiver.ssrc), (("192.0.2.10", 45000), 7))
            self.assertIsNone(receive(1, 7, 45002))
            self.assertEqual(receiver.remote_port, 45000)
            self.assertIsNotNone(receive(2, 7, 45002))
            self.assertEqual(receiver.remote_port, 45002)
            self.assertIsNone(receive(3, 9, 45006))
            self.assertEqual(receiver.ssrc, 7)
            self.assertIsNotNone(receive(4, 9, 45006))
            self.assertEqual((receiver.remote_port, receiver.ssrc), (45006, 9))
        finally:
            decoder.close()
            encoder.close()

    def test_initial_outbound_state_precedes_permanent_driver_watcher(self):
        from tests.support.reference_driver import Gate, connection_fixture, prepare_connection

        async def observe_answer_barrier():
            registry, session, _, source, destination, _factory = connection_fixture()
            answered = source.answer_gate = Gate()
            operation = None
            try:
                prepared = await prepare_connection(session, source, destination)
                with self.assertRaises(RuntimeError):
                    await prepared.complete()
                self.assertEqual(source.answers, 0)
                prepared.commit()
                operation = asyncio.create_task(prepared.complete())
                async with asyncio.timeout(1):
                    await answered.entered.wait()
                    self.assertTrue(prepared.receipt.current)
                    self.assertFalse(session.answer_committed)
                    self.assertEqual((source.activations, destination.activations), (0, 0))
                    answered.release.set()
                    await operation
                self.assertTrue(session.answer_committed and prepared.receipt.current)
                self.assertEqual((source.answers, source.activations, destination.activations), (1, 1, 1))
            finally:
                answered.release.set()
                if operation is not None:
                    await asyncio.gather(operation, return_exceptions=True)
                await registry.shutdown()

        asyncio.run(observe_answer_barrier())

    def test_outbound_state_carries_resolved_target_device_identity(self):
        from tests.test_voip_backend_route_contract import _projection_case
        presentation, runtime, session = _projection_case(state="in_call",
            target_endpoint_id="receiver", target_device_id="previous-device")
        runtime.endpoints.update("receiver", device_id="receiver-device")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(details["target_device_id"], "receiver-device")
        runtime.endpoints.update("receiver", device_id="replacement-device")
        self.assertEqual(presentation.projection_details(runtime, session)["target_device_id"],
                         "replacement-device")
        session.update_participants(target_endpoint_id="no-longer-registered")
        self.assertEqual(presentation.projection_details(runtime, session)["target_device_id"], "")

    def test_video_hold_resume_keeps_per_call_camera_authorization(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from tests.permanent_media_support import attach_runtime
        from tests.test_voip_backend_route_contract import _projection_case, _pending_video_offer
        from tests.support.module_loader import load_voip_stack_module as load

        async def accepted_reoffers(authorized):
            _, runtime, session = _projection_case(state="in_call", endpoint_id="receiver")
            registry, hass = runtime.sip, SimpleNamespace(data={})
            runtime = attach_runtime(hass, registry)
            load("ha.composition.driver_composition").compose_leg_drivers(hass, runtime)
            wire = load("core.sip_dialog")
            previous = replace(_pending_video_offer(session), initial_response_sent=True)
            registry.observe_leg(session.call_id, previous.call_id, kind=LegKind.SIP, role="caller",
                state="in_call", sip_call_id=previous.call_id)
            leg = session.legs[previous.call_id]
            streams = load("drivers.sip.media_stream")
            audio = load("drivers.sip.audio_media_leg").AudioMediaLeg(previous, streams.MediaStream(42000))
            registry.attach_leg_media(session.call_id, leg.leg_id, "audio", audio)
            video = streams.MediaStream(42002)
            registry.attach_leg_media(session.call_id, leg.leg_id, "video", video)
            leg.driver.bind_incoming_contract(previous)
            descriptor = {"invite": previous, "endpoint_id": "receiver", "audio_leg": audio,
                "local_rtp_port": audio.local_port, "local_video_rtp_port": video.local_port,
                "camera_send_authorized": authorized}
            registry.attach_media(session.call_id, descriptor)
            participant = find_document_participant(session, "receiver")
            try:
                for offered, expected in (("inactive", "inactive"),
                        ("sendrecv", "sendrecv" if authorized else "recvonly")):
                    fmt = replace(previous.video_format, direction=offered)
                    offer = ("v=0\r\no=- 1 2 IN IP4 192.0.2.10\r\ns=door\r\n"
                        "c=IN IP4 192.0.2.10\r\nt=0 0\r\nm=audio 41000 RTP/AVP 96\r\n"
                        "a=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n"
                        "m=video 41002 RTP/AVP 103\r\na=rtpmap:103 H264/90000\r\n"
                        f"a=fmtp:103 packetization-mode=1;profile-level-id=42e01f\r\na={offered}\r\n").encode()
                    updated = replace(previous, video_format=fmt, local_video_format=fmt,
                        video_answer_format=fmt, remote_sdp=offer,
                        remote_video_connection_held=offered == "inactive")
                    observation, receipt = participant.media_observation, leg.accepted_media_receipt
                    preparation = await load("ha.media.media_renegotiation")._prepare_route_media_update(
                        hass, "127.0.0.1", previous, updated, "INVITE")
                    result = await load("drivers.sip.media_update").incoming_media_result(preparation)
                    self.assertEqual(result.status, 200)
                    self.assertIn(f"a={expected}", result.answer_sdp.split("m=video ", 1)[1].splitlines())
                    await result.commit()
                    self.assertIs(participant.media_observation, observation)
                    self.assertIs(descriptor["invite"], updated)
                    self.assertIs(wire.commit_accepted_media(result.commit_accepted, updated),
                        wire.AcceptedMediaCommitResult.COMMITTED)
                    self.assertIsNot(leg.accepted_media_receipt, receipt)
                    self.assertTrue(leg.accepted_media_receipt.current)
                    self.assertEqual(participant.media_observation.revision,
                        (observation.revision if observation else 0) + 1)
                    self.assertIs(descriptor["camera_send_authorized"], authorized)
                    self.assertEqual(descriptor["video_direction"], expected)
                    previous = updated
            finally:
                await registry.shutdown()

        for granted in (False, True):
            with self.subTest(camera_granted=granted):
                asyncio.run(accepted_reoffers(granted))

    def test_browser_video_send_is_independent_from_receive_transcoding(self) -> None:
        from custom_components.voip_stack.core.sdp import RtpVideoFormat
        from custom_components.voip_stack.drivers.ws.video_codec_session import VideoCodecSession

        for transcode in (False, True):
            for camera in (False, True):
                session = VideoCodecSession(
                    call_id="directional-video", local_rtp_port=41000,
                    remote_rtp_host="192.0.2.1", remote_rtp_port=42000,
                    remote_rtcp_host="192.0.2.1", remote_rtcp_port=42001, remote_rtcp_mux=False,
                    video_format=RtpVideoFormat(payload_type=103, encoding="VP8"),
                    local_video_format=RtpVideoFormat(payload_type=96, encoding="H263"),
                    local_direction="sendrecv", camera_send_enabled=camera,
                    transcoding_enabled=transcode,
                )
                with self.subTest(camera=camera, transcoding=transcode):
                    self.assertTrue(session.requires_receive_transcoding)
                    self.assertEqual(session.can_send, camera)
                    self.assertEqual(session.can_receive, transcode)

    def test_inbound_answer_preserves_logical_phone_as_callee(self):
        from tests.test_voip_backend_route_contract import _projection_case
        presentation, runtime, session = _projection_case(state="in_call", callee="Desk", dialed_target="601")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(details["dialed_target"], "601")
        self.assertEqual(session.callee, "Desk")
        # The original dialed target survives the answer; it is not rewritten
        # from a redirected or replaced wire participant.

    def test_phone_services_accept_only_the_device_selector(self) -> None:
        from tests.support.service_schemas import load_service_schemas, schema_fields
        import yaml

        schemas = load_service_schemas()
        descriptions = yaml.safe_load((COMPONENT / "services.yaml").read_text())
        for service in (
            "answer", "decline", "hangup", "call", "forward", "transfer",
            "set_dnd", "set_auto_answer", "set_send_video", "set_account_settings",
        ):
            documented = dict(descriptions[service]["fields"])
            for field in tuple(documented.values()):
                documented.update(field.get("fields", {}))
            for fields in (documented, schema_fields(schemas[service])):
                self.assertIn("device_id", fields)
                self.assertNotIn("endpoint_id", fields)
                self.assertNotIn("entity_id", fields)

    def test_rtp_sender_identity_survives_browser_media_handoff(self) -> None:
        import struct
        from types import SimpleNamespace

        from .permanent_media_support import MemoryDatagramTransport, MemoryMediaStream, make_memory_audio_leg
        from .voip_phase1_support import _load_audio_ws_runtime_module, _load_intercom_module, rtp, sdp
        _load_audio_ws_runtime_module()
        from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
        from functools import partial
        from custom_components.voip_stack.ha.media.relay_codecs import RelayCodecs
        from custom_components.voip_stack.drivers.ws.video_jpeg_normalizer import BrowserJpegNormalizer
        from custom_components.voip_stack.drivers.ws.frame_sip_video import FrameSipVideoConnection
        from custom_components.voip_stack.drivers.ws.frame_video_port import FrameVideoPort
        from custom_components.voip_stack.pbx.call.session import CallSession
        from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
        from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer, peer_audio_contract
        from custom_components.voip_stack.drivers.sip.sip_video_relay import VideoRtpPeer
        from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner

        async def observe():
            from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
            unadmitted = SipCallClient(local_ip="127.0.0.1", local_name="unadmitted",
                local_sip_port=0, local_rtp_port=42000)
            assert unadmitted.audio_rtp_source is None and unadmitted.video_rtp_source is None
            await unadmitted.close()
            session = CallSession("document-reload", 1)
            hass = SimpleNamespace(loop=asyncio.get_running_loop())
            audio_format = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)
            audio_frames = FrameAudioPort(input_format=audio_format.audio_format,
                output_format=audio_format.audio_format)
            audio = make_memory_audio_leg(peer_audio_contract(RtpPeer("127.0.0.1", 45000, 96,
                audio_format.audio_format, rtp_format=audio_format, send_rtp_format=audio_format),
                call_id="sender-wire"))
            pair = PcmDuplexConnection(session, audio_frames, audio)
            video_stream = MemoryMediaStream(42002)
            video_stream.rtp_transport = MemoryDatagramTransport()
            video_stream.rtcp_transport = MemoryDatagramTransport()
            video_frames = FrameVideoPort()
            video_format = sdp.RtpVideoFormat(120, encoding="VP8", direction="sendrecv")
            video = FrameSipVideoConnection(session, video_frames, video_stream,
                VideoRtpPeer("127.0.0.1", 45002, 45003, video_format, local_video_format=video_format),
                make_jpeg_normalizer=partial(BrowserJpegNormalizer, RelayCodecs(hass)), is_current=lambda: session.live, document_direction="sendrecv")
            picture = b"\x00\x9d\x01\x2a" + bytes(range(251)) * 9
            try:
                await pair.prepare()
                pair.commit()
                await video.prepare()
                video.commit()
                await asyncio.wait_for(video.started.wait(), 1)
                assert video.connected
                audio_sender = audio.sender
                video_sender = video.codec.rtp_source
                assert video_sender is video_stream.state["video_sender"]
                previous = None
                video_packets = []
                for level in (1234, 2345):
                    owner = MediaWebSocketOwner(client_id="document", user_id="owner")
                    audio_lease = audio_frames.acquire_document(owner, is_current=lambda: session.live)
                    video_lease = video_frames.acquire_document(owner, is_current=lambda: session.live)
                    if previous is not None:
                        old_audio, old_video = previous
                        assert not old_audio.current and not old_video.current
                        assert not old_audio.send(struct.pack("<480h", *([999] * 480)))
                        assert not old_video.send(struct.pack("!BBI", 1, 1, 0) + picture)
                    audio_input = struct.pack("<480h", *([level] * 480))
                    audio_output = struct.pack("!480h", *([level] * 480))
                    assert audio_lease.send(audio_input)
                    assert video_lease.send_control("tx_epoch")
                    beginning = len(video_stream.rtp_transport.sent)
                    assert video_lease.send(struct.pack("!BBI", 1, 1, 9000) + picture)
                    async with asyncio.timeout(1):
                        while not any(rtp.parse_packet(raw).payload == audio_output
                                      for raw, _ in audio.transport.sent):
                            await asyncio.sleep(0)
                        while True:
                            sent = [rtp.parse_packet(raw) for raw, _ in video_stream.rtp_transport.sent[beginning:]]
                            fragments = [packet for packet in sent if packet.payload]
                            if fragments and fragments[-1].marker:
                                break
                            await asyncio.sleep(0)
                    assert len(fragments) > 1 and all(packet.payload_type == 120 for packet in fragments)
                    decode = _load_intercom_module("video_rtp").Vp8Depacketizer()
                    access = [value for packet in fragments if (value := decode.push(packet)) is not None]
                    assert len(access) == 1 and access[0].data == picture
                    video_packets.extend(fragments)
                    assert audio.sender is audio_sender and video.codec.rtp_source is video_sender
                    previous = audio_lease, video_lease
                audio_packets = [rtp.parse_packet(raw) for raw, _ in audio.transport.sent]
                assert len(audio_packets) >= 2 and {p.ssrc for p in audio_packets} == {audio_sender.ssrc}
                assert all((b.sequence - a.sequence) % 65536 == 1 and
                    (b.timestamp - a.timestamp) % (1 << 32) == 480
                    for a, b in zip(audio_packets, audio_packets[1:]))
                # Symmetric-RTP keepalives on this same source also consume
                # sequence numbers between the two pictures.
                video_wire = [rtp.parse_packet(raw) for raw, _ in video_stream.rtp_transport.sent]
                assert {p.ssrc for p in video_wire} == {video_sender.ssrc}
                assert all((b.sequence - a.sequence) % 65536 == 1
                    for a, b in zip(video_wire, video_wire[1:])), [
                        (p.sequence, p.timestamp, len(p.payload)) for p in video_wire]
                assert 0 < (video_packets[-1].timestamp - video_packets[0].timestamp) % (1 << 32) < 1 << 31
            finally:
                await video.stop()
                await pair.stop()
                await audio_frames.close()
                await video_frames.close()
                await audio.close()
                await video_stream.close()
                assert not session.tasks

        asyncio.run(observe())



if __name__ == "__main__":
    unittest.main()
