"""A parked call keeps its accepted media owner across camera OFF and ON."""
import asyncio
import struct
from types import SimpleNamespace
from aiohttp import WSMsgType
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components import voip_stack
from custom_components.voip_stack import video_ws_view
from custom_components.voip_stack.audio_ws import encode_audio_frame, decode_audio_frame
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.media_ws_session import async_media_websocket_session
from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
from .test_owned_video_hold_sequence_ha import BrowserBoundary, verify_browser_media, wait_until
from custom_components.voip_stack.browser_phone_data import _ha_softphone_store
from custom_components.voip_stack.core import sdp
from .test_parked_browser_video_retarget_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations, park_and_picker, pickup,
    verify_resumed_browser_media,
)

pytestmark = pytest.mark.ha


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
    lease, audio_source = media['rtp_reservation'], media['audio_rtp_source']
    audio_transport = audio.handoff_transport
    audio_port = audio.local_rtp_port
    for enabled in ((False, False, True) if reject_off_video else (False, True)):
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': enabled}, blocking=True)
        await asyncio.sleep(0)
        dialog = state.client.dialog
        store = _ha_softphone_store(state.lab.hass, picker.endpoint_id)
        assert store['send_video'] is enabled
        assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'
        assert state.lab.calls.resource_for(state.call_id, 'softphone_media') is media
        assert media['rtp_reservation'] is lease and not lease.released
        assert media['audio_rtp_source'] is audio_source
        assert audio.handoff_transport is audio_transport
        assert audio.local_rtp_port == audio_port
        assert state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)] is audio
        await verify_pcm_only(state)
        if enabled:
            assert dialog.video_format is not None
            assert dialog.local_video_direction in {'sendonly', 'sendrecv'}
            assert store['video_negotiated'] is True, (store, dialog)
            assert store['video_direction'] == dialog.local_video_direction
            active = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id)
            assert active is not None and active.local_rtp_port == dialog.local_video_rtp_port
            assert active.remote_rtp_port == dialog.remote_video_rtp_port
            assert active.local_direction == dialog.local_video_direction
            assert active.camera_send_enabled
            if reject_off_video:
                await wait_until(lambda: (state.call_id, picker.endpoint_id) not in state.lab.runtime.media.sessions_for('video'))
                state.video_boundary = BrowserBoundary()
                video_ws_view._detach_video_socket(state.lab.hass, active)
                async def run_video():
                    owner = MediaWebSocketOwner(websocket=state.video_boundary, client_id='new-browser-owner')
                    async with async_media_websocket_session(state.lab.runtime.media, state.lab.calls, state.call_id,
                            picker.endpoint_id, owner, channel='video', timeout=2, shutdown_event=None,
                            pin_client_identity=True, local_bridge=None, publish_state=lambda: None):
                        await video_ws_view._run_video_session(state.lab.hass, state.video_boundary, active,
                            endpoint_id=picker.endpoint_id)
                state.tasks.append(asyncio.create_task(run_video()))
                await asyncio.wait_for(state.video_boundary.ready.wait(), 2)
            await verify_browser_media(state)
    assert [(event['direction'], event['status']) for event in state.peer.events[before:]] == [
        ('recvonly', 200), ('sendrecv', 200)]


async def verify_pcm_only(state):
    """Independent decoded sample signs prove duplex PCM during camera OFF."""
    tx = state.boundary.json[0]['tx_format'].split(':')
    count = round(int(tx[0]) * float(tx[3]) / 1000)
    rx_count = state.client.dialog.recv_format.audio_format.nominal_frame_samples
    while not state.boundary.audio.empty():
        state.boundary.audio.get_nowait()
    while not state.peer.phone.audio.empty():
        state.peer.phone.audio.get_nowait()
    for _ in range(8):
        state.boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=encode_audio_frame(struct.pack(f'<{count}h', *([-2345] * count)))))
        packet = rtp.RtpPacket(state.peer.phone.payload_type, state.media_sequence,
            state.media_sequence * rx_count, 0x1111, struct.pack(f'!{rx_count}h', *([1234] * rx_count)))
        state.peer.phone.rtp_socket.sendto(rtp.build_packet(packet),
            (state.client.local_ip, state.client.dialog.local_rtp_port))
        state.media_sequence += 1
        await asyncio.sleep(float(tx[3]) / 1000)
    async with asyncio.timeout(2):
        while True:
            raw = decode_audio_frame(await state.boundary.audio.get())
            values = struct.unpack(f'<{len(raw)//2}h', raw)
            if values and abs(sum(values)/len(values) - 1234) < 20:
                break
    async with asyncio.timeout(2):
        while True:
            raw, _ = await state.peer.phone.audio.get()
            packet = rtp.parse_packet(raw)
            values = struct.unpack(f'!{len(packet.payload)//2}h', packet.payload)
            if values and abs(sum(values)/len(values) + 2345) < 20:
                break


