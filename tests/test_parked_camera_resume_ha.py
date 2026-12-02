"""A parked call keeps its accepted media owner across camera OFF and ON."""
import asyncio
import struct as struct
from types import SimpleNamespace
from aiohttp import WSMsgType
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components import voip_stack
from custom_components.voip_stack import video_ws_view
from custom_components.voip_stack.audio_ws import encode_audio_frame as encode_audio_frame, decode_audio_frame as decode_audio_frame
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.media_ws_session import async_media_websocket_session as async_media_websocket_session
from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner as MediaWebSocketOwner
from .browser_pcm_probe import verify_pcm_only
from .test_owned_video_hold_sequence_ha import BrowserBoundary as BrowserBoundary, verify_browser_media, wait_until
from custom_components.voip_stack.browser_phone_data import _ha_softphone_store
from custom_components.voip_stack.core import sdp
from .test_parked_browser_video_retarget_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations, park_and_picker, pickup,
    verify_resumed_browser_media,
)

pytestmark = pytest.mark.ha


def audio_identity(state):
    owner = state.lab.calls.get_leg_media(state.call_id, state.client.dialog_ids.call_id)
    assert owner is not None and owner.audio is not None
    audio = owner.audio
    stream = audio.stream
    return (audio, audio.receiver, audio.encoder, audio.sender,
        stream.rtp_transport, stream.rtcp_transport,
        stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease)


async def remote_video_contract(state, monkeypatch, *, direction='inactive', video=True):
    """Change real accepted SIP capability on the same RTP/RTCP endpoints."""
    from custom_components.voip_stack.core import sip
    previous = state.client.dialog
    replies = asyncio.Queue()
    sequence = getattr(state, 'remote_offer_sequence', 40)
    state.remote_offer_sequence = sequence + 1
    native_receive = state.peer.phone.datagram_received
    def receive(raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            replies.put_nowait(message)
        native_receive(raw, address)
    signaling_port = state.peer.phone.transport.get_extra_info('sockname')[1]
    headers = [('Via', f'SIP/2.0/UDP 127.0.0.1:{signaling_port};branch=z9hG4bK-camera-contract-{sequence};rport'),
        ('From', f'<{previous.remote_uri}>;tag={state.client.dialog_ids.remote_tag}'),
        ('To', f'<{previous.local_uri}>;tag={state.client.dialog_ids.local_tag}'),
        ('Call-ID', previous.call_id), ('CSeq', f'{sequence} INVITE'),
        ('Contact', f'<sip:bedroom@127.0.0.1:{signaling_port}>'), ('Content-Type', 'application/sdp')]
    body = ('v=0\r\n' + f'o=- 1 {sequence} IN IP4 127.0.0.1\r\ns=Independent camera contract\r\n'
        'c=IN IP4 127.0.0.1\r\nt=0 0\r\n'
        f'm=audio {state.peer.phone.rtp_socket.getsockname()[1]} RTP/AVP {state.peer.phone.payload_type}\r\n'
        f'a=rtpmap:{state.peer.phone.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n'
        f'm=video {state.peer.video_socket.getsockname()[1] if video else 0} RTP/AVP 26\r\n'
        f'a=rtpmap:26 JPEG/90000\r\na={direction}\r\n')
    with monkeypatch.context() as receiver:
        receiver.setattr(state.peer.phone, 'datagram_received', receive)
        state.peer.phone.transport.sendto(sip.build_request('INVITE', previous.local_uri, headers, body.encode()),
            state.peer.phone.remote)
        async with asyncio.timeout(2):
            while True:
                reply = await replies.get()
                if reply.header('CSeq') == f'{sequence} INVITE' and reply.status_code >= 200:
                    break
        assert reply.status_code == 200
        ack = [(name, value) for name, value in headers if name not in {'CSeq', 'Content-Type'}]
        ack.append(('CSeq', f'{sequence} ACK'))
        state.peer.phone.transport.sendto(sip.build_request('ACK', previous.local_uri, ack), state.peer.phone.remote)
        await wait_until(lambda: state.client.dialog is not previous)
    accepted = state.client.dialog
    assert accepted.local_rtp_port == previous.local_rtp_port
    if video:
        assert accepted.local_video_rtp_port == previous.local_video_rtp_port
    state.peer.direction = accepted.local_video_direction
    return accepted


@pytest.mark.parametrize('source_call', [False, True], indirect=True)
@pytest.mark.parametrize('reject_off_video', [True, False])
async def test_pickup_camera_off_on_retains_current_wire_and_media(source_call, monkeypatch, reject_off_video):
    state = source_call
    picker, _application = await park_and_picker(state)
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.store import config_entry
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=picker.name, unique_id='phone:' + picker.endpoint_id,
        data={'kind': 'browser', 'name': picker.name, 'username': picker.endpoint_id, 'video_enabled': True}))
    await pickup(state, picker)
    await verify_resumed_browser_media(state, picker, receive_video=state.peer.direction == 'sendrecv')
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    native_respond = state.peer.phone.respond
    def respond(request, remote, status, body=b''):
        offered = sdp.parse_video_sdp(request.body)
        if reject_off_video and offered and offered['direction'] == 'recvonly':
            body = body.replace(f'm=video {state.peer.video_socket.getsockname()[1]}'.encode(), b'm=video 0')
        native_respond(request, remote, status, body)
    monkeypatch.setattr(state.peer.phone, 'respond', respond)
    # Once video is rejected there is no live remote endpoint to retarget.
    state.peer.require_inactive_for_retarget = False
    before = len(state.peer.events)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    audio = state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)]
    identity = audio_identity(state)
    audio_port = audio.local_rtp_port
    previous_dialog = state.client.dialog
    gateway = media['gateway_video']
    video_owner = gateway.source_stream
    video_identity = (video_owner.rtp_transport, video_owner.rtcp_transport,
        video_owner.rtp_socket.fileno(), video_owner.rtcp_socket.fileno(), video_owner.lease)
    for enabled in ((False, False, True) if reject_off_video else (False, True)):
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': enabled}, blocking=True)
        await asyncio.sleep(0)
        store = _ha_softphone_store(state.lab.hass, picker.endpoint_id)
        assert store['send_video'] is enabled
        assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'
        assert state.lab.calls.resource_for(state.call_id, 'softphone_media') is media
        assert audio_identity(state) == identity
        assert audio.audio_leg is identity[0] and audio.local_rtp_port == audio_port
        assert not identity[-1].released
        assert state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)] is audio
        assert gateway.source_stream is video_owner
        assert (video_owner.rtp_transport, video_owner.rtcp_transport,
            video_owner.rtp_socket.fileno(), video_owner.rtcp_socket.fileno(), video_owner.lease) == video_identity
        await verify_pcm_only(state)
        active = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id)
        assert active is not None and active.local_rtp_port == media['video_stream'].local_port
        assert active.remote_rtp_port == gateway.video.right_port
        assert active.local_direction == media['video_direction']
        assert active.camera_send_enabled is enabled
        if enabled:
            assert store['video_negotiated'] is True
            assert media['video_direction'] in {'sendonly', 'sendrecv'}
            await verify_browser_media(state)
    # Camera consent gates the browser consumer, without revoking an already
    # accepted peer capability or creating a new offer solely to move media.
    assert state.client.dialog is previous_dialog
    assert state.peer.events[before:] == []


