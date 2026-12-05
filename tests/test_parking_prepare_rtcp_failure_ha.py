"""Browser pickup reuses the established control receiver on its permanent leg."""

import asyncio

import pytest

from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.drivers.sip.audio_rtcp import AudioRtcpSession
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from .test_automation_originate_ha import lab as lab
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, verify_browser_media, wait_until,
)
from .test_retained_browser_video_handoff_ha import attach_recipient_audio, attach_recipient_video
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


def binding(stream):
    return (stream, stream.lease, stream.local_port, stream.rtp_socket.fileno(),
        stream.rtcp_socket.fileno(), stream.rtp_transport, stream.rtcp_transport)


@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_browser_pickup_never_restarts_or_rebinds_the_live_rtcp_owner(source_call, monkeypatch, failure):
    state = source_call
    runtime = state.lab
    await verify_browser_media(state)
    source_leg = runtime.calls.get_leg_media(state.call_id, state.client.dialog.call_id)
    audio, video = source_leg.audio, source_leg.video
    audio_binding, video_binding = binding(audio.stream), binding(video)
    sender, control = audio.sender, audio.rtcp
    control_transport = control.transport
    wire_before = len(state.peer.events)
    parked = await runtime.hass.services.async_call("voip_stack", "park", {
        "device_id": state.endpoint.device_id,
    }, blocking=True, return_response=True, context=state.context)
    await wait_until(lambda: state.boundary.closed and state.video_boundary.closed)
    application = runtime.calls.resource_for(state.call_id, "parking")
    assert application.media.rtcp is control and not control.closed
    assert binding(audio.stream) == audio_binding and binding(video) == video_binding
    attempts = []

    async def forbidden_restart(_owner, **_kwargs):
        attempts.append(_owner)
        if failure == "cancel":
            raise asyncio.CancelledError
        raise OSError("A live leg must not restart its existing RTCP receiver")

    pickup = None
    try:
        with monkeypatch.context() as fault:
            fault.setattr(AudioRtcpSession, "start", forbidden_restart)
            pickup = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
                "device_id": state.endpoint.device_id, "slot": parked["slot"],
                "media_client_id": state.document_id, "send_video": True,
                "accept_video": True,
            }, blocking=True, context=state.context))
            await wait_until(lambda: pickup.done() or runtime.calls.resource_for(state.call_id,
                f"softphone_media_endpoint:{state.endpoint.endpoint_id}") is not None)
            if pickup.done():
                await pickup
            state.audio, state.boundary = await attach_recipient_audio(
                state, state.endpoint, client_id=state.document_id, command=pickup)
            await pickup
        assert attempts == []
        assert not get_parking_lot(runtime.hass).calls
        assert runtime.calls.get_leg_media(state.call_id, state.client.dialog.call_id) is source_leg
        assert binding(audio.stream) == audio_binding and binding(video) == video_binding
        assert audio.sender is sender and audio.rtcp is control
        assert control.transport is control_transport and not control.closed
        assert state.peer.events[wire_before:] == []
        selected = video_ws_view._active_video_session(runtime.hass, state.endpoint.endpoint_id,
            document_id=state.document_id, call_id=state.call_id)
        assert selected is not None
        await attach_recipient_video(state, state.endpoint, selected)
        await verify_browser_media(state)
        await runtime.hass.services.async_call("voip_stack", "hangup", {
            "device_id": state.endpoint.device_id,
        }, blocking=True, context=state.context)
        await wait_until(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        assert control.closed
    finally:
        if pickup is not None and not pickup.done():
            pickup.cancel()
            await asyncio.gather(pickup, return_exceptions=True)
