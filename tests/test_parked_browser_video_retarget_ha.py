"""Held SIP video resumes through its production browser pickup transaction."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock as AsyncMock

import pytest

from custom_components.voip_stack.ha.media import bridge_media_updates as bridge_media_updates
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.pbx.park import ParkingError
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
    BrowserBoundary, verify_browser_media, sdp as sdp, wait_until,
)

pytestmark = pytest.mark.ha


async def park_and_picker(state):
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from .browser_document_test_inputs import connect_browser
    result = await state.lab.hass.services.async_call('voip_stack', 'park',
        {'device_id': state.endpoint.device_id}, blocking=True, return_response=True)
    assert result['slot'] == '701'
    picker = PhoneEndpoint(endpoint_id='pickup-browser', name='pickup_browser', username='pickup_browser',
        device_id='pickup-browser-device', kind=EndpointKind.BROWSER, availability='available',
        capabilities=frozenset({'audio', 'dtmf', 'video'}))
    state.lab.runtime.endpoints.register(picker)
    entity = er.async_get(state.lab.hass).async_get_or_create("event", "voip_stack", picker.endpoint_id,
        config_entry=config_entry(state.lab.hass), suggested_object_id=picker.endpoint_id)
    state.lab.runtime.endpoints.update(picker.endpoint_id, entity_ids=(entity.entity_id,))
    connect_browser(state.lab.runtime, picker.endpoint_id,
        document_id="new-browser-owner", user_id=state.context.user_id)
    return picker, state.lab.calls.resource_for(state.call_id, 'parking')


def start_pickup(state, picker):
    task = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'call', {
        'device_id': picker.device_id, 'destination': '701',
        'media_client_id': 'new-browser-owner', 'send_video': True,
    }, blocking=True, context=state.context))
    state.tasks.append(task)
    return task


async def pickup(state, picker):
    from .test_retained_browser_video_handoff_ha import attach_recipient_audio
    task = start_pickup(state, picker)
    try:
        state.audio, boundary = await attach_recipient_audio(state, picker,
            client_id='new-browser-owner', command=task)
        result = await task
        state.boundary = boundary
        return result
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def verify_resumed_browser_media(state, picker, *, receive_video):
    from custom_components.voip_stack.ha.web import video_ws_view
    from custom_components.voip_stack.core import rtp, video_rtp
    from .test_bridge_video_framerate_wire_ha import _jpeg_frame
    from .test_retained_browser_video_handoff_ha import attach_recipient_video

    await wait_until(lambda: video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id,
        document_id="new-browser-owner", call_id=state.call_id) is not None)
    video = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id,
        document_id="new-browser-owner", call_id=state.call_id)
    state.video = video
    await attach_recipient_video(state, picker, video)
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
    assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == ports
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
    await wait_until(lambda: getattr(state.lab.calls.resource_for(state.call_id, 'relay').video_attachment,
        "stream", None) is source_stream)
    assert all(event['call_id'] == wire_id for event in state.peer.events)
    assert state.lab.calls.get_session(state.call_id).control.application is None
    assert find_document_participant(state.lab.calls.get_session(state.call_id), picker.endpoint_id).driver.current()
    assert not get_parking_lot(state.lab.hass).calls
    assert state.client.dialog.local_video_direction == expected_direction
    assert state.lab.calls.resource_for(state.call_id, 'parking') is None
    assert old_media.closed.is_set() and not application.commit_receipt.current
    assert not old_media.video_hold.current
    await verify_resumed_browser_media(state, picker, receive_video=expected_direction == 'sendrecv')


async def test_cancel_before_plan_admission_leaves_parked_browser_pickup_retryable(source_call, monkeypatch):
    from custom_components.voip_stack.ha.composition.pickup import PickupRoute

    state = source_call
    picker, application = await park_and_picker(state)
    ports = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    dialog = state.client.dialog
    parked = get_parking_lot(state.lab.hass).calls["701"]
    entered, release = asyncio.Event(), asyncio.Event()
    route = PickupRoute.__call__
    with monkeypatch.context() as fault:
        async def hold_before_plan(adapter, request):
            assert request.admission.reservation.current
            entered.set()
            await release.wait()
            return await route(adapter, request)
        fault.setattr(PickupRoute, "__call__", hold_before_plan)
        command = start_pickup(state, picker)
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert parked.claim is not None
            command.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(command, 2)
        finally:
            release.set()
    assert state.client.dialog is dialog
    assert state.lab.calls.resource_for(state.call_id, "pickup") is None
    assert_retryable(state, picker, application, ports)
    await pickup(state, picker)
    await verify_resumed_browser_media(state, picker, receive_video=dialog.local_video_direction == "sendrecv")


async def test_cancel_after_parked_pickup_commit_keeps_recipient_media(source_call, monkeypatch):
    from .test_retained_browser_video_handoff_ha import attach_recipient_audio, hold_committed_source_answer

    state = source_call
    picker, application = await park_and_picker(state)
    session = state.lab.calls.get_session(state.call_id)
    dialog = state.client.dialog
    source_stream = application.media.video_hold.stream
    ports = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    entered, release = hold_committed_source_answer(state, monkeypatch)
    command = start_pickup(state, picker)
    try:
        state.audio, state.boundary = await attach_recipient_audio(
            state, picker, client_id="new-browser-owner", command=command,
        )
        worker = await asyncio.wait_for(entered, 2)
        assert worker in session.tasks
        assert "701" not in get_parking_lot(state.lab.hass).calls
        assert picker.endpoint_id in session.endpoint_claims
        assert not command.done()
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(command, 2)
        assert not worker.done()
    finally:
        release.set()
    await asyncio.wait_for(asyncio.shield(worker), 2)
    assert session.live and session.control.application is None
    assert find_document_participant(session, picker.endpoint_id).driver.current()
    assert state.client.dialog is dialog
    relay = state.lab.calls.resource_for(state.call_id, "relay")
    assert relay.video_attachment.stream is source_stream
    assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == ports
    assert application.media.closed.is_set()
    await verify_resumed_browser_media(state, picker, receive_video=dialog.local_video_direction == "sendrecv")


@pytest.mark.parametrize('failure', ['prepare', 'cancel', 'cancel_twice', 'cancel_cleanup', 'claim', 'activate', 'flush'])
async def test_failed_resume_preserves_leg_and_releases_browser_for_retry(source_call, monkeypatch, failure):
    from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
    from custom_components.voip_stack.drivers.ws.document_connections import PreparedDocumentEndpoint
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
    state = source_call
    picker, application = await park_and_picker(state)
    ports = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    old_port, old_dialog = state.peer.video_port, state.client.dialog
    source = state.lab.calls.get_leg_media(state.call_id, old_dialog.call_id)
    identities = (source.audio.attachment, source.video.attachment,
        source.audio.stream.rtp_socket, source.video.rtp_socket, source.video.rtcp_socket, source.video.lease)
    seen, release, cleaning = asyncio.Event(), asyncio.Event(), asyncio.Event()
    native_prepare, native_rollback = PcmDuplexConnection.prepare, PcmDuplexConnection.rollback
    committed_claims, restored_claims = [], []
    parked, timer = application.parked, application.parked.timer
    if failure == 'flush':
        async def unexpected_return(_claim):
            pytest.fail('A failed browser commit must retain its parking timer')
        get_parking_lot(state.lab.hass).arm_return(parked, 60, unexpected_return)
        timer = parked.timer
        assert timer is not None and not timer.done() and not timer.cancelling()
    cancelled = asyncio.Event()
    start = len(state.peer.events)
    with monkeypatch.context() as fault:
        if failure in {'prepare', 'cancel', 'cancel_twice', 'cancel_cleanup'}:
            async def prepare(connection, **options):
                result = await native_prepare(connection, **options)
                seen.set()
                if failure == 'prepare':
                    raise RuntimeError('injected prepared browser failure')
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                return result
            fault.setattr(PcmDuplexConnection, 'prepare', prepare)
            if failure in {'cancel_twice', 'cancel_cleanup'}:
                async def rollback(connection):
                    cleaning.set()
                    await release.wait()
                    await native_rollback(connection)
                fault.setattr(PcmDuplexConnection, 'rollback', rollback)
        elif failure == 'claim':
            native_adopt = PreparedDocumentEndpoint.adopt_connection
            def reject_claim(endpoint, receipt):
                native_adopt(endpoint, receipt)
                raise RuntimeError('injected document claim publication failure')
            fault.setattr(PreparedDocumentEndpoint, 'adopt_connection', reject_claim)
        elif failure == 'activate':
            activate = PcmDuplexConnection.activate
            def fail_activation(connection):
                activate(connection)
                raise RuntimeError('injected common connection activation failure')
            fault.setattr(PcmDuplexConnection, 'activate', fail_activation)
        else:
            flush = MediaConnection.flush
            def fail_flush(connection):
                flush(connection)
                if any(isinstance(getattr(item, 'owner', None), PcmDuplexConnection) for item in connection.prepared):
                    claim = state.lab.calls.resource_for(state.call_id, 'pickup')
                    assert claim.claimed and claim.receipt.current
                    assert claim.reservation.claim.parked is parked
                    assert not claim.reservation.current
                    assert '701' not in get_parking_lot(state.lab.hass).calls
                    assert parked.timer is timer and not timer.done() and not timer.cancelling()
                    committed_claims.append(claim)
                    raise RuntimeError('injected browser common flush failure')
            fault.setattr(MediaConnection, 'flush', fail_flush)
            async def rollback(connection):
                if committed_claims:
                    claim = committed_claims[0]
                    assert not claim.claimed and claim.receipt is None
                    assert claim.reservation.current and parked.claim is claim.reservation.claim
                    assert get_parking_lot(state.lab.hass).calls['701'] is parked
                    assert parked.timer is timer and not timer.done() and not timer.cancelling()
                    restored_claims.append(claim)
                await native_rollback(connection)
            fault.setattr(PcmDuplexConnection, 'rollback', rollback)
        if failure.startswith('cancel'):
            task = asyncio.create_task(pickup(state, picker))
            try:
                await asyncio.wait_for(seen.wait(), 2)
                task.cancel()
                await asyncio.wait_for(cancelled.wait(), 2)
                if failure in {'cancel_twice', 'cancel_cleanup'}:
                    await asyncio.wait_for(cleaning.wait(), 2)
                    assert not task.done()
                if failure == 'cancel_twice':
                    task.cancel()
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
    if failure == 'flush':
        assert len(committed_claims) == 1 and restored_claims
        assert all(claim is committed_claims[0] for claim in restored_claims)
        assert parked.timer is timer and not timer.done() and not timer.cancelling()
    assert state.peer.events[start:] == []
    assert state.peer.video_port == old_port and state.client.dialog is old_dialog
    assert (source.audio.attachment, source.video.attachment,
        source.audio.stream.rtp_socket, source.video.rtp_socket, source.video.rtcp_socket, source.video.lease) == identities
    assert_retryable(state, picker, application, ports)
    await pickup(state, picker)
    session = state.lab.calls.get_session(state.call_id)
    assert session.control.application is None
    assert find_document_participant(session, picker.endpoint_id).driver.current()
    await verify_resumed_browser_media(state, picker, receive_video=old_dialog.local_video_direction == 'sendrecv')


@pytest.mark.parametrize('replacement', ['owner', 'dialog'])
async def test_superseded_browser_connection_cannot_restore_or_terminate_successor(source_call, monkeypatch, replacement):
    from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection
    state = source_call
    picker, application = await park_and_picker(state)
    registry = state.lab.calls
    old_ports = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    old_dialog = state.client.dialog
    old_stream = application.media.video_hold.stream
    original_prepare = PcmDuplexConnection.prepare
    successors = []
    offer_count = len(state.peer.events)

    async def supersede(connection, **options):
        result = await original_prepare(connection, **options)
        if replacement == 'owner':
            successor_hold = VideoHoldConnection(old_stream)
            await successor_hold.start()
            successor = SimpleNamespace(video_hold=successor_hold, stop=successor_hold.stop)
            successors.append(successor)
            registry.get_session(state.call_id).install_conversation_control('successor')
            old_media = registry.resource_for(state.call_id, 'relay')
            registry.release_resource(state.call_id, f'relay:{state.call_id}', value=old_media)
            registry.get_session(state.call_id).add_resource('superseded_media', old_media, lambda _reason: old_media.stop())
            registry.attach_relay(state.call_id, successor)
        else:
            # A real, independently accepted direction change wins while the
            # browser candidate is staged. Its complete audio/video generation
            # must invalidate the obsolete consumer preparation.
            from custom_components.voip_stack.drivers.sip.sip_local_media import apply_endpoint_local_offer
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
        fault.setattr(PcmDuplexConnection, 'prepare', supersede)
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
        assert registry.get_session(state.call_id).control.application is None
        assert find_document_participant(registry.get_session(state.call_id), picker.endpoint_id).driver.current()
        await verify_resumed_browser_media(state, picker, receive_video=True)


async def test_failure_retiring_previous_application_preserves_committed_conversation(source_call, monkeypatch):
    state = source_call
    picker, application = await park_and_picker(state)
    original_release = type(application).retire_for_route
    previous_media = application.media
    source = state.source_leg.media
    identity = (source.audio, source.video, source.audio.stream.rtp_socket,
        source.audio.stream.rtcp_socket, source.video.rtp_socket, source.video.rtcp_socket,
        source.audio.stream.lease, source.video.lease)
    retired = []

    async def fail_after_retirement(actual):
        await original_release(actual)
        if actual is not application:
            return
        retired.append(True)
        raise RuntimeError('injected failure after committed application retirement')

    monkeypatch.setattr(type(application), 'retire_for_route', fail_after_retirement)
    await pickup(state, picker)
    assert retired
    session = state.lab.calls.get_session(state.call_id)
    assert session.live and session.control.application is None
    assert not application.commit_receipt.current and previous_media.closed.is_set()
    assert state.lab.calls.resource_for(state.call_id, 'parking') is None
    assert not get_parking_lot(state.lab.hass).calls
    assert state.lab.runtime.endpoints.get(picker.endpoint_id).active_call_id == state.call_id
    assert (source.audio, source.video, source.audio.stream.rtp_socket,
        source.audio.stream.rtcp_socket, source.video.rtp_socket, source.video.rtcp_socket,
        source.audio.stream.lease, source.video.lease) == identity
    assert not identity[-1].released and not identity[-2].released
    await verify_resumed_browser_media(state, picker,
        receive_video=state.client.dialog.local_video_direction == 'sendrecv')
