"""Camera outcomes keep exact authority and a complete accepted SIP contract."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_video_port


import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.ha.media import document_sip_video
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import record_browser_media_observation
from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.drivers.ws.frame_sip_video import FrameSipVideoConnection
from custom_components.voip_stack.ha.media.media_camera_authorization import request_camera_send
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.ha.services.browser_video_intent import async_apply_send_video_intent
from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg

from .browser_pcm_probe import verify_pcm_only
from .native_video_test_inputs import document_media, document_participant, native_relation, replace_document_media
from .test_parked_camera_resume_ha import (
    audio_identity, configured_picker, remote_video_contract,
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("replacement", ["current", "authority", "descriptor", "control"])
async def test_camera_result_cannot_overwrite_a_newer_exact_authority(
    source_call, monkeypatch, replacement,
):
    """A real rejected video answer is published only by its current operation."""
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    session = state.lab.calls.get_session(state.call_id)
    participant = document_participant(state)
    descriptor = document_media(state)
    identities = audio_identity(state)
    await verify_pcm_only(state)

    respond = state.peer.phone.respond

    def refuse_video(request, remote, status, body=b""):
        if status == 200:
            body = body.replace(
                f"m=video {state.peer.video_socket.getsockname()[1]}".encode(),
                b"m=video 0",
            )
        return respond(request, remote, status, body)

    monkeypatch.setattr(state.peer.phone, "respond", refuse_video)
    entered, release = asyncio.Event(), asyncio.Event()
    apply_camera = document_sip_video.DocumentSipVideoRelation.apply_camera

    async def finish_before_delivery(relation, *args):
        result = await apply_camera(relation, *args)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(document_sip_video.DocumentSipVideoRelation, "apply_camera", finish_before_delivery)
    operation = asyncio.create_task(async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, True))
    records = []
    unsubscribe = state.lab.calls.subscribe_committed(records.append)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert state.client.dialog.video_format is None
        assert state.client._prepared_reinvite is None
        assert audio_identity(state) == identities
        if replacement == "authority":
            request_camera_send(state.lab.hass, session, picker.endpoint_id, False)
        elif replacement == "descriptor":
            replace_document_media(state, descriptor, dict(descriptor))
        elif replacement == "control":
            with SessionHandoff(state.lab.calls, session):
                session.install_conversation_control("successor")

        successor_observation = None
        if replacement != "current":
            assert record_browser_media_observation(state.lab.calls, session, picker.endpoint_id,
                method="LOCAL_VIDEO_INTENT", video_requested=False,
                failure_detail="document_video_unavailable", accepted=False)
            successor_observation = participant.media_observation
        before_delivery = len(records)
        release.set()
        assert await asyncio.wait_for(operation, 2) is False
        if replacement == "current":
            assert participant.media_observation.failure_detail == "video_rejected"
            assert state.lab.runtime.browser_phone_states[picker.endpoint_id]["video_failure_reason"] == "video_rejected"
            assert len(records) == before_delivery + 1
        else:
            assert participant.media_observation is successor_observation
            assert state.lab.runtime.browser_phone_states[picker.endpoint_id]["video_failure_reason"] == "document_video_unavailable"
            assert len(records) == before_delivery
        assert audio_identity(state) == identities
        assert not identities[-1].released
        assert not any(message.method == "BYE" for message in state.peer.phone.requests)
        await verify_pcm_only(state)
    finally:
        release.set()
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        unsubscribe()


@pytest.mark.parametrize("failure", ["prepare", "refresh"])
async def test_optional_camera_fault_keeps_newly_committed_audio_and_drains_exact_video(
    source_call, monkeypatch, failure,
):
    """A local optional-video fault never sends compensation for committed audio."""
    state = source_call
    picker = await configured_picker(state)
    await remote_video_contract(state, monkeypatch)
    relation = native_relation(state)
    original_component = relation.component
    previous = state.client.dialog
    previous_receipt = relation.remote_leg.accepted_media_receipt
    identity = audio_identity(state)
    stream = relation.remote_owner.video
    video_identity = (stream, stream.rtp_transport, stream.rtcp_transport,
        stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease)
    original_offers = len(state.peer.events)
    respond = state.peer.phone.respond

    def change_packet_time(request, remote, status, body=b""):
        return respond(request, remote, status, body.replace(b"a=ptime:10", b"a=ptime:20"))

    monkeypatch.setattr(state.peer.phone, "respond", change_packet_time)
    fault_components = []
    committed_audio = []
    prepare_update = document_sip_video.prepare_accepted_leg_update
    current_operation = asyncio.current_task()
    refresh = original_component.refresh_frame_contract

    def unavailable_refresh():
        if asyncio.current_task() is current_operation:
            fault_components.append(original_component)
            raise RuntimeError("injected optional camera refresh after accepted audio")
        return refresh()

    async def capture_committed_update(*args, **kwargs):
        update = await prepare_update(*args, **kwargs)

        async def commit():
            await update.commit()
            committed_audio.append(audio_identity(state))
            if failure == "refresh":
                monkeypatch.setattr(original_component, "refresh_frame_contract", unavailable_refresh)

        return replace(update, commit=commit)

    monkeypatch.setattr(document_sip_video, "prepare_accepted_leg_update", capture_committed_update)
    if failure == "prepare":
        await original_component.stop()
        prepare = FrameSipVideoConnection.prepare

        async def unavailable(component):
            await prepare(component)
            fault_components.append(component)
            raise RuntimeError("injected optional camera worker preparation failure")

        monkeypatch.setattr(FrameSipVideoConnection, "prepare", unavailable)

    assert await async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, True) is False
    accepted = state.client.dialog
    assert accepted is not previous and accepted.video_format is not None
    assert accepted.send_format.frame_ms == 20
    assert identity[0].contract.send_format == accepted.send_format
    assert identity[0].contract.recv_format == accepted.recv_format
    from custom_components.voip_stack.drivers.sip.hold import accepted_leg_media
    receipt = relation.remote_leg.accepted_media_receipt
    assert receipt is not previous_receipt and receipt.current
    assert receipt.accepted == accepted_leg_media(accepted)
    assert state.client._prepared_reinvite is None
    assert len(state.peer.events) == original_offers + 1, "No compensating re-INVITE follows the audio commit"
    assert len(committed_audio) == 1
    assert audio_identity(state) == committed_audio[0]
    # A newly accepted packet time legitimately changes the encoder. Every
    # permanent transport/receiver/sender stays exact, and the fault retains
    # the newly committed encoder rather than restoring its predecessor.
    assert committed_audio[0][:2] + committed_audio[0][3:] == identity[:2] + identity[3:]
    assert not identity[-1].released
    assert (stream, stream.rtp_transport, stream.rtcp_transport,
        stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease) == video_identity
    assert not stream.lease.released
    assert len(fault_components) == 1
    failed = fault_components[0]
    assert failed.closed.is_set() and not failed.connected
    assert failed._worker is None or failed._worker.done()
    if failure == "prepare":
        from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection
        assert stream.attachment is not None and stream.attachment.current
        assert isinstance(stream.attachment.owner, VideoHoldConnection)
        assert stream.attachment.owner.current
    else:
        assert stream.attachment is None
    assert document_video_port(relation.document_leg).attachment is None
    assert document_participant(state).media_observation.failure_detail == "document_video_unavailable"
    projected = state.lab.runtime.browser_phone_states[picker.endpoint_id]
    assert projected["state"] == "in_call"
    assert projected["video_active"] is False
    assert projected["video_failure_reason"] == "document_video_unavailable"
    assert not any(message.method == "BYE" for message in state.peer.phone.requests)
    await verify_pcm_only(state)

async def test_camera_worker_failure_on_an_already_accepted_direction_keeps_its_cause(
    source_call, monkeypatch,
):
    """Reattaching optional frames needs no SIP offer and cannot erase a fault."""
    state = source_call
    picker = await configured_picker(state)
    relation = native_relation(state)
    stream = relation.remote_owner.video
    peer = video_leg(stream).peer
    assert peer is not None and not peer.connection_held
    assert sdp.remote_can_receive(peer.send_format)
    identity = audio_identity(state)
    previous_dialog = state.client.dialog
    offers = len(state.peer.events)
    await relation.component.stop()
    failures = []
    prepare = FrameSipVideoConnection.prepare

    async def unavailable(component):
        await prepare(component)
        failures.append(component)
        raise RuntimeError("injected frame restart failure on accepted SIP direction")

    monkeypatch.setattr(FrameSipVideoConnection, "prepare", unavailable)
    assert await async_apply_send_video_intent(state.lab.hass, picker.endpoint_id, True) is False
    assert document_participant(state).media_observation.failure_detail == "document_video_unavailable"
    assert state.lab.runtime.browser_phone_states[picker.endpoint_id]["video_failure_reason"] == "document_video_unavailable"
    assert state.client.dialog is previous_dialog
    assert len(state.peer.events) == offers
    assert audio_identity(state) == identity
    assert not identity[-1].released
    assert len(failures) == 1
    assert failures[0].closed.is_set() and not failures[0].connected
    assert stream.attachment is None and not stream.closed
    assert document_video_port(relation.document_leg).attachment is None
    await verify_pcm_only(state)

