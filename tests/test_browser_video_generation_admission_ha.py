"""A reconnect cannot retire the video worker acknowledging a pending offer."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_video_port


import asyncio
from io import BytesIO
from types import SimpleNamespace

from PIL import Image
import pytest
from aiohttp import web

from custom_components.voip_stack.ha.services import service_handlers as voip_stack
from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_owner_key
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.ha.configuration.store import config_entry
from homeassistant.config_entries import ConfigSubentry
from custom_components.voip_stack.core import rtp, video_rtp
from custom_components.voip_stack.ha.web.media_ws_session import (
    MediaWebSocketRequestContext, async_claimed_media_websocket,
)
from custom_components.voip_stack.drivers.ws.video_receive_generation import VideoGenerationUpdates
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
    BrowserBoundary, wait_until,
)
from .test_bridge_video_framerate_wire_ha import _jpeg_frame

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("source_call", [True], indirect=True)
async def test_camera_services_control_only_the_owning_document(
    source_call, hass_admin_user, hass_read_only_user, monkeypatch,
):
    from homeassistant.auth.const import GROUP_ID_ADMIN
    from homeassistant.core import Context
    from homeassistant.exceptions import ServiceValidationError, Unauthorized
    from homeassistant.setup import async_setup_component
    from pytest_homeassistant.common import MockUser
    from custom_components.voip_stack.ha.composition.native_services import register_native_services
    from custom_components.voip_stack.ha.configuration import phone_config
    from custom_components.voip_stack.switch import PhoneEndpointDndSwitch
    from .test_native_phone_primitives_ha import platform_for
    from .test_retained_browser_video_handoff_ha import verify_remote_picture

    state = source_call
    hass, runtime = state.lab.hass, state.lab.runtime
    call = state.lab.calls.get_session(state.call_id)
    endpoint = runtime.endpoints.require(state.endpoint.endpoint_id)
    entry = config_entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    row = ConfigSubentry(subentry_type="phone", title=endpoint.name,
        unique_id="phone:" + endpoint.endpoint_id, data={"kind": "browser", "name": endpoint.name,
            "username": endpoint.endpoint_id, "video_enabled": True, "extension": "360", "send_video": True})
    hass.config_entries.async_add_subentry(entry, row)
    await register_native_services(hass)
    assert await async_setup_component(hass, "switch", {})
    platform = platform_for(SimpleNamespace(hass=hass, entry=entry), "switch")
    switch = PhoneEndpointDndSwitch(hass, endpoint, runtime.endpoints)
    await platform.async_add_entities([switch])
    port = state.video.port
    scope = {"device_id": endpoint.device_id}
    owner = {"call_id": call.call_id, "expected_generation": call.generation,
             "media_client_id": state.document_id}
    grant = call.controllers.document_grant_for(state.video.participant_id)
    assert grant.user_id == state.context.user_id == hass_admin_user.id
    assert port.document_can_send and port.document_can_receive
    writer = phone_config.update_phone_subentry
    writes = []

    def observe_write(hass, entry, identity, updates):
        writes.append((identity, dict(updates)))
        return writer(hass, entry, identity, updates)

    monkeypatch.setattr("custom_components.voip_stack.ha.presentation.browser_phone_runtime.update_phone_subentry",
        observe_write)

    async def setting(name, fields, context=state.context):
        await hass.services.async_call("voip_stack", name, {**scope, **fields}, blocking=True, context=context)

    async def toggle(enabled, context=state.context):
        await setting("set_send_video", {**owner, "send_video": enabled}, context)

    try:
        await toggle(False)
        assert row.data["send_video"] is True
        assert not port.document_can_send and port.document_can_receive
        await verify_remote_picture(state)
        await setting("set_account_settings", {"auto_answer": True})
        assert row.data["auto_answer"] and row.data["send_video"]
        assert not port.document_can_send and port.document_can_receive
        await setting("set_account_settings", {"send_video": True})
        assert port.document_can_send and port.document_can_receive
        assert row.data["send_video"] and row.data["auto_answer"] and row.data["extension"] == "360"
        await setting("set_send_video", {**owner, "send_video": False})
        assert not port.document_can_send and port.document_can_receive
        changed = call.legs[state.video.participant_id].media_observation
        with pytest.raises(ServiceValidationError, match="active browser client"):
            await setting("set_send_video", {"media_client_id": state.document_id, "send_video": True})
        assert row.data["send_video"] and not port.document_can_send
        assert call.legs[state.video.participant_id].media_observation is changed
        assert writes == [(endpoint.endpoint_id, {"auto_answer": True})]
        before = len(writes)
        for invalid in ({"call_id": "ended"}, {"expected_generation": call.generation + 1},
                        {"media_client_id": "another-browser-document"}):
            with pytest.raises(ServiceValidationError):
                await setting("set_send_video", {**owner, **invalid, "send_video": True})
        other_admin = MockUser(groups=[await hass.auth.async_get_group(GROUP_ID_ADMIN)]).add_to_hass(hass)
        for actor in (other_admin, hass_read_only_user):
            context = Context(user_id=actor.id)
            with pytest.raises(Unauthorized):
                await toggle(True, context)
            with pytest.raises(Unauthorized):
                await setting("set_account_settings", {"send_video": True}, context)
        assert len(writes) == before
        assert not port.document_can_send and port.document_can_receive
        assert call.controllers.document_grant_for(state.video.participant_id) is grant
        from custom_components.voip_stack.ha.services import softphone_video_intent
        original_apply = softphone_video_intent.async_apply_send_video_intent
        admitted = asyncio.Event()

        async def observe_admission(*args, **kwargs):
            admitted.set()
            return await original_apply(*args, **kwargs)

        monkeypatch.setattr(softphone_video_intent, "async_apply_send_video_intent", observe_admission)
        await call.video_intent_lock.acquire()
        queued = asyncio.create_task(toggle(True))
        replacement = None
        try:
            await asyncio.wait_for(admitted.wait(), 2)
            assert not queued.done()
            replacement = state.lab.calls.bind_document_controller(call, grant.leg,
                document_id=grant.document_id, user_id=grant.user_id)
        finally:
            call.video_intent_lock.release()
            await asyncio.wait_for(queued, 2)
            if replacement is not None:
                assert state.lab.calls.restore_document_controller(replacement)
        assert not port.document_can_send and port.document_can_receive
        await toggle(True)
        assert port.document_can_send and port.document_can_receive
    finally:
        await platform.async_reset()


@pytest.mark.parametrize("source_call", [True], indirect=True)
@pytest.mark.parametrize("cancel_waiter", [False, True], ids=["ready-worker", "cancelled-reconnect"])
async def test_http_video_reconnect_waits_for_pending_generation_ack(
    source_call, monkeypatch, cancel_waiter, hass_admin_user,
):
    from .retained_video_peer import remote_video_offer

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
    from homeassistant.helpers import entity_registry as er
    switch = er.async_get(state.lab.hass).async_get_or_create("switch", "voip_stack",
        endpoint_id + "_camera", config_entry=entry,
        suggested_object_id=endpoint_id + "_camera")
    endpoint = runtime.endpoints.require(endpoint_id)
    runtime.endpoints.update(endpoint_id, entity_ids=(*endpoint.entity_ids, switch.entity_id))
    state.lab.hass.services.async_register("voip_stack", "set_send_video",
        voip_stack._handle_set_send_video_service)
    key = browser_media_owner_key(registry, state.call_id, endpoint_id, state.document_id)
    previous_owner = runtime.media.owners_for("video")[key]
    previous_worker = state.video
    port = previous_worker.port
    previous_lease = port.document
    assert previous_lease.current and previous_lease.owner is previous_owner
    assert previous_owner.client_id == state.document_id
    assert previous_owner.user_id == state.context.user_id == hass_admin_user.id
    component = previous_worker.relation.component
    codec = component.codec
    stream = state.source_leg.media.video
    assert component.frames is port and component.stream is stream
    assert port.attachment.owner is component and stream.attachment.owner is codec
    identities = (stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease,
        stream.rtp_transport, stream.rtcp_transport)
    token, grant = call.token, call.controllers.document_grant_for(previous_worker.participant_id)
    assert document_video_port(grant.leg) is port and grant.document_id == state.document_id
    released = []
    native_release = port.release_document

    def observe_release(lease):
        result = native_release(lease)
        if result:
            released.append(lease)
        return result

    monkeypatch.setattr(port, "release_document", observe_release)

    # Native camera consent is local; it does not author another SIP offer.
    # A real peer reoffer below supplies the pending accepted generation.
    dialog = state.client.dialog
    offers = tuple(state.peer.events)
    await state.lab.hass.services.async_call("voip_stack", "set_send_video",
        {"device_id": state.endpoint.device_id, "send_video": False}, blocking=True,
        context=state.context)
    assert not port.document_can_send and port.document_can_receive
    assert state.client.dialog is dialog and tuple(state.peer.events) == offers
    staged, settle, attempted, claimed, hello_started, hello_finish = (asyncio.Event() for _ in range(6))
    native_prepare = VideoGenerationUpdates.prepare
    plans = []

    async def hold_prepared_worker(updates, *args, **kwargs):
        plan = await native_prepare(updates, *args, **kwargs)
        if updates is codec.generation_updates:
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
    # Only the WebSocket I/O is supplied by the test. Actual user/account
    # authorization, document grant, SIP generation and frame leases remain real.
    request = SimpleNamespace(transport=None, app={"hass": state.lab.hass},
        get=lambda key: hass_admin_user if key == "hass_user" else None)
    context = MediaWebSocketRequestContext(state.lab.hass, hass_admin_user.id, state.document_id,
        endpoint_id, state.call_id)
    replacement = None

    async def reconnect():
        nonlocal replacement
        attempted.set()
        async with async_claimed_media_websocket(request, context, registry, channel="video",
                max_msg_size=262144, timeout=2, publish_state=lambda: None) as owned:
            claimed.set()
            assert previous_owner.released.is_set()
            assert await owned.prepare(request)
            replacement = video_ws_view._active_video_session(state.lab.hass, endpoint_id,
                document_id=state.document_id, call_id=state.call_id)
            assert replacement.port is port and replacement.descriptor is previous_worker.descriptor
            assert replacement.relation is previous_worker.relation
            await video_ws_view._run_frame_video_session(state.lab.hass, browser, replacement,
                document_owner=owned.owner, on_ready=owned.media_session.media_ready)

    async def picture(boundary, sequence):
        jpeg = await _jpeg_frame((160, 120))
        for packet in video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=sequence,
                timestamp=sequence * 9000, ssrc=0x7890):
            await state.lab.hass.loop.sock_sendto(state.peer.video_socket, rtp.build_packet(packet),
                ("127.0.0.1", stream.local_port))
        frame = await asyncio.wait_for(boundary.audio.get(), 2)
        assert Image.open(BytesIO(frame[6:])).convert("RGB").tobytes() == Image.open(BytesIO(jpeg)).convert("RGB").tobytes()

    intent = asyncio.create_task(remote_video_offer(state, monkeypatch,
        enabled=True, sequence=771, direction="sendonly"))
    reconnecting = None
    try:
        await asyncio.wait_for(staged.wait(), 2)
        assert call.video_intent_lock.locked() and plans
        reconnecting = asyncio.create_task(reconnect())
        await attempted.wait()
        await picture(state.video_boundary, 100)
        assert not claimed.is_set() and not previous_owner.handoff_requested.is_set()
        assert not previous_owner.released.is_set() and not state.video_boundary.closed
        assert port.document is previous_lease and previous_lease.current and not released
        assert previous_worker.relation.component is component and component.connected
        if cancel_waiter:
            reconnecting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reconnecting
            assert not previous_owner.handoff_requested.is_set()
        settle.set()
        reply = await asyncio.wait_for(intent, 3)
        assert reply.status_code == 200 and reply.header("CSeq") == "771 INVITE"
        assert not port.document_can_send and port.document_can_receive
        if cancel_waiter:
            assert not call.video_intent_lock.locked()
            assert runtime.media.owners_for("video")[key] is previous_owner
            assert port.document is previous_lease and previous_lease.current and not released
            await picture(state.video_boundary, 300)
        else:
            await asyncio.wait_for(hello_started.wait(), 2)
            assert claimed.is_set() and call.video_intent_lock.locked()
            assert runtime.media.owners_for("video")[key] is not previous_owner
            assert not browser.ready.is_set()
            hello_finish.set()
            await asyncio.wait_for(browser.ready.wait(), 2)
            await wait_until(lambda: not call.video_intent_lock.locked())
            assert replacement.port is port and port.document.owner is runtime.media.owners_for("video")[key]
            assert port.document.current and port.document is not previous_lease
            assert previous_lease.released.is_set() and released == [previous_lease]
            assert not replacement.port.document_can_send and replacement.port.document_can_receive
            await picture(browser, 300)
        assert (stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease,
            stream.rtp_transport, stream.rtcp_transport) == identities
        assert not stream.lease.released
        assert call.owns(token) and call.controllers.document_grant_for(previous_worker.participant_id) is grant
        assert document_video_port(grant.leg) is port and state.source_leg.media.video is stream
    finally:
        settle.set()
        hello_finish.set()
        browser.force_close()
        if reconnecting is not None:
            reconnecting.cancel()
        intent.cancel()
        await asyncio.gather(intent, *((reconnecting,) if reconnecting is not None else ()), return_exceptions=True)
        assert not call.video_intent_lock.locked()
