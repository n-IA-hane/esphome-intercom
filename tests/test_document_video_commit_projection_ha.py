"""Video replacement commits once while permanent document audio stays live.

Call, Dial, READY, grants, frame ports and journal are production objects. Only
document sockets and encoded access-unit payloads are controlled test inputs;
this is a server transport/ownership proof, not a Chromium decoder test.
"""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


import asyncio

import pytest
from aiohttp import WSMsgType

from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
from custom_components.voip_stack.drivers.ws.document_video import DocumentVideoRelation
from custom_components.voip_stack.pbx.call.journal import CallCommitRecord

from .native_document_test_inputs import exchange_pcm
from .test_automation_originate_ha import lab as lab
from .test_native_frame_websocket_ha import (
    input_message,
    native_pair as native_pair,
    picture,
    video_pair,
)

pytestmark = pytest.mark.ha


def _permanent_owners(relation: DocumentVideoRelation) -> tuple[object, ...]:
    """Capture exact participants, controls, audio resources and media grants."""
    session = relation.session
    legs = (relation.left_leg, relation.right_leg)
    return (
        session,
        session.control,
        relation.receipt,
        relation.audio_connection,
        *legs,
        *(leg.driver for leg in legs),
        *(leg.media for leg in legs),
        *(document_audio_port(leg) for leg in legs),
        *relation.receipt.attachments,
        *(session.controllers.document_grant_for(leg.leg_id) for leg in legs),
    )


def _assert_exact_owners(actual: tuple[object, ...], expected: tuple[object, ...]) -> None:
    assert len(actual) == len(expected)
    assert all(current is captured for current, captured in zip(actual, expected, strict=True))


async def test_document_video_replacement_commits_once_and_old_stop_preserves_successor(
    native_pair, monkeypatch,
):
    pair = native_pair
    registry, session = pair.lab.calls, pair.session
    ((left_media, left_socket), (right_media, right_socket)) = await video_pair(pair)
    ports = (left_media.port, right_media.port)
    leases = tuple(port.document for port in ports)
    descriptors = tuple(
        browser_media_descriptor(registry, session.call_id, phone.endpoint_id,
            document_id=document)
        for phone, document in zip(pair.phones, pair.documents, strict=True)
    )
    previous = descriptors[0]["native_video"]
    assert isinstance(previous, DocumentVideoRelation)
    assert descriptors[1]["native_video"] is previous
    assert previous.current and previous.component.connected
    assert previous.receipt.current
    assert all(lease.current for lease in leases)
    permanent = _permanent_owners(previous)
    call_identity = session.call_id, session.generation
    formats = tuple((port.direction, port.input_format, port.output_format) for port in ports)
    assert tuple(direction for direction, _tx, _rx in formats) == ("sendrecv", "sendrecv")
    old_attachments = tuple(port.attachment for port in ports)
    old_component = previous.component

    # Delay only the captured predecessor's retirement, without replacing its
    # implementation. The real commit must be visible while this gate is shut.
    stop_entered, release_stop = asyncio.Event(), asyncio.Event()
    retirement: list[asyncio.Task] = []
    original_stop = old_component.stop

    async def delayed_stop() -> None:
        if not retirement:
            retirement.append(asyncio.current_task())
        stop_entered.set()
        await release_stop.wait()
        await original_stop()

    monkeypatch.setattr(old_component, "stop", delayed_stop)
    records: list[CallCommitRecord] = []

    def committed(record: CallCommitRecord) -> None:
        if (record.call_id, record.generation) == call_identity:
            records.append(record)

    unsubscribe = registry.subscribe_committed(committed)
    try:
        replacement = DocumentVideoRelation.from_participants(
            session, previous.left_leg.driver, previous.right_leg.driver,
            previous.audio_connection, previous.receipt,
        )
        assert await replacement.enable()
        await asyncio.wait_for(stop_entered.wait(), 1)
        assert not retirement[0].done() and not release_stop.is_set()
        assert replacement is not previous and replacement.current
        assert replacement.component is not old_component and replacement.component.connected
        _assert_exact_owners(_permanent_owners(replacement), permanent)
        assert (session.call_id, session.generation) == call_identity
        assert registry.get_session(session.call_id, generation=session.generation) is session
        assert tuple((port.direction, port.input_format, port.output_format) for port in ports) == formats
        assert all(descriptor["native_video"] is replacement for descriptor in descriptors)
        new_attachments = tuple(port.attachment for port in ports)
        assert all(not attachment.current for attachment in old_attachments)
        assert all(attachment.current and attachment.owner is replacement.component
            for attachment in new_attachments)

        assert len(records) == 1, "Replacing the video owner must deliver one committed record"
        record, = records
        assert record.snapshot is session.committed_state
        assert record.activities == ()
        projected = dict(record.snapshot.projection_facts)
        for phone in pair.phones:
            facts = dict(projected[phone.endpoint_id])
            assert facts["video_active"] and facts["video_negotiated"]
            assert facts["video_direction"] == "sendrecv"
            state = _ha_softphone_state(pair.lab.hass, phone.endpoint_id)
            assert state["sequence"] == record.snapshot.sequence
            assert state["video_active"] and state["video_direction"] == "sendrecv"

        session.state_changed()
        assert records == [record], "An equivalent notification must not duplicate the commit"
        release_stop.set()
        await asyncio.wait_for(asyncio.shield(retirement[0]), 1)
        await old_component.stop()
        assert not old_component.connected
        assert replacement.component.connected and replacement.receipt.current
        _assert_exact_owners(_permanent_owners(replacement), permanent)
        _assert_exact_owners(tuple(port.document for port in ports), leases)
        _assert_exact_owners(tuple(port.attachment for port in ports), new_attachments)
        assert all(lease.current for lease in leases)
        assert all(not port.closed and not port.quiesced for port in ports)
        assert tuple((port.direction, port.input_format, port.output_format) for port in ports) == formats
        session.state_changed()
        assert records == [record], "Retiring the predecessor must not publish an inactive successor"
        for phone in pair.phones:
            state = _ha_softphone_state(pair.lab.hass, phone.endpoint_id)
            assert state["video_active"] and state["video_direction"] == "sendrecv"
            assert state["sequence"] == record.snapshot.sequence

        left_frame = picture(27000, b"fresh-left-after-retirement")
        right_frame = picture(36000, b"fresh-right-after-retirement")
        input_message(left_socket, WSMsgType.BINARY, left_frame)
        input_message(right_socket, WSMsgType.BINARY, right_frame)
        assert await asyncio.wait_for(right_socket.frames.get(), 1) == left_frame
        assert await asyncio.wait_for(left_socket.frames.get(), 1) == right_frame
        assert all(port.rx_frames == port.tx_frames == 1 for port in ports)
        assert not left_socket.closed and not right_socket.closed
        await exchange_pcm(pair.boundaries[0], pair.boundaries[1], 4100)
        await exchange_pcm(pair.boundaries[1], pair.boundaries[0], -3200)
        _assert_exact_owners(_permanent_owners(replacement), permanent)
        assert replacement.component.connected and replacement.receipt.current
        assert not pair.lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        release_stop.set()
        if retirement:
            await asyncio.wait_for(asyncio.shield(retirement[0]), 1)
        unsubscribe()