@pytest.mark.parametrize('direction', ['browser-to-sip', 'sip-to-browser'])
async def test_pcm_probe_rejects_replayed_samples_from_previous_invocation(source_call, monkeypatch, direction):
    """A live route carrying previous PCM cannot satisfy the next probe."""
    from dataclasses import replace

    state = source_call
    captured, attempted = {}, []
    replay = False
    put_message = state.boundary.messages.put_nowait
    peer_socket = state.peer.phone.rtp_socket

    def capture_browser(message):
        if message.type == WSMsgType.BINARY:
            if replay and direction == 'browser-to-sip':
                attempted.append(message.data)
                message = SimpleNamespace(type=message.type, data=captured['browser-to-sip'])
            elif not replay:
                captured['browser-to-sip'] = message.data
        put_message(message)

    class PeerCapture:
        def __getattr__(self, name):
            return getattr(peer_socket, name)

        def sendto(self, raw, address):
            packet = rtp.parse_packet(raw)
            if replay and direction == 'sip-to-browser':
                attempted.append(packet.payload)
                # Keep fresh RTP headers: the rejected result must be stale
                # PCM, rather than a packet dropped as a duplicate.
                raw = rtp.build_packet(replace(packet, payload=captured['sip-to-browser']))
            elif not replay:
                captured['sip-to-browser'] = packet.payload
            return peer_socket.sendto(raw, address)

    with monkeypatch.context() as capture:
        capture.setattr(state.boundary.messages, 'put_nowait', capture_browser)
        capture.setattr(state.peer.phone, 'rtp_socket', PeerCapture())
        await verify_pcm_only(state)
        assert captured.keys() == {'browser-to-sip', 'sip-to-browser'}
        replay = True
        with pytest.raises(TimeoutError):
            await verify_pcm_only(state)
        assert attempted and all(value != captured[direction] for value in attempted)
        replay = False
        await verify_pcm_only(state)


