"""Failed browser admission retires only its exact preparation authority."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import callback

from custom_components.voip_stack import browser_application_handoff as handoff
from custom_components.voip_stack.browser_media_connection import BrowserConnectionPlan, reserve_browser_connection
from custom_components.voip_stack.browser_playback import BrowserPlayback
from custom_components.voip_stack.const import CALL_EVENT
from custom_components.voip_stack.endpoint_session import CleanupStage, SessionHandoff
from custom_components.voip_stack.local_application import LocalCallApplication
from custom_components.voip_stack.media_leg import StaleMediaConnection
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.runtime_data import require_runtime_data
from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
from .test_automation_call import application as application


pytestmark = pytest.mark.ha


async def prepare_forward(application):
    app, registry, _peer, _released = application
    await app.answer()
    playback = BrowserPlayback()
    registry.own_resource(app.session.call_id, f"browser_playback:{app.session.call_id}",
        playback, playback.close, stage=CleanupStage.MEDIA)
    target = PhoneEndpoint(endpoint_id="rollback-target", name="Target",
        device_id="rollback-target-device", kind=EndpointKind.BROWSER)
    require_runtime_data(app.hass).endpoints.register(target)
    events = []
    @callback
    def observe(event):
        events.append(dict(event.data))
    unsubscribe = app.hass.bus.async_listen(CALL_EVENT, observe)
    runtime = SimpleNamespace(hass=app.hass, local_ip="127.0.0.1")
    return app, registry, playback, target, events, unsubscribe, runtime


async def test_failed_browser_readiness_has_one_cancelled_departure(application, monkeypatch):
    app, registry, playback, target, events, unsubscribe, runtime = await prepare_forward(application)
    control, media = app.session.control, app.media
    metadata = dict(app.session.metadata)
    monkeypatch.setattr(BrowserPlayback, "wait_ready", AsyncMock(side_effect=RuntimeError("readiness failed")))
    try:
        with pytest.raises(RuntimeError, match="readiness failed"):
            await handoff.forward_application_to_browser(runtime, registry, app.session,
                app.invite, target, app, accepted_decision={"action": "answer_ha",
                    "endpoint_id": target.endpoint_id, "media_client_id": "old-document"})
        await asyncio.sleep(0)  # Drain queued event callbacks, not this live call's tasks.
        departures = [event for event in events if event.get("endpoint_id") == target.endpoint_id
            and event.get("state") == "cancelled"]
        assert len(departures) == 1
        assert departures[0]["reason"] == "cancelled"
        assert departures[0]["terminal_reason"] == "cancelled"
        assert not any(event.get("reason") == "forwarded" for event in departures)
        assert registry.resource_for(app.session.call_id, "browser_playback") is playback
        assert app.session.live and app.session.control is control and app.media is media
        assert not media.closed.is_set()
        assert app.session.metadata.get("endpoint_id") == metadata.get("endpoint_id")
        assert target.endpoint_id not in app.session.endpoint_claims
    finally:
        unsubscribe()


async def test_browser_plan_rejects_replaced_control_of_the_same_application_type(application):
    app, registry, _playback, target, _events, unsubscribe, _runtime = await prepare_forward(application)
    prepared = await reserve_browser_connection(app.hass, app.session, app.media,
        endpoint_id=target.endpoint_id, media_client_id="selected-document")
    original_control = app.session.control
    audio = app.media.audio_leg
    identity = (audio, audio.sender, audio.encoder, audio.receiver, audio.attachment,
        audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())
    try:
        prepared.validate_source()
        successor = replace(app)
        with SessionHandoff(registry, app.session):
            app.session.control.bind_application(successor)
        assert type(successor) is type(app)
        assert app.session.control is not original_control
        assert app.session.control.name == original_control.name
        with pytest.raises(StaleMediaConnection, match="participant changed"):
            prepared.stage_descriptor()
        assert registry.resource_for(app.session.call_id,
            f"softphone_media_endpoint:{target.endpoint_id}") is None
        assert (audio, audio.sender, audio.encoder, audio.receiver, audio.attachment,
            audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno()) == identity
    finally:
        await prepared.rollback()
        unsubscribe()


@pytest.mark.parametrize("wait_boundary", ["document_release", "prepared_rollback"])
async def test_suspended_rollback_cannot_mutate_a_successor_control(application, monkeypatch, wait_boundary):
    app, registry, _playback, target, events, unsubscribe, runtime = await prepare_forward(application)
    media_runtime = require_runtime_data(app.hass).media
    call_id = app.session.call_id
    owner_key = f"{target.endpoint_id}|{call_id}"
    old_owner = MediaWebSocketOwner(client_id="old-document")
    entered, resume = asyncio.Event(), asyncio.Event()
    if wait_boundary == "document_release":
        media_runtime.owners_for("audio")[owner_key] = old_owner
        entered, resume = old_owner.handoff_requested, old_owner.released
    else:
        rollback = BrowserConnectionPlan.rollback
        async def suspended_rollback(prepared):
            entered.set()
            await resume.wait()
            await rollback(prepared)
        monkeypatch.setattr(BrowserConnectionPlan, "rollback", suspended_rollback)
    monkeypatch.setattr(BrowserPlayback, "wait_ready", AsyncMock(side_effect=RuntimeError("readiness failed")))
    task = asyncio.create_task(handoff.forward_application_to_browser(runtime, registry, app.session,
        app.invite, target, app, accepted_decision={"action": "answer_ha",
            "endpoint_id": target.endpoint_id, "media_client_id": "old-document"}))
    successor_owner = MediaWebSocketOwner(client_id="successor-document")
    try:
        await asyncio.wait_for(entered.wait(), 2)
        staged = registry.resource_for(call_id, f"softphone_media_endpoint:{target.endpoint_id}")
        staged_playback = registry.resource_for(call_id, "browser_playback")
        assert staged is not None and staged_playback is not None
        successor = LocalCallApplication(app.hass, app.session, app.invite, app.contact,
            app.local_ip, media=app.media, playback=staged_playback)
        with SessionHandoff(registry, app.session):
            app.session.add_resource("successor_application", successor, lambda _reason: None)
            app.session.control.bind_application(successor)
            app.session.update_metadata(endpoint_id=target.endpoint_id,
                dest_endpoint_id=target.endpoint_id, media_client_id="successor-document",
                ring_endpoint_ids=(target.endpoint_id,))
            staged["media_client_id"] = "successor-document"
            media_runtime.owners_for("audio")[owner_key] = successor_owner
        control, metadata = app.session.control, dict(app.session.metadata)
        media = app.media.audio_leg
        identity = (media, media.sender, media.encoder, media.receiver,
            media.stream.rtp_socket.fileno(), media.stream.rtcp_socket.fileno(), media.attachment)
        await asyncio.sleep(0)
        events.clear()
        resume.set()
        with pytest.raises(RuntimeError, match="readiness failed"):
            await asyncio.wait_for(task, 2)
        await asyncio.sleep(0)
        assert app.session.control is control and app.session.live
        assert app.session.metadata == metadata
        assert target.endpoint_id in app.session.endpoint_claims
        assert registry.resource_for(call_id, f"softphone_media_endpoint:{target.endpoint_id}") is staged
        assert registry.resource_for(call_id, "browser_playback") is staged_playback
        assert not staged_playback._closed
        assert media_runtime.owners_for("audio")[owner_key] is successor_owner
        assert not successor_owner.handoff_requested.is_set()
        assert not any(event.get("endpoint_id") == target.endpoint_id
            and event.get("state") == "cancelled" for event in events)
        assert (media, media.sender, media.encoder, media.receiver,
            media.stream.rtp_socket.fileno(), media.stream.rtcp_socket.fileno(), media.attachment) == identity
    finally:
        resume.set()
        old_owner.released.set()
        successor_owner.released.set()
        await asyncio.gather(task, return_exceptions=True)
        media_runtime.owners_for("audio").pop(owner_key, None)
        unsubscribe()
