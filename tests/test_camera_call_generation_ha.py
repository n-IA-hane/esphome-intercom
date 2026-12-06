"""Late camera work cannot reach a genuinely recreated Call and its media.

Both calls use the real service, Plan, Dial, document grant and READY path.
Only the identity source and asynchronous completion gates are controlled.
Document sockets carry real PCM and encoded access-unit envelopes in memory;
this is not a browser decoder or external SIP interoperability test.
"""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio

import pytest
from aiohttp import WSMsgType

from custom_components.voip_stack.ha.media import media_camera_authorization
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import (
    browser_media_descriptor,
    browser_media_playback,
)
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.ws.document_video import DocumentVideoRelation
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.services.softphone_video_intent import (
    async_apply_send_video_intent,
)

from .native_document_test_inputs import (
    connect_pair,
    connect_video,
    exchange_pcm,
    until,
)
from .test_automation_originate_ha import (
    assert_call_resources_released,
    lab as lab,
)
from .test_native_frame_websocket_ha import (
    input_message,
    native_pair as native_pair,
    picture,
    video_pair,
)

pytestmark = pytest.mark.ha


def _exact_owners(session, phones, documents):
    """Observe physical participants and their grants without defining them."""
    owners = [session, session.control]
    for phone, document in zip(phones, documents, strict=True):
        leg = find_document_participant(session,
            phone.endpoint_id, media_client_id=document
        )
        assert leg is not None
        grant = session.controllers.document_grant_for(leg.leg_id)
        assert grant is not None and grant.leg is leg
        assert leg.driver is not None
        assert document_audio_port(leg) is not None
        assert document_video_port(leg) is not None
        owners.extend((
            leg,
            leg.driver,
            leg.media,
            document_audio_port(leg),
            document_video_port(leg),
            document_audio_port(leg).attachment,
            document_video_port(leg).attachment,
            grant,
        ))
    return tuple(owners)


