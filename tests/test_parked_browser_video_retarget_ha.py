"""Held SIP video resumes through its production browser pickup transaction."""

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock as AsyncMock

import pytest

from custom_components.voip_stack import bridge_media_updates as bridge_media_updates
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.parking_lot import ParkingError
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
    BrowserBoundary, verify_browser_media, sdp as sdp, wait_until,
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
    from .test_retained_browser_video_handoff_ha import attach_recipient_audio
    task = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'call', {
        'device_id': picker.device_id, 'destination': '701',
        'media_client_id': 'new-browser-owner', 'send_video': True,
    }, blocking=True))
    state.tasks.append(task)
    try:
        await wait_until(lambda: task.done() or state.lab.calls.resource_for(state.call_id,
            f'softphone_media_endpoint:{picker.endpoint_id}') is not None)
        boundary = None
        if not task.done():
            _audio, boundary = await attach_recipient_audio(state, picker, client_id='new-browser-owner')
        result = await task
        if boundary is not None:
            state.boundary = boundary
        return result
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def verify_resumed_browser_media(state, picker, *, receive_video):
    from custom_components.voip_stack import audio_ws_view as audio_ws_view, video_ws_view
    from custom_components.voip_stack.core import rtp, video_rtp
    from custom_components.voip_stack.media_ws_session import async_media_websocket_session
    from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
    from .test_bridge_video_framerate_wire_ha import _jpeg_frame

    state.video_boundary = BrowserBoundary()
    video = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id)
    video_ws_view._bind_video_stream(state.lab.hass, video)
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
    assert state.peer.direction == state.client.dialog.local_video_direction
    assert application.media.video_hold.current


@pytest.mark.parametrize('source_call', [False, True], indirect=True)
async def test_public_browser_pickup_reconnects_held_media_on_same_wire(source_call):
    state = source_call
    picker, application = await park_and_picker(state)
    old_port = state.peer.video_port
    old_media = application.media
    source_stream = old_media.video_hold.stream
    wire_id = state.client.dialog.call_id
    expected_direction = state.client.dialog.local_video_direction
    start = len(state.peer.events)
    await pickup(state, picker)
    offers = state.peer.events[start:]
    assert offers == []
    assert state.peer.video_port == old_port
    assert state.lab.calls.resource_for(state.call_id, 'relay').video_relay.left_stream is source_stream
    assert all(event['call_id'] == wire_id for event in state.peer.events)
    assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'
    assert not get_parking_lot(state.lab.hass).calls
    assert state.client.dialog.local_video_direction == expected_direction
    assert state.lab.calls.resource_for(state.call_id, 'parking') is None
    assert application.media is None and old_media.closed.is_set()
    await verify_resumed_browser_media(state, picker, receive_video=expected_direction == 'sendrecv')