@pytest.mark.parametrize('change', ['cancel', 'cancel_twice', 'owner', 'descriptor', 'dialog'])
async def test_pending_camera_choice_cannot_mutate_a_successor_or_escape_cancellation(source_call, monkeypatch, change):
    from custom_components.voip_stack import softphone_video_intent as module
    state = source_call
    picker, _application = await park_and_picker(state)
    await pickup(state, picker)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    previous_source, previous_direction = media['invite'], media['video_direction']
    lease, source = media['rtp_reservation'], media['audio_rtp_source']
    previous = state.client.dialog
    prepared = asyncio.Event()
    release = asyncio.Event()
    native_prepare = module._prepare_client_reinvite

    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        prepared.set()
        await release.wait()
        return candidate
    monkeypatch.setattr(module, '_prepare_client_reinvite', pause)
    _ha_softphone_store(state.lab.hass, picker.endpoint_id)['send_video'] = False
    task = asyncio.create_task(module.async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, False))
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
            state.lab.calls.transition(state.call_id, owner='successor', state='in_call')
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
            assert state.peer.direction == 'sendonly'
            assert state.client._prepared_reinvite is None
        else:
            assert not await asyncio.wait_for(task, 3)
            if change == 'owner':
                assert state.lab.calls.get_session(state.call_id).owner == 'successor'
            elif change == 'descriptor':
                assert state.lab.calls.resource_for(state.call_id, 'softphone_media') is successor
                assert successor == media
            else:
                assert state.client.dialog is successor_dialog
        # Direct registry replacement deliberately bypasses the public source
        # adoption lock. It exercises an obsolete controller's inertness only.
        # Legal handoff and its reusable SIP owner are proven separately below.
        if change not in {'owner', 'descriptor'}:
            assert state.client._prepared_reinvite is None
        assert media['invite'] is previous_source
        assert media['video_direction'] == previous_direction
        assert media['rtp_reservation'] is lease and not lease.released
        assert media['audio_rtp_source'] is source
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
        if change in {'owner', 'descriptor'}:
            # The only legal way to retire a replaced generation is its
            # existing session closure, which invalidates the SIP capability.
            from custom_components.voip_stack.endpoint_session import TerminationIntent
            candidate = state.client._prepared_reinvite[1]
            await state.lab.calls.request_termination(state.call_id, TerminationIntent('superseded_generation'))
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
    from custom_components.voip_stack import softphone_video_intent as module
    from custom_components.voip_stack.local_call_media import ApplicationCallSource
    state = source_call
    picker, _application = await park_and_picker(state)
    await pickup(state, picker)
    native_answer = state.peer.phone.answer
    restore_rejected = []
    def answer():
        peer = state.peer
        request, remote = peer.phone.last_request, peer.phone.remote
        video = sdp.parse_video_sdp(request.body)
        if video['direction'] == 'sendonly':
            restore_rejected.append(True)
            peer.finish(request, remote, int(video['media_port']), video['direction'], 488)
            return
        native_answer()
    monkeypatch.setattr(state.peer.phone, 'answer', answer)
    def invalid(*args, **kwargs):
        raise ValueError('candidate descriptor rejected')
    monkeypatch.setattr(ApplicationCallSource, 'from_peer_dialog', invalid)
    _ha_softphone_store(state.lab.hass, picker.endpoint_id)['send_video'] = False
    with pytest.raises(ValueError, match='candidate descriptor rejected'):
        await module.async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, False)
    assert restore_rejected
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool['used']


