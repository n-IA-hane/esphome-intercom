"""Slots share the call session's cleanup and arbitrate pickup atomically."""

from custom_components.voip_stack.media_leg import MediaStream as MediaStream

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.parking_lot import ParkingLot, ParkingError
from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
from custom_components.voip_stack.endpoint_session import TerminationIntent
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


def prepared_video_candidate(peer, call_id, *, source_client=None):
    """Let the mocked signaling owner return a canonical committed SIP DTO."""
    from custom_components.voip_stack.core import sdp, sip
    from custom_components.voip_stack.sip_client import SipDialog
    from custom_components.voip_stack.sip_listener import SipInvite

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
    body = sdp.build_offer_directional("127.0.0.1", peer.host, 41000,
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
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack import parking, call_transfer, bridge_media_updates
    from custom_components.voip_stack.audio_media_leg import AudioMediaLeg
    from custom_components.voip_stack.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.media_ports import acquire_media_stream, attach_leg_media
    from custom_components.voip_stack.runtime_data import VoipStackRuntime
    from custom_components.voip_stack.sip_rtp_bridge import SipRtpRelay
    from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay, VideoRtpPeer
    from custom_components.voip_stack.core.sdp import RtpVideoFormat
    from .sip_peer_sockets import bind_media_pair

    owner = SipEndpointRuntime()
    owner.activate()
    runtime = VoipStackRuntime({'rtp_port': 43000}, {}, {}, EndpointRegistry(), None, sip=owner)
    entry = MockConfigEntry(domain='voip_stack', data={})
    entry.runtime_data = runtime
    entry.add_to_hass(hass)
    original = owner.upsert('transaction-original', state='in_call', owner='bridge', caller='Caller', callee='Receiver',
        source_endpoint_id='caller', dest_endpoint_id='callee')
    audio_legs, video_streams = [], []
    peers = [VideoRtpPeer('127.0.0.1', port, port + 1,
        RtpVideoFormat(payload_type=103, encoding='H264')) for port in (44000, 45000)]
    for (wire_id, role), peer in zip(((original.call_id, 'caller'), ('transaction-destination', 'callee')), peers, strict=True):
        client = SimpleNamespace(dialog_ids=SimpleNamespace(call_id=wire_id,
            local_tag=f'local-{role}', remote_tag=f'remote-{role}'), local_ip='127.0.0.1',
            close=AsyncMock(), terminate=AsyncMock(), on_refer=None, on_media_update=None, on_info_dtmf=None,
            audio_rtp_source=None, max_forwards=70, async_wait_for_media_idle=AsyncMock(return_value=True),
            _closing=False, _closed=False, _incoming_refer_task=None, incoming_refer_dialog=None,
            dialog=prepared_video_candidate(peer, wire_id, source_client=True))
        owner.add_leg(original.call_id, wire_id, role=role, state='in_call').dialog = client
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
    monkeypatch.setattr(parking, 'parking_settings', lambda _: {})
    monkeypatch.setattr(call_transfer, '_inbound_server', lambda *_: (None, None))
    monkeypatch.setattr(parking, 'call_registry', lambda _: owner)
    monkeypatch.setattr(bridge_media_updates, 'call_registry', lambda _: owner)
    try:
        yield SimpleNamespace(hass=hass, runtime=runtime, owner=owner, original=original,
            relay=relay, video=video, lot=lot)
    finally:
        for session in tuple(owner.sessions.values()):
            await session.terminate(TerminationIntent('fixture_cleanup'))


def application_source(state, side='left'):
    from custom_components.voip_stack.local_call_media import ApplicationCallSource
    from custom_components.voip_stack.media_connections import LocalMediaEndpoint
    wire = state.original.call_id if side == 'left' else 'transaction-destination'
    client = state.original.legs[wire].dialog
    invite = ApplicationCallSource.from_client(client, call_id=state.original.call_id,
        caller=state.original.caller, allow_video=True)
    return LocalMediaEndpoint(state.hass, state.original.call_id, wire,
        getattr(state.relay, side + '_media'), invite)


@pytest.mark.parametrize('origin', ['caller', 'callee'])
async def test_parking_goal_and_slot_are_released_when_cleanup_raises(av_transaction_owner, monkeypatch, origin):
    from custom_components.voip_stack import parking, media_connections
    state = av_transaction_owner
    native = media_connections.prepare_source_application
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
    monkeypatch.setattr(media_connections, 'prepare_source_application', prepare)
    with pytest.raises(RuntimeError, match='cleanup observer failed'):
        await parking.park_established_sip_call(state.hass, state.original.call_id, origin)
    assert staged and staged[0].retired
    assert faults == ['cutover', 'cleanup']
    assert set(state.owner.sessions) == {state.original.call_id}
    assert not state.lot.calls and state.original.live
    assert state.original.retired_signaling_ids == frozenset()
    assert all(state.original.legs.get(identity) is leg and not leg.closed
        for identity, leg in previous_legs.items())
    assert all(not leg.dialog.close.called and not leg.dialog.terminate.called
        for leg in previous_legs.values())
    assert state.owner.resource_for(state.original.call_id, 'relay') is state.relay
    assert state.relay.connected
    assert all(stream.attachment.owner is state.video for stream in (state.video.left_stream, state.video.right_stream))


async def test_video_activation_failure_restores_both_original_media_consumers(av_transaction_owner, monkeypatch):
    from custom_components.voip_stack.media_connections import prepare_source_application
    from custom_components.voip_stack.video_media_leg import VideoHoldConnection
    state = av_transaction_owner
    source = application_source(state)
    previous_audio, previous_video = source.audio_leg.attachment, state.video.left_stream.attachment
    prepared = await prepare_source_application(source, lambda _reason: None)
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
    from custom_components.voip_stack.media_connections import prepare_source_application
    from custom_components.voip_stack.video_media_leg import VideoHoldConnection
    state = av_transaction_owner
    source = application_source(state)
    previous_audio = source.audio_leg.attachment
    prepared = await prepare_source_application(source, lambda _reason: None)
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
    from custom_components.voip_stack.media_connections import prepare_source_application
    from custom_components.voip_stack.sip_video_relay import _TranscodeGeneration
    from custom_components.voip_stack.video_media_leg import VideoHoldConnection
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
    pending = asyncio.create_task(prepare_source_application(source, lambda _reason: None))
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
    from custom_components.voip_stack.media_connections import prepare_source_application
    from custom_components.voip_stack.media_leg import StaleMediaConnection
    state = av_transaction_owner
    source = application_source(state, 'right')
    previous_audio, previous_video = source.audio_leg.attachment, state.video.right_stream.attachment
    prepared = await prepare_source_application(source, lambda _reason: None)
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
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay
    from custom_components.voip_stack.store import config_entry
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
    source_client = runtime.calls.source_sip_client_for(source_id)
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
        import socket
        from custom_components.voip_stack import media_ports
        from custom_components.voip_stack import sip_listener
        from custom_components.voip_stack.core import sip, sdp
        from custom_components.voip_stack.media_connections import PreparedMediaConnection
        from custom_components.voip_stack.sip_client import SipCallClient
        from custom_components.voip_stack.audio_media_leg import AudioMediaLeg
        bound, expected_first, received = {}, [], []
        resume_invites = {}
        application = runtime.calls.resource_for(source_id, "parking")
        source_wire_id = (application.source_client.dialog.call_id if application.source_client is not None else source_id)
        from custom_components.voip_stack.runtime_data import sip_endpoint_manager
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
        native_bind, native_invite = media_ports.bind_sip_audio_socket, SipCallClient.invite
        native_prepare, native_receive = PreparedMediaConnection.prepare, AudioMediaLeg.receive_rtp

        def bind_before_offer(port):
            sock = native_bind(port)
            bound[port] = sock
            return sock

        async def invite_after_bind(client, **kwargs):
            assert set(bound) == {client.local_rtp_port, client.local_rtp_port + 1}
            return await native_invite(client, **kwargs)

        async def prepare_with_queued_first(cls, media, remote, **kwargs):
            sock = kwargs['reservation'].audio_socket(kwargs['right_port'])
            assert sock is bound[kwargs['right_port']]
            async with asyncio.timeout(1):
                while True:
                    try:
                        expected_first.append(sock.recvfrom(2048, socket.MSG_PEEK)[0])
                        break
                    except BlockingIOError:
                        await asyncio.sleep(.001)
            return await native_prepare(media, remote, **kwargs)

        def receive(leg, raw, addr):
            if expected_first and leg.local_port in bound and len(received) < 2:
                received.append(bytes(raw))
            return native_receive(leg, raw, addr)

        monkeypatch.setattr(media_ports, "bind_sip_audio_socket", bind_before_offer)
        monkeypatch.setattr(SipCallClient, "invite", invite_after_bind)
        monkeypatch.setattr(PreparedMediaConnection, "prepare", classmethod(prepare_with_queued_first))
        monkeypatch.setattr(AudioMediaLeg, "receive_rtp", receive)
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
    assert not lot.calls and not runtime.runtime.rtp_port_pool["used"]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"video": ("transfer_a", "transfer_b", "transfer_c"),
                                                "h264_profile_level_id": "42c01f",
                                                "video_keyframe_interval": 1}], indirect=True)
