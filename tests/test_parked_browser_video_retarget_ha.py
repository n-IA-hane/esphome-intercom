"""Held SIP video resumes through its production browser pickup transaction."""

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack import bridge_media_updates
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
    BrowserBoundary, verify_browser_media, sdp, wait_until,
)

pytestmark = pytest.mark.ha


async def park_and_picker(state):
    result = await state.lab.hass.services.async_call('voip_stack', 'park',
        {'device_id': state.endpoint.device_id}, blocking=True, return_response=True)
    assert result['slot'] == '701'
    picker = PhoneEndpoint(endpoint_id='pickup-browser', name='pickup_browser', username='pickup_browser',
        device_id='pickup-browser-device', kind=EndpointKind.BROWSER, availability='available',
        capabilities=frozenset({'audio', 'dtmf', 'video'}))
    state.lab.runtime.endpoints.register(picker)
    return picker, state.lab.calls.resource_for(state.call_id, 'parking')


async def pickup(state, picker):
    return await state.lab.hass.services.async_call('voip_stack', 'call', {
        'device_id': picker.device_id, 'destination': '701',
        'media_client_id': 'new-browser-owner', 'send_video': True,
    }, blocking=True)


async def verify_resumed_browser_media(state, picker, *, receive_video):
    from custom_components.voip_stack import audio_ws_view, video_ws_view
    from custom_components.voip_stack.core import rtp, video_rtp
    from custom_components.voip_stack.media_ws_session import async_media_websocket_session
    from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
    from .test_bridge_video_framerate_wire_ha import _jpeg_frame

    state.boundary, state.video_boundary = BrowserBoundary(), BrowserBoundary()
    audio = audio_ws_view._active_softphone_media_session(state.lab.hass, picker.endpoint_id)
    state.tasks.append(asyncio.create_task(audio_ws_view._run_audio_session(state.lab.hass,
        state.boundary, audio, endpoint_id=picker.endpoint_id)))
    await asyncio.wait_for(state.boundary.ready.wait(), 2)
    video = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id)
    video_ws_view._detach_video_socket(state.lab.hass, video)
    async def run_video():
        owner = MediaWebSocketOwner(websocket=state.video_boundary, client_id='new-browser-owner')
        async with async_media_websocket_session(state.lab.runtime.media, state.lab.calls, state.call_id,
                picker.endpoint_id, owner, channel='video', timeout=2, shutdown_event=None,
                pin_client_identity=True, local_bridge=None, publish_state=lambda: None):
            await video_ws_view._run_video_session(state.lab.hass, state.video_boundary, video,
                endpoint_id=picker.endpoint_id)
    state.tasks.append(asyncio.create_task(run_video()))
    await asyncio.wait_for(state.video_boundary.ready.wait(), 2)
    await verify_browser_media(state)
    if receive_video:
        frame = await _jpeg_frame((8, 8))
        for packet in video_rtp.packetize_jpeg(frame, payload_type=26, sequence=1000,
                timestamp=900000, ssrc=0x4567):
            await state.lab.hass.loop.sock_sendto(state.peer.video_socket, rtp.build_packet(packet),
                ('127.0.0.1', state.client.dialog.local_video_rtp_port))
        received = await asyncio.wait_for(state.video_boundary.audio.get(), 2)
        from PIL import Image
        # JPEG RTP legitimately reconstructs headers without the encoder's
        # comment segment. Compare independent decoded pixels, not metadata.
        actual = Image.open(BytesIO(received[6:])).convert('RGB')
        expected = Image.open(BytesIO(frame)).convert('RGB')
        assert actual.size == expected.size == (8, 8)
        assert actual.tobytes() == expected.tobytes()


def assert_retryable(state, picker, application, ports):
    registry = state.lab.calls
    session = registry.get_session(state.call_id)
    assert session.live and session.owner == 'parking'
    assert registry.resource_for(state.call_id, 'parking') is application
    assert registry.resource_for(state.call_id, 'relay') is application.media
    assert set(state.lab.runtime.rtp_port_pool['used']) == ports
    assert get_parking_lot(state.lab.hass).calls['701'].claim is None
    assert picker.endpoint_id not in session.endpoint_claims
    assert not state.lab.runtime.endpoints.get(picker.endpoint_id).active_call_id
    assert state.peer.direction == 'inactive'


