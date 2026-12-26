"""A compliant independent UDP peer proves unknown-video offer policy publicly."""

from custom_components.voip_stack.drivers.sip.admission import route_refusal_response


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import json
import re
import secrets
import socket
import struct
from dataclasses import replace

import pytest

from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
from tests.test_udp_outbound_flow_ha import sip_listener_port
from tests.test_automation_originate_ha import lab as lab, register_shared_phone
from .native_document_test_inputs import begin_call, drain_tasks, register_documents

pytestmark = pytest.mark.ha


def set_configured_video_policy(lab, username, enabled):
    """Exercise persisted account policy through the canonical directory owner."""
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry, phone_subentries
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from custom_components.voip_stack.ha.configuration.store import config_entry

    entry = config_entry(lab.hass)
    subentry = next(row for row in phone_subentries(entry) if row.data.get("username") == username)
    lab.hass.config_entries.async_update_subentry(entry, subentry,
        data={**subentry.data, "video_enabled": enabled})
    subentry = entry.subentries[subentry.subentry_id]
    previous = lab.runtime.endpoints.require(username)
    configured = endpoint_from_subentry(entry, subentry)
    lab.runtime.endpoints.upsert(replace(configured, availability=previous.availability,
        device_id=previous.device_id, entity_ids=previous.entity_ids,
        active_call_id=previous.active_call_id))
    registrar = sip_registrar(lab.hass)
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)


def source_account(lab, username, display_name):
    """Give the real SIP caller credentials, without granting trust by address."""
    from .test_trunk_calls_ha import sip_test_account

    identity = username
    if lab.runtime.endpoints.get(identity) is None:
        lab.runtime.endpoints.register(PhoneEndpoint(
            endpoint_id=identity, username=username, name=display_name,
            kind=EndpointKind.SIP_ACCOUNT, capabilities=frozenset({"audio", "dtmf"}),
        ))
    return sip_test_account(lab, identity)


@pytest.mark.parametrize("request_video", [False, True])
@pytest.mark.parametrize("policy", [
    "unknown_compliant", "known_audio_only", "unknown_bad_profile", "baseline_subset",
    "unoffered_codec", "unoffered_feedback_transport",
])
async def test_public_unknown_video_negotiates_without_relaxing_profile_validation(
    lab, monkeypatch, hass_admin_user, policy, request_video,
):
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: False})
    source = PhoneEndpoint(endpoint_id="browser:unknown-video", device_id="unknown-video-browser",
        name="Unknown video browser", kind=EndpointKind.BROWSER,
        capabilities=frozenset({"audio", "dtmf", "video"}))
    lab.runtime.endpoints.register(source)
    document_id = "unknown-video-document"
    context = await register_documents(lab, (source,), hass_admin_user, (document_id,))
    tasks = []
    capabilities = ["audio", "dtmf"] if policy == "known_audio_only" else []
    destination_index = next(index for index, row in enumerate(lab.roster)
        if row.metadata.get("endpoint_id") == "bedroom0")
    lab.roster[destination_index] = replace(lab.roster[destination_index],
        metadata={**lab.roster[destination_index].metadata, "capabilities": capabilities})
    if policy == "known_audio_only":
        set_configured_video_policy(lab, "bedroom0", False)
    lab.runtime.directory.replace(lab.roster)
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    lab.runtime.endpoints.update("bedroom0", availability="available")
    phone = lab.phones[0]
    answers, offered = [], []

    def answer():
        request = phone.last_request
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000)
        formats = sdp.offered_video_formats(request.body)
        offered.append(formats)
        video = formats[0] if formats else None
        if video is not None and policy in {"unknown_bad_profile", "baseline_subset"}:
            # Exercise the original Baseline payload with the common subset
            # and with an unrelated High profile which must still fail.
            video = next(fmt for fmt in formats if fmt.payload_type == 103)
            assert video.profile_level_id == "42801f"
            video = replace(video, profile_level_id="42e01f" if policy == "baseline_subset" else "64001f")
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1",
            phone.rtp_socket.getsockname()[1], audio, audio,
            remote_sdp=request.body, video_port=35002 if video is not None else 0,
            video_format=video, video_direction="sendonly")
        if video is not None and policy == "unoffered_feedback_transport":
            body = body.replace("m=video 35002 RTP/AVP ", "m=video 35002 RTP/AVPF ")
        if video is not None and policy == "unoffered_codec":
            body = body.replace(f"a=rtpmap:{video.payload_type} {video.encoding}/90000",
                                f"a=rtpmap:{video.payload_type} H265/90000")
        answers.append(body)
        phone.respond(request, phone.remote, 200, body.encode())
        phone.answered.set()

    monkeypatch.setattr(phone, "answer", answer)
    call_id = ""
    try:
        session, document, command = await begin_call(lab, source, "bedroom0",
            document_id, context, tasks, receive_video=request_video)
        call_id = session.call_id
        await command
        async with asyncio.timeout(3):
            while not session.answer_committed:
                await asyncio.sleep(0)
        sip_leg, = (leg for leg in session.legs.values() if leg.dialog is not None)
        client = sip_leg.dialog
        dialog = client.dialog
        assert bool(offered[0]) is (request_video and policy != "known_audio_only")
        assert dialog.send_format.sample_rate == dialog.recv_format.sample_rate == 16000
        assert dialog.send_format.frame_ms == dialog.recv_format.frame_ms
        if request_video and policy in {"unknown_compliant", "baseline_subset"}:
            assert dialog.video_format is not None
            assert dialog.video_format.profile_level_id == ("42c01f" if policy == "baseline_subset" else "42c028")
            assert dialog.local_video_direction == "recvonly"
        else:
            assert dialog.video_format is None
            if request_video and policy in {"unoffered_feedback_transport", "unoffered_codec"}:
                from .native_document_test_inputs import exchange_sip_pcm
                with pytest.raises(sdp.SdpError):
                    sdp.validate_sdp_answer(phone.invites[0].body, answers[0])
                assert not dialog.recv_video_formats and not dialog.remote_video_payload_types
                assert not dialog.local_video_rtp_port and not dialog.remote_video_rtp_port
                assert dialog.local_video_direction == "inactive"
                await exchange_sip_pcm(lab, document.socket, client, phone)
                assert len(phone.invites) == 1
            if request_video and policy == "unknown_bad_profile":
                assert sdp.offered_video_formats(answers[0])[0].profile_level_id == "64001f"
    finally:
        if call_id:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": source.device_id, "call_id": call_id,
            }, blocking=True, context=context)
        await drain_tasks(tasks)
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    if request_video and policy in {"unoffered_feedback_transport", "unoffered_codec"}:
        from .test_automation_originate_ha import assert_call_resources_released
        assert_call_resources_released(lab)