@pytest.mark.parametrize("camera_enabled", [False, True])
@pytest.mark.parametrize("pickup_target", ["sip", "browser"])
@pytest.mark.parametrize("source_role", ["uac", "uas"])
async def test_browser_parks_existing_video_and_another_sip_phone_picks_up(
    registered_phones, trunks, monkeypatch, camera_enabled, pickup_target, source_role, tmp_path
):
    from unittest.mock import AsyncMock
    from aiohttp import WSMsgType
    from custom_components.voip_stack import audio_ws_view, video_ws_view, softphone_originate
    from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.media_ws_session import async_media_websocket_session
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner

    runtime = trunks
    from custom_components.voip_stack.sip_client import SipCallClient
    responses = []
    native_read_response = SipCallClient._read_response

    async def observe_response(client, *args, **kwargs):
        result = await native_read_response(client, *args, **kwargs)
        if result is not None:
            message, _address = result
            if message.status_code == 200 and message.header("CSeq").endswith(" INVITE"):
                responses.append(message.body)
        return result

    monkeypatch.setattr(SipCallClient, "_read_response", observe_response)
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    runtime.runtime.transport_config[CONF_SIP_VIDEO] = True
    runtime.runtime.transport_config[CONF_VIDEO_CAMERA_SEND] = camera_enabled
    endpoint = PhoneEndpoint(endpoint_id="av-browser", name="av_browser", username="av_browser", device_id="av-browser-device",
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf", "video"}))
    runtime.runtime.endpoints.register(endpoint)
    from custom_components.voip_stack.roster import RosterEntry, dump_roster_json
    runtime.roster.append(RosterEntry(endpoint.name, metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id}))
    runtime.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(runtime.roster)})
    monkeypatch.setattr(softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(softphone_originate, "_resolve_target_device", AsyncMock(return_value=None))

    class Browser:
        def __init__(self):
            self.ready, self.frames, self.messages = asyncio.Event(), asyncio.Queue(), asyncio.Queue()
            self.closed = False
        def force_close(self):
            self.closed = True
            self.messages.put_nowait(SimpleNamespace(type=WSMsgType.CLOSE))
        def __aiter__(self): return self
        async def __anext__(self): return await self.messages.get()
        async def send_json(self, _): self.ready.set()
        async def send_bytes(self, value): self.frames.put_nowait(value)

    tasks = []
    async def wait_for(predicate):
        async with asyncio.timeout(6):
            while not predicate():
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)

    try:
        if source_role == "uac":
            await runtime.hass.services.async_call("voip_stack", "call", {
                "device_id": endpoint.device_id, "destination": "transfer_a", "media_client_id": "av-browser-client",
                "send_video": True,
            }, blocking=True)
        else:
            await asyncio.to_thread(registered_phones[0].command,
                f'/dial sip:av_browser@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
            await wait_for(lambda: runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id)
            await runtime.hass.services.async_call("voip_stack", "answer", {
                "device_id": endpoint.device_id, "media_client_id": "av-browser-client", "send_video": True,
            }, blocking=True)
        call_id = runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
        client = runtime.calls.sip_client_for(call_id)
        from custom_components.voip_stack.runtime_data import sip_endpoint_manager
        def source_dialog():
            return client.dialog if client is not None else sip_endpoint_manager(runtime.hass).invite_for_call(call_id)
        await wait_for(lambda: source_dialog() is not None and runtime.calls.get_session(call_id).state == "in_call")
        if source_dialog().video_format is None:
            (tmp_path / "peer-output.txt").write_text(registered_phones[0].read())
            for index, body in enumerate(responses):
                (tmp_path / f"peer-answer-{index}.sdp").write_bytes(body)
        assert source_dialog().video_format is not None
        from custom_components.voip_stack.websocket_api import _ha_softphone_state
        assert _ha_softphone_state(runtime.hass, endpoint.endpoint_id)["parking"]["video_supported"] is True
        original_wire_id = source_dialog().call_id
        audio = audio_ws_view._active_softphone_media_session(runtime.hass, endpoint.endpoint_id)
        video = video_ws_view._active_video_session(runtime.hass, endpoint.endpoint_id)
        assert video is not None
        video_ws_view._bind_video_stream(runtime.hass, video)
        audio_browser, video_browser = Browser(), Browser()
        tasks.append(asyncio.create_task(audio_ws_view._run_audio_session(runtime.hass, audio_browser, audio,
            endpoint_id=endpoint.endpoint_id)))

        async def run_video():
            owner = MediaWebSocketOwner(websocket=video_browser, client_id="av-browser-client")
            async with async_media_websocket_session(runtime.runtime.media, runtime.calls, call_id,
                    endpoint.endpoint_id, owner, channel="video", timeout=2, shutdown_event=None,
                    pin_client_identity=True, local_bridge=None, publish_state=lambda: None):
                await video_ws_view._run_video_session(runtime.hass, video_browser, video, endpoint_id=endpoint.endpoint_id)
        tasks.append(asyncio.create_task(run_video()))
        await asyncio.wait_for(audio_browser.frames.get(), 2)
        assert len(await asyncio.wait_for(video_browser.frames.get(), 3)) > 6
        result = await runtime.hass.services.async_call("voip_stack", "park", {"device_id": endpoint.device_id},
                                                       blocking=True, return_response=True)
        assert result["call_id"] == call_id and result["slot"] == "701"
        assert result["generation"] == runtime.calls.get_session(call_id).generation
        await asyncio.wait_for(asyncio.gather(*tasks), 3)
        assert audio_browser.closed and video_browser.closed
        application = runtime.calls.resource_for(call_id, "parking")
        held_video = application.media.video_hold
        assert held_video is not None and held_video.current
        source_video_stream = held_video.stream
        video_identity = (source_video_stream.rtp_socket, source_video_stream.rtcp_socket,
            source_video_stream.rtp_transport, source_video_stream.rtcp_transport, source_video_stream.lease)
        assert source_dialog().call_id == original_wire_id
        assert client is None or not client._closed
        if pickup_target == "browser":
            from .test_retained_browser_video_handoff_ha import attach_recipient_audio
            async def pickup_ready():
                pending = asyncio.create_task(runtime.hass.services.async_call('voip_stack', 'call', {
                    'device_id': endpoint.device_id, 'destination': '701', 'media_client_id': 'av-browser-client',
                    'send_video': True,
                }, blocking=True))
                try:
                    await wait_for(lambda: pending.done() or runtime.calls.resource_for(call_id,
                        f'softphone_media_endpoint:{endpoint.endpoint_id}') is not None)
                    active_audio = boundary = None
                    if not pending.done():
                        active_audio, boundary = await attach_recipient_audio(
                            SimpleNamespace(lab=runtime, call_id=call_id, tasks=tasks), endpoint,
                            client_id='av-browser-client')
                    await pending
                    return active_audio, boundary
                finally:
                    if not pending.done():
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
            if not camera_enabled:
                native_transition = runtime.calls.transition
                old_media = application.media
                old_ports = set(runtime.runtime.rtp_port_pool["used"])
                rejected = []

                def reject_answer_claim(*args, **kwargs):
                    if kwargs.get("owner") == "ha_softphone" and kwargs.get("state") == "in_call" and not rejected:
                        rejected.append(True)
                        return None
                    return native_transition(*args, **kwargs)

                with monkeypatch.context() as fault:
                    fault.setattr(runtime.calls, "transition", reject_answer_claim)
                    with pytest.raises(ParkingError, match='could not accept'):
                        await pickup_ready()
                assert rejected and application.media is old_media and not old_media.closed.is_set()
                assert old_media.video_hold is held_video and held_video.current
                assert runtime.calls.get_session(call_id).owner == "parking"
                assert get_parking_lot(runtime.hass).calls["701"].claim is None
                assert runtime.runtime.rtp_port_pool["used"] == old_ports
                assert source_dialog().call_id == original_wire_id
            audio, audio_browser = await pickup_ready()
            assert not get_parking_lot(runtime.hass).calls
            video = video_ws_view._active_video_session(runtime.hass, endpoint.endpoint_id)
            assert video is not None and video.local_direction == ("sendrecv" if camera_enabled else "recvonly")
            if client is not None:
                assert video.request_remote_keyframe == client.request_video_keyframe
                info_responses = []
                native_request = client._send_in_dialog_request

                async def observe_info(method, **kwargs):
                    response = await native_request(method, **kwargs)
                    if method == "INFO":
                        info_responses.append(response)
                    return response

                monkeypatch.setattr(client, "_send_in_dialog_request", observe_info)
                accepted = await video.request_remote_keyframe()
                response = info_responses[-1]
                # Baresip4.6 accepts only DTMF or empty INFO (call.c2008);
                # unsupported legacy media-control receives488 on this dialog.
                assert response is not None and response.status_code in (200, 488)
                assert accepted is (response.status_code == 200)
                assert response.header("Call-ID") == original_wire_id
                assert info_responses[-1].header("CSeq").endswith(" INFO")
            video_ws_view._bind_video_stream(runtime.hass, video)
            video_browser = Browser()
            tasks.append(asyncio.create_task(run_video()))
            await asyncio.wait_for(audio_browser.audio.get(), 2)
            # Baresip 4.6 avcodec_keyint is seconds (gop_size = keyint * fps).
            # The existing peer fixture uses a five-second GOP.
            assert len(await asyncio.wait_for(video_browser.frames.get(), 6)) > 6
            assert source_dialog().call_id == original_wire_id
            await runtime.hass.services.async_call("voip_stack", "hangup", {"device_id": endpoint.device_id}, blocking=True)
            await wait_for(lambda: not runtime.calls.sessions)
            assert not runtime.runtime.rtp_port_pool["used"]
            return
        await asyncio.to_thread(registered_phones[1].dial, "701")
        await wait_for(lambda: not get_parking_lot(runtime.hass).calls)
        relay = runtime.calls.resource_for(call_id, "relay")
        video_relay = relay.video_relay
        assert video_relay.left_stream is source_video_stream
        assert (source_video_stream.rtp_socket, source_video_stream.rtcp_socket,
            source_video_stream.rtp_transport, source_video_stream.rtcp_transport, source_video_stream.lease) == video_identity
        await wait_for(lambda: relay.left_tx_packets > 20 and relay.right_tx_packets > 20
                       and video_relay.right_tx_packets > 10
                       and video_relay.left_tx_packets > 10)
        assert source_dialog().call_id == original_wire_id and registered_phones[0].read().count("Call established") == 1
        await asyncio.to_thread(registered_phones[1].hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool["used"]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_local_browser_video_snapshot_supports_shared_video_parking(trunks):
    from custom_components.voip_stack.local_softphone_runtime import (
        async_setup_local_softphone_bridge, async_shutdown_local_softphone_bridge, start_local_softphone_call,
    )
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.websocket_api import _ha_softphone_state
    runtime = trunks
    for name in ("video-local-a", "video-local-b"):
        runtime.runtime.endpoints.register(PhoneEndpoint(endpoint_id=name, name=name,
            device_id="device-" + name, kind=EndpointKind.BROWSER, availability="available",
            capabilities=frozenset({"audio", "dtmf", "video"})))
    bridge = async_setup_local_softphone_bridge(runtime.hass)
    call = start_local_softphone_call(runtime.hass, "video-local-a", "video-local-b",
        caller_owner_id="owner-a", request_video=True, enable_caller_video_send=True)
    try:
        bridge.answer(call.call_id, "video-local-b", "owner-b", enable_video_send=True)
        snapshot = _ha_softphone_state(runtime.hass, "video-local-a")
        assert snapshot["video_active"] is True
        assert snapshot["parking"]["video_supported"] is True
        assert runtime.calls.get_session(call.call_id).owner == "local_bridge"
    finally:
        await runtime.calls.terminate_call_wait(call.call_id, reason="fixture_cleanup")
        async_shutdown_local_softphone_bridge(runtime.hass)


@pytest.mark.fault
@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"video": ("transfer_a", "transfer_b", "transfer_c"),
                                                "manual": "transfer_c"}], indirect=True)