@pytest.mark.parametrize("completion", ["queued", "accepted_before_retirement"])
async def test_late_camera_work_cannot_cross_real_call_generation(
    native_pair, monkeypatch, completion,
):
    pair = native_pair
    lab, registry, previous = pair.lab, pair.lab.calls, pair.session
    call_id, generation = previous.call_id, previous.generation
    previous_video = await video_pair(pair)
    previous_audio_ports = tuple(item.media.frame_audio for item in pair.media)
    previous_video_ports = tuple(media.port for media, _socket in previous_video)
    previous_video_leases = tuple(port.document for port in previous_video_ports)
    previous_legs = tuple(
        find_document_participant(previous, phone.endpoint_id, media_client_id=document)
        for phone, document in zip(pair.phones, pair.documents, strict=True)
    )
    descriptor = browser_media_descriptor(
        registry, call_id, pair.phones[0].endpoint_id,
        document_id=pair.documents[0],
    )
    relation = descriptor["native_video"]
    assert isinstance(relation, DocumentVideoRelation)
    assert relation.current and relation.component.connected
    previous_component = relation.component
    original_apply = DocumentVideoRelation.apply_camera
    original_request = media_camera_authorization.request_camera_send
    entered, release = asyncio.Event(), asyncio.Event()
    worker_calls = []
    held_lock = completion == "queued"
    successor = None
    unsubscribe = None

    def observe_request(hass, session, endpoint_id, enabled, *, owns_target=None):
        authorization = original_request(
            hass, session, endpoint_id, enabled, owns_target=owns_target
        )
        if session is previous and held_lock:
            entered.set()
        return authorization

    async def delayed_result(owner, endpoint_id, enabled, authorization):
        # Run the real relation before holding its result. The late result is
        # allowed to describe the predecessor; it cannot publish to the next Call.
        outcome = original_apply(owner, endpoint_id, enabled, authorization)
        if owner is relation:
            worker_calls.append(outcome)
            assert outcome.accepted
            entered.set()
            await release.wait()
        return outcome

    monkeypatch.setattr(
        media_camera_authorization, "request_camera_send", observe_request
    )
    monkeypatch.setattr(DocumentVideoRelation, "apply_camera", delayed_result)
    if held_lock:
        await previous.video_intent_lock.acquire()
    task = asyncio.create_task(async_apply_send_video_intent(
        lab.hass, pair.phones[0].endpoint_id, False
    ))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not task.done()
        assert len(worker_calls) == (0 if held_lock else 1)

        intent = TerminationIntent(TerminalReason.LOCAL_HANGUP)
        barrier = registry.request_termination(
            call_id, intent, generation=generation
        )
        assert barrier is not None
        retired = await asyncio.wait_for(asyncio.shield(barrier), 3)
        assert not retired.errors
        assert previous.terminated.is_set()
        assert registry.get_session(call_id, generation=generation) is None
        assert all(leg.closed for leg in previous_legs)
        assert all(port.closed for port in previous_audio_ports)
        assert all(port.closed for port in previous_video_ports)
        assert all(not lease.current for lease in previous_video_leases)
        assert not relation.current and not previous_component.connected
        await until(lambda: all(boundary.closed for boundary in pair.boundaries))
        assert not task.done(), (
            "The old completion gate remains independent of teardown"
        )

        original_identity = sip.make_call_id
        repeated_ids = []

        def next_identity(prefix="voip"):
            if prefix == "ha":
                repeated_ids.append(call_id)
                return call_id
            return original_identity(prefix)

        monkeypatch.setattr(sip, "make_call_id", next_identity)
        successor, documents = await connect_pair(
            lab, pair.phones, pair.documents, pair.context, pair.tasks,
            caller_send=True, callee_send=True,
        )
        assert repeated_ids == [call_id]
        assert successor is not previous
        assert successor.call_id == call_id
        assert successor.generation > generation
        assert previous.generation == generation
        assert registry.get_session(
            call_id, generation=successor.generation
        ) is successor
        assert registry.get_session(call_id, generation=generation) is None
        for phone, document in zip(pair.phones, pair.documents, strict=True):
            playback = browser_media_playback(
                registry, call_id, phone.endpoint_id, document_id=document
            )
            assert playback is not None
            await asyncio.wait_for(playback.wait_ready(fail_on_detach=True), 1)
        successor_video = tuple([
            await connect_video(lab, successor, phone.endpoint_id, document, pair.tasks)
            for phone, document in zip(pair.phones, pair.documents, strict=True)
        ])
        owners = _exact_owners(successor, pair.phones, pair.documents)
        descriptors = tuple(
            browser_media_descriptor(
                registry, call_id, phone.endpoint_id, document_id=document
            )
            for phone, document in zip(pair.phones, pair.documents, strict=True)
        )
        successor_relation = descriptors[0]["native_video"]
        assert successor_relation is not relation and successor_relation.current
        assert descriptors[1]["native_video"] is successor_relation
        assert all(item["camera_send_authorized"] for item in descriptors)
        captured_socket_owners = tuple(
            (channel, key, owner)
            for channel in ("audio", "video")
            for key, owner in lab.runtime.media.owners_for(channel).items()
        )
        assert len(captured_socket_owners) == 4
        records = []

        def committed(record):
            if (record.call_id, record.generation) == (call_id, successor.generation):
                records.append(record)

        unsubscribe = registry.subscribe_committed(committed)
        baseline = successor.committed_state
        if held_lock:
            previous.video_intent_lock.release()
            held_lock = False
        release.set()
        assert await asyncio.wait_for(task, 2) is False
        assert len(worker_calls) == (0 if completion == "queued" else 1)
        assert not previous.video_intent_lock.locked()
        assert await previous.terminate(intent) is retired
        await previous_component.stop()
        assert registry.request_termination(
            call_id, intent, generation=generation
        ) is None
        assert records == []
        assert successor.committed_state is baseline
        assert registry.get_session(call_id) is successor and successor.live
        assert successor.state == "in_call"
        assert all(
            actual is captured
            for actual, captured in zip(
                _exact_owners(successor, pair.phones, pair.documents),
                owners,
                strict=True,
            )
        )
        assert successor_relation.current and successor_relation.component.connected
        assert all(item["camera_send_authorized"] for item in descriptors)
        for channel, key, owner in captured_socket_owners:
            assert lab.runtime.media.owners_for(channel).get(key) is owner
        assert not previous_video_leases[0].send(picture(9000, b"retired-frame"))

        left = documents[pair.phones[0].endpoint_id].socket
        right = documents[pair.phones[1].endpoint_id].socket
        await exchange_pcm(left, right, 4100)
        await exchange_pcm(right, left, -3200)
        (left_media, left_video), (right_media, right_video) = successor_video
        left_frame = picture(18000, b"successor-left")
        right_frame = picture(27000, b"successor-right")
        input_message(left_video, WSMsgType.BINARY, left_frame)
        input_message(right_video, WSMsgType.BINARY, right_frame)
        assert await asyncio.wait_for(right_video.frames.get(), 1) == left_frame
        assert await asyncio.wait_for(left_video.frames.get(), 1) == right_frame
        assert left_media.port.rx_frames == right_media.port.rx_frames == 1
        assert not left.closed and not right.closed
        assert not left_video.closed and not right_video.closed
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports

        terminal = registry.request_termination(
            call_id, intent, generation=successor.generation
        )
        assert terminal is not None
        result = await asyncio.wait_for(asyncio.shield(terminal), 3)
        assert not result.errors
        await until(lambda: left.closed and right.closed)
        assert left_media.port.closed and right_media.port.closed
        assert all(document.media.frame_audio.closed for document in documents.values())
        assert_call_resources_released(lab)
        successor = None
    finally:
        if held_lock:
            previous.video_intent_lock.release()
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if unsubscribe is not None:
            unsubscribe()
        if successor is not None and successor.live:
            barrier = registry.request_termination(
                successor.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP),
                generation=successor.generation,
            )
            if barrier is not None:
                await asyncio.shield(barrier)