async def test_camera_offer_keeps_peer_audio_delta_on_existing_browser_owner(source_call, monkeypatch):
    state = source_call
    picker, _application = await park_and_picker(state)
    await pickup(state, picker)
    await verify_resumed_browser_media(state, picker, receive_video=False)
    native_respond = state.peer.phone.respond
    def respond(request, remote, status, body=b''):
        native_respond(request, remote, status, body.replace(b'a=ptime:10', b'a=ptime:20'))
    monkeypatch.setattr(state.peer.phone, 'respond', respond)
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.store import config_entry
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=picker.name, unique_id='phone:' + picker.endpoint_id,
        data={'kind': 'browser', 'name': picker.name, 'username': picker.endpoint_id, 'video_enabled': True}))
    native_update = state.client.on_media_update
    calls = []
    async def observe(*args):
        calls.append(args)
        return await native_update(*args)
    monkeypatch.setattr(state.client, 'on_media_update', observe)
    audio = state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)]
    generation = audio.media_generation
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': False}, blocking=True)
    assert len(calls) == 1
    assert audio.send_format.frame_ms == 20
    assert audio.media_generation == generation + 1
    assert state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)] is audio
    assert state.lab.calls.resource_for(state.call_id, 'softphone_media')['invite'].send_format == audio.send_format
    await verify_pcm_only(state)


@pytest.mark.parametrize('failure', ['cancel', 'commit'])
async def test_staged_audio_update_rolls_back_before_camera_compensation(source_call, monkeypatch, failure):
    from custom_components.voip_stack import softphone_video_intent as module
    from custom_components.voip_stack.sip_client import PreparedDialogMediaUpdate
    from custom_components.voip_stack.sip_endpoint import PreparedEndpointVideoReinvite
    state = source_call
    picker, _application = await park_and_picker(state)
    await pickup(state, picker)
    native_respond = state.peer.phone.respond
    def respond(request, remote, status, body=b''):
        native_respond(request, remote, status, body.replace(b'a=ptime:10', b'a=ptime:20'))
    monkeypatch.setattr(state.peer.phone, 'respond', respond)
    entered, release = asyncio.Event(), asyncio.Event()
    events = []
    async def commit():
        events.append('commit')
        entered.set()
        await release.wait()
    async def rollback():
        events.append('rollback')
    async def prepare(*args):
        return PreparedDialogMediaUpdate(commit, rollback=rollback)
    monkeypatch.setattr(state.client, 'on_media_update', prepare)
    native_commit = PreparedEndpointVideoReinvite.commit
    def reject(prepared):
        if not events:
            events.append('rejected')
            return False
        return native_commit(prepared)
    if failure == 'commit':
        monkeypatch.setattr(PreparedEndpointVideoReinvite, 'commit', reject)
    _ha_softphone_store(state.lab.hass, picker.endpoint_id)['send_video'] = False
    task = asyncio.create_task(module.async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, False))
    try:
        if failure == 'cancel':
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            assert not await asyncio.wait_for(task, 3)
        assert events[-1] == 'rollback' and events.count('rollback') == 1
        assert state.client._prepared_reinvite is None
        assert state.client.dialog.local_video_direction == 'sendonly'
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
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