@pytest.mark.parametrize("failure", ["reject", "cancel"])
async def test_video_pickup_before_answer_failure_preserves_park_and_retry(registered_phones, trunks, failure):
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.store import config_entry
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
    await wait_for(lambda: runtime.runtime.rtp_port_pool["used"] == {
        media.audio_leg.local_port, source_stream.local_port})
    ports = set(runtime.runtime.rtp_port_pool["used"])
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
        assert runtime.runtime.rtp_port_pool["used"] == ports
        await asyncio.to_thread(picker.dial, "701")
        await wait_for(lambda: not lot.calls)
        relay = runtime.calls.resource_for(session.call_id, "relay")
        video = relay.video_relay
        assert video.left_stream is source_stream
        await wait_for(lambda: relay.left_tx_packets > 20 and relay.right_tx_packets > 20
                       and video.left_tx_packets > 5 and video.right_tx_packets > 5)
        await asyncio.to_thread(picker.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool["used"]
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
    from custom_components.voip_stack.parking import get_parking_lot, park_established_sip_call
    from custom_components.voip_stack.store import config_entry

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
    client = runtime.calls.sip_client_for(destination_id)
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
        ports = set(runtime.runtime.rtp_port_pool["used"])
        pending = asyncio.create_task(park_established_sip_call(
            runtime.hass, session.call_id, "transfer_a" if park_origin == "caller" else "transfer_b"))
        waiting_task = asyncio.create_task(waiting.wait())
        done, _ = await asyncio.wait({pending, waiting_task}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
        assert waiting_task in done and not pending.done(), "parking overtook the pending media commit"
        assert not lot.calls and set(runtime.calls.sessions) == {session.call_id}
        assert runtime.calls.resource_for(session.call_id, "relay") is relay
        assert video._staged_peers == stages and runtime.runtime.rtp_port_pool["used"] == ports
        if outcome == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert not settled.is_set() and video._staged_peers == stages
        elif outcome == "terminated":
            runtime.calls.request_termination(session.call_id, TerminationIntent("waiting_owner_ended"),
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
    assert not lot.calls and not runtime.runtime.rtp_port_pool["used"]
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
    assert not lot.calls and not runtime.runtime.rtp_port_pool["used"]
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
    from custom_components.voip_stack.endpoint_session import CallLeg, EndpointCallSession
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.sip_rtp_bridge import SipRtpRelay
    from custom_components.voip_stack.store import config_entry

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
    native_cleanup = EndpointCallSession._run_termination
    paused_task = None
    stop_claimed = False
    service_task = None

    async def pause_after_close():
        nonlocal paused_task
        paused_task = asyncio.current_task()
        closed.set()
        await resume.wait()

    async def close_leg(current, reason):
        await native_close(current, reason)
        if (
            boundary == "leg"
            and current is leg
            and asyncio.current_task().get_name().startswith("parking-retire-")
        ):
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
    monkeypatch.setattr(EndpointCallSession, "_run_termination", terminate)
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
        retired = leg if boundary == "leg" else relay
        assert any(resource.value is retired for resource in session.resources)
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
        assert not runtime.runtime.rtp_port_pool["used"]
        assert not get_parking_lot(runtime.hass).calls
        assert not session.endpoint_claims




@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"video": ("transfer_a", "transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("unavailable", ["known_audio_only", "video_disabled"])
async def test_service_video_parking_adapts_to_audio_only_pickup(
    registered_phones, trunks, unavailable, tmp_path,
):
    from custom_components.voip_stack.const import CONF_SIP_VIDEO
    from custom_components.voip_stack.endpoint_routing import peer_video_codec
    from .test_video_originate_unknown_ha import set_configured_video_policy
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.store import config_entry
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
    await wait_for(lambda: runtime.runtime.rtp_port_pool["used"] == {
        media.audio_leg.local_port, stream.local_port})
    ports = set(runtime.runtime.rtp_port_pool['used'])
    identity = (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease,
        stream.rtp_transport, stream.rtcp_transport)
    runtime.runtime.endpoints.update("transfer_c", device_id="audio-pickup-picker")
    if unavailable == "known_audio_only":
        set_configured_video_policy(runtime, "transfer_c", False)
        registrar = runtime.calls.component("registrar")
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
    assert set(runtime.runtime.rtp_port_pool['used']) == ports | {resumed.right_media.local_port}
    assert (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease,
        stream.rtp_transport, stream.rtcp_transport) == identity
    destination = runtime.calls.sip_client_for(runtime.calls.bridge_link_for(session.call_id))
    assert destination.dialog is not None and destination.dialog.video_format is None
    assert "m=video" not in destination.dialog.local_sdp_body
    await wait_for(lambda: resumed.left_tx_packets > 60 and resumed.right_tx_packets > 60)
    assert new_hold.current and new_hold.received > 0
    assert caller.read().count("Call established") == 1
    await asyncio.to_thread(picker.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not lot.calls and not runtime.runtime.rtp_port_pool["used"]
    assert not runtime.calls.endpoint_claims_snapshot() and not runtime.calls.relays_snapshot()
    for peer in registered_phones:
        await asyncio.to_thread(peer.close)
    assert_peer_audio_tones(tmp_path, (("transfer_a", 650), ("transfer_c", 450)))