@pytest.mark.parametrize('change', ['cancel', 'cancel_twice', 'owner', 'descriptor', 'dialog'])
async def test_pending_camera_choice_cannot_mutate_a_successor_or_escape_cancellation(source_call, monkeypatch, change):
    from custom_components.voip_stack import bridge_media_updates, softphone_video_intent as module
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    previous_source, previous_direction = media['invite'], media['video_direction']
    identity = audio_identity(state)
    previous = state.client.dialog
    prepared, release = asyncio.Event(), asyncio.Event()
    native_prepare = bridge_media_updates.prepare_source_video_update

    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        assert candidate is not None
        prepared.set()
        await release.wait()
        return candidate
    monkeypatch.setattr(bridge_media_updates, 'prepare_source_video_update', pause)
    _ha_softphone_store(state.lab.hass, picker.endpoint_id)['send_video'] = True
    task = asyncio.create_task(module.async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, True))
    try:
        await asyncio.wait_for(prepared.wait(), 2)
        if change.startswith('cancel'):
            task.cancel()
            await asyncio.sleep(0)
            if change == 'cancel_twice':
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done()
        elif change == 'owner':
            from custom_components.voip_stack.endpoint_session import SessionHandoff
            from custom_components.voip_stack.media_camera_authorization import request_camera_send
            session = state.lab.calls.get_session(state.call_id)
            old_control = session.control
            with SessionHandoff(state.lab.calls, session):
                state.lab.calls.transition(state.call_id, owner='successor', state='in_call')
            successor_control = session.control
            assert successor_control is not old_control
            # A fresh explicit consent belongs to the new control. Cleanup of
            # the suspended operation must not restore its older OFF snapshot.
            assert request_camera_send(state.lab.hass, session,
                picker.endpoint_id, True).admitted().apply()
        elif change == 'descriptor':
            state.lab.calls.take_media(state.call_id)
            successor = dict(media)
            state.lab.calls.attach_media(state.call_id, successor)
        else:
            candidate = state.client._prepared_reinvite[1]
            assert state.client.commit_prepared_reinvite(previous, candidate)
            updated = await state.client.async_prepare_video_reinvite(expected_dialog=candidate,
                local_video_rtp_port=candidate.local_video_rtp_port,
                video_formats=state.client.video_formats, video_direction='sendonly')
            assert updated is not None and state.client.commit_prepared_reinvite(candidate, updated)
            successor_dialog = state.client.dialog
        release.set()
        if change.startswith('cancel'):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            assert state.peer.direction == previous.local_video_direction
            assert state.client._prepared_reinvite is None
        else:
            with pytest.raises(RuntimeError, match='changed|stale'):
                await asyncio.wait_for(task, 3)
            if change == 'owner':
                assert state.lab.calls.get_session(state.call_id).control is successor_control
                assert media['camera_send_authorized'] is True
            elif change == 'descriptor':
                assert state.lab.calls.resource_for(state.call_id, 'softphone_media') is successor
                assert successor == media
            else:
                assert state.client.dialog is successor_dialog
        if change not in {'owner', 'descriptor'}:
            assert state.client._prepared_reinvite is None
        if change.startswith('cancel'):
            from custom_components.voip_stack.local_call_media import LocalAudioContract
            # A compensating 2xx is a fresh complete answer. The descriptor
            # must reflect it instead of resurrecting the pre-offer snapshot.
            assert state.client.dialog is not previous
            accepted = LocalAudioContract.from_dialog(state.client.dialog)
            assert {name: getattr(media['invite'], name) for name in LocalAudioContract.__dataclass_fields__} == {
                name: getattr(accepted, name) for name in LocalAudioContract.__dataclass_fields__}
            assert audio_identity(state)[0].contract == accepted
        else:
            assert media['invite'] is previous_source
        assert media['video_direction'] == previous_direction
        assert audio_identity(state) == identity and not identity[-1].released
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
        if change in {'owner', 'descriptor'}:
            from custom_components.voip_stack.endpoint_session import TerminationIntent
            candidate = state.client._prepared_reinvite[1]
            await state.lab.calls.request_termination(state.call_id, TerminationIntent.from_external('superseded_generation'))
            await wait_until(lambda: not state.lab.calls.sessions)
            assert state.client.dialog is None
            assert state.client.prepared_reinvite_identity(candidate) is None
            assert not state.lab.runtime.rtp_port_pool['used']
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_failed_current_camera_restore_terminates_only_its_call(source_call, monkeypatch):
    from custom_components.voip_stack import bridge_media_updates, softphone_video_intent as module
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    native_answer = state.peer.phone.answer
    restore_rejected = []
    def answer():
        peer = state.peer
        request, remote = peer.phone.last_request, peer.phone.remote
        video = sdp.parse_video_sdp(request.body)
        if video['direction'] == 'inactive':
            restore_rejected.append(True)
            peer.finish(request, remote, int(video['media_port']), video['direction'], 488)
            return
        native_answer()
    monkeypatch.setattr(state.peer.phone, 'answer', answer)
    async def invalid(*args, **kwargs):
        raise ValueError('candidate connection rejected')
    monkeypatch.setattr(bridge_media_updates, 'prepare_owned_video_generation', invalid)
    _ha_softphone_store(state.lab.hass, picker.endpoint_id)['send_video'] = True
    with pytest.raises(ValueError, match='candidate connection rejected'):
        await module.async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, True)
    assert restore_rejected
    await wait_until(lambda: not state.lab.calls.sessions)
    assert state.client.dialog is None and state.client._prepared_reinvite is None
    assert any(request.method == 'BYE' for request in state.peer.phone.requests)
    assert not state.lab.runtime.rtp_port_pool['used']


