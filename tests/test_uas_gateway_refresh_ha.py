"""A UAS local refresh applies its answer to the admitted permanent ports."""

import asyncio

import pytest

from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.drivers.sip import media_leg_updates
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
from custom_components.voip_stack.drivers.sip.sip_local_media import apply_endpoint_local_offer, local_offer_is_admitted
from .retained_video_peer import retained_source_call, remote_video_offer
from .native_video_test_inputs import native_relation, document_media, current_video
from .test_retained_browser_video_handoff_ha import (
    attach_recipient_audio, attach_recipient_video, offer_transfer,
    verify_browser_picture, verify_remote_picture, verify_pcm_only,
    wait_until, lab as lab, custom_integrations as custom_integrations,
)


source_call = retained_source_call
pytestmark = pytest.mark.ha


@pytest.mark.parametrize("source_call", [("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("operation", ["refresh", "activation"])
async def test_uas_refresh_uses_admitted_owner_without_unlocking_it(source_call, monkeypatch, operation):
    state = source_call
    registry = state.lab.calls
    recipient, transfer = await offer_transfer(state)
    answer = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": True, "accept_video": True,
    }, blocking=True, context=state.context))
    state.tasks.append(answer)
    state.audio, state.boundary = await attach_recipient_audio(state, recipient, command=answer)
    await answer
    assert (await asyncio.wait_for(transfer, 5))["success"]
    relation = native_relation(state)
    await wait_until(lambda: relation.component is not None and relation.component.connected)
    video = current_video(state)
    assert video is not None
    await attach_recipient_video(state, recipient, video)
    await verify_browser_picture(state)
    await verify_remote_picture(state)
    session = registry.get_session(state.call_id)
    descriptor = document_media(state)
    assert relation.current
    media_owner = state.source_leg.media
    leg = media_owner.audio
    identity = (leg, leg.sender, leg.stream.rtp_transport, leg.stream.rtcp_transport,
        leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease,
        media_owner.video, media_owner.video.rtp_transport, media_owner.video.rtcp_transport,
        media_owner.video.rtp_socket.fileno(), media_owner.video.rtcp_socket.fileno(), media_owner.video.lease)
    manager = sip_endpoint_manager(state.lab.hass)
    endpoint = next(item for item in manager._dialog_endpoints() if state.call_id in item.active_dialogs)
    dialog = endpoint.active_dialogs[state.call_id]
    previous = dialog.invite
    native_accepted_prepare = media_leg_updates.prepare_accepted_leg_update
    native_incoming = leg.attachment.signaling.prepare_incoming
    remote_admissions, admitted = [], []

    async def observe_accepted(registry, call_id, previous, updated, **kwargs):
        if call_id == state.call_id:
            admitted.append(local_offer_is_admitted(session))
            assert session.video_intent_lock.locked()
        return await native_accepted_prepare(registry, call_id, previous, updated, **kwargs)

    async def observe_remote(*args, **kwargs):
        remote_admissions.append(local_offer_is_admitted(session))
        return await native_incoming(*args, **kwargs)

    monkeypatch.setattr(media_leg_updates, "prepare_accepted_leg_update", observe_accepted)
    monkeypatch.setattr(leg.attachment.signaling, "prepare_incoming", observe_remote)
    # A busy intention never grants another wire offer the capability held
    # by the local operation. Its rejection leaves both consumers current.
    await session.video_intent_lock.acquire()
    try:
        refused = await remote_video_offer(state, monkeypatch, enabled=True, sequence=71)
        assert refused.status_code == 491
        assert not admitted
    except BaseException:
        session.video_intent_lock.release()
        raise
    before_remote = len(remote_admissions)
    before_offers = len(state.peer.events)
    if operation == "refresh":
        action = endpoint._send_session_refresh(state.call_id, dialog, "INVITE")
    else:
        from custom_components.voip_stack.core import sdp
        local = manager.local_sdp_for_call(state.call_id)
        video_offer = sdp.parse_video_sdp(local)
        async def prepare():
            return await endpoint.async_prepare_video_reinvite(state.call_id,
                local_video_rtp_port=int(video_offer["media_port"]),
                video_formats=tuple(sdp.offered_video_formats(local)),
                video_direction=str(video_offer["direction"]))

        action = apply_endpoint_local_offer(endpoint, prepare, call_id=state.call_id)
    refresh = asyncio.create_task(action)
    state.tasks.append(refresh)
    try:
        # The old conversation continues while another media intent owns the
        # lock. No local offer is sent before admission is obtained.
        await verify_pcm_only(state)
        await verify_remote_picture(state)
        assert not refresh.done() and state.peer.events[before_offers:] == []
        assert not admitted
    finally:
        session.video_intent_lock.release()
    response = await asyncio.wait_for(refresh, 5)
    assert (response is not None and response.status_code == 200) if operation == "refresh" else response is True
    assert admitted == [True]
    # A local offer has already obtained its complete answer. Applying that
    # answer must use the admitted owner, without treating it as a new remote
    # offer whose video consent could rewrite the accepted contract.
    assert len(remote_admissions) == before_remote
    assert len(state.peer.events) == before_offers + 1
    assert dialog.invite is not previous and dialog.prepared_video_reinvite is None
    assert not dialog.local_offer_in_progress
    assert not session.video_intent_lock.locked() and not local_offer_is_admitted(session)
    assert relation.current and descriptor is document_media(state)
    assert (leg, leg.sender, leg.stream.rtp_transport, leg.stream.rtcp_transport,
        leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease,
        media_owner.video, media_owner.video.rtp_transport, media_owner.video.rtcp_transport,
        media_owner.video.rtp_socket.fileno(), media_owner.video.rtcp_socket.fileno(), media_owner.video.lease) == identity
    assert not identity[6].released and not identity[-1].released
    assert leg.contract.send_format == dialog.invite.send_format
    assert leg.contract.recv_format == dialog.invite.recv_format
    await verify_browser_picture(state)
    await verify_remote_picture(state)
