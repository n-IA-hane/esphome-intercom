"""The real document descriptor and grant precede READY and common cutover."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio

import pytest

from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
from custom_components.voip_stack.ha.web.media_call_lifetime import active_media_call
from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.web.websocket_owner import (
    MediaWebSocketOwner, async_claim_call_media_owner, async_release_media_owner,
)
from .test_automation_call import application as application
from .test_browser_application_rollback_ha import prepare_forward, audio_identity
from .test_browser_paging_ha import Browser

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("existing_participant", [False, True])
@pytest.mark.parametrize("cached_call_id", ["", "stale-renderer-call"])
async def test_staged_browser_authority_precedes_ready(application, existing_participant, cached_call_id):
    app, registry, _playback, target, _events, unsubscribe, runtime = await prepare_forward(application)
    session, media = app.session, app.media.audio_leg
    original_attachment = media.attachment
    identity = audio_identity(media)
    if existing_participant:
        with registry.state_operation():
            registry.claim_endpoint(session.call_id, target.endpoint_id, role="group_candidate")
            registry.observe_leg(session.call_id, f"browser:{target.endpoint_id}",
                kind=LegKind.BROWSER, role='browser_phone', projects_account=True, endpoint_id=target.endpoint_id, state="ringing",
                generation=session.generation)
    runtime.browser_phone_states[target.endpoint_id] = {"call_id": cached_call_id, "state": "in_call"}
    observations = []

    def observe(_snapshot):
        if registry.resource_for(session.call_id, f"softphone_media_endpoint:{target.endpoint_id}") is not None:
            observations.append(active_media_call(app.hass, target.endpoint_id,
                call_id=session.call_id, token=session.token, document_id="selected-document"))

    remove_observer = registry.subscribe_state(observe)
    sip_ports = runtime.rtp_port_pool.snapshot().used_ports
    endpoint = prepare_document_endpoint(app.hass, session, target.endpoint_id, "selected-document")
    connection = None

    async def connect():
        nonlocal connection
        await endpoint.wait_ready()
        connection = await prepare_participant_connection(session,
            app.source_driver, endpoint.leg.driver)

        def publish(_media):
            endpoint.adopt_connection(connection.receipt)

        connection.commit(publish=publish)
        await connection.complete()

    transfer = asyncio.create_task(connect())
    browser = Browser()
    owner = MediaWebSocketOwner(websocket=browser, user_id="test-user", client_id="selected-document")
    owner_map, owner_lock, owner_key = await async_claim_call_media_owner(
        runtime.media, registry, session.call_id, target.endpoint_id, owner,
        channel="audio", timeout=1)
    endpoint.playback.attach(browser)
    audio = audio_ws_view._active_softphone_media_session(app.hass,
        target.endpoint_id, document_id="selected-document")
    worker = asyncio.create_task(audio_ws_view._run_audio_session(app.hass, browser, audio,
        endpoint_id=target.endpoint_id, playback=endpoint.playback, document_owner=owner))
    try:
        participant = find_document_participant(session, target.endpoint_id, media_client_id="selected-document")
        assert participant is endpoint.leg and participant.kind is LegKind.BROWSER
        assert observations and all(active is not None and active.participant is participant
            for active in observations)
        assert audio.frame_audio is endpoint.audio
        assert runtime.rtp_port_pool.snapshot().used_ports == sip_ports
        assert audio_ws_view._active_softphone_media_session(app.hass, target.endpoint_id,
            document_id="another-document", call_id=session.call_id) is None
        await asyncio.sleep(0)
        assert not transfer.done(), "READY must precede replacement of the source consumer"
        assert media.attachment is original_attachment and original_attachment.current
        browser.ready()
        await asyncio.wait_for(transfer, 2)
        assert endpoint.committed and connection.committed and connection.receipt.current
        assert registry.resource_for(session.call_id,
            f"softphone_media_endpoint:{target.endpoint_id}") is endpoint.descriptor
        assert registry.resource_for(session.call_id, "relay") is connection.relay
        assert media.attachment is not original_attachment and not original_attachment.current
        after = audio_identity(media)
        assert after[:4] == identity[:4] and after[5:] == identity[5:]
        assert find_document_participant(session, target.endpoint_id, media_client_id="selected-document") is participant
        assert endpoint.audio.document.current and session.live
    finally:
        remove_observer()
        unsubscribe()
        browser.force_close()
        if not transfer.done():
            transfer.cancel()
        await asyncio.gather(transfer, worker, return_exceptions=True)
        await async_release_media_owner(owner_map, owner_lock, owner_key, owner)
        if connection is not None:
            await connection.rollback()
        await endpoint.rollback()