async def test_camera_offer_keeps_peer_audio_delta_on_existing_browser_owner(source_call, monkeypatch):
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    native_respond = state.peer.phone.respond
    def respond(request, remote, status, body=b''):
        native_respond(request, remote, status, body.replace(b'a=ptime:10', b'a=ptime:20'))
    monkeypatch.setattr(state.peer.phone, 'respond', respond)
    audio = state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)]
    leg = audio.audio_leg
    descriptors = leg.stream.rtp_transport, leg.stream.rtcp_transport, leg.sender
    native_update = leg.prepare_media_update
    calls = []
    def observe(contract):
        calls.append(contract)
        return native_update(contract)
    monkeypatch.setattr(leg, 'prepare_media_update', observe)
    generation = leg.media_generation
    before_offers = len(state.peer.events)
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': True}, blocking=True)
    assert len(state.peer.events) == before_offers + 1
    assert len(calls) == 1
    assert leg.contract.send_format.frame_ms == 20
    assert leg.media_generation == generation + 1
    assert audio.audio_leg is leg
    assert (leg.stream.rtp_transport, leg.stream.rtcp_transport, leg.sender) == descriptors
    assert state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)] is audio
    assert state.lab.calls.resource_for(state.call_id, 'softphone_media')['invite'].send_format == leg.contract.send_format
    await verify_pcm_only(state)


@pytest.mark.parametrize('failure', ['cancel', 'commit'])
async def test_camera_failure_discards_only_unapplied_audio_before_full_compensation(source_call, monkeypatch, failure):
    from custom_components.voip_stack import bridge_media_updates, softphone_video_intent as module
    from custom_components.voip_stack.sip_endpoint import PreparedEndpointVideoReinvite
    state = source_call
    picker = await configured_picker(state)
    previous = await remote_video_contract(state, monkeypatch)
    leg = audio_identity(state)[0]
    identity = (leg, leg.sender, leg.stream.rtp_transport, leg.stream.rtcp_transport,
        leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease)
    before_offers = len(state.peer.events)
    native_respond = state.peer.phone.respond
    def respond(request, remote, status, body=b''):
        native_respond(request, remote, status, body.replace(b'a=ptime:10', b'a=ptime:20'))
    monkeypatch.setattr(state.peer.phone, 'respond', respond)
    entered, release = asyncio.Event(), asyncio.Event()
    events = []
    native_generation = bridge_media_updates.prepare_owned_video_generation
    async def prepare(*args, **kwargs):
        native_apply, native_rollback = await native_generation(*args, **kwargs)
        async def commit():
            events.append('commit')
            if failure == 'cancel':
                entered.set()
                await release.wait()
            return await native_apply()
        async def rollback():
            events.append('rollback')
            return await native_rollback()
        return commit, rollback
    monkeypatch.setattr(bridge_media_updates, 'prepare_owned_video_generation', prepare)
    native_commit = PreparedEndpointVideoReinvite.commit
    rejected = False
    def reject(prepared):
        nonlocal rejected
        if not rejected:
            rejected = True
            events.append('rejected')
            return False
        return native_commit(prepared)
    if failure == 'commit':
        monkeypatch.setattr(PreparedEndpointVideoReinvite, 'commit', reject)
    _ha_softphone_store(state.lab.hass, picker.endpoint_id)['send_video'] = True
    task = asyncio.create_task(module.async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, True))
    try:
        if failure == 'cancel':
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            # The accepted generation settles under a shield. Cancellation
            # must drain that commit before compensating its actual answer.
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            with pytest.raises(RuntimeError, match='changed before media commit'):
                await asyncio.wait_for(task, 3)
        if failure == 'cancel':
            # Cancellation drains the accepted, shielded commit. It must
            # apply a complete compensation instead of discarding live media.
            assert events == ['commit', 'commit']
        else:
            # The rejected publication restores the candidate, then applies
            # the full answer actually accepted by the compensating offer.
            assert events == ['commit', 'rejected', 'rollback', 'commit']
        assert len(state.peer.events) == before_offers + 2
        assert state.client._prepared_reinvite is None
        assert state.client.dialog.local_video_direction == previous.local_video_direction
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
        # The compensating SIP answer's accepted audio ptime is authoritative.
        assert leg.contract.send_format == state.client.dialog.send_format
        assert leg.contract.send_format.frame_ms == 20
        assert (leg, leg.sender, leg.stream.rtp_transport, leg.stream.rtcp_transport,
            leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease) == identity
        assert not identity[-1].released
        await verify_pcm_only(state)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def configured_picker(state):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.store import config_entry
    picker, _application = await park_and_picker(state)
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=picker.name, unique_id='phone:' + picker.endpoint_id,
        data={'kind': 'browser', 'name': picker.name, 'username': picker.endpoint_id, 'video_enabled': True}))
    await pickup(state, picker)
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    await verify_resumed_browser_media(state, picker, receive_video=False)
    return picker


