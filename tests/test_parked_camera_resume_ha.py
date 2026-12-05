"""A parked call keeps its accepted media owner across camera OFF and ON."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from
import asyncio
import struct as struct
from types import SimpleNamespace
from aiohttp import WSMsgType
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.voip_stack.ha.services import service_handlers as voip_stack
from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame as encode_audio_frame, decode_audio_frame as decode_audio_frame
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.ha.web.media_ws_session import async_media_websocket_session as async_media_websocket_session
from custom_components.voip_stack.ha.web.websocket_owner import MediaWebSocketOwner as MediaWebSocketOwner
from .browser_pcm_probe import verify_pcm_only
from .native_video_test_inputs import originate_document, replace_document_media, document_media, document_participant, native_relation, current_audio, current_video
from .test_owned_video_hold_sequence_ha import BrowserBoundary as BrowserBoundary, verify_browser_media, wait_until
from custom_components.voip_stack.ha.presentation.browser_phone_data import _ha_softphone_store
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
    from custom_components.voip_stack.ha.configuration.store import config_entry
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
    media = document_media(state)
    audio = state.audio
    frame_audio = audio.frame_audio
    identity = audio_identity(state)
    audio_port = identity[0].local_port
    previous_dialog = state.client.dialog
    relation = native_relation(state)
    video_owner = relation.remote_owner.video
    video_identity = (video_owner.rtp_transport, video_owner.rtcp_transport,
        video_owner.rtp_socket.fileno(), video_owner.rtcp_socket.fileno(), video_owner.lease)
    for enabled in ((False, False, True) if reject_off_video else (False, True)):
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': enabled}, blocking=True)
        await asyncio.sleep(0)
        store = _ha_softphone_store(state.lab.hass, picker.endpoint_id)
        assert store['send_video'] is enabled
        session = state.lab.calls.get_session(state.call_id)
        assert session.control.application is None
        assert document_participant(state).driver.current()
        assert document_media(state) is media
        assert audio_identity(state) == identity
        assert current_audio(state).frame_audio is frame_audio
        assert state.client.dialog.local_rtp_port == audio_port
        assert state.lab.runtime.rtp_port_pool.snapshot().used_ports == {audio_port, video_owner.rtp_socket.getsockname()[1]}
        assert not identity[-1].released
        assert relation.remote_owner.video is video_owner
        assert (video_owner.rtp_transport, video_owner.rtcp_transport,
            video_owner.rtp_socket.fileno(), video_owner.rtcp_socket.fileno(), video_owner.lease) == video_identity
        await verify_pcm_only(state)
        assert relation.component.stream is video_owner
        assert relation.component.codec.remote_rtp_port == state.client.dialog.remote_video_rtp_port
        assert relation.component.codec.local_direction == media['video_direction']
        assert relation.send_camera is enabled
        assert relation.component.codec.camera_send_enabled is enabled
        if enabled:
            assert store['video_negotiated'] is True
            assert media['video_direction'] in {'sendonly', 'sendrecv'}
            active = current_video(state)
            assert active is not None and active.port is document_video_port(document_participant(state))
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
    from custom_components.voip_stack.ha.media import document_sip_video
    from custom_components.voip_stack.ha.services import softphone_video_intent as module
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    media = document_media(state)
    previous_source, previous_direction = state.client.dialog, media['video_direction']
    identity = audio_identity(state)
    previous = state.client.dialog
    prepared, release = asyncio.Event(), asyncio.Event()
    native_prepare = document_sip_video.prepare_accepted_leg_update

    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        assert candidate is not None
        prepared.set()
        await release.wait()
        return candidate
    monkeypatch.setattr(document_sip_video, 'prepare_accepted_leg_update', pause)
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
            from custom_components.voip_stack.pbx.call.session import SessionHandoff
            from custom_components.voip_stack.ha.media.media_camera_authorization import request_camera_send
            session = state.lab.calls.get_session(state.call_id)
            old_control = session.control
            with SessionHandoff(state.lab.calls, session):
                session.install_conversation_control('successor')
            successor_control = session.control
            assert successor_control is not old_control
            # A fresh explicit consent belongs to the new control. Cleanup of
            # the suspended operation must not restore its older OFF snapshot.
            assert request_camera_send(state.lab.hass, session,
                picker.endpoint_id, True).admitted().apply()
        elif change == 'descriptor':
            successor = dict(media)
            replace_document_media(state, media, successor)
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
            assert not await asyncio.wait_for(task, 3)
            if change == 'owner':
                assert state.lab.calls.get_session(state.call_id).control is successor_control
                assert media['camera_send_authorized'] is True
            elif change == 'descriptor':
                assert document_media(state) is successor
                assert successor == media
            else:
                assert state.client.dialog is successor_dialog
        if change not in {'owner', 'descriptor'}:
            assert state.client._prepared_reinvite is None
        if change.startswith('cancel'):
            from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
            # A compensating 2xx is a fresh complete answer. The descriptor
            # must reflect it instead of resurrecting the pre-offer snapshot.
            assert state.client.dialog is not previous
            accepted = audio_contract_from_negotiated(state.client.dialog)
            assert audio_contract_from_negotiated(state.client.dialog) == accepted
            assert audio_identity(state)[0].contract == accepted
        elif change != 'dialog':
            assert state.client.dialog is previous_source
        assert media['video_direction'] == previous_direction
        assert audio_identity(state) == identity and not identity[-1].released
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
        if change in {'owner', 'descriptor'}:
            from custom_components.voip_stack.pbx.call.termination import TerminationIntent
            candidate = state.client._prepared_reinvite[1]
            await state.lab.calls.request_termination(state.call_id, legacy_intent_from(TerminationIntent, 'superseded_generation'))
            await wait_until(lambda: not state.lab.calls.sessions)
            assert state.client.dialog is None
            assert state.client.prepared_reinvite_identity(candidate) is None
            assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_failed_current_camera_restore_terminates_only_its_call(source_call, monkeypatch):
    from custom_components.voip_stack.ha.media import document_sip_video
    from custom_components.voip_stack.ha.services import softphone_video_intent as module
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
    monkeypatch.setattr(document_sip_video, 'prepare_accepted_leg_update', invalid)
    _ha_softphone_store(state.lab.hass, picker.endpoint_id)['send_video'] = True
    with pytest.raises(ValueError, match='candidate connection rejected'):
        await module.async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, True)
    assert restore_rejected
    await wait_until(lambda: not state.lab.calls.sessions)
    assert state.client.dialog is None and state.client._prepared_reinvite is None
    assert any(request.method == 'BYE' for request in state.peer.phone.requests)
    assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports


async def test_camera_offer_keeps_peer_audio_delta_on_existing_browser_owner(source_call, monkeypatch):
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    native_respond = state.peer.phone.respond
    def respond(request, remote, status, body=b''):
        native_respond(request, remote, status, body.replace(b'a=ptime:10', b'a=ptime:20'))
    monkeypatch.setattr(state.peer.phone, 'respond', respond)
    audio = current_audio(state)
    leg = state.source_leg.media.audio
    descriptors = leg.stream.rtp_transport, leg.stream.rtcp_transport, leg.sender
    native_update = leg.prepare_media_update
    calls = []
    def observe(contract, **options):
        calls.append(contract)
        return native_update(contract, **options)
    monkeypatch.setattr(leg, 'prepare_media_update', observe)
    generation = leg.media_generation
    before_offers = len(state.peer.events)
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': True}, blocking=True)
    assert len(state.peer.events) == before_offers + 1
    assert len(calls) == 1
    assert leg.contract.send_format.frame_ms == 20
    assert leg.media_generation == generation + 1
    assert state.source_leg.media.audio is leg
    assert (leg.stream.rtp_transport, leg.stream.rtcp_transport, leg.sender) == descriptors
    assert current_audio(state).frame_audio is audio.frame_audio
    assert state.client.dialog.send_format == leg.contract.send_format
    await verify_pcm_only(state)


@pytest.mark.parametrize('failure', ['cancel', 'commit'])
async def test_camera_failure_discards_only_unapplied_audio_before_full_compensation(source_call, monkeypatch, failure):
    from custom_components.voip_stack.ha.media import document_sip_video
    from custom_components.voip_stack.ha.services import softphone_video_intent as module
    from custom_components.voip_stack.drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite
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
    from dataclasses import replace
    from custom_components.voip_stack.drivers.sip import media_leg_updates
    native_generation = media_leg_updates.prepare_accepted_leg_update
    async def prepare(*args, **kwargs):
        prepared = await native_generation(*args, **kwargs)
        async def commit():
            events.append('commit')
            if failure == 'cancel':
                entered.set()
                await release.wait()
            return await prepared.commit()
        async def rollback():
            events.append('rollback')
            return await prepared.rollback()
        return replace(prepared, commit=commit, rollback=rollback)
    monkeypatch.setattr(document_sip_video, 'prepare_accepted_leg_update', prepare)
    monkeypatch.setattr(media_leg_updates, 'prepare_accepted_leg_update', prepare)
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
            assert not await asyncio.wait_for(task, 3)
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
    from custom_components.voip_stack.ha.configuration.store import config_entry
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
    from custom_components.voip_stack.ha.media import document_sip_video
    from custom_components.voip_stack.pbx.bridge.membership import MembershipChange
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch, video=video)
    accepted, release = asyncio.Event(), asyncio.Event()
    native_prepare = document_sip_video.prepare_accepted_leg_update
    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        assert candidate is not None
        accepted.set()
        await release.wait()
        return candidate
    monkeypatch.setattr(document_sip_video, 'prepare_accepted_leg_update', pause)
    admissions = []
    native_membership_prepare = MembershipChange.prepare
    async def observe_membership(change, *args, **kwargs):
        admissions.append(change)
        return await native_membership_prepare(change, *args, **kwargs)
    monkeypatch.setattr(MembershipChange, 'prepare', observe_membership)
    media = document_media(state)
    identity = audio_identity(state)
    camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': True}, blocking=True))
    park = None
    try:
        await asyncio.wait_for(accepted.wait(), 2)
        assert state.client._prepared_reinvite is not None
        park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
            'device_id': picker.device_id}, blocking=True, return_response=True))
        await wait_until(lambda: park.done() or admissions)
        assert all(not change.committed for change in admissions)
        assert find_document_participant(state.lab.calls.get_session(state.call_id), picker.endpoint_id) is not None
        assert document_media(state) is media
        assert audio_identity(state) == identity and not identity[-1].released
        await verify_pcm_only(state)
        release.set()
        await asyncio.wait_for(camera, 3)
        with pytest.raises(ServiceValidationError, match='changed|progress|pending|busy|not settled'):
            await asyncio.wait_for(park, 3)
        assert state.client._prepared_reinvite is None
        assert state.lab.calls.get_session(state.call_id).control.application is None
        assert find_document_participant(state.lab.calls.get_session(state.call_id), picker.endpoint_id).driver.current()
        assert document_media(state) is media
        assert audio_identity(state) == identity and not identity[-1].released
        await verify_pcm_only(state)
        monkeypatch.setattr(document_sip_video, 'prepare_accepted_leg_update', native_prepare)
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
    from custom_components.voip_stack.pbx.bridge.membership import MembershipChange
    state = source_call
    picker = await configured_picker(state)
    await verify_pcm_only(state)
    identity = audio_identity(state)
    session = state.lab.calls.get_session(state.call_id)
    token = session.token
    installed, release = asyncio.Event(), asyncio.Event()
    retiring = []
    native_retire = MembershipChange.retire
    async def pause(change, media, connected_party, *, connection_retirement=None):
        retiring.append(change)
        installed.set()
        await release.wait()
        return await native_retire(change, media, connected_party,
            connection_retirement=connection_retirement)
    monkeypatch.setattr(MembershipChange, 'retire', pause)
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
        'device_id': picker.device_id}, blocking=True, return_response=True))
    try:
        await asyncio.wait_for(installed.wait(), 3)
        assert not park.done()
        change = retiring[0]
        assert change.committed
        assert session.legs.get(change.retained.leg_id) is change.retained
        assert change.operator.leg_id not in session.legs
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
    from custom_components.voip_stack.ha.media import document_sip_video
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    accepted, release = asyncio.Event(), asyncio.Event()
    candidates = []
    native_prepare = document_sip_video.prepare_accepted_leg_update
    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        assert candidate is not None
        try:
            candidates.append(candidate.contract)
            accepted.set()
            await release.wait()
            return candidate
        except BaseException:
            # Until the barrier returns, the test owns this staged worker and its locks.
            await candidate.rollback()
            raise
    monkeypatch.setattr(document_sip_video, 'prepare_accepted_leg_update', pause)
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
        old_client = state.client
        successor = await originate_document(state, picker, 'new-browser-owner',
            send_video=True, receive_video=False)
        successor_id = state.call_id
        successor_dialog = successor.dialog
        release.set()
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await asyncio.wait_for(camera, 3)
        assert state.source_leg.driver.client is successor
        assert successor.dialog is successor_dialog
        assert _ha_softphone_store(state.lab.hass, picker.endpoint_id)['call_id'] == successor_id
        assert old_client.dialog is None
        assert old_client.prepared_reinvite_identity(candidates[0]) is None
        await state.lab.hass.services.async_call('voip_stack', 'hangup', {
            'device_id': picker.device_id, 'call_id': successor_id}, blocking=True)
        await wait_until(lambda: not state.lab.calls.sessions)
        assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        release.set()
        await asyncio.gather(camera, return_exceptions=True)


async def test_obsolete_signaling_revision_cannot_adopt_after_fresh_source(source_call, monkeypatch):
    from custom_components.voip_stack.ha.media.connection_negotiation import retained_signaling_guard
    from unittest.mock import AsyncMock
    state = source_call
    driver = state.driver
    await remote_video_contract(state, monkeypatch)
    previous_dialog = state.client.dialog
    obsolete = retained_signaling_guard(state.lab.hass, state.source_leg.leg_id, client=state.client)
    identity = audio_identity(state)
    ports = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.configuration.store import config_entry
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=state.endpoint.name, unique_id='phone:' + state.endpoint.endpoint_id,
        data={'kind': 'browser', 'name': state.endpoint.name, 'username': state.endpoint.endpoint_id, 'video_enabled': True}))
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': state.endpoint.device_id, 'send_video': True}, blocking=True)
    assert state.client.dialog is not previous_dialog
    before = len(state.peer.events)
    # A previous accepted SIP revision cannot authorize a new consumer, while
    # the permanent driver and current revision keep their exact media owner.
    current = retained_signaling_guard(state.lab.hass, state.source_leg.leg_id, client=state.client)
    current()
    with pytest.raises(RuntimeError, match='changed'):
        await driver.prepare_application(AsyncMock(), validate_source=obsolete)
    assert state.lab.calls.get_session(state.call_id).legs[state.source_leg.leg_id].driver is driver
    current()
    assert audio_identity(state) == identity and not identity[-1].released
    assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == ports
    assert len(state.peer.events) == before
    await configured_picker(state)


@pytest.mark.parametrize('enabled', [True, False], ids=['camera-on', 'camera-off'])
async def test_camera_waits_for_prepared_park_connection_before_rechecking_owner(source_call, monkeypatch, enabled):
    from custom_components.voip_stack.ha.media import media_connections
    from custom_components.voip_stack.ha.media.document_sip_video import DocumentSipVideoRelation
    state = source_call
    picker = await configured_picker(state)
    prepared, release = asyncio.Event(), asyncio.Event()
    admitted = asyncio.Event()
    native_prepare = media_connections.LocalMediaEndpoint.prepare_application
    native_camera = DocumentSipVideoRelation.apply_camera
    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        prepared.set()
        await release.wait()
        return candidate
    async def observe_camera(gateway, *args, **kwargs):
        admitted.set()
        return await native_camera(gateway, *args, **kwargs)
    monkeypatch.setattr(media_connections.LocalMediaEndpoint, 'prepare_application', pause)
    monkeypatch.setattr(DocumentSipVideoRelation, 'apply_camera', observe_camera)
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
        monkeypatch.setattr(media_connections.LocalMediaEndpoint, 'prepare_application', native_prepare)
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
    from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
    from custom_components.voip_stack.ha.media.document_sip_video import DocumentSipVideoRelation
    state = source_call
    picker = await configured_picker(state)
    restored, release = asyncio.Event(), asyncio.Event()
    admitted = asyncio.Event()
    native_prepare, native_stop = LocalCallMedia.prepare, LocalCallMedia.stop
    native_camera = DocumentSipVideoRelation.apply_camera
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
    monkeypatch.setattr(DocumentSipVideoRelation, 'apply_camera', observe_camera)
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
        assert state.lab.calls.get_session(state.call_id).control.application is None
        assert find_document_participant(state.lab.calls.get_session(state.call_id), picker.endpoint_id).driver.current()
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
    media = document_media(state)
    assert media['camera_send_authorized'] is consent
    identity = audio_identity(state)
    previous_audio = identity[0].contract
    accepted = await remote_video_contract(state, monkeypatch, direction=remote_direction)
    assert media['camera_send_authorized'] is consent
    # A peer asking to receive video cannot authorize this browser's camera.
    expected_direction = 'inactive' if not consent else sdp.local_direction_for_remote(remote_direction)
    assert accepted.local_video_direction == expected_direction
    relation = native_relation(state)
    recreated = relation.component.frames
    assert recreated.direction == media['video_direction']
    assert relation.send_camera is consent
    assert relation.component.codec.camera_send_enabled is (consent and recreated.document_can_send)
    if not consent:
        assert recreated.direction in {'recvonly', 'inactive'}
    current_identity = audio_identity(state)
    assert current_identity[0] is identity[0] and current_identity[3:] == identity[3:]
    assert not identity[-1].released
    from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
    actual_audio = audio_contract_from_negotiated(accepted)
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
