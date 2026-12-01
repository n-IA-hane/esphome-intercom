"""A UAS local refresh reenters only its exact admitted browser gateway."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack import video_ws_view
from custom_components.voip_stack.browser_gateway_video import BrowserGatewayVideo
from custom_components.voip_stack.runtime_data import sip_endpoint_manager
from custom_components.voip_stack.sip_client import SipMediaUpdatePending
from custom_components.voip_stack.sip_local_media import local_offer_is_admitted
from .retained_video_peer import retained_source_call
from .test_retained_browser_video_handoff_ha import (
    attach_recipient_audio, attach_recipient_video, offer_transfer,
    verify_browser_picture, verify_remote_picture, verify_pcm_only,
    wait_until, lab as lab, custom_integrations as custom_integrations,
)


source_call = retained_source_call
pytestmark = pytest.mark.ha


@pytest.mark.parametrize("source_call", [("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("operation", ["refresh", "activation"])
async def test_uas_gateway_refresh_uses_admitted_owner_without_unlocking_it(source_call, monkeypatch, operation):
    state = source_call
    registry = state.lab.calls
    recipient, transfer = await offer_transfer(state)
    await state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": True, "accept_video": True,
    }, blocking=True)
    await wait_until(lambda: registry.resource_for(state.call_id,
        f"softphone_media_endpoint:{recipient.endpoint_id}") is not None or transfer.done())
    if transfer.done():
        assert (await transfer)["success"]
    _audio, state.boundary = await attach_recipient_audio(state, recipient)
    assert (await asyncio.wait_for(transfer, 5))["success"]
    video = video_ws_view._active_video_session(state.lab.hass, recipient.endpoint_id)
    assert video is not None
    await attach_recipient_video(state, recipient, video)
    await verify_browser_picture(state)
    await verify_remote_picture(state)
    session = registry.get_session(state.call_id)
    descriptor = registry.resource_for(state.call_id, "softphone_media")
    gateway = descriptor["gateway_video"]
    assert gateway.owns()
    media_owner = registry.get_leg_media(state.call_id, state.call_id)
    leg = media_owner.audio
    identity = (leg, leg.sender, leg.stream.rtp_transport, leg.stream.rtcp_transport,
        leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease,
        media_owner.video, media_owner.video.rtp_transport, media_owner.video.rtcp_transport,
        media_owner.video.rtp_socket.fileno(), media_owner.video.rtcp_socket.fileno(), media_owner.video.lease)
    manager = sip_endpoint_manager(state.lab.hass)
    endpoint = next(item for item in manager._dialog_endpoints() if state.call_id in item.active_dialogs)
    dialog = endpoint.active_dialogs[state.call_id]
    previous = dialog.invite
    native_remote_prepare = BrowserGatewayVideo.prepare_remote_update
    native_source_prepare = BrowserGatewayVideo.prepare_source_update
    remote_admissions = []
    admitted = []

    async def observe_remote(current, operation):
        if current is gateway:
            remote_admissions.append(local_offer_is_admitted(session))
        return await native_remote_prepare(current, operation)

    async def observe_source(current, previous, updated, **kwargs):
        if current is gateway:
            admitted.append(local_offer_is_admitted(session))
            assert session.video_intent_lock.locked()
        return await native_source_prepare(current, previous, updated, **kwargs)

    monkeypatch.setattr(BrowserGatewayVideo, "prepare_remote_update", observe_remote)
    monkeypatch.setattr(BrowserGatewayVideo, "prepare_source_update", observe_source)
    # A caller merely seeing a busy lock has no permission to bypass it.
    await session.video_intent_lock.acquire()
    refused = AsyncMock()
    with pytest.raises(SipMediaUpdatePending):
        await gateway.prepare_remote_update(refused)
    refused.assert_not_awaited()
    assert remote_admissions == [False]
    assert not admitted
    before_offers = len(state.peer.events)
    if operation == "refresh":
        action = endpoint._send_session_refresh(state.call_id, dialog, "INVITE")
    else:
        from custom_components.voip_stack.core import sdp
        local = manager.local_sdp_for_call(state.call_id)
        video_offer = sdp.parse_video_sdp(local)
        action = manager.async_activate_video_reinvite(state.call_id,
            local_video_rtp_port=int(video_offer["media_port"]),
            video_formats=tuple(sdp.offered_video_formats(local)),
            video_direction=str(video_offer["direction"]))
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
    assert remote_admissions == [False]
    assert len(state.peer.events) == before_offers + 1
    assert dialog.invite is not previous and dialog.prepared_video_reinvite is None
    assert not dialog.local_offer_in_progress
    assert not session.video_intent_lock.locked() and not local_offer_is_admitted(session)
    assert gateway.owns() and descriptor is registry.resource_for(state.call_id, "softphone_media")
    assert (leg, leg.sender, leg.stream.rtp_transport, leg.stream.rtcp_transport,
        leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease,
        media_owner.video, media_owner.video.rtp_transport, media_owner.video.rtcp_transport,
        media_owner.video.rtp_socket.fileno(), media_owner.video.rtcp_socket.fileno(), media_owner.video.lease) == identity
    assert not identity[6].released and not identity[-1].released
    assert leg.contract.send_format == dialog.invite.send_format
    assert leg.contract.recv_format == dialog.invite.recv_format
    await verify_browser_picture(state)
    await verify_remote_picture(state)