@pytest.mark.parametrize('video', [False, True], ids=['add-video-from-audio-only', 'enable-new-camera-direction'])
async def test_public_park_cannot_adopt_while_camera_offer_is_accepted_pending(source_call, monkeypatch, video):
    from custom_components.voip_stack import bridge_media_updates
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch, video=video)
    accepted, release = asyncio.Event(), asyncio.Event()
    native_prepare = bridge_media_updates.prepare_source_video_update
    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        assert candidate is not None
        accepted.set()
        await release.wait()
        return candidate
    monkeypatch.setattr(bridge_media_updates, 'prepare_source_video_update', pause)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    identity = audio_identity(state)
    camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': True}, blocking=True))
    park = None
    try:
        await asyncio.wait_for(accepted.wait(), 2)
        assert state.client._prepared_reinvite is not None
        park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
            'device_id': picker.device_id}, blocking=True, return_response=True))
        await wait_until(lambda: park.done() or state.lab.calls.resource_for(state.call_id, 'owned_sip_source') is not None)
        captured = state.lab.calls.resource_for(state.call_id, 'owned_sip_source')
        if captured is not None:
            assert not captured.adopted and captured.successor is None
        assert state.lab.calls.resource_for(state.call_id, 'softphone_media') is media
        assert audio_identity(state) == identity and not identity[-1].released
        await verify_pcm_only(state)
        release.set()
        await asyncio.wait_for(camera, 3)
        with pytest.raises(ServiceValidationError, match='changed|progress|pending|busy'):
            await asyncio.wait_for(park, 3)
        assert state.client._prepared_reinvite is None
        assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'
        assert state.lab.calls.resource_for(state.call_id, 'softphone_media') is media
        assert audio_identity(state) == identity and not identity[-1].released
        await verify_pcm_only(state)
        monkeypatch.setattr(bridge_media_updates, 'prepare_source_video_update', native_prepare)
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': True}, blocking=True)
        assert state.client._prepared_reinvite is None
        assert state.client.dialog.local_video_direction != 'inactive'
        retried = await state.lab.hass.services.async_call('voip_stack', 'park', {
            'device_id': picker.device_id}, blocking=True, return_response=True)
        assert retried['slot'] == '701' and retried['call_id'] == state.call_id
        parking_owner = state.lab.calls.resource_for(state.call_id, 'parking')
        hold = parking_owner.media.video_hold
        assert hold.current and hold.peer.send_format.direction != 'inactive'
        owner = state.lab.calls.get_leg_media(state.call_id, state.client.dialog_ids.call_id)
        assert hold.stream is owner.video and hold.leg.peer is hold.peer
        await pickup(state, picker)
        await verify_resumed_browser_media(state, picker, receive_video=state.peer.direction == 'sendrecv')
        assert state.client._prepared_reinvite is None
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
    finally:
        release.set()
        await asyncio.gather(camera, *(tuple([park]) if park is not None else ()), return_exceptions=True)


