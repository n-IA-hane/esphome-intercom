"""A reconnect cannot retire the video worker acknowledging a pending offer."""

import asyncio
from io import BytesIO
from types import SimpleNamespace

from PIL import Image
import pytest
from aiohttp import web

from custom_components import voip_stack
from custom_components.voip_stack import authorization, video_ws_view
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.store import config_entry
from homeassistant.config_entries import ConfigSubentry
from custom_components.voip_stack.core import rtp, video_rtp
from custom_components.voip_stack.media_ws_session import (
    MediaWebSocketRequestContext, async_claimed_media_websocket,
)
from custom_components.voip_stack.video_receive_generation import VideoGenerationUpdates
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
    BrowserBoundary, wait_until,
)
from .test_bridge_video_framerate_wire_ha import _jpeg_frame

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("source_call", [True], indirect=True)
@pytest.mark.parametrize("cancel_waiter", [False, True], ids=["ready-worker", "cancelled-reconnect"])
async def test_http_video_reconnect_waits_for_pending_generation_ack(source_call, monkeypatch, cancel_waiter):
    state = source_call
    runtime, registry = state.lab.runtime, state.lab.calls
    call = registry.get_session(state.call_id)
    endpoint_id = state.endpoint.endpoint_id
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title=state.endpoint.name, unique_id="phone:" + endpoint_id,
        data={"kind": "browser", "name": state.endpoint.name, "username": endpoint_id,
              "video_enabled": True}))
    state.lab.hass.services.async_register("voip_stack", "set_send_video",
        voip_stack._handle_set_send_video_service)
    key = f"{endpoint_id}|{state.call_id}"
    previous_owner = runtime.media.owners_for("video")[key]
    previous_worker = runtime.media.sessions_for("video")[(state.call_id, endpoint_id)]
    stream = previous_worker.media_stream
    identities = (stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease,
        stream.rtp_transport, stream.rtcp_transport)
    staged, settle, attempted, claimed, hello_started, hello_finish = (asyncio.Event() for _ in range(6))
    native_prepare = VideoGenerationUpdates.prepare
    plans = []

    async def hold_prepared_worker(updates, *args, **kwargs):
        plan = await native_prepare(updates, *args, **kwargs)
        if updates is previous_worker.generation_updates:
            plans.append(plan)
            staged.set()
            try:
                await settle.wait()
            except BaseException:
                await plan.rollback()
                raise
        return plan
    monkeypatch.setattr(VideoGenerationUpdates, "prepare", hold_prepared_worker)

    class ReconnectedBrowser(BrowserBoundary):
        async def prepare(self, _request):
            return None

        async def send_json(self, message):
            if not self.ready.is_set():
                hello_started.set()
                await hello_finish.wait()
            await super().send_json(message)

    browser = ReconnectedBrowser()
    monkeypatch.setattr(web, "WebSocketResponse", lambda **_kwargs: browser)
    # Authentication is the already-authorized HTTP boundary. The owner,
    # generation admission, SIP offer, UDP worker and decoder remain real.
    monkeypatch.setattr(authorization, "require_http_control", lambda _request: "")
    monkeypatch.setattr(authorization, "require_user_endpoint_permission", lambda *_args: None)
    request = SimpleNamespace(transport=None, get=lambda _key: None)
    context = MediaWebSocketRequestContext(state.lab.hass, "", "sequence-browser-owner",
        endpoint_id, state.call_id, None)
    replacement = None

    async def reconnect():
        nonlocal replacement
        attempted.set()
        async with async_claimed_media_websocket(request, context, registry, channel="video",
                max_msg_size=262144, timeout=2, local_call=None, publish_state=lambda: None) as owned:
            claimed.set()
            assert previous_owner.released.is_set()
            assert await owned.prepare(request)
            replacement = video_ws_view._active_video_session(state.lab.hass, endpoint_id)
            video_ws_view._bind_video_stream(state.lab.hass, replacement)
            await video_ws_view._run_video_session(state.lab.hass, browser, replacement,
                endpoint_id=endpoint_id, on_ready=owned.media_session.media_ready)

    async def picture(boundary, sequence):
        jpeg = await _jpeg_frame((160, 120))
        for packet in video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=sequence,
                timestamp=sequence * 9000, ssrc=0x7890):
            await state.lab.hass.loop.sock_sendto(state.peer.video_socket, rtp.build_packet(packet),
                ("127.0.0.1", stream.local_port))
        frame = await asyncio.wait_for(boundary.audio.get(), 2)
        assert Image.open(BytesIO(frame[6:])).convert("RGB").tobytes() == Image.open(BytesIO(jpeg)).convert("RGB").tobytes()

    intent = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "set_send_video",
        {"device_id": state.endpoint.device_id, "send_video": False}, blocking=True))
    reconnecting = None
    try:
        await asyncio.wait_for(staged.wait(), 2)
        assert call.video_intent_lock.locked() and plans
        reconnecting = asyncio.create_task(reconnect())
        await attempted.wait()
        await picture(state.video_boundary, 100)
        assert not claimed.is_set() and not previous_owner.handoff_requested.is_set()
        assert not previous_owner.released.is_set() and not state.video_boundary.closed
        assert runtime.media.sessions_for("video")[(state.call_id, endpoint_id)] is previous_worker
        if cancel_waiter:
            reconnecting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reconnecting
            assert not previous_owner.handoff_requested.is_set()
        settle.set()
        await asyncio.wait_for(intent, 3)
        assert not previous_worker.can_send and previous_worker.can_receive
        if cancel_waiter:
            assert not call.video_intent_lock.locked()
            assert runtime.media.owners_for("video")[key] is previous_owner
            await picture(state.video_boundary, 300)
        else:
            await asyncio.wait_for(hello_started.wait(), 2)
            assert claimed.is_set() and call.video_intent_lock.locked()
            assert runtime.media.owners_for("video")[key] is not previous_owner
            assert not browser.ready.is_set()
            hello_finish.set()
            await asyncio.wait_for(browser.ready.wait(), 2)
            await wait_until(lambda: not call.video_intent_lock.locked())
            assert replacement is runtime.media.sessions_for("video")[(state.call_id, endpoint_id)]
            assert not replacement.can_send and replacement.can_receive
            await picture(browser, 300)
        assert (stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease,
            stream.rtp_transport, stream.rtcp_transport) == identities
        assert not stream.lease.released
    finally:
        settle.set()
        hello_finish.set()
        browser.force_close()
        if reconnecting is not None:
            reconnecting.cancel()
        intent.cancel()
        await asyncio.gather(intent, *((reconnecting,) if reconnecting is not None else ()), return_exceptions=True)
        assert not call.video_intent_lock.locked()
