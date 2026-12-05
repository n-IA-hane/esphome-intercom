"""Document preparation preserves source media and drains exact retired ports."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from dataclasses import replace

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.drivers.ws.browser_playback import BrowserPlayback
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
from custom_components.voip_stack.pbx.call.session import CleanupStage, SessionHandoff
from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
from .browser_document_test_inputs import connect_browser
from .test_automation_call import application as application

pytestmark = pytest.mark.ha


async def prepare_forward(application, *, document_id="selected-document"):
    app, registry, _peer, _released = application
    await app.answer()
    playback = BrowserPlayback()
    registry.own_resource(app.session.call_id, f"browser_playback:{app.session.call_id}",
        playback, playback.close, stage=CleanupStage.MEDIA)
    target = PhoneEndpoint(endpoint_id="rollback-target", name="Target",
        device_id="rollback-target-device", kind=EndpointKind.BROWSER)
    runtime = require_runtime_data(app.hass)
    runtime.endpoints.register(target)
    connect_browser(runtime, target.endpoint_id, document_id=document_id)
    events = []

    @callback
    def observe(event):
        events.append(dict(event.data))

    unsubscribe = app.hass.bus.async_listen(CALL_EVENT, observe)
    return app, registry, playback, target, events, unsubscribe, runtime


def audio_identity(audio):
    return (audio, audio.sender, audio.encoder, audio.receiver, audio.attachment,
        audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())


async def test_failed_browser_readiness_withdraws_only_its_prepared_participation(application):
    app, registry, playback, target, events, unsubscribe, _runtime = await prepare_forward(application)
    control, media = app.session.control, app.media
    identity = audio_identity(media.audio_leg)
    participants = app.session.participants
    endpoint = prepare_document_endpoint(app.hass, app.session, target.endpoint_id, "selected-document")
    socket = object()
    endpoint.playback.attach(socket)
    ready = asyncio.create_task(endpoint.wait_ready())
    try:
        await asyncio.sleep(0)
        endpoint.playback.detach(socket)
        with pytest.raises(ConnectionError, match="connection ended"):
            await ready
        await endpoint.rollback()
        await endpoint.rollback()
        await asyncio.sleep(0)
        assert endpoint.retired and not endpoint.committed
        assert target.endpoint_id not in app.session.endpoint_claims
        assert find_document_participant(app.session, target.endpoint_id) is None
        assert app.session.controllers.document_grant_for(endpoint.leg.leg_id) is None
        assert registry.resource_for(app.session.call_id, f"softphone_media_endpoint:{target.endpoint_id}") is None
        assert registry.resource_for(app.session.call_id, "browser_playback") is playback
        assert app.session.live and app.session.control is control and app.media is media
        assert app.session.participants == participants and not media.closed.is_set()
        assert audio_identity(media.audio_leg) == identity
        departures = [event for event in events if event.get("endpoint_id") == target.endpoint_id
            and event.get("type") == "ended"]
        assert len(departures) == 1
        assert departures[0]["reason"] == "cancelled"
        assert departures[0]["terminal_reason"] == "cancelled"
        assert not any(event.get("type") == "failed" for event in events)
    finally:
        unsubscribe()
        await endpoint.rollback()


async def test_connection_rejects_replaced_control_of_the_same_application_type(application):
    app, registry, _playback, target, _events, unsubscribe, _runtime = await prepare_forward(application)
    endpoint = prepare_document_endpoint(app.hass, app.session, target.endpoint_id, "selected-document")
    prepared = await prepare_participant_connection(app.session,
        app.source_driver, endpoint.leg.driver)
    control = app.session.control
    audio = app.media.audio_leg
    identity = audio_identity(audio)
    try:
        prepared.validate()
        successor = replace(app)
        with SessionHandoff(registry, app.session):
            app.session.control.bind_application(successor)
        assert type(successor) is type(app)
        assert app.session.control is not control
        assert app.session.control.name == control.name
        with pytest.raises(RuntimeError, match="authority"):
            prepared.commit()
        assert not prepared.committed
        assert audio_identity(audio) == identity
        assert audio.attachment.current
    finally:
        await prepared.rollback()
        await endpoint.rollback()
        unsubscribe()


@pytest.mark.parametrize("wait_boundary", ["playback", "audio"])
async def test_suspended_rollback_closes_only_captured_resources(application, monkeypatch, wait_boundary):
    app, registry, _playback, target, events, unsubscribe, runtime = await prepare_forward(application)
    endpoint = prepare_document_endpoint(app.hass, app.session, target.endpoint_id, "selected-document")
    entered, resume = asyncio.Event(), asyncio.Event()
    resource = endpoint.playback if wait_boundary == "playback" else endpoint.audio
    close = resource.close

    async def delayed_close(*args):
        entered.set()
        await resume.wait()
        await close(*args)

    monkeypatch.setattr(resource, "close", delayed_close)
    task = asyncio.create_task(endpoint.rollback())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert endpoint.retired and target.endpoint_id not in app.session.endpoint_claims
        connect_browser(runtime, target.endpoint_id, document_id="successor-document")
        successor = prepare_document_endpoint(app.hass, app.session,
            target.endpoint_id, "successor-document")
        successor.adopt()
        control, participants = app.session.control, app.session.participants
        grant = app.session.controllers.document_grant_for(successor.leg.leg_id)
        identity = audio_identity(app.media.audio_leg)
        events.clear()
        resume.set()
        await asyncio.wait_for(task, 2)
        assert app.session.control is control and app.session.live
        assert app.session.participants == participants
        assert target.endpoint_id in app.session.endpoint_claims
        assert registry.resource_for(app.session.call_id,
            f"softphone_media_endpoint:{target.endpoint_id}") is successor.descriptor
        assert app.session.controllers.document_grant_for(successor.leg.leg_id) is grant
        assert not successor.playback._closed and not successor.audio.closed
        assert document_audio_port(successor.leg) is successor.audio
        assert audio_identity(app.media.audio_leg) == identity
        assert not any(event.get("endpoint_id") == target.endpoint_id
            and event.get("type") in {"ended", "failed"} for event in events)
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
        unsubscribe()


async def test_stale_preparation_rollback_does_not_close_playback_adopted_by_successor(application):
    app, registry, _playback, target, _events, unsubscribe, _runtime = await prepare_forward(application)
    old = prepare_document_endpoint(app.hass, app.session, target.endpoint_id, "selected-document")
    successor = prepare_document_endpoint(app.hass, app.session, target.endpoint_id, "selected-document")
    successor.adopt()
    try:
        assert successor.playback is old.playback
        await old.rollback()
        assert old.retired
        assert not successor.playback._closed and not successor.audio.closed
        assert registry.resource_for(app.session.call_id,
            f"softphone_media_endpoint:{target.endpoint_id}") is successor.descriptor
        assert app.session.controllers.document_grant_for(successor.leg.leg_id) is successor.controller_binding.grant
    finally:
        unsubscribe()


@pytest.mark.parametrize("borrowed", [False, True])
async def test_outer_publication_failure_releases_only_new_document_resources(
    application, monkeypatch, borrowed,
):
    app, registry, _playback, target, _events, unsubscribe, _runtime = await prepare_forward(application)
    previous = None
    prepared = None
    successor = None
    capture_view_facts = registry.capture_view_facts
    try:
        if borrowed:
            previous = prepare_document_endpoint(app.hass, app.session,
                target.endpoint_id, "selected-document")
            previous.adopt()
            connection = object()
            previous.playback.attach(connection)
            previous.playback.ready(connection)
        original_media = audio_identity(app.media.audio_leg)
        original_tasks = set(app.session.cleanup_tasks)

        def capture(session):
            if (prepared is not None and session is app.session
                    and registry.resource_for(session.call_id,
                        f"softphone_media_endpoint:{target.endpoint_id}") is prepared.descriptor):
                raise RuntimeError("rejected outer document publication")
            return capture_view_facts(session)

        monkeypatch.setattr(registry, "capture_view_facts", capture)
        with pytest.raises(RuntimeError, match="outer document publication"):
            # The inner preparation has returned successfully. The enclosing
            # publication still owns its rollback and newly allocated ports.
            with registry.state_operation():
                prepared = prepare_document_endpoint(app.hass, app.session,
                    target.endpoint_id, "selected-document")
                assert not prepared.retired
        monkeypatch.setattr(registry, "capture_view_facts", capture_view_facts)

        assert prepared.retired and not prepared.committed
        assert audio_identity(app.media.audio_leg) == original_media
        if borrowed:
            assert prepared.audio is previous.audio and prepared.playback is previous.playback
            assert registry.get_leg_media(app.session.call_id, previous.leg.leg_id) is previous.media_owner
            assert registry.resource_for(app.session.call_id,
                f"softphone_media_endpoint:{target.endpoint_id}") is previous.descriptor
            assert app.session.controllers.document_grant_for(previous.leg.leg_id) is previous.controller_binding.grant
            assert not previous.audio.quiesced and not previous.audio.closed
            assert previous.playback._ready and not previous.playback._closed
            assert app.session.cleanup_tasks == original_tasks
        else:
            assert prepared.audio.quiesced and prepared.playback._closed
            assert registry.get_leg_media(app.session.call_id, prepared.leg.leg_id) is None
            assert find_document_participant(app.session, target.endpoint_id) is None
            assert target.endpoint_id not in app.session.endpoint_claims
            cleanups = tuple(app.session.cleanup_tasks - original_tasks)
            assert len(cleanups) == 2
            # Reuse the public identity before any asynchronous cleanup gets
            # a turn. Closing the failed preparation must preserve this owner.
            successor = prepare_document_endpoint(app.hass, app.session,
                target.endpoint_id, "selected-document")
            successor.adopt()
            assert successor.leg.leg_id == prepared.leg.leg_id
            assert successor.audio is not prepared.audio
            assert successor.media_owner is not prepared.media_owner
            await asyncio.wait_for(asyncio.gather(*cleanups), 2)
            assert prepared.audio.closed
            assert not successor.audio.closed and not successor.audio.quiesced
            assert not successor.playback._closed
            assert registry.get_leg_media(app.session.call_id, successor.leg.leg_id) is successor.media_owner
            assert app.session.controllers.document_grant_for(successor.leg.leg_id) is successor.controller_binding.grant
            assert registry.resource_for(app.session.call_id,
                f"softphone_media_endpoint:{target.endpoint_id}") is successor.descriptor
    finally:
        monkeypatch.setattr(registry, "capture_view_facts", capture_view_facts)
        if prepared is not None:
            await prepared.rollback()
        unsubscribe()