async def test_committed_parking_rejects_old_browser_camera_before_browser_release(source_call, monkeypatch):
    from custom_components.voip_stack.owned_sip_source import OwnedSipSource
    state = source_call
    picker = await configured_picker(state)
    await verify_pcm_only(state)
    identity = audio_identity(state)
    session = state.lab.calls.get_session(state.call_id)
    token = session.token
    installed, release = asyncio.Event(), asyncio.Event()
    retiring = []
    native_retire = OwnedSipSource._retire_browser_connection
    async def pause(source):
        retiring.append(source)
        installed.set()
        await release.wait()
        return await native_retire(source)
    monkeypatch.setattr(OwnedSipSource, '_retire_browser_connection', pause)
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
        'device_id': picker.device_id}, blocking=True, return_response=True))
    try:
        await asyncio.wait_for(installed.wait(), 3)
        assert not park.done()
        source = retiring[0]
        assert source.adopted and source.successor is None
        assert state.lab.calls.resource_for(state.call_id, 'owned_sip_source') is None
        application = state.lab.calls.resource_for(state.call_id, 'parking')
        assert application is not None and session.control.application is application
        assert state.lab.calls.resource_for(state.call_id, 'relay') is application.media
        assert application.media.video_hold.current
        hold = application.media.video_hold
        assert picker.endpoint_id not in session.endpoint_claims
        assert not state.lab.runtime.endpoints.require(picker.endpoint_id).active_call_id
        assert _ha_softphone_store(state.lab.hass, picker.endpoint_id)['state'] == 'idle'
        before = len(state.peer.events)
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': False}, blocking=True)
        assert len(state.peer.events) == before
        assert state.client._prepared_reinvite is None
        assert application.media.video_hold is hold and hold.current
        assert audio_identity(state) == identity and not identity[-1].released
        # An idle card may change its next-call preference, but its stale
        # camera command must leave the parked caller and accepted media live.
        from custom_components.voip_stack.core.audio_format import AudioFormat
        while not state.peer.phone.audio.empty():
            state.peer.phone.audio.get_nowait()
        async def frames():
            for _ in range(8):
                yield struct.pack('<960h', *([4312] * 960))
        await application.media.play_pcm_stream(frames(), source_format=AudioFormat(48000, frame_ms=20))
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet((await state.peer.phone.audio.get())[0])
                values = struct.unpack(f'!{len(packet.payload) // 2}h', packet.payload)
                if values and abs(sum(values) / len(values) - 4312) < 20:
                    break
        assert session.live and session.token == token and not park.done()
        release.set()
        assert (await asyncio.wait_for(park, 3))['slot'] == '701'
        assert audio_identity(state) == identity and hold.current
        await pickup(state, picker)
        await verify_resumed_browser_media(state, picker, receive_video=state.peer.direction == 'sendrecv')
        assert session.live and session.token == token and audio_identity(state) == identity
    finally:
        release.set()
        await asyncio.gather(park, return_exceptions=True)


async def test_hangup_retires_pending_source_before_new_browser_generation(source_call, monkeypatch):
    from custom_components.voip_stack import bridge_media_updates
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    accepted, release = asyncio.Event(), asyncio.Event()
    candidates = []
    native_prepare = bridge_media_updates.prepare_source_video_update
    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        assert candidate is not None
        candidates.append(candidate.candidate)
        accepted.set()
        await release.wait()
        return candidate
    monkeypatch.setattr(bridge_media_updates, 'prepare_source_video_update', pause)
    camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': True}, blocking=True))
    try:
        await asyncio.wait_for(accepted.wait(), 2)
        await state.lab.hass.services.async_call('voip_stack', 'hangup', {
            'device_id': picker.device_id, 'call_id': state.call_id}, blocking=True)
        await wait_until(lambda: not state.lab.calls.sessions)
        assert state.client.dialog is None
        assert state.client.prepared_reinvite_identity(candidates[0]) is None
        state.peer.require_inactive_for_retarget = False
        native_respond = state.peer.phone.respond
        def matching_sections(request, remote, status, body=b''):
            if sdp.parse_video_sdp(request.body) is None:
                body = body.split(b'm=video', 1)[0]
            native_respond(request, remote, status, body)
        monkeypatch.setattr(state.peer.phone, 'respond', matching_sections)
        await state.lab.hass.services.async_call('voip_stack', 'call', {
            'device_id': picker.device_id, 'destination': 'bedroom0', 'media_client_id': 'new-browser-owner',
            'send_video': True, 'receive_video': False}, blocking=True)
        await wait_until(lambda: (phone := state.lab.runtime.endpoints.get(picker.endpoint_id))
            and phone.active_call_id and phone.active_call_id != state.call_id
            and state.lab.calls.sip_client_for(phone.active_call_id).dialog is not None)
        successor_id = state.lab.runtime.endpoints.get(picker.endpoint_id).active_call_id
        successor = state.lab.calls.sip_client_for(successor_id)
        successor_dialog = successor.dialog
        release.set()
        with pytest.raises(RuntimeError, match='owner changed'):
            await asyncio.wait_for(camera, 3)
        assert state.lab.calls.sip_client_for(successor_id) is successor
        assert successor.dialog is successor_dialog
        assert _ha_softphone_store(state.lab.hass, picker.endpoint_id)['call_id'] == successor_id
        assert state.client.dialog is None
        assert state.client.prepared_reinvite_identity(candidates[0]) is None
        await state.lab.hass.services.async_call('voip_stack', 'hangup', {
            'device_id': picker.device_id, 'call_id': successor_id}, blocking=True)
        await wait_until(lambda: not state.lab.calls.sessions)
        assert not state.lab.runtime.rtp_port_pool['used']
    finally:
        release.set()
        await asyncio.gather(camera, return_exceptions=True)