@pytest.fixture
def occupied_transcoder_rtcp(request, monkeypatch):
    """Another UDP owner acquires the first adjacent port before FFmpeg opens it."""
    from custom_components.voip_stack.drivers.ws import video_transcoder

    if not request.param:
        yield
        return
    select_pair = video_transcoder._available_udp_port
    attempted = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        def select_then_claim_adjacent():
            port = select_pair()
            if not attempted:
                other.bind(("127.0.0.1", port + 1))
            attempted.append(port)
            return port

        monkeypatch.setattr(video_transcoder, "_available_udp_port", select_then_claim_adjacent)
        yield
    assert len(attempted) >= 2 and attempted[0] not in attempted[1:]


@pytest.mark.parametrize("source_codec,transcoding,video_enabled,known_audio_only,expected,occupied_transcoder_rtcp", [
    pytest.param("JPEG", False, True, False, "direct", False, id="direct-no-transcoder"),
    pytest.param("JPEG", True, True, False, "direct", False, id="direct-with-transcoding-enabled"),
    pytest.param("H264", True, True, False, "convert", False, id="unknown-h264-to-jpeg"),
    pytest.param("H264", True, True, False, "convert", True,
                 id="unknown-h264-to-jpeg-rtcp-in-use"),
    pytest.param("H264", True, True, False, "missing", False, id="ffmpeg-unavailable-keeps-audio"),
    pytest.param("H264", False, True, False, "audio", False, id="no-transcoding-rejects-only-video"),
    pytest.param("JPEG", True, False, False, "audio", False, id="video-policy-disabled"),
    pytest.param("JPEG", True, True, True, "audio", False, id="known-audio-only-destination"),
], indirect=["occupied_transcoder_rtcp"])
async def test_forwarded_standard_sip_uses_sdp_and_preserves_direct_video(
    lab, monkeypatch, source_codec, transcoding, video_enabled, known_audio_only, expected, occupied_transcoder_rtcp,
):
    """Real forward O/A and RTP replace legacy source-text capability prerequisites."""
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.ha.composition.routing import call_forwarder
    from custom_components.voip_stack.ha.sip import invite_router
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.directory import peer_snapshot
    from custom_components.voip_stack.ha.configuration.const import CONF_VIDEO_TRANSCODING
    from custom_components.voip_stack.core import rtp, video_rtp
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    if expected == "missing":
        from custom_components.voip_stack.drivers.ws import video_transcoder
        def unavailable():
            raise OSError("no video socket")
        monkeypatch.setattr(video_transcoder, "_available_udp_port", unavailable)
        expected = "audio"
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    # The endpoint owns UDP and TCP at one address. Keep its listener outside
    # the OS ephemeral range used by earlier outgoing TCP connections.
    for _ in range(128):
        listener = 10000 + secrets.randbelow(2000)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, socket.socket() as tcp:
                udp.bind(("127.0.0.1", listener))
                tcp.bind(("127.0.0.1", listener))
        except OSError:
            continue
        break
    else:
        raise RuntimeError("No free UDP/TCP port in the SIP laboratory range")
    lab.runtime.transport_config.update({
        "sip_port": listener, CONF_SIP_VIDEO: video_enabled,
        CONF_VIDEO_TRANSCODING: transcoding,
    })
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers",
                        lambda *_args: lab.roster)
    for module in (invite_router, call_forwarder):
        monkeypatch.setattr(module, "_roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    source = PhoneEndpoint(endpoint_id="plain-source", username="plain-source",
        name="Standard source", kind=EndpointKind.SIP_ACCOUNT,
        capabilities=frozenset({"audio", "dtmf"}), availability="available")
    lab.runtime.endpoints.register(source)
    lab.roster.append(RosterEntry("plain-source", address="127.0.0.2",
        metadata={"endpoint_id": source.endpoint_id, "endpoint_kind": "sip_account"}))
    assert not source.supports("video")
    for name in ("bedroom0", "bedroom1"):
        lab.runtime.endpoints.update(name, availability="available")
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    for index in range(2):
        await register_shared_phone(lab, index, network=True)
    # The listener restart creates new registrations for the same Contact URIs.
    # Route against the current registrar receipts, exactly as a directory refresh does.
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    registered = sip_registrar(lab.hass).registered_roster_entries()
    lab.roster[:] = compose_directory_entries(lab.hass, [], registered)
    lab.runtime.directory.replace(lab.roster)
    if known_audio_only:
        set_configured_video_policy(lab, "bedroom1", False)
    account = source_account(lab, "plain-source", "Standard source")
    first, destination = lab.phones
    first.auto_answer = False
    sockets = []
    def media_socket(host):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((host, 0))
        sock.setblocking(False)
        sockets.append(sock)
        return sock
    source_audio = media_socket("127.0.0.2")
    source_video = media_socket("127.0.0.2")
    destination_video = media_socket("127.0.0.1")
    offered = []
    def answer():
        request = destination.last_request
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000)
        videos = sdp.offered_video_formats(request.body)
        offered.extend(videos)
        jpeg = next((fmt for fmt in videos if fmt.encoding == "JPEG"), None)
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1",
            destination.rtp_socket.getsockname()[1], audio, audio,
            remote_sdp=request.body, video_port=destination_video.getsockname()[1] if jpeg else 0,
            video_format=jpeg, video_direction="recvonly")
        destination.respond(request, destination.remote, 200, body.encode())
        destination.answered.set()
    monkeypatch.setattr(destination, "answer", answer)
    source_format = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG") if source_codec == "JPEG" else sdp.CONSTRAINED_BASELINE_H264_FORMAT
    caller = SipCallClient(local_ip="127.0.0.2", local_name="plain-source", local_sip_port=0,
        local_uri_user=account.username, username=account.username, password=account.password,
        local_rtp_port=source_audio.getsockname()[1], supported_formats=(AudioFormat(16000, frame_ms=20),),
        local_video_rtp_port=source_video.getsockname()[1], video_formats=(source_format,), video_direction="sendonly")
    call_id = ""
    try:
        assert await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=listener, timeout=2) == "ringing"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(lab.calls.resolve_session_id(call_id))
        assert session is not None
        source_leg = session.legs[call_id]
        source_driver, source_media = source_leg.driver, source_leg.media
        token = session.token
        assert source_leg.sip_call_id == call_id and source_driver.current()
        await lab.runtime.forwarding.forward(call_id=session.call_id, destination="bedroom1", on_failure="terminate")
        assert await caller.wait_for_final(timeout=3) == "in_call"
        await asyncio.wait_for(destination.answered.wait(), 2)
        assert lab.calls.get_session(session.call_id) is session and session.owns(token)
        assert session.legs[source_leg.leg_id] is source_leg and source_leg.driver is source_driver
        assert source_leg.media is source_media and caller.dialog_ids.call_id == call_id
        relay = lab.calls.resource_for(session.call_id, "relay")
        video = relay.video_relay
        assert caller.dialog.send_format.sample_rate == caller.dialog.recv_format.sample_rate == 16000
        assert bool(offered) is (video_enabled and not known_audio_only)
        if offered:
            assert offered[0].encoding == source_codec
        assert (caller.dialog.video_format is not None) is (expected != "audio")
        if expected == "audio":
            assert video is None
            assert not lab.runtime.media.transcoders
        else:
            assert video is not None
            assert video.transcodes_from("left") is (expected == "convert")
            assert video.transcodes_from("right") is False
            if expected == "direct":
                assert not video.transcoding and not lab.runtime.media.transcoders
        samples = caller.dialog.send_format.sample_rate * caller.dialog.send_format.frame_ms // 1000
        pcm = struct.pack(f"!{samples}h", *([1200] * samples))
        await lab.hass.loop.sock_sendto(source_audio, rtp.build_packet(rtp.RtpPacket(
            caller.dialog.send_format.payload_type, 5, 0, 0x1212, pcm)),
            (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port))
        async with asyncio.timeout(2):
            while True:
                raw, _ = await destination.audio.get()
                if len(raw) >= 12 and raw[0] >> 6 == 2:
                    packet = rtp.parse_packet(raw)
                    if packet.payload:
                        assert packet.payload == pcm[:len(packet.payload)]
                        break
        if expected != "audio":
            process = await asyncio.create_subprocess_exec("ffmpeg", "-nostdin", "-v", "error",
                "-f", "lavfi", "-i", "color=c=red:size=160x120:rate=5", "-frames:v", "1", "-an",
                *(["-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-threads", "1", "-huffman", "default", "-force_duplicated_matrix", "1", "-f", "image2pipe"]
                  if source_codec == "JPEG" else ["-c:v", "libx264", "-profile:v", "baseline", "-pix_fmt", "yuv420p", "-threads", "1", "-f", "h264"]),
                "pipe:1", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            frame, error = await asyncio.wait_for(process.communicate(), 5)
            assert process.returncode == 0, error.decode()
            packets = (video_rtp.packetize_jpeg(frame, payload_type=caller.dialog.video_format.payload_type,
                sequence=10, timestamp=90000, ssrc=0x3434) if source_codec == "JPEG" else
                video_rtp.packetize_annex_b(frame, payload_type=caller.dialog.video_format.payload_type,
                sequence=10, timestamp=90000, ssrc=0x3434))
            packets = list(packets)
            async def send_video():
                sequence, timestamp = 10, 90000
                for _ in range(20 if source_codec == "H264" else 1):
                    batch = (video_rtp.packetize_annex_b(frame,
                        payload_type=caller.dialog.video_format.payload_type,
                        sequence=sequence, timestamp=timestamp, ssrc=0x3434)
                        if source_codec == "H264" else packets)
                    for packet in batch:
                        await lab.hass.loop.sock_sendto(source_video, rtp.build_packet(packet),
                            ("127.0.0.1", video.left_port))
                    sequence = rtp.next_sequence(batch[-1].sequence)
                    timestamp = rtp.next_timestamp(timestamp, 18000)
                    if source_codec == "H264":
                        await asyncio.sleep(1 / 5)
            sender = asyncio.create_task(send_video())
            decoder = video_rtp.JpegDepacketizer()
            received, decoded = [], None
            try:
                async with asyncio.timeout(6):
                    while decoded is None:
                        raw = await lab.hass.loop.sock_recv(destination_video, 65535)
                        if len(raw) < 12 or raw[0] >> 6 != 2:
                            continue
                        packet = rtp.parse_packet(raw)
                        received.append(packet.payload)
                        decoded = decoder.push(packet)
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            assert video_rtp.jpeg_dimensions(decoded.data) == (160, 120)
            from io import BytesIO
            from PIL import Image
            pixel = Image.open(BytesIO(decoded.data)).convert("RGB").getpixel((80, 60))
            assert pixel[0] > 180 and pixel[1] < 60 and pixel[2] < 60
            if expected == "direct":
                assert received == [packet.payload for packet in packets]
                assert video.transcoded_output_packets == 0
            else:
                assert video.transcoded_output_packets > 0
            assert relay is lab.calls.resource_for(session.call_id, "relay")
        assert caller.bye()
        if lab.calls.get_session(session.call_id) is session:
            await asyncio.wait_for(session.termination_started.wait(), 3)
            await lab.calls.request_termination(session.call_id, session.termination_intent)
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.runtime.media.transcoders
    finally:
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        for sock in sockets:
            sock.close()


@pytest.mark.parametrize('policy,direction', [
    ('unknown', 'sendrecv'), ('unknown', 'sendonly'), ('unknown', 'recvonly'),
    ('observed_audio_only', 'sendrecv'), ('observed_jpeg', 'sendrecv'),
    ('options_native_jpeg', 'sendrecv'), ('options_native_audio_only', 'sendrecv'),
    ('answer_audio_only', 'sendrecv'),
])
async def test_registered_managed_target_negotiates_video_after_audio_only_discovery(lab, monkeypatch, tmp_path, policy, direction):
    """REGISTER, partial OPTIONS and the real resolver must reach second-leg SDP."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.core import rtp, sip, video_rtp
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.ha.configuration.managed_phones import ManagedPhone, managed_records, save_managed_account
    from custom_components.voip_stack.ha.directory.peer_snapshot import async_build_peer_snapshot
    from custom_components.voip_stack.pbx.plan.peer_media_profile import peer_video_codec
    from custom_components.voip_stack.ha.composition.routing.endpoint_routing import ha_router_decision
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sync_registry_from_entry
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteReason
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.ha.configuration.store import config_entry, sip_accounts
    from tests.test_sip_capabilities_ha import RegisteredPeer, register_peer, wait_until
    import pytest_socket

    # HA's autouse fixture overwrites the marker allowlist during fixture setup.
    # The larger video INVITE may try TCP before falling back to this UDP peer.
    pytest_socket.socket_allow_hosts(['127.0.0.1', '127.0.0.2', '127.0.0.3'])

    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    listener = sip_listener_port()
    lab.runtime.transport_config.update({"sip_port": listener, CONF_SIP_VIDEO: True})
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    sockets, transports = [], []
    def media_socket(host):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((host, 0))
        sock.setblocking(False)
        sockets.append(sock)
        return sock
    source_audio = media_socket('127.0.0.2')
    source_video = media_socket('127.0.0.2')
    sink_audio = media_socket('127.0.0.3')
    sink_video = media_socket('127.0.0.3')
    jpeg = sdp.RtpVideoFormat(payload_type=26, encoding='JPEG')
    entry = config_entry(lab.hass)
    stale_static_roster = list(lab.roster)
    _add_phone_subentry(lab.hass, entry, data={
        'kind': 'sip_account', 'username': 'caller', 'name': 'Caller',
        'password': 'fixture-only', 'username_source': 'user',
        'enabled': True, 'video_enabled': True,
    }, title='Caller')
    caller = SipCallClient(local_ip='127.0.0.2', local_name='caller', local_sip_port=0,
        local_uri_user='caller', username='caller', password='fixture-only',
        local_rtp_port=source_audio.getsockname()[1],
        supported_send_formats=[AudioFormat(16000, frame_ms=10), AudioFormat(48000, frame_ms=10)],
        supported_recv_formats=[AudioFormat(48000, frame_ms=10), AudioFormat(16000, frame_ms=20)],
        supported_send_rtp_formats=(sdp.RtpPcmFormat(96, 'L16', 48000, 1, 10), sdp.RtpPcmFormat(97, 'L16', 16000, 1, 20)),
        supported_recv_rtp_formats=(sdp.RtpPcmFormat(96, 'L16', 48000, 1, 10, max_frame_ms=20), sdp.RtpPcmFormat(97, 'L16', 16000, 1, 20, max_frame_ms=20)),
        local_video_rtp_port=source_video.getsockname()[1], video_formats=(jpeg,), video_direction=direction)
    observed = {}
    caller_invites = []
    send_raw = caller._send_raw

    async def observe_caller_offer(raw, host, port):
        message = sip.parse_message(raw)
        await send_raw(raw, host, port)
        if message.method == 'INVITE':
            caller_invites.append(message)

    monkeypatch.setattr(caller, '_send_raw', observe_caller_offer)

    class CallerWire(RegisteredPeer):
        def datagram_received(self, raw, address):
            if sip.parse_message(raw).is_response:
                caller.queue.put_nowait((raw, address))
            super().datagram_received(raw, address)

    class SinkWire(RegisteredPeer):
        def answer(self, request, address, status=200, body=b"", content_type="application/sdp"):
            if request.method == 'OPTIONS':
                observed.update(options_request=request, options_body=body,
                                options_status=status, options_content_type=content_type)
            return super().answer(request, address, status, body, content_type)

        def datagram_received(self, raw, address):
            request = sip.parse_message(raw)
            if request.method == 'OPTIONS' and policy.startswith('options_native_'):
                from pathlib import Path
                body = (Path(__file__).parent / 'fixtures/sdp/native_options_capabilities.sdp').read_bytes()
                body = body.replace(b'192.0.2.192', b'127.0.0.3')
                if policy == 'options_native_audio_only':
                    body = body.split(b'm=video', 1)[0]
                self.options.put_nowait((request, address))
                self.answer(request, address, body=body)
                return
            if request.method != 'INVITE':
                super().datagram_received(raw, address)
                return
            videos = sdp.offered_video_formats(request.body)
            observed.update(request=request, videos=videos)
            audio = next(f for f in sdp.offered_pcm_formats(request.body)
                         if f.encoding == 'L16' and f.sample_rate == 16000)
            selected = next((f for f in videos if f.encoding == 'JPEG'), None)
            if policy == 'answer_audio_only':
                selected = None
            answer_direction = {'sendonly': 'recvonly', 'recvonly': 'sendonly', 'sendrecv': 'sendrecv'}[direction]
            body = sdp.build_answer_directional('127.0.0.3', '127.0.0.3',
                sink_audio.getsockname()[1], audio, audio, remote_sdp=request.body,
                video_port=sink_video.getsockname()[1] if selected else 0,
                video_format=selected, video_direction=answer_direction)
            self.answer(request, address, body=body.encode())

    transport, source = await lab.hass.loop.create_datagram_endpoint(
        lambda: CallerWire('no-ptime'), local_addr=('127.0.0.2', 0))
    transports.append(transport)
    caller.transport, caller.protocol = transport, source
    caller.local_sip_port = transport.get_extra_info('sockname')[1]
    transport, sink = await lab.hass.loop.create_datagram_endpoint(
        lambda: SinkWire('no-ptime'), local_addr=('127.0.0.3', 0))
    transports.append(transport)
    origin = MockConfigEntry(domain='esphome', data={'host': '127.0.0.3', 'device_name': 'managed_sink'})
    origin.add_to_hass(lab.hass)
    device = dr.async_get(lab.hass).async_get_or_create(config_entry_id=origin.entry_id,
        identifiers={('esphome', '84c7bb000003')},
        connections={(dr.CONNECTION_NETWORK_MAC, '84:c7:bb:00:00:03')}, name='Managed sink')
    record = ManagedPhone(device.id, origin.entry_id, '84c7bb000003', 'fixture-only',
        username='managed_sink', display_name='Managed sink', api_host='127.0.0.3', extension='101')
    target_account = save_managed_account(lab.hass, entry, record, username_source='user')
    lab.hass.config_entries.async_update_subentry(entry, target_account,
        data={**target_account.data, 'enabled': True, 'video_enabled': True})
    sync_registry_from_entry(lab.hass, entry)
    restored = managed_records(entry)[device.id]
    assert 'managed_esphome_phones' not in entry.data
    assert lab.runtime.endpoints.by_username('caller').endpoint_id == 'caller'
    target_endpoint = lab.runtime.endpoints.by_username(restored.username)
    assert target_endpoint.endpoint_id == restored.username
    assert target_endpoint.extension == '101' and target_endpoint.device_id == device.id
    state_entity = er.async_get(lab.hass).async_get_or_create('sensor', 'esphome', 'managed_sink_voip_state',
        device_id=device.id, config_entry=origin)
    lab.hass.states.async_set(state_entity.entity_id, 'idle')
    entity = er.async_get(lab.hass).async_get_or_create('sensor', 'esphome', 'managed_sink_voip_endpoint',
        device_id=device.id, config_entry=origin)
    state = ('Managed sink | 127.0.0.3 | ' + str(transport.get_extra_info('sockname')[1]) +
        ' | 40000 | full_duplex | 16000:s16le:1:10 | 48000:s16le:1:10 | sip_udp | 101'
        if policy.startswith('observed_') else 'unknown')
    if policy == 'observed_jpeg':
        state += ' | video=jpeg'
    lab.hass.states.async_set(entity.entity_id, state)
    registrar = sip_registrar(lab.hass)
    registrar.enabled = True
    registrar.update_accounts(sip_accounts(lab.hass))
    assert registrar.accounts['caller'].password == caller.password
    assert registrar.accounts[restored.username].password == record.password
    call_id = ''
    try:
        await register_peer(lab, sink, restored.username,
            contact=f"sip:opaque-sink@127.0.0.3:{transport.get_extra_info('sockname')[1]};transport=udp")
        await register_peer(lab, source, 'caller', contact=f'sip:opaque-caller@127.0.0.2:{caller.local_sip_port}')
        await wait_until(lambda: all(registrar.registered_contacts(name)[0].capabilities is not None
                                    for name in ['managed_sink', 'caller']))
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
        peers = await async_build_peer_snapshot(lab.hass)
        rows = compose_directory_entries(lab.hass, peers, registrar.registered_roster_entries())
        # Reproduce the measured fixture defect without changing unknown-target policy.
        stale = ha_router_decision(lab.hass, '101', stale_static_roster, source_endpoint_id='caller')
        assert stale.entry is None and stale.action is RouteAction.REJECT
        assert route_refusal_response(stale).status == 503 and stale.reason is RouteReason.TRUNK_UNAVAILABLE
        # Both consumers receive the same production projection and registration facts.
        lab.roster[:] = rows
        lab.runtime.directory.replace(lab.roster)
        route = ha_router_decision(lab.hass, '101', lab.roster, source_endpoint_id='caller')
        assert route.action is RouteAction.FORWARD and route.entry.id == restored.username
        row = lab.runtime.directory.resolve('101')
        assert row.id == restored.username and row.extension == '101'
        assert row.metadata['endpoint_id'] == restored.username
        assert lab.runtime.endpoints.by_username('caller').availability.value == 'available'
        assert lab.runtime.endpoints.by_username(restored.username).availability.value == 'available'
        assert row.metadata['sip_capabilities_known'] is True
        binding = registrar.registered_contacts(restored.username)[0]
        assert row.sip_uri == binding.contact_uri
        assert observed['options_request'].method == 'OPTIONS'
        assert sip.parse_sip_uri(observed['options_request'].uri) == sip.parse_sip_uri(binding.contact_uri)
        assert observed['options_status'] == 200
        assert observed['options_content_type'] == 'application/sdp'
        assert observed['options_body'].startswith(b'v=0\r\n')
        if policy.startswith('options_native_'):
            assert row.metadata['sip_audio_tx_formats'] == [
                'L16/48000/1', 'L16/16000/1', 'G722/8000/1']
            assert row.metadata['sip_audio_rx_formats'] == [
                'L16/48000/1/10', 'L16/16000/1/10', 'G722/8000/1/10']
            assert row.metadata['sip_audio_receiver_ptime'] == 10
        else:
            assert row.metadata['sip_audio_tx_formats'] == row.metadata['sip_audio_rx_formats'] == [
                'L16/48000/1', 'L16/16000/1']
            assert row.metadata['sip_audio_receiver_ptime'] == 0
        assert 'sip_audio_tx_geometry_complete' not in row.metadata
        assert 'sip_audio_rx_geometry_complete' not in row.metadata
        assert row.metadata['sip_audio_receiver_maxptime'] == 10
        assert 'sdp_features' not in row.metadata
        expected_contract = 'jpeg' if policy == 'options_native_jpeg' else None
        assert binding.capabilities.get('sip_video_codec') == expected_contract
        assert row.metadata.get('sip_video_codec') == expected_contract
        assert peer_video_codec(None, row) == expected_contract
        while not caller.queue.empty():
            caller.queue.get_nowait()
        result = await caller.invite(target='101', remote_host='127.0.0.1', remote_sip_port=listener, timeout=3)
        if result == 'ringing':
            result = await caller.wait_for_final(timeout=3)
        call_id = caller.dialog_ids.call_id
        assert result == 'in_call'
        assert observed['videos']
        has_video = policy != 'answer_audio_only'
        assert (caller.dialog.video_format is not None) is has_video
        assert caller.dialog.send_format.sample_rate == 16000
        assert caller.dialog.recv_format.sample_rate == 48000
        assert caller.dialog.send_format.frame_ms == 20
        # The exact wire offer, rather than a PCM preset, authorizes RX10.
        session = lab.calls.get_session(lab.calls.resolve_session_id(call_id))
        assert session is not None and session.live
        source_leg = session.legs[call_id]
        assert source_leg.sip_call_id == call_id and source_leg.driver.current()
        caller_request = caller_invites[-1]
        caller_offer = caller_request.body
        assert caller_request.header('Call-ID') == call_id
        assert source_leg.driver.media_source().invite.remote_sdp == caller_offer
        assert b'x-voip-stack' not in caller_offer
        assert {fmt.sample_rate for fmt in sdp.offered_pcm_formats(caller_offer)} >= {16000, 48000}
        assert re.search(rb'^a=ptime:10\r?$', caller_offer, re.MULTILINE)
        assert caller.dialog.recv_format.frame_ms == 10
        relay = lab.calls.resource_for(session.call_id, 'relay')
        if has_video:
            assert caller.dialog.local_video_direction == direction
            video = relay.video_relay
            assert video is not None and not video.transcoding
            assert not lab.runtime.media.transcoders
            from io import BytesIO
            from PIL import Image
            encoded = BytesIO()
            Image.new('RGB', (160, 120), (230, 15, 10)).save(encoded, format='JPEG', subsampling=2)
            frame = encoded.getvalue()
            for can_send, sender, receiver, port, ssrc in (
                (direction != 'recvonly', source_video, sink_video, video.left_port, 0x1234),
                (direction != 'sendonly', sink_video, source_video, video.right_port, 0x5678),
            ):
                if not can_send:
                    continue
                packets = list(video_rtp.packetize_jpeg(frame, payload_type=26,
                    sequence=19, timestamp=90000, ssrc=ssrc))
                for packet in packets:
                    await lab.hass.loop.sock_sendto(sender, rtp.build_packet(packet), ('127.0.0.1', port))
                decoder = video_rtp.JpegDepacketizer()
                received, decoded = [], None
                async with asyncio.timeout(2):
                    while decoded is None:
                        raw = await lab.hass.loop.sock_recv(receiver, 65535)
                        if len(raw) < 12 or raw[0] >> 6 != 2:
                            continue
                        packet = rtp.parse_packet(raw)
                        received.append(packet.payload)
                        decoded = decoder.push(packet)
                assert received == [packet.payload for packet in packets]
                assert video_rtp.jpeg_dimensions(decoded.data) == (160, 120)
                pixel = Image.open(BytesIO(decoded.data)).convert('RGB').getpixel((80, 60))
                assert pixel[0] > 180 and pixel[1] < 60 and pixel[2] < 60
            assert video.transcoded_output_packets == 0
        else:
            assert relay.video_relay is None
    finally:
        (tmp_path / 'caller-invite-wire.json').write_text(json.dumps([
            {'call_id': request.header('Call-ID'), 'cseq': request.header('CSeq'),
             'uri': request.uri, 'body': request.body.decode(errors='replace')}
            for request in caller_invites], indent=2))
        if caller.dialog is not None:
            caller.bye()
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, 'test_done'))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        for transport in transports:
            transport.close()
        for sock in sockets:
            sock.close()
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize('video_enabled', [False, True])
async def test_registered_sip_account_preserves_configured_video_policy_without_discovery(lab, video_enabled):
    """An absent peer must not erase the real account's explicit media policy."""
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.pbx.plan.peer_media_profile import peer_video_codec
    from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_data, sip_account_phone_data
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.configuration.store import config_entry

    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_SIP_VIDEO: True})
    data = sip_account_phone_data({'username': 'manual-policy', 'password': 'fixture-only'})
    data['video_enabled'] = video_enabled
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type='phone',
        title='manual-policy', unique_id='phone:manual-policy', data=data))
    endpoint = endpoint_from_data(entry, data)
    lab.runtime.endpoints.register(endpoint)
    rows = compose_directory_entries(lab.hass, [], [RosterEntry(
        id=endpoint.username, sip_uri='sip:opaque-manual@127.0.0.1:41000',
        metadata={'registered': True, 'sip_transport': 'udp'},
    )])
    row = next(row for row in rows if row.id == endpoint.username)
    assert endpoint.supports('video') is video_enabled
    assert row.metadata.get('configured_video_enabled') is (None if video_enabled else False)
    assert peer_video_codec(None, row) == (None if video_enabled else '')
