"""Real RTP codec continuity and the card's existing SIP source acquisition."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from .browser_document_test_inputs import connect_browser
from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
from dataclasses import replace
import math
import socket
import struct
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.ha.media import media_ports
from custom_components.voip_stack.drivers.ws.audio_ws_frames import DeferredAudioFrames as DeferredAudioFrames
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.audio_pcm import PcmFrameConverter as PcmFrameConverter
from custom_components.voip_stack.core.rtp_payload import RtpPayloadEncoder
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
from custom_components.voip_stack.ha.media.media_connections import PreparedMediaConnection
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver
from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer, SipRtpRelay
from .test_browser_pcm_edge_ha import WebSocketBoundary
from .test_queue_call_ha import queue_lab as queue_lab, wait_until
from .test_trunk_calls_ha import trunks as trunks, lab as lab

from .permanent_media_support import make_audio_leg

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("control", ["", "source", "ambiguous", "claims-only"], ids=["no-card", "legacy-control", "ambiguous", "claims-only"])
async def test_source_selection_requires_an_actual_participation(queue_lab, control):
    from custom_components.voip_stack.pbx.bridge.participation import select_participant
    runtime = queue_lab
    session = runtime.calls.upsert("capture-admission", owner="ha_softphone", state="in_call")
    try:
        if control in {"ambiguous", "claims-only"}:
            for identity in ("capture-card-a", "capture-card-b"):
                runtime.runtime.endpoints.register(PhoneEndpoint(endpoint_id=identity,
                    name=identity, kind=EndpointKind.BROWSER, availability="available"))
                runtime.calls.claim_endpoint(session.call_id, identity, role="destination")
                if control == "ambiguous":
                    runtime.calls.observe_leg(session.call_id, f"browser:{identity}",
                        kind=LegKind.BROWSER, role="ha_softphone", projects_account=True, endpoint_id=identity, state="in_call")
        elif control:
            runtime.runtime.endpoints.update(control, kind=EndpointKind.ESPHOME)
            runtime.calls.claim_endpoint(session.call_id, control, role="caller")
        resources, legs = tuple(session.resources), dict(session.legs)
        with pytest.raises(RuntimeError, match="unique selected participation"):
            select_participant(session)
        assert tuple(session.resources) == resources and dict(session.legs) == legs
    finally:
        await runtime.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))


def tone(fmt, *, offset=0):
    samples = [round(10000 * math.sin(2 * math.pi * 650 * (offset + i) / fmt.sample_rate))
               for i in range(fmt.nominal_frame_samples)]
    return b"".join(struct.pack("<h", sample) * fmt.channels for sample in samples)


@pytest.mark.parametrize("fmt", [sdp.RtpPcmFormat(110, "L16", 16000, 1, 20),
    sdp.RtpPcmFormat(9, "G722", 8000, 1, 20), sdp.RtpPcmFormat(111, "OPUS", 48000, 2, 20)],
    ids=["L16", "G722", "Opus"])
async def test_connection_preserves_actual_stateful_codecs_and_retargets_only_pcm_consumer(lab, fmt):
    """The native codec and receive sequence continue while the PCM sink changes."""
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    browser_output = AudioFormat(48000, "s16le", 2, 10)
    capture = AudioFormat(48000, "s16le", 1, 10)
    owner = make_audio_leg(RtpPeer("127.0.0.1", peer.getsockname()[1], fmt.payload_type,
        fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt,
        inbound_rtp_formats=(fmt,), outbound_rtp_formats=(fmt,)))
    session = lab.calls.upsert(owner.contract.call_id, owner="ha_softphone", state="in_call",
        caller="codec-peer", callee="application")
    assert lab.calls.observe_leg(session.call_id, owner.contract.call_id,
        kind=LegKind.SIP, role="caller", state="in_call")
    canonical = lab.calls.attach_leg_media(session.call_id, owner.contract.call_id, "audio", owner)
    descriptors = (owner.stream.rtp_socket.fileno(), owner.stream.rtcp_socket.fileno())
    receiver, encoder = owner.receiver, owner.encoder
    reference, remote = RtpAudioReceiver(fmt), RtpPayloadEncoder(fmt)
    owner.sender.sequence, owner.sender.timestamp, owner.sender.ssrc = 501, 123456, 0x102030
    media = bind_local_call_media(
        lab.hass, invite=owner.contract, port=owner, reservation=None,
        session_id=owner.contract.call_id, leg_id=owner.contract.call_id, on_complete=lambda _reason: None,
    )
    old = owner.connect_pcm("browser", lambda *_: None, browser_output)
    try:
        encoder.encode(tone(encoder.input_format))
        assert owner.send_pcm(tone(capture), capture) == 0
        pending_input = owner.tx_inputs
        assert owner.has_pending_pcm and owner.pending_native_pcm_bytes == len(tone(capture))
        for index in range(4):
            packet = rtp.RtpPacket(fmt.payload_type, 100 + index, index * fmt.rtp_timestamp_step,
                0x998877, remote.encode(tone(fmt.audio_format, offset=index * fmt.audio_format.nominal_frame_samples)))
            owner.receive_rtp(rtp.build_packet(packet), ("127.0.0.1", peer.getsockname()[1]))
            reference.decode_rtp(packet, normalize_frames=True)
        native_decoder, native_encoder = receiver._decoders[fmt.payload_type], encoder._codec
        admission, sender = receiver.receive_state, owner.sender
        await media.prepare()
        assert old.current
        media.commit()
        assert lab.calls.get_leg_media(session.call_id, owner.contract.call_id) is canonical
        assert canonical.audio is owner
        assert (owner.stream.rtp_socket.fileno(), owner.stream.rtcp_socket.fileno()) == descriptors
        assert not old.current and media.decoder is receiver and media.encoder is encoder
        assert receiver._decoders[fmt.payload_type] is native_decoder and encoder._codec is native_encoder
        assert receiver.receive_state is admission and receiver.source_ssrc == 0x998877
        assert receiver.output_pcm == fmt.audio_format and encoder.input_format == fmt.audio_format
        assert media._attachment.converter.src == fmt.audio_format
        assert media._attachment.converter.dst == AudioFormat(16000, "s16le", 1, 20)
        assert media.rtp_source is sender and sender.clock_rate == fmt.rtp_clock_rate
        assert (sender.sequence, sender.timestamp, sender.ssrc) == (501, 123456, 0x102030)
        # The retired browser's incomplete TX frame remains with that consumer;
        # it cannot leak into the application's first outgoing audio quantum.
        assert owner.tx_converter is None
        assert not owner.has_pending_pcm and owner.tx_inputs is not pending_input
        for index in range(4, 8):
            packet = rtp.RtpPacket(fmt.payload_type, 100 + index, index * fmt.rtp_timestamp_step,
                0x998877, remote.encode(tone(fmt.audio_format, offset=index * fmt.audio_format.nominal_frame_samples)))
            actual = receiver.decode_rtp(packet, normalize_frames=True)
            expected = reference.decode_rtp(packet, normalize_frames=True)
            assert actual == expected and any(any(frame) for frame in actual)
        assert receiver._decoders[fmt.payload_type] is native_decoder and encoder._codec is native_encoder
    finally:
        await media.stop()
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))
        assert owner.stream.closed
        remote.close()
        reference.close()
        peer.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("incoming", [False, True], ids=["UAC", "UAS"])
@pytest.mark.parametrize("attached", [False, True], ids=["noWS", "activeWS"])
async def test_permanent_source_stages_connections_on_same_udp_leg_and_closes_once(queue_lab, hass_admin_user, incoming, attached):
    """The common membership commit retains the real SIP dialog and media."""
    from contextlib import AsyncExitStack
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.pbx.bridge.membership import MembershipChange
    from custom_components.voip_stack.pbx.bridge.participation import select_participant
    from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
    from custom_components.voip_stack.pbx.bridge.media_leg import StaleMediaConnection
    from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
    from custom_components.voip_stack.core.sip import parse_sip_uri
    from .document_media_test_inputs import connected_document, document_context
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.store import config_entry

    runtime = queue_lab
    card = PhoneEndpoint(endpoint_id="owned-source-card", username="owned-source-card", name="Source card",
        device_id="owned-source-device", kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "dtmf"}))
    document_id = "owned-source-browser"
    runtime.runtime.endpoints.register(card)
    entity = er.async_get(runtime.hass).async_get_or_create("event", "voip_stack", "owned-source-call",
        config_entry=config_entry(runtime.hass), suggested_object_id="owned_source_call")
    runtime.runtime.endpoints.update(card.endpoint_id, entity_ids=(entity.entity_id,))
    connect_browser(runtime.runtime, card.endpoint_id, document_id=document_id, user_id=hass_admin_user.id)
    runtime.roster.append(RosterEntry(card.username, name=card.name,
        metadata={"local_ha": True, "endpoint_id": card.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    prepared = command = None
    destination = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    destination.bind(("127.0.0.1", 0))
    destination.setblocking(False)
    source_client = None
    try:
        async with AsyncExitStack() as stack:
            context = document_context(runtime.runtime, card.endpoint_id, document_id)
            if incoming:
                source_client, audio = await runtime.caller()
                assert await source_client.invite(target=card.username, remote_host="127.0.0.1",
                    remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3) == "ringing"
                call_id = source_client.dialog_ids.call_id
                command = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "answer", {
                    "device_id": card.device_id, "call_id": call_id, "media_client_id": document_id},
                    blocking=True, context=context))
            else:
                call_id = ""
                command = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "call", {
                    "device_id": card.device_id, "destination": "bedroom0", "media_client_id": document_id},
                    blocking=True, context=context))
                audio = runtime.phones[0].rtp_socket
            document = await stack.enter_async_context(connected_document(runtime, card.endpoint_id,
                document_id, call_id=call_id, command=command))
            await asyncio.wait_for(command, 3)
            call_id = document.media.call_id
            if source_client is not None:
                assert await source_client.wait_for_final(timeout=3) == "in_call"
            await wait_until(lambda: runtime.calls.get_session(call_id).state == "in_call")
            session = runtime.calls.get_session(call_id)
            operator = find_document_participant(session, card.endpoint_id)
            retained = select_participant(session, peer_of=operator.leg_id)
            driver = retained.driver
            source = await driver.acquire_source()
            owner = source.audio_leg
            original_media = (owner.receiver, owner.encoder, owner.sender, owner.stream.rtp_socket,
                owner.stream.rtcp_socket, owner.local_port)
            descriptor = browser_media_descriptor(runtime.calls, call_id, card.endpoint_id,
                document_id=document_id)
            fmt = source.invite.recv_format
            def packet(index):
                return rtp.build_packet(rtp.RtpPacket(fmt.payload_type, 100 + index,
                    index * fmt.rtp_timestamp_step, 0x552299,
                    struct.pack(f"!{fmt.audio_format.nominal_frame_samples}h", *([1700] * fmt.audio_format.nominal_frame_samples))))
            if attached:
                await runtime.hass.loop.sock_sendto(audio, packet(0), ("127.0.0.1", owner.local_port))
                await document.receive_signal()
                assert owner.receiver.source_ssrc == 0x552299
            else:
                await stack.aclose()
            target = SipInvite(source_host="127.0.0.1", source_port=5060,
                request_uri=parse_sip_uri("sip:target@127.0.0.1"), caller_uri=parse_sip_uri("sip:peer@127.0.0.1"),
                target="target", caller="peer", call_id="independent-media-target", cseq="1 INVITE",
                remote_sdp=b"", send_format=source.invite.send_format, recv_format=source.invite.recv_format,
                send_formats=source.invite.send_formats, recv_formats=source.invite.recv_formats,
                remote_rtp_host="127.0.0.1", remote_rtp_port=destination.getsockname()[1])
            assert runtime.calls.observe_leg(call_id, target.call_id, kind=LegKind.SIP, role="candidate",
                state="ringing", sip_call_id=target.call_id)
            target_leg = session.legs[target.call_id]
            target_leg.driver.bind_incoming_contract(target)
            change = MembershipChange(session.control, operator)
            async def prepare():
                return await prepare_participant_connection(session, driver,
                    target_leg.driver, membership_change=change)
            prepared = await prepare()
            assert not change.committed and card.endpoint_id in session.endpoint_claims
            assert browser_media_descriptor(runtime.calls, call_id, card.endpoint_id, document_id=document_id) is descriptor
            if not attached:
                original_attachment = owner.attachment
                late = owner.connect_pcm("late consumer", lambda *_: None)
                try:
                    with pytest.raises(StaleMediaConnection):
                        prepared.validate()
                    assert not change.committed and card.endpoint_id in session.endpoint_claims
                finally:
                    assert late.restore_previous(original_attachment)
            await prepared.rollback()
            assert not change.committed and operator is find_document_participant(session, card.endpoint_id)
            assert browser_media_descriptor(runtime.calls, call_id, card.endpoint_id, document_id=document_id) is descriptor
            prepared = await prepare()
            relay = prepared.commit()
            await prepared.complete()
            assert prepared.receipt.current and change.committed
            assert retained.driver is driver and driver.current()
            assert card.endpoint_id not in session.endpoint_claims
            assert browser_media_descriptor(runtime.calls, call_id, card.endpoint_id, document_id=document_id) is None
            assert not relay.left_transport.is_closing()
            assert (owner.receiver, owner.encoder, owner.sender, owner.stream.rtp_socket,
                owner.stream.rtcp_socket, owner.local_port) == original_media
            if attached:
                await asyncio.wait_for(document.owner.released.wait(), 3)
                assert relay.left_decoder.source_ssrc == 0x552299
            await runtime.hass.loop.sock_sendto(audio, packet(1), ("127.0.0.1", owner.local_port))
            async with asyncio.timeout(3):
                while True:
                    received = rtp.parse_packet(await runtime.hass.loop.sock_recv(destination, 4096))
                    if any(received.payload):
                        break
            assert received.payload_type == target.send_format.payload_type
            assert session.live and len([item for item in session.resources if item.name.startswith("relay:")]) == 1
            await runtime.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, "test_complete"))
            await wait_until(lambda: not runtime.calls.sessions)
            assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if prepared is not None:
            await prepared.rollback()
        if command is not None and not command.done():
            command.cancel()
            await asyncio.gather(command, return_exceptions=True)
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        destination.close()


def test_receiver_retarget_carries_partial_native_pcm_without_reinterpreting_48k():
    fmt = sdp.RtpPcmFormat(110, "L16", 16000, 1, 20)
    receiver = RtpAudioReceiver(fmt, output_pcm=AudioFormat(48000, "s16le", 2, 10))
    output = []
    try:
        def packet(sequence, start, samples):
            values = [round(10000 * math.sin(2 * math.pi * 650 * (start + i) / 16000)) for i in range(samples)]
            return rtp.RtpPacket(110, sequence, start, 0x123456, struct.pack(f"!{samples}h", *values))
        assert receiver.decode_rtp(packet(1, 0, 160), normalize_frames=True) == []
        native = receiver._decoders[110]
        admission = receiver.receive_state
        previous_output = receiver.output_pcm
        ready, commit = receiver.prepare_retarget_output(fmt.audio_format)
        assert receiver.output_pcm == previous_output
        commit()
        output.extend(ready)
        output.extend(receiver.decode_rtp(packet(2, 160, 320), normalize_frames=True))
        output.extend(receiver.decode_rtp(packet(3, 480, 160), normalize_frames=True))
        assert [len(frame) for frame in output] == [640, 640]
        assert receiver._decoders[110] is native and receiver.receive_state is admission
        assert receiver.output_pcm == fmt.audio_format and receiver.source_ssrc == 0x123456
        assert receiver._next_timestamp == 640
        samples = struct.unpack("<640h", b"".join(output))
        stable = samples[160:]
        def power(frequency):
            return abs(sum(value * complex(math.cos(2 * math.pi * frequency * i / 16000),
                math.sin(2 * math.pi * frequency * i / 16000)) for i, value in enumerate(stable)))
        assert power(650) > 8 * max(power(450), power(900))
    finally:
        receiver.close()


@pytest.mark.parametrize("owner", ["application", "relay"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_audio_preparation_does_not_acquire_or_close_source(hass, socket_enabled, monkeypatch, owner, cancel):
    """A failing prepared consumer leaves the native decoder and current sink usable."""
    from custom_components.voip_stack.drivers.sip import audio_media_leg
    from .plan_test_inputs import close_plan, plan_runtime
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    output = AudioFormat(48000, "s16le", 1, 10)
    permanent = make_audio_leg(RtpPeer("127.0.0.1", peer.getsockname()[1], fmt.payload_type,
        fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt))
    reference = RtpAudioReceiver(fmt)
    receiver, encoder = permanent.receiver, permanent.encoder
    queue = asyncio.Queue()
    current = permanent.connect_pcm("browser", lambda pcm, _fmt: queue.put_nowait(pcm), output)
    source = tone(fmt.audio_format)
    packet = rtp.RtpPacket(96, 1, 0, 12345,
        b"".join(source[index:index + 2][::-1] for index in range(0, len(source), 2)))
    permanent.receive_rtp(rtp.build_packet(packet), ("127.0.0.1", peer.getsockname()[1]))
    reference.decode_rtp(packet, normalize_frames=True)
    queued = tuple(queue._queue)
    native_decoder, native_encoder = receiver._decoders[96], encoder._codec
    other = None
    application_host = None
    if owner == "application":
        application_host = plan_runtime(hass, ())
        calls = application_host.calls
        call_id = permanent.contract.call_id
        calls.upsert(call_id, state="in_call", owner="router")
        assert calls.observe_leg(call_id, call_id, kind=LegKind.SIP, role="caller", state="in_call")
        calls.attach_leg_media(call_id, call_id, "audio", permanent)
        successor = bind_local_call_media(
            hass, invite=permanent.contract, port=permanent, reservation=None,
            session_id=permanent.contract.call_id, leg_id=permanent.contract.call_id, on_complete=lambda _reason: None,
        )
        def fail_conversion(*_args, **_kwargs):
            if cancel:
                raise asyncio.CancelledError()
            raise RuntimeError("injected PCM preparation failure")
        patch_target, attribute = audio_media_leg, "_consumer_converter"
    else:
        target = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
        other = make_audio_leg(RtpPeer("127.0.0.1", peer.getsockname()[1], target.payload_type,
            target.audio_format, rtp_format=target, send_rtp_format=target))
        successor = SipRtpRelay(left_media=permanent, right_media=other)
        def fail_conversion(*_args, **_kwargs):
            if cancel:
                raise asyncio.CancelledError()
            raise RuntimeError("injected destination preparation failure")
        patch_target, attribute = other, "prepare_consumer"
    conversion = Mock(side_effect=fail_conversion)
    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(patch_target, attribute, conversion)
            with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
                await successor.prepare()
        conversion.assert_called_once()
        await successor.stop()
        assert current.current and receiver.output_pcm == fmt.audio_format
        assert receiver._decoders[96] is native_decoder and encoder._codec is native_encoder
        assert tuple(queue._queue) == queued
        assert not permanent.transport.is_closing()
        packet = replace(packet, sequence=2, timestamp=320)
        assert receiver.decode_rtp(packet, normalize_frames=True) == reference.decode_rtp(packet, normalize_frames=True)
        assert encoder.encode(tone(encoder.input_format))
    finally:
        await successor.stop()
        await permanent.close()
        if other is not None:
            await other.close()
        reference.close()
        peer.close()
        if application_host is not None:
            await close_plan(application_host)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_public_uac_transfer_to_browser_keeps_real_sip_peer_and_duplex_audio(queue_lab, monkeypatch, hass_admin_user):
    """Public call/transfer/answer retain the permanent UAC and native document media."""
    from contextlib import AsyncExitStack
    from aiohttp import WSMsgType
    from types import SimpleNamespace
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.pbx.bridge.participation import select_participant
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from .document_media_test_inputs import connected_document, document_context

    runtime = queue_lab
    operator = PhoneEndpoint(endpoint_id="uac-transfer-operator", username="uac-transfer-operator",
        name="UAC operator", device_id="uac-operator-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    recipient = PhoneEndpoint(endpoint_id="uac-transfer-recipient", username="uac-transfer-recipient",
        name="UAC recipient", device_id="uac-recipient-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    documents = {operator.endpoint_id: "uac-operator-client", recipient.endpoint_id: "uac-recipient-client"}
    for endpoint in (operator, recipient):
        runtime.runtime.endpoints.register(endpoint)
        entity = er.async_get(runtime.hass).async_get_or_create("event", "voip_stack", endpoint.endpoint_id,
            config_entry=config_entry(runtime.hass), suggested_object_id=endpoint.endpoint_id)
        runtime.runtime.endpoints.update(endpoint.endpoint_id, entity_ids=(entity.entity_id,))
        connect_browser(runtime.runtime, endpoint.endpoint_id,
            document_id=documents[endpoint.endpoint_id], user_id=hass_admin_user.id)
        runtime.roster.append(RosterEntry(endpoint.username, name=endpoint.name,
            metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    phone = runtime.phones[0]
    received_refers = []
    original_receive = phone.datagram_received
    def receive(raw, address):
        message = sip.parse_message(raw)
        if message.method == "REFER":
            received_refers.append(message)
            phone.transport.sendto(sip.build_uas_response(message, 405, "Method Not Allowed"), address)
        else:
            original_receive(raw, address)
    monkeypatch.setattr(phone, "datagram_received", receive)
    commands = []
    try:
        async with AsyncExitStack() as stack:
            operator_context = document_context(runtime.runtime, operator.endpoint_id, documents[operator.endpoint_id])
            originate = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "call", {
                "device_id": operator.device_id, "destination": "bedroom0",
                "media_client_id": documents[operator.endpoint_id]}, blocking=True, context=operator_context))
            commands.append(originate)
            operator_document = await stack.enter_async_context(connected_document(runtime,
                operator.endpoint_id, documents[operator.endpoint_id], command=originate))
            await asyncio.wait_for(originate, 3)
            call_id = operator_document.media.call_id
            await wait_until(lambda: runtime.calls.get_session(call_id).state == "in_call")
            session = runtime.calls.get_session(call_id)
            await wait_until(lambda: session.artifacts.forward_claim is None)
            operator_leg = find_document_participant(session, operator.endpoint_id)
            retained = select_participant(session, peer_of=operator_leg.leg_id)
            client, driver, native_audio = retained.dialog, retained.driver, retained.media.audio
            original_dialog, original_port = client.dialog, native_audio.local_port
            original_media = (native_audio.receiver, native_audio.encoder, native_audio.sender,
                native_audio.stream.rtp_socket, native_audio.stream.rtcp_socket)
            transfer = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "transfer", {
                "device_id": operator.device_id, "call_id": call_id, "expected_generation": session.generation, "destination": recipient.username},
                blocking=True, return_response=True, context=operator_context))
            commands.append(transfer)
            async with asyncio.timeout(2):
                while runtime.runtime.softphones.get(recipient.endpoint_id, {}).get("state") != "ringing":
                    if transfer.done():
                        pytest.fail(f"Transfer ended before offering the document: {await transfer}")
                    await asyncio.sleep(0)
            recipient_context = document_context(runtime.runtime, recipient.endpoint_id, documents[recipient.endpoint_id])
            answer = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "answer", {
                "device_id": recipient.device_id, "call_id": call_id,
                "media_client_id": documents[recipient.endpoint_id]}, blocking=True, context=recipient_context))
            commands.append(answer)
            document = await stack.enter_async_context(connected_document(runtime, recipient.endpoint_id,
                documents[recipient.endpoint_id], call_id=call_id, command=answer))
            await asyncio.wait_for(answer, 3)
            response = await asyncio.wait_for(transfer, 8)
            assert response["success"], response
            assert not received_refers and len(phone.invites) == 1
            assert client.dialog is original_dialog and sip_calls.source_sip_client_for(runtime.calls, call_id) is client
            assert retained.driver is driver and driver.current() and retained.media.audio is native_audio
            assert operator.endpoint_id not in session.endpoint_claims and recipient.endpoint_id in session.endpoint_claims
            assert runtime.calls.resource_for(call_id, "owned_sip_source") is None
            assert native_audio.local_port == original_port and not native_audio.transport.is_closing()
            assert (native_audio.receiver, native_audio.encoder, native_audio.sender,
                native_audio.stream.rtp_socket, native_audio.stream.rtcp_socket) == original_media
            await asyncio.wait_for(operator_document.owner.released.wait(), 3)
            wire = client.dialog.recv_format
            for index in range(12):
                count = wire.audio_format.nominal_frame_samples
                payload = struct.pack(f"!{count}h", *([2310] * count))
                await runtime.hass.loop.sock_sendto(phone.rtp_socket, rtp.build_packet(rtp.RtpPacket(
                    wire.payload_type, 200 + index, index * wire.rtp_timestamp_step, 0x810055, payload)),
                    ("127.0.0.1", native_audio.local_port))
                await asyncio.sleep(wire.frame_ms / 1000)
            received = await document.receive_signal()
            while not document.socket.audio.empty():
                candidate = document.socket.audio.get_nowait()
                if any(candidate):
                    received = candidate
            assert all(abs(value - 2310) <= 1 for value in struct.unpack(f"<{len(received)//2}h", received)[-64:])
            capture = parse_audio_format_token(document.socket.contracts[-1]["tx_format"])
            async def capture_tone():
                loop = asyncio.get_running_loop()
                deadline = loop.time()
                frame = encode_audio_frame(struct.pack("<h", -1230) * (capture.nominal_frame_bytes // 2))
                while True:
                    # Dispatch from the simulated audio device can arrive late on the HA event loop.
                    await asyncio.sleep(.005)
                    document.socket.incoming.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=frame))
                    deadline += capture.frame_ms / 1000
                    await asyncio.sleep(max(0, deadline - loop.time()))

            sent_format = client.dialog.send_format
            assert (sent_format.payload_type, sent_format.encoding, sent_format.sample_rate,
                sent_format.channels, sent_format.frame_ms) == (100, "L16", 16000, 1, 20)
            steady = []
            capture_task = asyncio.create_task(capture_tone())
            commands.append(capture_task)
            try:
                async with asyncio.timeout(3):
                    while len(steady) < 6:
                        packet = rtp.parse_packet((await phone.audio.get())[0])
                        # Capture starts between RTP ticks; its first nonzero
                        # packet may contain the partial leading quantum. Keep
                        # the input running until 120 ms of complete audio is
                        # measured, within the original three-second bound.
                        if (packet.payload_type != 100 or len(packet.payload) != 640
                                or not all(abs(value + 1230) <= 1 for value in
                                    struct.unpack("!320h", packet.payload))):
                            steady.clear()
                            continue
                        if steady and (packet.ssrc != steady[-1].ssrc
                                or ((packet.sequence - steady[-1].sequence) & 0xFFFF) != 1
                                or ((packet.timestamp - steady[-1].timestamp) & 0xFFFFFFFF) != 320):
                            steady.clear()
                        steady.append(packet)
            finally:
                capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            assert steady[0].ssrc == native_audio.sender.ssrc
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": recipient.device_id, "call_id": call_id}, blocking=True, context=recipient_context)
            await wait_until(lambda: not runtime.calls.sessions)
            await asyncio.wait_for(document.worker, 3)
            assert document.owner.released.is_set() and not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        for task in commands:
            if not task.done():
                task.cancel()
        await asyncio.gather(*commands, return_exceptions=True)
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