async def test_released_source_reference_cannot_adopt_after_fresh_capture(source_call):
    from custom_components.voip_stack.owned_sip_source import OwnedSipSource
    from unittest.mock import AsyncMock
    state = source_call
    obsolete = state.owned
    identity = audio_identity(state)
    ports = set(state.lab.runtime.rtp_port_pool['used'])
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.store import config_entry
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=state.endpoint.name, unique_id='phone:' + state.endpoint.endpoint_id,
        data={'kind': 'browser', 'name': state.endpoint.name, 'username': state.endpoint.endpoint_id, 'video_enabled': True}))
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': state.endpoint.device_id, 'send_video': True}, blocking=True)
    assert state.client.dialog is not obsolete.dialog
    before = len(state.peer.events)
    # Discard only the obsolete routing capability; its permanent signaling
    # leg remains the same owner of every codec, descriptor and lease.
    assert state.lab.calls.release_resource(state.call_id,
        f'owned_sip_source:{state.call_id}', value=obsolete, generation=obsolete.generation)
    await obsolete.close('obsolete_capability')
    assert state.lab.calls.resource_for(state.call_id, 'owned_sip_source') is None
    current = OwnedSipSource.capture(state.lab.hass, state.lab.calls.get_session(state.call_id), state.endpoint.endpoint_id)
    assert current is not obsolete
    current.validate()
    with pytest.raises(RuntimeError, match='changed'):
        await obsolete.adopt_application(AsyncMock())
    assert state.lab.calls.resource_for(state.call_id, 'owned_sip_source') is current
    assert audio_identity(state) == identity and not identity[-1].released
    assert set(state.lab.runtime.rtp_port_pool['used']) == ports
    assert len(state.peer.events) == before
    await configured_picker(state)


@pytest.mark.parametrize('enabled', [True, False], ids=['camera-on', 'camera-off'])
async def test_camera_waits_for_prepared_park_connection_before_rechecking_owner(source_call, monkeypatch, enabled):
    from custom_components.voip_stack import media_connections
    from custom_components.voip_stack.browser_gateway_video import BrowserGatewayVideo
    state = source_call
    picker = await configured_picker(state)
    prepared, release = asyncio.Event(), asyncio.Event()
    admitted = asyncio.Event()
    native_prepare = media_connections.prepare_source_application
    native_camera = BrowserGatewayVideo.apply_camera
    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        prepared.set()
        await release.wait()
        return candidate
    async def observe_camera(gateway, *args, **kwargs):
        admitted.set()
        return await native_camera(gateway, *args, **kwargs)
    monkeypatch.setattr(media_connections, 'prepare_source_application', pause)
    monkeypatch.setattr(BrowserGatewayVideo, 'apply_camera', observe_camera)
    identity = audio_identity(state)
    before = len(state.peer.events)
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
        'device_id': picker.device_id}, blocking=True, return_response=True))
    camera = observation = None
    try:
        await asyncio.wait_for(prepared.wait(), 2)
        camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': enabled}, blocking=True))
        observation = asyncio.create_task(admitted.wait())
        await asyncio.wait({observation, camera}, timeout=.05, return_when=asyncio.FIRST_COMPLETED)
        assert not admitted.is_set() and not camera.done()
        await verify_pcm_only(state)
        assert audio_identity(state) == identity
        release.set()
        result = await asyncio.wait_for(park, 3)
        await asyncio.wait_for(camera, 3)
        assert result['slot'] == '701' and result['call_id'] == state.call_id
        assert not admitted.is_set()
        assert state.peer.events[before:] == []
        assert state.client._prepared_reinvite is None
        assert state.lab.calls.get_session(state.call_id).live
        assert audio_identity(state) == identity and not identity[-1].released
        assert state.lab.calls.resource_for(state.call_id, 'relay').rtp_source is identity[3]
        monkeypatch.setattr(media_connections, 'prepare_source_application', native_prepare)
        await pickup(state, picker)
        await verify_resumed_browser_media(state, picker, receive_video=state.peer.direction == 'sendrecv')
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
    finally:
        release.set()
        if observation is not None:
            observation.cancel()
        await asyncio.gather(park, *(tuple([camera]) if camera is not None else ()),
            *(tuple([observation]) if observation is not None else ()), return_exceptions=True)