@pytest.mark.parametrize('enabled', [True, False], ids=['add-video-from-audio-only', 'stop-active-video'])
async def test_public_park_cannot_adopt_while_camera_offer_is_accepted_pending(source_call, monkeypatch, enabled):
    from custom_components.voip_stack import softphone_video_intent as module
    from custom_components.voip_stack.owned_sip_source import OwnedSipSource
    state = source_call
    picker = await configured_picker(state)
    if enabled:
        native_respond = state.peer.phone.respond
        def reject_video(request, remote, status, body=b''):
            native_respond(request, remote, status,
                body.replace(f'm=video {state.peer.video_socket.getsockname()[1]}'.encode(), b'm=video 0'))
        with monkeypatch.context() as reject:
            reject.setattr(state.peer.phone, 'respond', reject_video)
            await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
                'device_id': picker.device_id, 'send_video': False}, blocking=True)
        assert state.client.dialog.video_format is None
        state.peer.require_inactive_for_retarget = False
    accepted, release, adopting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    native_prepare, native_adopt = module._prepare_client_reinvite, OwnedSipSource._adopt
    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        assert candidate is not None
        accepted.set()
        await release.wait()
        return candidate
    async def observe_adopt(source, *args, **kwargs):
        adopting.set()
        return await native_adopt(source, *args, **kwargs)
    monkeypatch.setattr(module, '_prepare_client_reinvite', pause)
    monkeypatch.setattr(OwnedSipSource, '_adopt', observe_adopt)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    lease, audio_source = media['rtp_reservation'], media['audio_rtp_source']
    camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': enabled}, blocking=True))
    park = None
    try:
        await asyncio.wait_for(accepted.wait(), 2)
        assert state.client._prepared_reinvite is not None
        park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
            'device_id': picker.device_id}, blocking=True, return_response=True))
        await wait_until(lambda: state.lab.calls.resource_for(state.call_id, 'owned_sip_source') is not None)
        assert not park.done()
        captured = state.lab.calls.resource_for(state.call_id, 'owned_sip_source')
        assert not captured.adopted and captured.successor is None
        assert state.lab.calls.resource_for(state.call_id, 'softphone_media') is media
        assert media['rtp_reservation'] is lease and not lease.released
        assert media['audio_rtp_source'] is audio_source
        await verify_pcm_only(state)
        release.set()
        await asyncio.wait_for(camera, 3)
        with pytest.raises(ServiceValidationError, match='changed|rejected video hold'):
            await asyncio.wait_for(park, 3)
        assert state.client._prepared_reinvite is None
        assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'
        assert state.lab.calls.resource_for(state.call_id, 'softphone_media') is media
        assert media['rtp_reservation'] is lease and not lease.released
        assert media['audio_rtp_source'] is audio_source
        await verify_pcm_only(state)
        monkeypatch.setattr(module, '_prepare_client_reinvite', native_prepare)
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': True}, blocking=True)
        assert state.client._prepared_reinvite is None
        assert state.lab.calls.resource_for(state.call_id, 'owned_sip_source') is None
        assert state.client.dialog.video_format.direction != 'inactive', (state.client.dialog.video_format, state.client.dialog.local_video_direction)
        retried = await state.lab.hass.services.async_call('voip_stack', 'park', {
            'device_id': picker.device_id}, blocking=True, return_response=True)
        assert retried['slot'] == '701' and retried['call_id'] == state.call_id
        parking_owner = state.lab.calls.resource_for(state.call_id, 'parking')
        assert parking_owner.video_source.video_format.direction != 'inactive', parking_owner.video_source
        await pickup(state, picker)
        await verify_resumed_browser_media(state, picker, receive_video=state.peer.direction == 'sendrecv')
        assert state.client._prepared_reinvite is None
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
    finally:
        release.set()
        await asyncio.gather(camera, *(tuple([park]) if park is not None else ()), return_exceptions=True)


async def test_adopted_source_rejects_old_browser_camera_before_parking_publication(source_call, monkeypatch):
    from custom_components.voip_stack import parking
    state = source_call
    picker = await configured_picker(state)
    installed, release = asyncio.Event(), asyncio.Event()
    native_start = parking.start_parking_application
    async def pause(*args, **kwargs):
        installed.set()
        await release.wait()
        return await native_start(*args, **kwargs)
    monkeypatch.setattr(parking, 'start_parking_application', pause)
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
        'device_id': picker.device_id}, blocking=True, return_response=True))
    try:
        await asyncio.wait_for(installed.wait(), 3)
        source = state.lab.calls.resource_for(state.call_id, 'owned_sip_source')
        assert source.adopted and source.successor is not None
        assert _ha_softphone_store(state.lab.hass, picker.endpoint_id)['state'] == 'in_call'
        before = len(state.peer.events)
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': False}, blocking=True)
        assert len(state.peer.events) == before
        assert state.client._prepared_reinvite is None
        release.set()
        assert (await asyncio.wait_for(park, 3))['slot'] == '701'
    finally:
        release.set()
        await asyncio.gather(park, return_exceptions=True)


async def test_hangup_retires_pending_source_before_new_browser_generation(source_call, monkeypatch):
    from custom_components.voip_stack import softphone_video_intent as module
    state = source_call
    picker = await configured_picker(state)
    accepted, release = asyncio.Event(), asyncio.Event()
    candidates = []
    native_prepare = module._prepare_client_reinvite
    async def pause(*args, **kwargs):
        candidate = await native_prepare(*args, **kwargs)
        assert candidate is not None
        candidates.append(candidate)
        accepted.set()
        await release.wait()
        return candidate
    monkeypatch.setattr(module, '_prepare_client_reinvite', pause)
    camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': False}, blocking=True))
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


async def test_rolled_back_source_reference_cannot_adopt_after_fresh_capture(source_call):
    from custom_components.voip_stack.owned_sip_source import OwnedSipSource
    from unittest.mock import AsyncMock
    state = source_call
    obsolete = state.owned
    lease = obsolete.reservation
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
    await obsolete.rollback_video()
    assert state.lab.calls.resource_for(state.call_id, 'owned_sip_source') is None
    current = OwnedSipSource.capture(state.lab.hass, state.lab.calls.get_session(state.call_id), state.endpoint.endpoint_id)
    assert current is not obsolete
    current.validate()
    with pytest.raises(RuntimeError, match='changed'):
        await obsolete.adopt_application(AsyncMock())
    assert state.lab.calls.resource_for(state.call_id, 'owned_sip_source') is current
    assert current.reservation is lease and not lease.released
    assert set(state.lab.runtime.rtp_port_pool['used']) == ports
    assert len(state.peer.events) == before
    await configured_picker(state)


