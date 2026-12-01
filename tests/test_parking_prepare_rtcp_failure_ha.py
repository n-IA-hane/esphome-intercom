"""RTCP startup failure compensates already accepted video pickup offers."""

import asyncio

import pytest

from custom_components.voip_stack import audio_ws_view, video_ws_view
from custom_components.voip_stack.audio_rtcp import AudioRtcpSession
from custom_components.voip_stack.parking import get_parking_lot
from .test_automation_originate_ha import lab as lab
from .test_owned_video_hold_sequence_ha import (
    BrowserBoundary,
    source_call as source_call,
    verify_browser_media,
    wait_until,
)
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_rtcp_start_failure_restores_accepted_pickup_before_releasing_video(
    source_call, monkeypatch, failure,
):
    state = source_call
    runtime = state.lab
    await verify_browser_media(state)
    parked = await runtime.hass.services.async_call("voip_stack", "park", {
        "device_id": state.endpoint.device_id,
    }, blocking=True, return_response=True)
    await wait_until(lambda: state.boundary.closed and state.video_boundary.closed)
    application = runtime.calls.resource_for(state.call_id, "parking")
    media = application.media
    session = runtime.calls.get_session(state.call_id)
    assert media.invite.audio_rtcp_min_interval > 0 and media.invite.audio_rtcp_allowed
    held_port = state.peer.video_port
    old_ports = set(runtime.runtime.rtp_port_pool["used"])

    # Exercise the branch that must open a fresh RTCP receiver. Close and
    # detach only that existing receiver; keep the genuine negotiated RTCP
    # policy, SIP dialogs, parking audio/video and their leases intact.
    closed = set()
    for resource in tuple(session.resources):
        if resource.name.startswith("audio_rtcp:"):
            await resource.value.close()
            closed.add(id(resource.value))
            session.release_resource(resource.name, value=resource.value)
    if media.rtcp is not None:
        if id(media.rtcp) not in closed:
            await media.rtcp.close()
        media.rtcp = None

    start = len(state.peer.events)
    entered = []

    async def failed_start(_owner, **_kwargs):
        offers = state.peer.events[start:]
        assert [(item["direction"], item["status"]) for item in offers] == [
            ("inactive", 200), ("sendonly", 200)]
        assert offers[0]["video_port"] == offers[1]["video_port"] != held_port
        entered.append(True)
        if failure == "cancel":
            raise asyncio.CancelledError
        raise OSError("injected RTCP receiver startup failure")

    async def pickup():
        await runtime.hass.services.async_call("voip_stack", "pickup", {
            "device_id": state.endpoint.device_id, "slot": parked["slot"],
            "media_client_id": "sequence-browser-owner", "send_video": True,
            "accept_video": True,
        }, blocking=True)

    with monkeypatch.context() as fault:
        fault.setattr(AudioRtcpSession, "start", failed_start)
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else OSError):
            await pickup()

    assert entered == [True]
    assert state.peer.video_port == held_port and state.peer.direction == "inactive"
    assert state.client._prepared_reinvite is None
    assert runtime.calls.get_session(state.call_id) is session and session.owner == "parking"
    assert application.media is media and not media.closed.is_set()
    assert get_parking_lot(runtime.hass).calls[parked["slot"]].claim is None
    assert set(runtime.runtime.rtp_port_pool["used"]) == old_ports
    assert not any(request.method == "BYE" for request in state.peer.phone.requests)

    # A second public pickup must work and carry audio and JPEG to the browser.
    await pickup()
    assert not get_parking_lot(runtime.hass).calls
    audio = audio_ws_view._active_softphone_media_session(runtime.hass, state.endpoint.endpoint_id)
    state.client.audio_rtp_socket = None
    state.boundary, state.video_boundary = BrowserBoundary(), BrowserBoundary()
    state.tasks.append(asyncio.create_task(audio_ws_view._run_audio_session(
        runtime.hass, state.boundary, audio, endpoint_id=state.endpoint.endpoint_id)))
    await asyncio.wait_for(state.boundary.ready.wait(), 2)
    video = video_ws_view._active_video_session(runtime.hass, state.endpoint.endpoint_id)
    assert video is not None and video.local_direction == "sendonly"
    video_ws_view._detach_video_socket(runtime.hass, video)

    async def run_video():
        from custom_components.voip_stack.media_ws_session import async_media_websocket_session
        from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
        owner = MediaWebSocketOwner(websocket=state.video_boundary, client_id="sequence-browser-owner")
        async with async_media_websocket_session(runtime.runtime.media, runtime.calls, state.call_id,
                state.endpoint.endpoint_id, owner, channel="video", timeout=2, shutdown_event=None,
                pin_client_identity=True, local_bridge=None, publish_state=lambda: None):
            await video_ws_view._run_video_session(runtime.hass, state.video_boundary, video,
                endpoint_id=state.endpoint.endpoint_id)

    state.tasks.append(asyncio.create_task(run_video()))
    await asyncio.wait_for(state.video_boundary.ready.wait(), 2)
    await verify_browser_media(state)
    await runtime.hass.services.async_call("voip_stack", "hangup", {
        "device_id": state.endpoint.device_id,
    }, blocking=True)
    await wait_until(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool["used"]