@pytest.mark.parametrize('enabled', [True, False], ids=['camera-on', 'camera-off'])
async def test_camera_cannot_overtake_public_park_compensation(source_call, monkeypatch, enabled):
    from custom_components.voip_stack.local_call_media import LocalCallMedia
    from custom_components.voip_stack.browser_gateway_video import BrowserGatewayVideo
    state = source_call
    picker = await configured_picker(state)
    restored, release = asyncio.Event(), asyncio.Event()
    admitted = asyncio.Event()
    native_prepare, native_stop = LocalCallMedia.prepare, LocalCallMedia.stop
    native_camera = BrowserGatewayVideo.apply_camera
    candidate_media = None
    async def fail_cutover(media):
        nonlocal candidate_media
        candidate_media = media
        await native_prepare(media)
        raise RuntimeError('injected source acquisition failure')
    async def pause_stop(media):
        await native_stop(media)
        if media is candidate_media:
            restored.set()
            await release.wait()
    async def observe_camera(gateway, *args, **kwargs):
        admitted.set()
        return await native_camera(gateway, *args, **kwargs)
    monkeypatch.setattr(LocalCallMedia, 'prepare', fail_cutover)
    monkeypatch.setattr(LocalCallMedia, 'stop', pause_stop)
    monkeypatch.setattr(BrowserGatewayVideo, 'apply_camera', observe_camera)
    identity = audio_identity(state)
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
        'device_id': picker.device_id}, blocking=True, return_response=True))
    camera = observation = None
    try:
        await asyncio.wait_for(restored.wait(), 3)
        camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': enabled}, blocking=True))
        observation = asyncio.create_task(admitted.wait())
        await asyncio.wait({observation, camera}, timeout=.05, return_when=asyncio.FIRST_COMPLETED)
        assert not admitted.is_set() and not camera.done()
        await verify_pcm_only(state)
        assert audio_identity(state) == identity
        release.set()
        with pytest.raises(ServiceValidationError, match='injected source acquisition failure'):
            await asyncio.wait_for(park, 3)
        await asyncio.wait_for(camera, 3)
        assert state.client._prepared_reinvite is None
        assert state.lab.calls.get_session(state.call_id).live
        assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'
        assert audio_identity(state) == identity and not identity[-1].released
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
        await verify_pcm_only(state)
    finally:
        release.set()
        if observation is not None:
            observation.cancel()
        await asyncio.gather(park, *(tuple([camera]) if camera is not None else ()),
            *(tuple([observation]) if observation is not None else ()), return_exceptions=True)


@pytest.mark.parametrize('remote_direction,consent', [('inactive', True), ('recvonly', False)])
async def test_remote_offer_updates_recreated_browser_direction_without_granting_camera(source_call, monkeypatch,
        remote_direction, consent):
    state = source_call
    picker = await configured_picker(state)
    if not consent:
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': False}, blocking=True)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    assert media['camera_send_authorized'] is consent
    identity = audio_identity(state)
    previous_audio = identity[0].contract
    accepted = await remote_video_contract(state, monkeypatch, direction=remote_direction)
    assert media['camera_send_authorized'] is consent
    # A peer asking to receive video cannot authorize this browser's camera.
    expected_direction = 'inactive' if not consent else sdp.local_direction_for_remote(remote_direction)
    assert accepted.local_video_direction == expected_direction
    recreated = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id)
    assert recreated.local_direction == media['video_direction']
    assert recreated.camera_send_enabled is consent
    if not consent:
        assert recreated.local_direction in {'recvonly', 'inactive'}
    current_identity = audio_identity(state)
    assert current_identity[0] is identity[0] and current_identity[3:] == identity[3:]
    assert not identity[-1].released
    from custom_components.voip_stack.local_call_media import LocalAudioContract
    actual_audio = LocalAudioContract.from_dialog(accepted)
    assert identity[0].contract == actual_audio
    # This independent remote offer also declares 10 ms PCM. Only a genuinely
    # changed codec contract may replace a decoder or encoder on that leg.
    if (actual_audio.recv_format, actual_audio.recv_formats) == (
            previous_audio.recv_format, previous_audio.recv_formats):
        assert current_identity[1] is identity[1]
    else:
        assert current_identity[1] is not identity[1]
    if (actual_audio.send_format, actual_audio.send_formats) == (
            previous_audio.send_format, previous_audio.send_formats):
        assert current_identity[2] is identity[2]
    else:
        assert current_identity[2] is not identity[2]
    await verify_pcm_only(state)