@pytest.mark.parametrize('source_call', [False, True], indirect=True)
async def test_public_browser_pickup_retargets_held_then_resumes_same_wire(source_call):
    state = source_call
    picker, application = await park_and_picker(state)
    old_port = state.peer.video_port
    old_media = application.media
    wire_id = state.client.dialog.call_id
    start = len(state.peer.events)
    await pickup(state, picker)
    offers = state.peer.events[start:]
    expected_direction = 'sendrecv' if source_call.owned.held_video.source.video_format.direction == 'sendrecv' else 'sendonly'
    assert [(event['direction'], event['status']) for event in offers] == [('inactive', 200), (expected_direction, 200)]
    assert offers[0]['video_port'] != old_port
    assert offers[0]['video_port'] == offers[1]['video_port']
    assert all(event['call_id'] == wire_id for event in state.peer.events)
    assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'
    assert not get_parking_lot(state.lab.hass).calls
    assert state.client.dialog.local_video_direction == expected_direction
    assert state.lab.calls.resource_for(state.call_id, 'parking') is None
    assert application.media is None and old_media.closed.is_set()
    await verify_resumed_browser_media(state, picker, receive_video=expected_direction == 'sendrecv')


@pytest.mark.parametrize('failure', ['reject', 'cancel', 'cancel_twice', 'cancel_held', 'commit'])
async def test_failed_resume_restores_port_and_releases_browser_for_retry(source_call, monkeypatch, failure):
    state = source_call
    picker, application = await park_and_picker(state)
    ports = set(state.lab.runtime.rtp_port_pool['used'])
    old_port = state.peer.video_port
    original_answer = state.peer.phone.answer
    seen = asyncio.Event()
    pending = []

    def answer():
        peer = state.peer
        request, remote = peer.phone.last_request, peer.phone.remote
        video = sdp.parse_video_sdp(request.body)
        held_move = video['direction'] == 'inactive' and int(video['media_port']) != peer.video_port
        if peer.direction == 'inactive' and (video['direction'] != 'inactive' or (failure == 'cancel_held' and held_move)):
            if failure == 'reject':
                peer.events.append({'call_id': request.header('Call-ID'), 'cseq': request.header('CSeq'),
                    'video_port': video['media_port'], 'direction': video['direction'], 'status': 488})
                peer.finish(request, remote, int(video['media_port']), video['direction'], 488)
            elif failure != 'commit':
                pending.append(original_answer)
                seen.set()
            else:
                original_answer()
            return
        original_answer()

    monkeypatch.setattr(state.peer.phone, 'answer', answer)
    start = len(state.peer.events)
    if failure == 'commit':
        native_transition = state.lab.calls.transition
        rejected = []
        def reject_claim(*args, **kwargs):
            if kwargs.get('owner') == 'ha_softphone' and kwargs.get('state') == 'in_call' and not rejected:
                rejected.append(True)
                return None
            return native_transition(*args, **kwargs)
        with monkeypatch.context() as fault:
            fault.setattr(state.lab.calls, 'transition', reject_claim)
            with pytest.raises(ServiceValidationError, match='changed before commit'):
                await pickup(state, picker)
        assert rejected
        assert [(e['direction'], e['status']) for e in state.peer.events[start:]] == [
            ('inactive', 200), ('sendonly', 200), ('inactive', 200), ('inactive', 200)]
    elif failure == 'reject':
        with pytest.raises(ServiceValidationError, match='rejected browser video pickup'):
            await pickup(state, picker)
        assert [(e['direction'], e['status']) for e in state.peer.events[start:]] == [
            ('inactive', 200), ('sendonly', 488), ('inactive', 200)]
    else:
        task = asyncio.create_task(pickup(state, picker))
        await asyncio.wait_for(seen.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        if failure == 'cancel_twice':
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        monkeypatch.setattr(state.peer.phone, 'answer', original_answer)
        pending[-1]()
        with pytest.raises(asyncio.CancelledError):
            await task
        expected = [('inactive', 200), ('inactive', 200)] if failure == 'cancel_held' else [
            ('inactive', 200), ('sendonly', 200), ('inactive', 200), ('inactive', 200)]
        assert [(e['direction'], e['status']) for e in state.peer.events[start:]] == expected
    assert state.peer.video_port == old_port
    assert_retryable(state, picker, application, ports)
    monkeypatch.setattr(state.peer.phone, 'answer', original_answer)
    await pickup(state, picker)
    assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'


@pytest.mark.parametrize('replacement', ['owner', 'dialog'])
async def test_superseded_browser_answer_cannot_restore_or_terminate_successor(source_call, monkeypatch, replacement):
    from custom_components.voip_stack.inbound_answer import AnswerTransaction
    state = source_call
    picker, application = await park_and_picker(state)
    registry = state.lab.calls
    original_commit = AnswerTransaction.commit
    successor = SimpleNamespace(stop=AsyncMock())
    restored, prepared_updates = [], []
    old_ports = set(state.lab.runtime.rtp_port_pool['used'])
    old_video_port = state.peer.video_port
    original_prepare = bridge_media_updates.prepare_source_video_update

    async def prepare(*args, **kwargs):
        prepared = await original_prepare(*args, **kwargs)
        prepared_updates.append(prepared)
        original_restore = prepared.restore
        async def restore(**kwargs):
            restored.append(True)
            return await original_restore(**kwargs)
        # Track the real production composite, without replacing its behavior.
        return _ObservePrepared(prepared, restore)

    async def supersede(transaction, *args, **kwargs):
        result = await original_commit(transaction, *args, claim=lambda: False, **{
            key: value for key, value in kwargs.items() if key != 'claim'})
        if replacement == 'owner':
            registry.transition(state.call_id, owner='successor', state='in_call')
            old_media = registry.resource_for(state.call_id, 'relay')
            registry.release_resource(state.call_id, f'relay:{state.call_id}', value=old_media)
            registry.get_session(state.call_id).add_resource('superseded_media', old_media, lambda _reason: old_media.stop())
            registry.attach_relay(state.call_id, successor)
        else:
            # A later offer owner settles the accepted pending SDP, then
            # returns the same physical source to parking through real SIP
            # offers. The obsolete answer must not overwrite this new dialog.
            assert prepared_updates[-1].commit()
            for port in (state.client.dialog.local_video_rtp_port, old_video_port):
                previous = state.client.dialog
                updated = await state.client.async_prepare_video_reinvite(expected_dialog=previous,
                    local_video_rtp_port=port, video_formats=(previous.video_format,), video_direction='inactive')
                assert updated is not None and state.client.commit_prepared_reinvite(previous, updated)
        return result

    monkeypatch.setattr(bridge_media_updates, 'prepare_source_video_update', prepare)
    monkeypatch.setattr(AnswerTransaction, 'commit', supersede)
    with pytest.raises(ServiceValidationError, match='changed before commit'):
        await pickup(state, picker)
    if replacement == 'owner':
        assert not restored
        assert registry.get_session(state.call_id).live
        assert registry.get_session(state.call_id).owner == 'successor'
        assert registry.resource_for(state.call_id, 'relay') is successor
    else:
        assert restored and prepared_updates[-1].superseded
        assert_retryable(state, picker, application, old_ports)
        monkeypatch.setattr(AnswerTransaction, 'commit', original_commit)
        await pickup(state, picker)
        assert registry.get_session(state.call_id).owner == 'ha_softphone'
    assert not state.client._closing and state.client.dialog is not None
    assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
    if replacement == 'owner':
        assert get_parking_lot(state.lab.hass).calls['701'].claim is None



async def test_current_owner_restore_rejection_still_terminates_failed_call(source_call, monkeypatch):
    state = source_call
    picker, _application = await park_and_picker(state)
    native_transition = state.lab.calls.transition
    rejected = []
    native_answer = state.peer.phone.answer
    restore_rejections = []

    def reject_claim(*args, **kwargs):
        if kwargs.get('owner') == 'ha_softphone' and kwargs.get('state') == 'in_call' and not rejected:
            rejected.append(True)
            return None
        return native_transition(*args, **kwargs)

    def answer():
        peer = state.peer
        request, remote = peer.phone.last_request, peer.phone.remote
        video = sdp.parse_video_sdp(request.body)
        if peer.direction != 'inactive' and video['direction'] == 'inactive':
            restore_rejections.append(True)
            peer.finish(request, remote, int(video['media_port']), video['direction'], 488)
            return
        native_answer()

    monkeypatch.setattr(state.lab.calls, 'transition', reject_claim)
    monkeypatch.setattr(state.peer.phone, 'answer', answer)
    with pytest.raises(ServiceValidationError, match='changed before commit'):
        await pickup(state, picker)
    assert rejected and restore_rejections
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool['used']
    assert not get_parking_lot(state.lab.hass).calls
    assert not state.lab.runtime.endpoints.get(picker.endpoint_id).active_call_id


class _ObservePrepared:
    def __init__(self, prepared, restore):
        self.prepared, self.restore = prepared, restore
    @property
    def candidate(self):
        return self.prepared.candidate
    @property
    def superseded(self):
        return self.prepared.superseded
    def commit(self):
        return self.prepared.commit()
