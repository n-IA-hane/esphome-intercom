"""Slots share the call session's cleanup and arbitrate pickup atomically."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests import media_negotiation_inputs as media_inputs

from custom_components.voip_stack.core.media import sockets as media_sockets

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from


from custom_components.voip_stack.drivers.sip.media_stream import MediaStream

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.park import ParkingLot, ParkingError
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


def prepared_video_candidate(peer, call_id, *, source_client=None):
    """Let the mocked signaling owner return a canonical committed SIP DTO."""
    from custom_components.voip_stack.core import sdp, sip
    from custom_components.voip_stack.drivers.sip.sip_client import SipDialog
    from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite

    audio = sdp.RtpPcmFormat(96, "L16", 8000, 1, 20)
    fields = dict(call_id=call_id, send_format=audio, recv_format=audio,
        remote_rtp_host=peer.host, remote_rtp_port=41000,
        video_format=peer.video_format, local_video_format=peer.recv_format,
        remote_video_rtp_host=peer.host, remote_video_rtp_port=peer.port,
        remote_video_rtcp_host=peer.rtcp_host, remote_video_rtcp_port=peer.rtcp_port,
        remote_video_connection_held=peer.connection_held)
    if source_client is not None:
        return SipDialog(target="source", remote_host=peer.host, remote_sip_port=5060,
            local_rtp_port=43000, local_uri="sip:pbx@127.0.0.1",
            remote_uri=f"sip:source@{peer.host}", **fields)
    body = media_inputs.build_offer_directional("127.0.0.1", peer.host, 41000,
        [audio.audio_format], [audio.audio_format], send_rtp_formats=(audio,),
        recv_rtp_formats=(audio,), video_port=peer.port, video_formats=(peer.video_format,),
        video_direction=peer.video_format.direction)
    return SipInvite(source_host=peer.signaling_host or peer.host, source_port=5060,
        request_uri=sip.parse_sip_uri("sip:pbx@127.0.0.1"),
        caller_uri=sip.parse_sip_uri(f"sip:source@{peer.host}"), target="pbx", caller="source",
        cseq="1 INVITE", remote_sdp=body.encode(), **fields)


@pytest.fixture
async def av_transaction_owner(hass, monkeypatch, socket_enabled):
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.composition import parking
    from custom_components.voip_stack.ha.media import bridge_media_updates
    from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.media.media_ports import acquire_media_stream, attach_leg_media
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay
    from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay, VideoRtpPeer
    from custom_components.voip_stack.core.sdp import RtpVideoFormat
    from .sip_peer_sockets import bind_media_pair

    owner = CallRegistry()
    owner.activate()
    runtime = VoipStackRuntime({'rtp_port': 43000}, {}, {}, EndpointRegistry(), None, sip=owner)
    entry = MockConfigEntry(domain='voip_stack', data={})
    entry.runtime_data = runtime
    entry.add_to_hass(hass)
    from custom_components.voip_stack.ha.composition.driver_composition import compose_leg_drivers
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    for name in ('caller', 'callee'):
        runtime.endpoints.register(PhoneEndpoint(endpoint_id=name, name=name,
            kind=EndpointKind.SIP_ACCOUNT, availability='available'))
    owner._bind_endpoint_registry(runtime.endpoints)
    compose_leg_drivers(hass, runtime)
    original = owner.upsert('transaction-original', state='in_call', owner='bridge', caller='Caller', callee='Receiver',
        source_endpoint_id='caller', dest_endpoint_id='callee')
    for name, role in (('caller', 'source'), ('callee', 'destination')):
        owner.claim_endpoint(original.call_id, name, role=role)
    audio_legs, video_streams = [], []
    peers = [VideoRtpPeer('127.0.0.1', port, port + 1,
        RtpVideoFormat(payload_type=103, encoding='H264')) for port in (44000, 45000)]
    for (wire_id, role), peer in zip(((original.call_id, 'caller'), ('transaction-destination', 'callee')), peers, strict=True):
        client = SipCallClient(call_id=wire_id, local_ip='127.0.0.1', local_name=role,
            local_sip_port=0, local_rtp_port=0)
        client.dialog_ids.local_tag = f'local-{role}'
        client.dialog_ids.remote_tag = f'remote-{role}'
        client.dialog = prepared_video_candidate(peer, wire_id, source_client=True)
        # Signaling I/O is outside this fixture; media attachment still uses the live client.
        client.terminate = AsyncMock()
        sip_calls.attach_sip_client(owner, original.call_id, wire_id, client,
            role=role, state='in_call', endpoint_id=role)
        for kind in ('audio', 'video'):
            data, control = bind_media_pair()
            stream = acquire_media_stream(hass, data.getsockname()[1], rtp_socket=data, rtcp_socket=control)
            if kind == 'audio':
                audio = AudioMediaLeg(client.dialog, stream)
                audio_legs.append(audio)
                attach_leg_media(hass, original.call_id, wire_id, kind, audio)
                client.dialog.local_rtp_port = stream.local_port
            else:
                attach_leg_media(hass, original.call_id, wire_id, kind, stream)
                video_streams.append(stream)
                client.dialog.local_video_rtp_port = stream.local_port
    owner.set_bridge_link(original.call_id, 'transaction-destination')
    relay = SipRtpRelay(left_media=audio_legs[0], right_media=audio_legs[1])
    video = SipVideoRtpRelay(left=peers[0], right=peers[1],
        left_stream=video_streams[0], right_stream=video_streams[1])
    relay.attach_video_relay(video)
    await relay.start()
    await video.start()
    owner.attach_relay(original.call_id, relay)
    lot = ParkingLot(('701',))
    monkeypatch.setattr(parking, 'get_parking_lot', lambda _: lot)
    monkeypatch.setattr(parking, 'parking_settings', lambda _: {
        'timeout': 180, 'hold_media': '', 'return_destination': '', 'return_timeout': None,
    })
    monkeypatch.setattr(bridge_media_updates, 'call_registry', lambda _: owner)
    try:
        yield SimpleNamespace(hass=hass, runtime=runtime, owner=owner, original=original,
            relay=relay, video=video, lot=lot)
    finally:
        for session in tuple(owner.sessions.values()):
            await session.terminate(legacy_intent_from(TerminationIntent, 'fixture_cleanup'))


def application_source(state, side='left'):
    from custom_components.voip_stack.drivers.sip.application_source import application_source_from_client
    from custom_components.voip_stack.ha.media.media_connections import LocalMediaEndpoint
    wire = state.original.call_id if side == 'left' else 'transaction-destination'
    client = state.original.legs[wire].dialog
    invite = application_source_from_client(client, call_id=state.original.call_id,
        caller=state.original.caller, allow_video=True)
    return LocalMediaEndpoint(state.hass, state.original.call_id, wire,
        getattr(state.relay, side + '_media'), invite)


@pytest.mark.parametrize('origin', ['caller', 'callee'])
async def test_parking_goal_and_slot_are_released_when_cleanup_raises(av_transaction_owner, monkeypatch, origin):
    from custom_components.voip_stack.ha.composition import parking
    from custom_components.voip_stack.ha.media import media_connections
    state = av_transaction_owner
    native = media_connections.LocalMediaEndpoint.prepare_application
    staged = []
    faults = []
    previous_legs = dict(state.original.legs)
    async def prepare(*args, **kwargs):
        prepared = await native(*args, **kwargs)
        staged.append(prepared)
        class FailedCandidate:
            media = prepared.media
            def validate(self):
                faults.append('cutover')
                raise RuntimeError('cutover rejected')
            def commit(self, **_kwargs):
                self.validate()
            async def rollback(self):
                await prepared.rollback()
                faults.append('cleanup')
                raise RuntimeError('cleanup observer failed')
        return FailedCandidate()
    monkeypatch.setattr(media_connections.LocalMediaEndpoint, 'prepare_application', prepare)
    with pytest.raises(RuntimeError, match='cleanup observer failed'):
        await parking.park_call(state.hass, state.original, origin)
    assert staged and staged[0].retired
    assert faults == ['cutover', 'cleanup']
    assert set(state.owner.sessions) == {state.original.call_id}
    assert not state.lot.calls and state.original.live
    assert state.original.retired_signaling_ids == frozenset()
    assert all(state.original.legs.get(identity) is leg and not leg.closed
        for identity, leg in previous_legs.items())
    assert all(not leg.dialog._closing and not leg.dialog._closed and not leg.dialog.terminate.called
        for leg in previous_legs.values())
    assert state.owner.resource_for(state.original.call_id, 'relay') is state.relay
    assert state.relay.connected
    assert all(stream.attachment.owner is state.video for stream in (state.video.left_stream, state.video.right_stream))


async def test_video_activation_failure_restores_both_original_media_consumers(av_transaction_owner, monkeypatch):
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection
    state = av_transaction_owner
    source = application_source(state)
    previous_audio, previous_video = source.audio_leg.attachment, state.video.left_stream.attachment
    prepared = await source.prepare_application(lambda _reason: None)
    native = VideoHoldConnection.activate
    def fail_after_activate(hold):
        native(hold)
        raise RuntimeError('video activation rejected')
    monkeypatch.setattr(VideoHoldConnection, 'activate', fail_after_activate)
    with pytest.raises(RuntimeError, match='video activation rejected'):
        prepared.commit()
    await prepared.rollback()
    assert source.audio_leg.attachment is previous_audio and previous_audio.current
    assert state.video.left_stream.attachment is previous_video and previous_video.current
    assert state.original.live and state.relay.connected


async def test_obsolete_application_rollback_does_not_detach_new_video_owner(av_transaction_owner):
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection
    state = av_transaction_owner
    source = application_source(state)
    previous_audio = source.audio_leg.attachment
    prepared = await source.prepare_application(lambda _reason: None)
    successor = VideoHoldConnection(state.video.left_stream)
    await successor.start()
    try:
        await prepared.rollback()
        assert successor.current and state.video.left_stream.attachment.owner is successor
        assert source.audio_leg.attachment is previous_audio and previous_audio.current
        assert state.original.live
    finally:
        successor.restore()
        await successor.stop()


async def test_cancelled_video_hold_keeps_previous_conversion_workers_alive(av_transaction_owner, monkeypatch):
    from custom_components.voip_stack.drivers.sip.sip_video_relay import _TranscodeGeneration
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection
    state = av_transaction_owner
    alive = set()
    class Worker:
        def __init__(self, side):
            self.side = side
            alive.add(self)
        async def async_close(self):
            alive.remove(self)
    workers = {side: Worker(side) for side in ('left', 'right')}
    state.video._transcode = _TranscodeGeneration({'left', 'right'}, workers, {}, {})
    entered = asyncio.Event()
    native = VideoHoldConnection.prepare
    async def pause(hold):
        await native(hold)
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(VideoHoldConnection, 'prepare', pause)
    source = application_source(state)
    tokens = source.audio_leg.attachment, state.video.left_stream.attachment
    pending = asyncio.create_task(source.prepare_application(lambda _reason: None))
    await asyncio.wait_for(entered.wait(), 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert alive == set(workers.values()) and state.video._transcode.transcoders == workers
    assert (source.audio_leg.attachment, state.video.left_stream.attachment) == tokens
    assert all(token.current for token in tokens) and state.original.live
    await state.video.stop()
    assert not alive


async def test_video_owner_validation_precedes_audio_consumer_cutover(av_transaction_owner):
    from custom_components.voip_stack.pbx.bridge.media_leg import StaleMediaConnection
    state = av_transaction_owner
    source = application_source(state, 'right')
    previous_audio, previous_video = source.audio_leg.attachment, state.video.right_stream.attachment
    prepared = await source.prepare_application(lambda _reason: None)
    successor = state.video.right_stream.prepare_consumer(object(), lambda *_args: None).commit()
    try:
        with pytest.raises(StaleMediaConnection):
            prepared.commit()
        assert source.audio_leg.attachment is previous_audio and previous_audio.current
        assert successor.current
        await prepared.rollback()
        assert successor.current
    finally:
        successor.restore_previous(previous_video)
@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"video": ("transfer_a", "transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("park_origin", ["callee", "caller"])
@pytest.mark.parametrize("pickup_fault", [False, True], ids=["pickup", "rollback-retry"])
@pytest.mark.parametrize("pickup_method", ["sip", "service"])
async def test_established_video_parking_reuses_source_and_resumes_on_another_phone(
    registered_phones, trunks, monkeypatch, tmp_path, park_origin, pickup_fault, pickup_method
):
    from collections import defaultdict
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot
    from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from .test_sip_phone_transfers_ha import assert_h264_color_bars

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    captured = defaultdict(list)
    original_activate = SipVideoRtpRelay.activate

    class CaptureTransport:
        def __init__(self, transport, key):
            self.transport, self.key = transport, key

        def sendto(self, raw, address):
            if len(captured[self.key]) < 512:
                captured[self.key].append(bytes(raw))
            self.transport.sendto(raw, address)

        def __getattr__(self, name):
            return getattr(self.transport, name)

    def observe_activate(relay):
        original_activate(relay)
        for key, transport in tuple(relay._transports.items()):
            if not key[1] and not isinstance(transport, CaptureTransport):
                relay._transports[key] = CaptureTransport(transport, (id(relay), key[0]))

    monkeypatch.setattr(SipVideoRtpRelay, "activate", observe_activate)
    caller, operator, picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(6):
            while not predicate():
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)

    await asyncio.to_thread(caller.dial, "transfer_b")
    await wait_for(lambda: any(s.state == "in_call" for s in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    source_id = session.call_id
    relay = runtime.calls.resource_for(source_id, "relay")
    video = relay.video_relay
    assert video is not None
    await wait_for(lambda: video.left_tx_packets > 3 and video.right_tx_packets > 3)
    retained = caller if park_origin == "callee" else operator
    parker_id = "transfer_b" if park_origin == "callee" else "transfer_a"
    source_audio = relay.left_transport if park_origin == "callee" else relay.right_transport
    retained_video = video.left_stream if park_origin == 'callee' else video.right_stream
    video_identity = (retained_video.rtp_socket, retained_video.rtcp_socket,
        retained_video.rtp_transport, retained_video.rtcp_transport, retained_video.lease)
    runtime.runtime.endpoints.update(parker_id, device_id="operator-video-device")
    response = await runtime.hass.services.async_call("voip_stack", "park",
        {"device_id": "operator-video-device"}, blocking=True, return_response=True)
    assert response["slot"] == "701"
    if park_origin == "callee":
        assert response["call_id"] == source_id
    source_id = response["call_id"]
    lot = get_parking_lot(runtime.hass)
    await wait_for(lambda: "701" in lot.calls and not runtime.runtime.endpoints.get(parker_id).active_call_id)
    parked_media = runtime.calls.resource_for(source_id, "relay")
    held = parked_media.video_hold
    assert parked_media.transport is source_audio and held.current and held.stream is retained_video
    assert video.stopping
    assert (retained_video.rtp_socket, retained_video.rtcp_socket,
        retained_video.rtp_transport, retained_video.rtcp_transport, retained_video.lease) == video_identity
    assert retained.read().count("Call established") == 1
    await asyncio.to_thread(retained.command, "/hold")
    source_client = sip_calls.source_sip_client_for(runtime.calls, source_id)
    # The media commit can precede the peer's ACK. Complete that existing
    # transaction before asking the same UA to originate its next offer.
    await wait_for(lambda: not parked_media.can_send and (
        source_client is None or source_client.snapshot()["pending_remote_invite_ack"] == 0))
    assert held.current and held.stream is retained_video
    await asyncio.to_thread(retained.command, "/resume")
    await wait_for(lambda: parked_media.can_send)
    assert held.current and held.stream is retained_video

    if pickup_fault:
        failed = []
        def fail_once(candidate):
            observe_activate(candidate)
            if candidate.left_stream is retained_video and not failed:
                failed.append(True)
                raise RuntimeError('injected AV consumer activation failure')
        monkeypatch.setattr(SipVideoRtpRelay, 'activate', fail_once)
        await asyncio.to_thread(picker.command, '/dial 701')
        await wait_for(lambda: failed and lot.calls['701'].claim is None
                       and not runtime.runtime.endpoints.get('transfer_c').active_call_id)
        assert runtime.calls.resource_for(source_id, 'relay') is parked_media
        assert parked_media.transport is source_audio
        assert parked_media.video_hold is held and held.current
        assert retained.read().count('Call established') == 1

    if pickup_method == "service":
        from custom_components.voip_stack.drivers.sip import sip_listener
        from custom_components.voip_stack.core import rtp, sip, sdp
        from custom_components.voip_stack.ha.media.media_connections import PreparedMediaConnection
        from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
        from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
        bound, expected_first, received = {}, [], []
        resume_invites = {}
        application = runtime.calls.resource_for(source_id, "parking")
        source_wire_id = (application.source_client.dialog.call_id if application.source_client is not None else source_id)
        from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
        manager = sip_endpoint_manager(runtime.hass)
        source_description = (application.source_client.dialog.local_sdp_body
            if application.source_client is not None else manager.local_sdp_for_call(source_wire_id))
        source_offer = (application.source_client.dialog.peer_offer_sdp
            if application.source_client is not None else manager.peer_offer_for_call(source_wire_id))
        assert sdp.parse_video_sdp(source_description)['direction'] == 'inactive'
        assert sdp.parse_video_sdp(source_offer)['direction'] == 'sendrecv'
        native_send = sip_listener.send_sip_datagram
        native_client_send = SipCallClient._send_dialog_request

        def observe_offer(raw):
            message = sip.parse_message(raw)
            if message.method == "INVITE" and message.header("Call-ID") == source_wire_id:
                _connection, _direction, sections = sdp.parse_media_sections(message.body)
                resume_invites[message.header("CSeq")] = {
                    'direction': sdp.parse_video_sdp(message.body)['direction'],
                    'audio_port': next(section['port'] for section in sections if section['media'] == 'audio'),
                    'video_port': sdp.parse_video_sdp(message.body)['media_port'],
                    'sdp': message.body.decode(),
                }

        def observe_wire(transport, raw, address):
            result = native_send(transport, raw, address)
            observe_offer(raw)
            return result

        def observe_client_wire(client, raw, host, port, *, network_target=None):
            result = native_client_send(client, raw, host, port, network_target=network_target)
            if result:
                observe_offer(raw)
            return result

        monkeypatch.setattr(SipCallClient, "_send_dialog_request", observe_client_wire)
        monkeypatch.setattr(sip_listener, "send_sip_datagram", observe_wire)
        native_bind, native_invite = media_sockets.bind_sip_audio_socket, SipCallClient.invite
        native_prepare, native_receive = PreparedMediaConnection.prepare, AudioMediaLeg.receive_rtp
        native_ingress = MediaStream.receive
        native_queue, native_deliver = AudioMediaLeg._queue_initial_receive, AudioMediaLeg._deliver_admitted_packet
        queued, delivered = [], []

        def bind_before_offer(port):
            sock = native_bind(port)
            bound[port] = sock
            return sock

        async def invite_after_bind(client, **kwargs):
            assert set(bound) == {client.local_rtp_port, client.local_rtp_port + 1}
            return await native_invite(client, **kwargs)

        async def prepare_with_queued_first(cls, media, remote, **kwargs):
            prepared = await native_prepare(media, remote, **kwargs)
            audio = prepared.destination_owner.audio
            assert audio.stream.rtp_socket is bound[audio.local_port]
            # The permanent driver is the only socket reader. Preserve the
            # first real datagram and its admitted packet until the common
            # connection publishes its consumer; never peek through its socket.
            await wait_for(lambda: expected_first and queued)
            assert not prepared.committed
            assert not delivered
            return prepared

        def ingress(stream, raw, addr, *, control=False):
            if (not control and stream.local_port in bound and not expected_first
                    and len(raw) >= 12 and raw[0] >> 6 == 2 and rtp.parse_packet(raw).payload):
                expected_first.append(bytes(raw))
            return native_ingress(stream, raw, addr, control=control)

        def receive(leg, raw, addr):
            if expected_first and leg.local_port in bound and len(received) < 2:
                received.append(bytes(raw))
            return native_receive(leg, raw, addr)

        def queue(leg, kind, value, *args, **kwargs):
            if kind == 'audio' and leg.local_port in bound and not queued:
                queued.append(value)
            return native_queue(leg, kind, value, *args, **kwargs)

        def deliver(leg, packet, *args):
            if leg.local_port in bound and not delivered:
                delivered.append(packet)
            return native_deliver(leg, packet, *args)

        monkeypatch.setattr(media_sockets, "bind_sip_audio_socket", bind_before_offer)
        monkeypatch.setattr(SipCallClient, "invite", invite_after_bind)
        monkeypatch.setattr(PreparedMediaConnection, "prepare", classmethod(prepare_with_queued_first))
        monkeypatch.setattr(MediaStream, "receive", ingress)
        monkeypatch.setattr(AudioMediaLeg, "receive_rtp", receive)
        monkeypatch.setattr(AudioMediaLeg, "_queue_initial_receive", queue)
        monkeypatch.setattr(AudioMediaLeg, "_deliver_admitted_packet", deliver)
        runtime.runtime.endpoints.update("transfer_c", device_id="pickup-video-device")
        await runtime.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "pickup-video-device", "slot": "701", "answer_timeout": 3,
        }, blocking=True, return_response=True)
    else:
        await asyncio.to_thread(picker.dial, "701")
    await wait_for(lambda: not lot.calls)
    resumed = runtime.calls.resource_for(source_id, "relay")
    video = resumed.video_relay
    assert resumed.left_transport is source_audio and video.left_stream is retained_video
    if pickup_method == 'service':
        assert expected_first and received[0] == expected_first[0]
        assert queued and delivered[0] is queued[0]
        # The application answered the peer's resume with inactive video.
        # Returning to a video recipient requires one real direction change,
        # on the very same source audio/video ports; a route change alone is
        # still insufficient reason to renegotiate.
        assert len(resume_invites) == 1
        resume_offer = next(iter(resume_invites.values()))
        assert resume_offer['direction'] == 'sendrecv'
        assert resume_offer['audio_port'] == parked_media.audio_leg.local_port
        assert resume_offer['video_port'] == retained_video.local_port
        import json
        (tmp_path / 'service-pickup-source-intent.json').write_text(json.dumps({
            'previous_local_sdp': source_description,
            'latest_peer_offer': source_offer.decode() if isinstance(source_offer, bytes) else source_offer,
            'resume_offers': resume_invites,
        }, indent=2))
    assert (retained_video.rtp_socket, retained_video.rtcp_socket,
        retained_video.rtp_transport, retained_video.rtcp_transport, retained_video.lease) == video_identity
    await wait_for(lambda: resumed.left_tx_packets > 20 and resumed.right_tx_packets > 20 and
                   all(len(captured[(id(video), side)]) >= 15 for side in ('left', 'right')))
    for side in ('left', 'right'):
        await asyncio.to_thread(assert_h264_color_bars, captured[(id(video), side)], tmp_path / f'pickup-{side}.h264')
    assert retained.read().count("Call established") == 1
    await asyncio.to_thread(picker.command, "/hold")
    await wait_for(lambda: not resumed.right.can_receive)
    await asyncio.to_thread(picker.command, "/resume")
    await wait_for(lambda: resumed.right.can_receive)
    after_hold = (video.left_tx_packets, video.right_tx_packets)
    await wait_for(lambda: video.left_tx_packets > after_hold[0] + 5 and video.right_tx_packets > after_hold[1] + 5)
    await asyncio.to_thread(picker.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not lot.calls and not runtime.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"video": ("transfer_a", "transfer_b", "transfer_c"),
                                                "h264_profile_level_id": "42c01f",
                                                "video_keyframe_interval": 1}], indirect=True)
@pytest.mark.parametrize("camera_enabled", [False, True])
@pytest.mark.parametrize("pickup_target", ["sip", "browser"])
@pytest.mark.parametrize("source_role", ["uac", "uas"])
async def test_browser_parks_existing_video_and_another_sip_phone_picks_up(
    registered_phones, trunks, monkeypatch, camera_enabled, pickup_target, source_role,
    tmp_path, hass_admin_user,
):
    import struct
    import math
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
    from .native_document_test_inputs import (register_documents, begin_call, answer_call,
        ready_audio, connect_video, drain_tasks)

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: camera_enabled,
        'parking': {**entry.data['parking'], 'enabled': True}})
    runtime.runtime.transport_config.update({CONF_SIP_VIDEO: True,
        CONF_VIDEO_CAMERA_SEND: camera_enabled})
    endpoint = PhoneEndpoint(endpoint_id='av-browser', name='av_browser', username='av_browser',
        device_id='av-browser-device', kind=EndpointKind.BROWSER, availability='available',
        capabilities=frozenset({'audio', 'dtmf', 'video'}))
    document_id = 'av-browser-client'
    context = await register_documents(runtime, (endpoint,), hass_admin_user, (document_id,))
    tasks, session = [], None

    async def wait_for(predicate):
        async with asyncio.timeout(6):
            while not predicate():
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)

    async def command(service, data, **kwargs):
        return await runtime.hass.services.async_call('voip_stack', service, data,
            blocking=True, context=context, **kwargs)

    async def require_picture(boundary):
        packet = await asyncio.wait_for(boundary.frames.get(), 4)
        assert len(packet) > 6 and packet[0] == 1
        return packet

    async def require_audio(boundary):
        async with asyncio.timeout(3):
            while True:
                pcm = audio_ws.decode_audio_frame(await boundary.frames.get())
                if any(pcm):
                    # A real independently generated 450-Hz Baresip tone,
                    # not a silent frame produced by the local render clock.
                    fmt = parse_audio_format_token(boundary.contracts[-1]['rx_format'])
                    samples = struct.unpack('<' + 'h' * (len(pcm) // 2), pcm)
                    powers = {frequency: abs(sum(value * complex(
                        math.cos(2 * math.pi * frequency * index / fmt.sample_rate),
                        math.sin(2 * math.pi * frequency * index / fmt.sample_rate))
                        for index, value in enumerate(samples))) for frequency in (450, 550, 650)}
                    assert max(powers, key=powers.get) == 450
                    return pcm

    try:
        if source_role == 'uac':
            session, audio, start = await begin_call(runtime, endpoint, 'transfer_a',
                document_id, context, tasks, send_video=True)
            await start
            await wait_for(lambda: session.state == 'in_call')
        else:
            await asyncio.to_thread(registered_phones[0].command,
                f'/dial sip:av_browser@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
            await wait_for(lambda: runtime.runtime.endpoints.require(endpoint.endpoint_id).active_call_id)
            session = runtime.calls.get_session(runtime.runtime.endpoints.require(endpoint.endpoint_id).active_call_id)
            audio = await answer_call(runtime, session, endpoint, document_id,
                context, tasks, send_video=True)
        call_id = session.call_id
        sip_leg = next(leg for leg in session.legs.values() if leg.endpoint_id == 'transfer_a')
        driver, client = sip_leg.driver, sip_leg.dialog
        wire_id = sip_leg.sip_call_id or sip_leg.leg_id

        def source_dialog():
            return client.dialog if client is not None else sip_endpoint_manager(runtime.hass).invite_for_call(wire_id)

        await wait_for(lambda: source_dialog() is not None and source_dialog().video_format is not None)
        video, video_browser = await connect_video(runtime, session, endpoint.endpoint_id, document_id, tasks)
        document_leg = find_document_participant(session, endpoint.endpoint_id)
        media = browser_media_descriptor(runtime.calls, call_id, endpoint.endpoint_id, document_id=document_id)
        relation = media['native_video']
        assert relation.current and video.port is document_video_port(document_leg)
        assert video.port.document_can_send is camera_enabled and video.port.document_can_receive
        assert _ha_softphone_state(runtime.hass, endpoint.endpoint_id)['parking']['video_supported']
        await require_audio(audio.socket)
        await require_picture(video_browser)
        source_owner = sip_leg.media
        source_audio = source_owner.audio
        source_video_stream = source_owner.video
        audio_identity = (source_owner, source_audio, source_audio.stream,
            source_audio.stream.rtp_socket, source_audio.stream.rtcp_socket, source_audio.stream.lease)
        video_identity = (source_video_stream, source_video_stream.rtp_socket,
            source_video_stream.rtcp_socket, source_video_stream.rtp_transport,
            source_video_stream.rtcp_transport, source_video_stream.lease)
        result = await command('park', {'device_id': endpoint.device_id}, return_response=True)
        assert result == {'call_id': call_id, 'slot': '701', 'generation': session.generation}
        await wait_for(lambda: audio.socket.closed and video_browser.closed)
        assert not document_leg.driver.current()
        assert session.controllers.document_grant_for(document_leg.leg_id) is None
        assert sip_leg.driver is driver and session.legs.get(sip_leg.leg_id) is sip_leg
        assert sip_leg.media is source_owner and source_dialog().call_id == wire_id
        assert await relation.component.codec.request_remote_keyframe() is False
        application = runtime.calls.resource_for(call_id, 'parking')
        held_video = application.media.video_hold
        assert held_video is not None and held_video.current and held_video.stream is source_video_stream
        assert (sip_leg.media, sip_leg.media.audio, sip_leg.media.audio.stream,
            sip_leg.media.audio.stream.rtp_socket, sip_leg.media.audio.stream.rtcp_socket,
            sip_leg.media.audio.stream.lease) == audio_identity
        assert (source_video_stream, source_video_stream.rtp_socket, source_video_stream.rtcp_socket,
            source_video_stream.rtp_transport, source_video_stream.rtcp_transport,
            source_video_stream.lease) == video_identity
        assert client is None or not client._closed

        if pickup_target == 'browser':
            async def pickup_ready():
                pending = asyncio.create_task(command('call', {'device_id': endpoint.device_id,
                    'destination': '701', 'media_client_id': document_id, 'send_video': True}))
                tasks.append(pending)
                active_audio = await ready_audio(runtime, endpoint.endpoint_id, document_id,
                    tasks, call_id=call_id, command=pending)
                await pending
                return active_audio

            if not camera_enabled:
                old_media, old_control = application.media, session.control
                old_ports = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
                old_audio_consumer, old_video_consumer = source_audio.attachment, source_video_stream.attachment
                rejected = []
                flush = MediaConnection.flush

                def reject_publication(connection):
                    flush(connection)
                    if (session.control.application is None and not rejected
                            and any(item.stream is source_audio for item in connection.prepared)):
                        rejected.append(True)
                        raise RuntimeError('injected document pickup publication failure')

                with monkeypatch.context() as fault:
                    fault.setattr(MediaConnection, 'flush', reject_publication)
                    with pytest.raises(ParkingError, match='The selected phone did not answer the pickup'):
                        await pickup_ready()
                assert rejected and session.control is old_control
                assert application.media is old_media and not old_media.closed.is_set()
                assert old_media.video_hold is held_video and held_video.current
                assert source_audio.attachment is old_audio_consumer
                assert source_video_stream.attachment is old_video_consumer
                assert get_parking_lot(runtime.hass).calls['701'].claim is None
                assert runtime.runtime.rtp_port_pool.snapshot().used_ports == old_ports
                assert not runtime.runtime.endpoints.require(endpoint.endpoint_id).active_call_id
                assert source_dialog().call_id == wire_id
            audio = await pickup_ready()
            assert not get_parking_lot(runtime.hass).calls
            video, video_browser = await connect_video(runtime, session, endpoint.endpoint_id, document_id, tasks)
            assert video.port.direction == ('sendrecv' if camera_enabled else 'recvonly')
            relation = video.relation
            assert relation.current and relation.remote_leg is sip_leg
            assert relation.component.stream is source_video_stream
            info_responses = []
            if client is not None:
                native_request = client._send_in_dialog_request
                async def observe_info(method, **kwargs):
                    response = await native_request(method, **kwargs)
                    if method == 'INFO':
                        info_responses.append(response)
                    return response
                monkeypatch.setattr(client, '_send_in_dialog_request', observe_info)
            else:
                manager = sip_endpoint_manager(runtime.hass)
                wire_owner = next(owner for owner in manager._dialog_endpoints()
                    if wire_id in owner.active_dialogs)
                native_request = wire_owner._send_dialog_request
                async def observe_info(call_id, dialog, method, **kwargs):
                    response = await native_request(call_id, dialog, method, **kwargs)
                    if method == 'INFO':
                        info_responses.append(response)
                    return response
                monkeypatch.setattr(wire_owner, '_send_dialog_request', observe_info)
            request_keyframe = relation.component.codec.request_remote_keyframe
            assert callable(request_keyframe)
            accepted = await request_keyframe()
            response = info_responses[-1]
            assert response is not None and response.status_code in (200, 488)
            assert accepted is (response.status_code == 200)
            assert response.header('Call-ID') == wire_id
            assert response.header('CSeq').endswith(' INFO')
            await require_audio(audio.socket)
            await require_picture(video_browser)
            assert source_dialog().call_id == wire_id
            assert (source_video_stream, source_video_stream.rtp_socket, source_video_stream.rtcp_socket,
                source_video_stream.rtp_transport, source_video_stream.rtcp_transport,
                source_video_stream.lease) == video_identity
            await command('hangup', {'device_id': endpoint.device_id})
        else:
            await asyncio.to_thread(registered_phones[1].dial, '701')
            await wait_for(lambda: not get_parking_lot(runtime.hass).calls)
            relay = runtime.calls.resource_for(call_id, 'relay')
            video_relay = relay.video_relay
            assert video_relay.left_stream is source_video_stream
            assert (source_video_stream, source_video_stream.rtp_socket, source_video_stream.rtcp_socket,
                source_video_stream.rtp_transport, source_video_stream.rtcp_transport,
                source_video_stream.lease) == video_identity
            await wait_for(lambda: relay.left_tx_packets > 20 and relay.right_tx_packets > 20
                and video_relay.right_tx_packets > 10 and video_relay.left_tx_packets > 10)
            assert source_dialog().call_id == wire_id
            assert registered_phones[0].read().count('Call established') == 1
            await asyncio.to_thread(registered_phones[1].hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert document_leg.closed and document_audio_port(document_leg).closed
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports and not get_parking_lot(runtime.hass).calls
    finally:
        if session is not None and session.live:
            await runtime.calls.request_termination(session.call_id, TerminationIntent(TerminalReason.COMPLETED))
        await drain_tasks(tasks)

@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_local_browser_video_snapshot_supports_shared_video_parking(trunks, hass_admin_user):
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
    from .native_document_test_inputs import register_documents, connect_pair, drain_tasks, exchange_pcm, until

    runtime = trunks
    runtime.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    phones = tuple(PhoneEndpoint(endpoint_id=name, name=name, device_id='device-' + name,
        kind=EndpointKind.BROWSER, availability='available',
        capabilities=frozenset({'audio', 'dtmf', 'video'}))
        for name in ('video-local-a', 'video-local-b'))
    documents = ('owner-a', 'owner-b')
    context = await register_documents(runtime, phones, hass_admin_user, documents)
    tasks, session = [], None
    try:
        session, audio = await connect_pair(runtime, phones, documents, context, tasks,
            caller_send=True, callee_send=True)
        await until(lambda: all(_ha_softphone_state(runtime.hass, phone.endpoint_id)['video_active']
            for phone in phones))
        for phone in phones:
            snapshot = _ha_softphone_state(runtime.hass, phone.endpoint_id)
            assert snapshot['video_active'] is True
            assert snapshot['parking']['video_supported'] is True
            participant = find_document_participant(session, phone.endpoint_id)
            assert participant.driver.leg is participant
            assert document_video_port(participant).document_can_send
            assert document_video_port(participant).document_can_receive
        assert session.control.application is None
        assert session.participants.endpoint_ids == frozenset(phone.endpoint_id for phone in phones)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        await exchange_pcm(audio[phones[0].endpoint_id].socket, audio[phones[1].endpoint_id].socket, 6000)
        await exchange_pcm(audio[phones[1].endpoint_id].socket, audio[phones[0].endpoint_id].socket, 9000)
    finally:
        if session is not None and session.live:
            await runtime.calls.request_termination(session.call_id, TerminationIntent(TerminalReason.COMPLETED))
        await drain_tasks(tasks)


@pytest.mark.fault
@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"video": ("transfer_a", "transfer_b", "transfer_c"),
                                                "manual": "transfer_c"}], indirect=True)
@pytest.mark.parametrize("failure", ["reject", "cancel"])
async def test_video_pickup_before_answer_failure_preserves_park_and_retry(registered_phones, trunks, failure):
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot
    from custom_components.voip_stack.ha.configuration.store import config_entry
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    caller, operator, picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)

    await asyncio.to_thread(caller.dial, "transfer_b")
    await wait_for(lambda: any(s.state == "in_call" for s in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    runtime.runtime.endpoints.update("transfer_b", device_id="parking-operator")
    await runtime.hass.services.async_call("voip_stack", "park", {"device_id": "parking-operator"},
                                         blocking=True, return_response=True)
    lot = get_parking_lot(runtime.hass)
    media = runtime.calls.resource_for(session.call_id, "relay")
    held, audio = media.video_hold, media.transport
    source_stream = held.stream
    # Parking publishes the retained source before the former operator's BYE
    # drains. Take the rollback baseline only after that terminal leg released
    # its own leases, rather than expecting those leases to survive pickup.
    await wait_for(lambda: runtime.runtime.rtp_port_pool.snapshot().used_ports == {
        media.audio_leg.local_port, source_stream.local_port})
    ports = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
    runtime.runtime.endpoints.update("transfer_c", device_id="parking-picker")
    pending = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
        "device_id": "parking-picker", "slot": "701", "answer_timeout": 8,
    }, blocking=True, return_response=True))
    try:
        await wait_for(lambda: any(leg.endpoint_id == "transfer_c" and leg.dialog is not None
            and leg.dialog.last_sip_status_code == 180 for leg in session.legs.values()))
        assert runtime.calls.resource_for(session.call_id, "relay") is media
        if failure == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            await asyncio.to_thread(picker.command, "/hangup")
            with pytest.raises(ParkingError, match="did not answer"):
                await pending
        assert session.live and session.owner == "parking" and session.state == "in_call"
        assert lot.calls["701"].claim is None
        assert runtime.calls.resource_for(session.call_id, "relay") is media
        assert media.transport is audio and not audio.is_closing()
        assert media.video_hold is held and held.current and held.stream is source_stream
        assert runtime.runtime.rtp_port_pool.snapshot().used_ports == ports
        await asyncio.to_thread(picker.dial, "701")
        await wait_for(lambda: not lot.calls)
        relay = runtime.calls.resource_for(session.call_id, "relay")
        video = relay.video_relay
        assert video.left_stream is source_stream
        await wait_for(lambda: relay.left_tx_packets > 20 and relay.right_tx_packets > 20
                       and video.left_tx_packets > 5 and video.right_tx_packets > 5)
        await asyncio.to_thread(picker.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.fault
@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"video": ("transfer_a", "transfer_b")}], indirect=True)
@pytest.mark.parametrize("park_origin", ["caller", "callee"])
@pytest.mark.parametrize("outcome", ["complete", "cancel", "terminated"])
async def test_parking_waits_for_remote_video_commit(
    registered_phones, trunks, monkeypatch, park_origin, outcome
):
    from dataclasses import replace
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot, park_call
    from custom_components.voip_stack.ha.configuration.store import config_entry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    caller, operator, _picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)

    await asyncio.to_thread(caller.dial, "transfer_b")
    await wait_for(lambda: any(session.state == "in_call" for session in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    destination_id = runtime.calls.bridge_link_for(session.call_id)
    client = sip_calls.sip_client_for(runtime.calls, destination_id)
    relay = runtime.calls.resource_for(session.call_id, "relay")
    video = relay.video_relay
    lot = get_parking_lot(runtime.hass)
    entered, release, waiting, settled = (asyncio.Event() for _ in range(4))
    native_prepare, native_idle = client.on_media_update, client.async_wait_for_media_idle

    async def blocked_prepare(*args):
        # Preserve the production callback identity used by its commit guard.
        monkeypatch.setattr(client, "on_media_update", native_prepare)
        update = await native_prepare(*args)

        async def blocked_commit():
            entered.set()
            await release.wait()
            try:
                await update.commit()
            finally:
                settled.set()

        return replace(update, commit=blocked_commit)

    async def observe_idle(**kwargs):
        waiting.set()
        return await native_idle(**kwargs)

    monkeypatch.setattr(client, "on_media_update", blocked_prepare)
    monkeypatch.setattr(client, "async_wait_for_media_idle", observe_idle)
    pending = None
    waiting_task = None
    try:
        await asyncio.to_thread(operator.command, "/hold")
        await asyncio.wait_for(entered.wait(), 2)
        stages = dict(video._staged_peers)
        assert stages and client.dialog.remote_audio_direction == "sendrecv"
        ports = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
        pending = asyncio.create_task(park_call(
            runtime.hass, session, "transfer_a" if park_origin == "caller" else "transfer_b"))
        waiting_task = asyncio.create_task(waiting.wait())
        done, _ = await asyncio.wait({pending, waiting_task}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
        assert waiting_task in done and not pending.done(), "parking overtook the pending media commit"
        assert not lot.calls and set(runtime.calls.sessions) == {session.call_id}
        assert runtime.calls.resource_for(session.call_id, "relay") is relay
        assert video._staged_peers == stages and runtime.runtime.rtp_port_pool.snapshot().used_ports == ports
        if outcome == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert not settled.is_set() and video._staged_peers == stages
        elif outcome == "terminated":
            runtime.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "waiting_owner_ended"),
                                              generation=session.generation)
            assert not session.live
        release.set()
        await asyncio.wait_for(settled.wait(), 2)
        if outcome == "complete":
            result = await asyncio.wait_for(pending, 3)
            assert result.parked.slot == "701"
            assert lot.calls["701"].session is result.session
            assert not video._staged_peers and video.stopping
            held = result.media.video_hold
            assert held.current and held.stream is (video.right_stream if park_origin == 'caller' else video.left_stream)
        elif outcome == "terminated":
            with pytest.raises(ParkingError, match="changed"):
                await pending
        else:
            assert session.live and not lot.calls
            assert runtime.calls.resource_for(session.call_id, "relay") is relay
            assert video.right.video_format.direction == "sendonly" and not video._staged_peers
        assert not list(runtime.calls.resource_items("replacement_grant"))
    finally:
        release.set()
        if waiting_task is not None:
            waiting_task.cancel()
            await asyncio.gather(waiting_task, return_exceptions=True)
        if pending is not None:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        for peer in registered_phones:
            await asyncio.to_thread(peer.command, "/hangupall")
        await wait_for(lambda: not runtime.calls.sessions)
    assert not lot.calls and not runtime.runtime.rtp_port_pool.snapshot().used_ports
    assert not runtime.calls.endpoint_claims_snapshot() and not runtime.calls.relays_snapshot()
    assert not video._staged_peers and not video._transports

    # The same registered phones and media pool remain reusable after waiting.
    await asyncio.to_thread(caller.dial, "transfer_b")
    await wait_for(lambda: any(current.state == "in_call" for current in runtime.calls.sessions.values()))
    next_session = next(iter(runtime.calls.sessions.values()))
    next_relay = runtime.calls.resource_for(next_session.call_id, "relay")
    await wait_for(lambda: next_relay.left_tx_packets > 3 and next_relay.right_tx_packets > 3
                   and next_relay.video_relay.left_tx_packets > 3 and next_relay.video_relay.right_tx_packets > 3)
    await asyncio.to_thread(caller.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not lot.calls and not runtime.runtime.rtp_port_pool.snapshot().used_ports
    assert not runtime.calls.endpoint_claims_snapshot() and not runtime.calls.relays_snapshot()


@pytest.mark.fault
@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{}, {"video": ("transfer_a", "transfer_b")}], indirect=True)
@pytest.mark.parametrize(
    "boundary,via_service",
    [("leg", True), ("leg", False), ("relay", True)],
    ids=["leg-service", "leg-refer", "relay-service"],
)
async def test_caller_bye_owns_resources_after_parking_close(
    registered_phones, trunks, monkeypatch, boundary, via_service
):
    from custom_components.voip_stack.pbx.call.session import CallLeg, CallSession
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay
    from custom_components.voip_stack.ha.configuration.store import config_entry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}}
    )
    caller, operator, _picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)

    await asyncio.to_thread(caller.dial, "transfer_b")
    await wait_for(
        lambda: any(s.state == "in_call" for s in runtime.calls.sessions.values())
    )
    session = next(iter(runtime.calls.sessions.values()))
    leg = session.legs[runtime.calls.bridge_link_for(session.call_id)]
    relay = runtime.calls.resource_for(session.call_id, "relay")
    retained_transport = relay.left_transport
    closed, resume, terminating, cleanup = (asyncio.Event() for _ in range(4))
    native_close = CallLeg.close
    native_stop = SipRtpRelay.stop
    native_cleanup = CallSession._run_termination
    paused_task = None
    stop_claimed = False
    service_task = None

    async def pause_after_close():
        nonlocal paused_task
        paused_task = asyncio.current_task()
        closed.set()
        await resume.wait()

    async def close_leg(current, reason, *, before_signaling=None):
        nonlocal stop_claimed
        pause = boundary == "leg" and current is leg and not stop_claimed
        stop_claimed |= pause
        await native_close(current, reason, before_signaling=before_signaling)
        if pause:
            await pause_after_close()

    async def stop_relay(current):
        nonlocal stop_claimed
        pause = boundary == "relay" and current is relay and not stop_claimed
        stop_claimed |= pause
        await native_stop(current)
        if pause:
            await pause_after_close()

    async def terminate(current, intent):
        if current is session:
            terminating.set()
            await cleanup.wait()
        return await native_cleanup(current, intent)

    monkeypatch.setattr(CallLeg, "close", close_leg)
    monkeypatch.setattr(SipRtpRelay, "stop", stop_relay)
    monkeypatch.setattr(CallSession, "_run_termination", terminate)
    try:
        if via_service:
            runtime.runtime.endpoints.update("transfer_b", device_id="operator-device")
            service_task = asyncio.create_task(
                runtime.hass.services.async_call(
                    "voip_stack", "park", {"device_id": "operator-device"},
                    blocking=True, return_response=True,
                )
            )
        else:
            await asyncio.to_thread(
                operator.command,
                f'/transfer sip:700@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}',
            )
        await asyncio.wait_for(closed.wait(), 5)
        lot = get_parking_lot(runtime.hass)
        assert lot.calls["701"].session is session
        assert runtime.calls.resource_for(session.call_id, "relay").transport is retained_transport
        assert caller.read().count("Call established") == 1
        retirement_resources = tuple(resource for resource in session.resources
            if resource.name.startswith("retired_signaling:" if boundary == "leg"
                else "retired_application:"))
        assert retirement_resources

        # BYE claims termination before its cleanup task can drain resources.
        # Resume the already-completed close in that exact scheduling window.
        await asyncio.to_thread(caller.hangup)
        await asyncio.wait_for(terminating.wait(), 5)
        assert not session.live
        with pytest.raises(RuntimeError, match="cleanup has started"):
            session.ensure_transferable()
        resume.set()
        result = (await asyncio.gather(paused_task, return_exceptions=True))[0]
        assert not isinstance(result, BaseException), repr(result)
        assert all(any(current is captured for current in session.resources)
            for captured in retirement_resources)
        if service_task is not None:
            response = await service_task
            assert response == {
                "call_id": session.call_id, "slot": "701", "generation": session.generation,
            }
    finally:
        resume.set()
        cleanup.set()
        if session._termination_task is not None:
            result = await asyncio.wait_for(asyncio.shield(session._termination_task), 5)
            assert not result.errors
        if paused_task is not None:
            await asyncio.gather(paused_task, return_exceptions=True)
        if service_task is not None:
            await asyncio.gather(service_task, return_exceptions=True)
        assert not runtime.calls.sessions
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        assert not get_parking_lot(runtime.hass).calls
        assert not session.endpoint_claims




@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"video": ("transfer_a", "transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("unavailable", ["known_audio_only", "video_disabled"])
async def test_service_video_parking_adapts_to_audio_only_pickup(
    registered_phones, trunks, unavailable, tmp_path,
):
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
    from custom_components.voip_stack.pbx.plan.peer_media_profile import peer_video_codec
    from .test_video_originate_unknown_ha import set_configured_video_policy
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot
    from custom_components.voip_stack.ha.configuration.store import config_entry
    runtime = trunks
    caller, _operator, picker = registered_phones
    from .test_sip_phone_transfers_ha import assert_peer_audio_tones
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})

    async def wait_for(predicate):
        async with asyncio.timeout(6):
            while not predicate():
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)

    await asyncio.to_thread(caller.dial, "transfer_b")
    await wait_for(lambda: any(s.state == "in_call" for s in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    runtime.runtime.endpoints.update("transfer_b", device_id="audio-pickup-operator")
    await runtime.hass.services.async_call("voip_stack", "park", {"device_id": "audio-pickup-operator"},
        blocking=True, return_response=True)
    lot = get_parking_lot(runtime.hass)
    media = runtime.calls.resource_for(session.call_id, "relay")
    held, audio = media.video_hold, media.transport
    stream = held.stream
    await wait_for(lambda: runtime.runtime.rtp_port_pool.snapshot().used_ports == {
        media.audio_leg.local_port, stream.local_port})
    ports = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
    identity = (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease,
        stream.rtp_transport, stream.rtcp_transport)
    runtime.runtime.endpoints.update("transfer_c", device_id="audio-pickup-picker")
    if unavailable == "known_audio_only":
        set_configured_video_policy(runtime, "transfer_c", False)
        registrar = _integration_services(runtime.hass).get("registrar")
        assert registrar.registered_contacts("transfer_c")
        picker_entry = next(entry for entry in runtime.roster if entry.metadata.get("endpoint_id") == "transfer_c")
        assert peer_video_codec(None, picker_entry) == ""
    else:
        runtime.runtime.transport_config[CONF_SIP_VIDEO] = False
    # A parked video call can continue on an audio-only phone. Retained-source
    # and media-owner failures still roll back without losing the parked call.
    accepted_peer = held.leg.peer
    await runtime.hass.services.async_call("voip_stack", "pickup", {
        "device_id": "audio-pickup-picker", "slot": "701", "answer_timeout": 3,
    }, blocking=True)
    await wait_for(lambda: not lot.calls)
    resumed = runtime.calls.resource_for(session.call_id, "relay")
    assert runtime.calls.get_session(session.call_id) is session
    assert resumed.video_relay is None and resumed.left_transport is audio
    new_hold, = resumed.video_holds
    assert new_hold.current and new_hold.stream is stream
    assert new_hold.peer.video_format == accepted_peer.video_format
    assert set(runtime.runtime.rtp_port_pool.snapshot().used_ports) == ports | {resumed.right_media.local_port}
    assert (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease,
        stream.rtp_transport, stream.rtcp_transport) == identity
    destination = sip_calls.sip_client_for(runtime.calls, runtime.calls.bridge_link_for(session.call_id))
    assert destination.dialog is not None and destination.dialog.video_format is None
    assert "m=video" not in destination.dialog.local_sdp_body
    await wait_for(lambda: resumed.left_tx_packets > 60 and resumed.right_tx_packets > 60)
    assert new_hold.current and new_hold.received > 0
    assert caller.read().count("Call established") == 1
    await asyncio.to_thread(picker.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not lot.calls and not runtime.runtime.rtp_port_pool.snapshot().used_ports
    assert not runtime.calls.endpoint_claims_snapshot() and not runtime.calls.relays_snapshot()
    for peer in registered_phones:
        await asyncio.to_thread(peer.close)
    assert_peer_audio_tones(tmp_path, (("transfer_a", 650), ("transfer_c", 450)))