@pytest.mark.parametrize('enabled', [True, False], ids=['camera-on', 'camera-off'])
async def test_camera_between_public_park_hold_steps_cannot_overtake_source_owner(source_call, monkeypatch, enabled):
    from custom_components.voip_stack import bridge_media_updates, softphone_video_intent as module
    state = source_call
    picker = await configured_picker(state)
    second_hold, release_hold = asyncio.Event(), asyncio.Event()
    accepted_camera, release_camera = asyncio.Event(), asyncio.Event()
    native_source, native_camera = bridge_media_updates.prepare_source_video_update, module._prepare_client_reinvite
    async def pause_second_hold(*args, **kwargs):
        current = state.client.dialog
        if (kwargs.get('video_direction') == 'inactive' and current is not None
                and current.local_video_direction == 'inactive'
                and kwargs['local_video_rtp_port'] != current.local_video_rtp_port):
            second_hold.set()
            await release_hold.wait()
        return await native_source(*args, **kwargs)
    async def pause_camera(*args, **kwargs):
        candidate = await native_camera(*args, **kwargs)
        if candidate is not None:
            accepted_camera.set()
            await release_camera.wait()
        return candidate
    monkeypatch.setattr(bridge_media_updates, 'prepare_source_video_update', pause_second_hold)
    monkeypatch.setattr(module, '_prepare_client_reinvite', pause_camera)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    lease, audio_source = media['rtp_reservation'], media['audio_rtp_source']
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
        'device_id': picker.device_id}, blocking=True, return_response=True))
    camera = observation = None
    try:
        await asyncio.wait_for(second_hold.wait(), 2)
        camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': enabled}, blocking=True))
        observation = asyncio.create_task(accepted_camera.wait())
        # A bounded admission observation distinguishes the queued operation
        # from a forbidden 200/ACK while the source's hold owns this contract.
        await asyncio.wait({observation, camera}, timeout=.05, return_when=asyncio.FIRST_COMPLETED)
        await verify_pcm_only(state)
        release_hold.set()
        if accepted_camera.is_set():
            await wait_until(park.done)
        release_camera.set()
        await asyncio.wait_for(camera, 3)
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
        result = await asyncio.wait_for(park, 3)
        assert result['slot'] == '701' and result['call_id'] == state.call_id
        assert state.client._prepared_reinvite is None
        assert state.lab.calls.get_session(state.call_id).live
        assert not accepted_camera.is_set()
        assert not lease.released and state.lab.calls.resource_for(state.call_id, 'relay').rtp_source is audio_source
        monkeypatch.setattr(module, '_prepare_client_reinvite', native_camera)
        await pickup(state, picker)
        await verify_resumed_browser_media(state, picker, receive_video=state.peer.direction == 'sendrecv')
    finally:
        release_hold.set()
        release_camera.set()
        if observation is not None:
            observation.cancel()
        await asyncio.gather(park, *(tuple([camera]) if camera is not None else ()),
            *(tuple([observation]) if observation is not None else ()), return_exceptions=True)