@pytest.mark.parametrize('failure', ['prepare', 'cancel', 'cancel_twice', 'cancel_cleanup', 'claim', 'activate', 'flush'])
async def test_failed_resume_preserves_leg_and_releases_browser_for_retry(source_call, monkeypatch, failure):
    from custom_components.voip_stack.media_connections import DirectBrowserConnection
    from custom_components.voip_stack.media_leg import MediaConnection
    from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay
    state = source_call
    picker, application = await park_and_picker(state)
    ports = set(state.lab.runtime.rtp_port_pool['used'])
    old_port, old_dialog = state.peer.video_port, state.client.dialog
    source = state.lab.calls.get_leg_media(state.call_id, old_dialog.call_id)
    identities = (source.audio.attachment, source.video.attachment,
        source.audio.stream.rtp_socket, source.video.rtp_socket, source.video.rtcp_socket, source.video.lease)
    seen, release, cleaning = asyncio.Event(), asyncio.Event(), asyncio.Event()
    native_prepare, native_rollback = DirectBrowserConnection.prepare, DirectBrowserConnection.rollback
    start = len(state.peer.events)
    with monkeypatch.context() as fault:
        if failure in {'prepare', 'cancel', 'cancel_twice', 'cancel_cleanup'}:
            async def prepare(connection, **options):
                result = await native_prepare(connection, **options)
                seen.set()
                if failure == 'prepare':
                    raise RuntimeError('injected prepared browser failure')
                await release.wait()
                return result
            fault.setattr(DirectBrowserConnection, 'prepare', prepare)
            if failure == 'cancel_cleanup':
                async def rollback(connection):
                    cleaning.set()
                    await release.wait()
                    await native_rollback(connection)
                fault.setattr(DirectBrowserConnection, 'rollback', rollback)
        elif failure == 'claim':
            native_transition = state.lab.calls.transition
            def reject_claim(*args, **kwargs):
                if kwargs.get('owner') == 'ha_softphone' and kwargs.get('state') == 'in_call':
                    return None
                return native_transition(*args, **kwargs)
            fault.setattr(state.lab.calls, 'transition', reject_claim)
        elif failure == 'activate':
            activate = SipVideoRtpRelay.activate
            def fail_activation(video):
                activate(video)
                raise RuntimeError('injected browser video activation failure')
            fault.setattr(SipVideoRtpRelay, 'activate', fail_activation)
        else:
            flush = MediaConnection.flush
            def fail_flush(connection):
                flush(connection)
                if any(isinstance(getattr(item, 'owner', None), SipVideoRtpRelay) for item in connection.prepared):
                    raise RuntimeError('injected browser common flush failure')
            fault.setattr(MediaConnection, 'flush', fail_flush)
        if failure.startswith('cancel'):
            task = asyncio.create_task(pickup(state, picker))
            try:
                await asyncio.wait_for(seen.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                if failure == 'cancel_twice':
                    task.cancel()
                    await asyncio.sleep(0)
                if failure == 'cancel_cleanup':
                    await asyncio.wait_for(cleaning.wait(), 2)
                    assert not task.done()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                # Even a failed barrier assertion must release the injected
                # cleanup hold and join the task owned by this test.
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        else:
            with pytest.raises(ParkingError, match='The selected phone did not answer the pickup'):
                await pickup(state, picker)
    if failure in {'prepare', 'cancel', 'cancel_twice', 'cancel_cleanup'}:
        assert seen.is_set(), 'The fault must follow actual connection preparation'
    assert state.peer.events[start:] == []
    assert state.peer.video_port == old_port and state.client.dialog is old_dialog
    assert (source.audio.attachment, source.video.attachment,
        source.audio.stream.rtp_socket, source.video.rtp_socket, source.video.rtcp_socket, source.video.lease) == identities
    assert_retryable(state, picker, application, ports)
    await pickup(state, picker)
    assert state.lab.calls.get_session(state.call_id).owner == 'ha_softphone'
    await verify_resumed_browser_media(state, picker, receive_video=old_dialog.local_video_direction == 'sendrecv')


@pytest.mark.parametrize('replacement', ['owner', 'dialog'])
async def test_superseded_browser_connection_cannot_restore_or_terminate_successor(source_call, monkeypatch, replacement):
    from custom_components.voip_stack.media_connections import DirectBrowserConnection
    from custom_components.voip_stack.video_media_leg import VideoHoldConnection
    state = source_call
    picker, application = await park_and_picker(state)
    registry = state.lab.calls
    old_ports = set(state.lab.runtime.rtp_port_pool['used'])
    old_dialog = state.client.dialog
    old_stream = application.media.video_hold.stream
    original_prepare = DirectBrowserConnection.prepare
    successors = []
    offer_count = len(state.peer.events)

    async def supersede(connection, **options):
        result = await original_prepare(connection, **options)
        if replacement == 'owner':
            successor_hold = VideoHoldConnection(old_stream)
            await successor_hold.start()
            successor = SimpleNamespace(video_hold=successor_hold, stop=successor_hold.stop)
            successors.append(successor)
            registry.transition(state.call_id, owner='successor', state='in_call')
            old_media = registry.resource_for(state.call_id, 'relay')
            registry.release_resource(state.call_id, f'relay:{state.call_id}', value=old_media)
            registry.get_session(state.call_id).add_resource('superseded_media', old_media, lambda _reason: old_media.stop())
            registry.attach_relay(state.call_id, successor)
        else:
            # A real, independently accepted direction change wins while the
            # browser candidate is staged. Its complete audio/video generation
            # must invalidate the obsolete consumer preparation.
            from custom_components.voip_stack.sip_local_media import apply_endpoint_local_offer
            client = state.client
            async def prepare_successor():
                return await client.async_prepare_video_reinvite(expected_dialog=old_dialog,
                    local_video_rtp_port=old_dialog.local_video_rtp_port,
                    video_formats=(old_dialog.video_format,), video_direction='sendrecv')
            assert await apply_endpoint_local_offer(client, prepare_successor)
            assert client.dialog is not old_dialog
            assert client.dialog.local_video_direction == state.peer.direction == 'sendrecv'
            successors.append(client.dialog)
        return result

    with monkeypatch.context() as fault:
        fault.setattr(DirectBrowserConnection, 'prepare', supersede)
        with pytest.raises(ParkingError, match='The selected phone did not answer the pickup'):
            await pickup(state, picker)
    assert registry.get_session(state.call_id).live
    assert not state.client._closing and state.client.dialog is not None
    assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
    assert get_parking_lot(state.lab.hass).calls['701'].claim is None
    if replacement == 'owner':
        assert registry.get_session(state.call_id).owner == 'successor'
        assert registry.resource_for(state.call_id, 'relay') is successors[0]
        assert successors[0].video_hold.current and old_stream.attachment.owner is successors[0].video_hold
    else:
        assert state.client.dialog is successors[0]
        assert len(state.peer.events) == offer_count + 1
        assert state.client.dialog.local_video_rtp_port == old_dialog.local_video_rtp_port
        assert_retryable(state, picker, application, old_ports)
        await pickup(state, picker)
        assert registry.get_session(state.call_id).owner == 'ha_softphone'
        await verify_resumed_browser_media(state, picker, receive_video=True)


async def test_failure_after_retiring_previous_application_terminates_current_call(source_call, monkeypatch):
    state = source_call
    picker, application = await park_and_picker(state)
    original_release = type(application).release_media_for_forward
    retired = []

    async def fail_after_retirement(actual):
        await original_release(actual)
        if actual is not application:
            return
        retired.append(True)
        raise RuntimeError('injected failure after committed application retirement')

    monkeypatch.setattr(type(application), 'release_media_for_forward', fail_after_retirement)
    with pytest.raises(ParkingError, match='The pickup conversation changed'):
        await pickup(state, picker)
    assert retired
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool['used']
    assert not get_parking_lot(state.lab.hass).calls
    assert not state.lab.runtime.endpoints.get(picker.endpoint_id).active_call_id
