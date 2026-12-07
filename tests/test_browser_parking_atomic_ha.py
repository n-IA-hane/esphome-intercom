"""Parking policy and a live browser's media share the common commit boundary."""
import asyncio

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.composition import parking
from custom_components.voip_stack.pbx import park as parking_owner
from custom_components.voip_stack.ha.media import media_connections
from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
from custom_components.voip_stack.pbx.park import ParkingError
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
    verify_browser_media, verify_picked_up_pcm,
)

pytestmark = pytest.mark.ha


def identity(owner):
    audio, video = owner.audio, owner.video
    return (audio.receiver, audio.encoder, audio.sender, audio.attachment,
        audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(), audio.stream.lease,
        video.attachment, video.rtp_socket.fileno(), video.rtcp_socket.fileno(), video.lease)


@pytest.mark.parametrize('source_call', [False, True], indirect=True)
@pytest.mark.parametrize('failure', ['policy', 'before_flush', 'after_flush'])
async def test_browser_parking_fault_restores_live_worker_policy_and_public_retry(source_call, monkeypatch, failure):
    state = source_call
    calls = state.lab.calls
    session = calls.get_session(state.call_id)
    control = session.control
    media_owner = calls.get_leg_media(state.call_id, state.client.dialog_ids.call_id)
    before = identity(media_owner)
    original_descriptor = calls.resource_for(state.call_id, 'softphone_media')
    original_relay = calls.resource_for(state.call_id, 'relay')
    policy = (session.owner, session.state, dict(session.metadata), dict(session.endpoint_claims), dict(session.legs))
    pool = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    await verify_browser_media(state)
    original_publish = parking_owner.commit_parking
    original_flush = MediaConnection.flush
    reached = []

    def fail():
        reached.append(True)
        application = calls.resource_for(state.call_id, 'parking')
        assert application is not None and application.media.video_hold.current
        assert session.owner == 'parking'
        assert parking.get_parking_lot(state.lab.hass).calls['701'].session is session
        raise RuntimeError('injected browser parking commit failure')

    def publish(*args, **kwargs):
        original_publish(*args, **kwargs)
        fail()

    def flush(connection):
        if not any(isinstance(item.owner, LocalCallMedia) for item in connection.attachments):
            return original_flush(connection)
        if failure == 'after_flush':
            original_flush(connection)
        fail()

    with monkeypatch.context() as fault:
        if failure == 'policy':
            fault.setattr(parking_owner, 'commit_parking', publish)
        else:
            fault.setattr(MediaConnection, 'flush', flush)
        with pytest.raises(ServiceValidationError, match='injected browser parking commit failure'):
            await state.lab.hass.services.async_call('voip_stack', 'park',
                {'device_id': state.endpoint.device_id}, blocking=True)
    assert reached == [True]
    assert session.control is control and session.committed_state.owner == 'browser_phone'
    assert calls.get_session(state.call_id) is session and session.live
    assert (session.owner, session.state, dict(session.metadata), dict(session.endpoint_claims), dict(session.legs)) == policy
    assert calls.resource_for(state.call_id, 'softphone_media') is original_descriptor
    assert calls.resource_for(state.call_id, 'relay') is original_relay
    assert identity(media_owner) == before
    assert before[3].current and before[7].current
    assert not before[6].released and not before[10].released
    assert state.lab.runtime.rtp_port_pool.snapshot().used_ports == pool
    assert state.lab.runtime.endpoints.get(state.endpoint.endpoint_id).active_call_id == state.call_id
    assert not parking.get_parking_lot(state.lab.hass).calls
    assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
    await verify_browser_media(state)
    result = await state.lab.hass.services.async_call('voip_stack', 'park',
        {'device_id': state.endpoint.device_id}, blocking=True, return_response=True)
    assert result['slot'] == '701'
    application = calls.resource_for(state.call_id, 'parking')
    assert application.media.audio_leg is media_owner.audio
    assert application.media.video_hold.stream is media_owner.video
    from .retained_video_peer import decline_picker_video
    declined_video = decline_picker_video(state.lab.phones[1], monkeypatch)
    await state.lab.hass.services.async_call('voip_stack', 'pickup',
        {'device_id': 'device-bedroom1', 'slot': '701', 'answer_timeout': 3}, blocking=True)
    await verify_picked_up_pcm(state)
    assert declined_video and len({request.header("Call-ID") for request in declined_video}) == 1


@pytest.mark.parametrize('source_call', [False, True], indirect=True)
async def test_prepared_browser_parking_has_no_claimable_slot(source_call, monkeypatch):
    state = source_call
    calls = state.lab.calls
    session = calls.get_session(state.call_id)
    control = session.control
    media_owner = calls.get_leg_media(state.call_id, state.client.dialog_ids.call_id)
    before = identity(media_owner)
    entered, release = asyncio.Event(), asyncio.Event()
    native = media_connections.LocalMediaEndpoint.prepare_application

    async def prepare(*args, **kwargs):
        prepared = await native(*args, **kwargs)
        entered.set()
        await release.wait()
        return prepared

    monkeypatch.setattr(media_connections.LocalMediaEndpoint, 'prepare_application', prepare)
    task = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park',
        {'device_id': state.endpoint.device_id}, blocking=True, return_response=True))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        lot = parking.get_parking_lot(state.lab.hass)
        assert not lot.calls and set(calls.sessions) == {state.call_id}
        with pytest.raises(ParkingError, match='No call is parked'):
            lot.claim('701', 'concurrent-picker')
        assert session.owner == 'browser_phone' and identity(media_owner) == before
        assert session.control is control and session.committed_state.owner == 'browser_phone'
        await verify_browser_media(state)
        release.set()
        assert (await asyncio.wait_for(task, 3))['slot'] == '701'
        application = calls.resource_for(state.call_id, 'parking')
        assert lot.calls['701'].session is session
        assert application.media.audio_leg is media_owner.audio and application.media.video_hold.current
    finally:
        release.set()
        await task


async def test_failed_browser_parking_withdraws_slot_before_async_worker_cleanup(source_call, monkeypatch):
    state = source_call
    calls = state.lab.calls
    session = calls.get_session(state.call_id)
    control = session.control
    media_owner = calls.get_leg_media(state.call_id, state.client.dialog_ids.call_id)
    before = identity(media_owner)
    cleaning, release = asyncio.Event(), asyncio.Event()
    native_flush, native_stop = MediaConnection.flush, LocalCallMedia.stop

    def fail(connection):
        native_flush(connection)
        if any(isinstance(item.owner, LocalCallMedia) for item in connection.attachments):
            raise RuntimeError('injected parked worker flush failure')

    async def stop(media):
        cleaning.set()
        await release.wait()
        await native_stop(media)

    monkeypatch.setattr(MediaConnection, 'flush', fail)
    monkeypatch.setattr(LocalCallMedia, 'stop', stop)
    task = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park',
        {'device_id': state.endpoint.device_id}, blocking=True))
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        assert not task.done()
        lot = parking.get_parking_lot(state.lab.hass)
        assert not lot.calls and session.owner == 'browser_phone'
        assert session.control is control and session.committed_state.owner == 'browser_phone'
        with pytest.raises(ParkingError, match='No call is parked'):
            lot.claim('701', 'concurrent-picker-during-cleanup')
        assert identity(media_owner) == before
        await verify_browser_media(state)
        release.set()
        with pytest.raises(ServiceValidationError, match='injected parked worker flush failure'):
            await asyncio.wait_for(task, 3)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