@pytest.mark.parametrize('enabled', [True, False], ids=['camera-on', 'camera-off'])
async def test_camera_cannot_overtake_public_park_compensation(source_call, monkeypatch, enabled):
    from custom_components.voip_stack import softphone_video_intent as module
    from custom_components.voip_stack.local_call_media import LocalCallMedia
    from custom_components.voip_stack.sip_endpoint import PreparedEndpointVideoReinvite
    state = source_call
    picker = await configured_picker(state)
    restored_once, release_restore = asyncio.Event(), asyncio.Event()
    accepted_camera, release_camera = asyncio.Event(), asyncio.Event()
    native_restore, native_camera = PreparedEndpointVideoReinvite.restore, module._prepare_client_reinvite
    paused = False
    async def pause_restore(prepared, **kwargs):
        nonlocal paused
        result = await native_restore(prepared, **kwargs)
        if result and not paused:
            paused = True
            restored_once.set()
            await release_restore.wait()
        return result
    def fail_cutover(*_args):
        raise RuntimeError('injected source acquisition failure')
    async def pause_camera(*args, **kwargs):
        candidate = await native_camera(*args, **kwargs)
        if candidate is not None:
            accepted_camera.set()
            await release_camera.wait()
        return candidate
    monkeypatch.setattr(PreparedEndpointVideoReinvite, 'restore', pause_restore)
    monkeypatch.setattr(LocalCallMedia, 'prepare_audio_state', fail_cutover)
    monkeypatch.setattr(module, '_prepare_client_reinvite', pause_camera)
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park', {
        'device_id': picker.device_id}, blocking=True, return_response=True))
    camera = observation = None
    try:
        await asyncio.wait_for(restored_once.wait(), 3)
        camera = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': enabled}, blocking=True))
        observation = asyncio.create_task(accepted_camera.wait())
        await asyncio.wait({observation, camera}, timeout=.05, return_when=asyncio.FIRST_COMPLETED)
        await verify_pcm_only(state)
        unsafe_admission = accepted_camera.is_set()
        release_restore.set()
        if unsafe_admission:
            await wait_until(park.done)
        release_camera.set()
        await asyncio.wait_for(camera, 3)
        assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
        with pytest.raises(ServiceValidationError, match='injected source acquisition failure'):
            await asyncio.wait_for(park, 3)
        assert not unsafe_admission
        assert state.client._prepared_reinvite is None
        assert state.lab.calls.get_session(state.call_id).live
        await verify_pcm_only(state)
    finally:
        release_restore.set()
        release_camera.set()
        if observation is not None:
            observation.cancel()
        await asyncio.gather(park, *(tuple([camera]) if camera is not None else ()),
            *(tuple([observation]) if observation is not None else ()), return_exceptions=True)


@pytest.mark.parametrize('remote_direction,consent', [('inactive', True), ('recvonly', False)])
async def test_remote_offer_updates_recreated_browser_direction_without_granting_camera(source_call, monkeypatch,
        remote_direction, consent):
    from custom_components.voip_stack.core import sip
    state = source_call
    picker = await configured_picker(state)
    if not consent:
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': False}, blocking=True)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    assert media['camera_send_authorized'] is consent
    previous = state.client.dialog
    replies = asyncio.Queue()
    native_receive = state.peer.phone.datagram_received
    def receive(raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            replies.put_nowait(message)
        native_receive(raw, address)
    monkeypatch.setattr(state.peer.phone, 'datagram_received', receive)
    signaling_port = state.peer.phone.transport.get_extra_info('sockname')[1]
    headers = [('Via', f'SIP/2.0/UDP 127.0.0.1:{signaling_port};branch=z9hG4bK-peer-video-40;rport'),
        ('From', f'<{previous.remote_uri}>;tag={state.client.dialog_ids.remote_tag}'),
        ('To', f'<{previous.local_uri}>;tag={state.client.dialog_ids.local_tag}'),
        ('Call-ID', previous.call_id), ('CSeq', '40 INVITE'),
        ('Contact', f'<sip:bedroom@127.0.0.1:{signaling_port}>'), ('Content-Type', 'application/sdp')]
    body = ('v=0\r\no=- 1 40 IN IP4 127.0.0.1\r\ns=Independent remote offer\r\n'
        'c=IN IP4 127.0.0.1\r\nt=0 0\r\n'
        f'm=audio {state.peer.phone.rtp_socket.getsockname()[1]} RTP/AVP {state.peer.phone.payload_type}\r\n'
        f'a=rtpmap:{state.peer.phone.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n'
        f'm=video {state.peer.video_socket.getsockname()[1]} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na={remote_direction}\r\n')
    state.peer.phone.transport.sendto(sip.build_request('INVITE', previous.local_uri, headers, body.encode()),
        state.peer.phone.remote)
    async with asyncio.timeout(2):
        while True:
            reply = await replies.get()
            if reply.header('CSeq') == '40 INVITE' and reply.status_code >= 200:
                break
    assert reply.status_code == 200
    ack = [(name, value) for name, value in headers if name not in {'CSeq', 'Content-Type'}]
    ack.append(('CSeq', '40 ACK'))
    state.peer.phone.transport.sendto(sip.build_request('ACK', previous.local_uri, ack), state.peer.phone.remote)
    await wait_until(lambda: state.client.dialog is not previous)
    accepted = state.client.dialog
    assert media['camera_send_authorized'] is consent
    assert media['video_direction'] == accepted.local_video_direction
    recreated = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id)
    assert recreated.local_direction == accepted.local_video_direction
    assert recreated.camera_send_enabled is consent
    assert media['camera_send_authorized'] is consent
    await verify_pcm_only(state)
