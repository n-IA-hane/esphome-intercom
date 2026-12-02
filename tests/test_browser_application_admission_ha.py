"""A selected browser can attach its document before acknowledging READY."""

import asyncio
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack import browser_application_handoff as handoff
from custom_components.voip_stack.endpoint_session import LegKind
from custom_components.voip_stack.media_call_lifetime import active_media_call
from custom_components.voip_stack.runtime_data import require_runtime_data
from .test_automation_call import application as application
from .test_browser_application_rollback_ha import prepare_forward
from .test_retained_browser_video_handoff_ha import attach_recipient_audio


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("existing_participant", [False, True])
@pytest.mark.parametrize("cached_call_id", ["", "stale-renderer-call"])
async def test_staged_browser_authority_precedes_ready(
    application, existing_participant, cached_call_id,
):
    app, registry, _playback, target, _events, unsubscribe, runtime = await prepare_forward(application)
    data = require_runtime_data(app.hass)
    session, media = app.session, app.media.audio_leg
    original_attachment = media.attachment
    identity = (media, media.sender, media.encoder, media.receiver,
        media.stream.rtp_socket.fileno(), media.stream.rtcp_socket.fileno())
    if existing_participant:
        with registry.state_operation():
            registry.claim_endpoint(session.call_id, target.endpoint_id, role="group_candidate")
            registry.observe_leg(session.call_id, f"browser:{target.endpoint_id}",
                role="ha_softphone", endpoint_id=target.endpoint_id, state="ringing",
                generation=session.generation)
    data.softphones[target.endpoint_id] = {"call_id": cached_call_id, "state": "in_call"}
    observations = []

    def observe(_snapshot):
        if registry.resource_for(session.call_id,
                f"softphone_media_endpoint:{target.endpoint_id}") is not None:
            observations.append(active_media_call(app.hass, target.endpoint_id,
                call_id=session.call_id, token=session.token))

    remove_observer = registry.subscribe_state(observe)
    state = SimpleNamespace(lab=SimpleNamespace(hass=app.hass, runtime=data, calls=registry),
        call_id=session.call_id, tasks=[])
    boundary = None
    transfer = asyncio.create_task(handoff.forward_application_to_browser(runtime,
        registry, session, app.invite, target, app,
        accepted_decision={"action": "answer_ha", "endpoint_id": target.endpoint_id,
            "media_client_id": "transfer-video-owner"}))
    try:
        async with asyncio.timeout(2):
            while registry.resource_for(session.call_id,
                    f"softphone_media_endpoint:{target.endpoint_id}") is None:
                if transfer.done():
                    await transfer
                await asyncio.sleep(0)
        descriptor = registry.resource_for(session.call_id,
            f"softphone_media_endpoint:{target.endpoint_id}")
        participant = session.browser_participant(target.endpoint_id)
        assert participant is not None and participant.kind is LegKind.BROWSER
        assert observations and all(active is not None and active.participant is participant
            for active in observations), "A staged descriptor was published without its admitted participant"
        assert media.attachment is original_attachment and original_attachment.current
        audio, boundary = await attach_recipient_audio(state, target, ready=False)
        assert audio.audio_leg is media and audio.defer_attachment
        assert not transfer.done(), "The source was replaced before the browser acknowledged READY"
        assert media.attachment is original_attachment and original_attachment.current
        boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT,
            data='{"type":"audio_ready"}'))
        await asyncio.wait_for(transfer, 2)
        assert registry.resource_for(session.call_id, "softphone_media") is descriptor
        assert descriptor["defer_audio_commit"] is False
        assert registry.resource_for(session.call_id, "relay").audio_leg is media
        assert (media, media.sender, media.encoder, media.receiver,
            media.stream.rtp_socket.fileno(), media.stream.rtcp_socket.fileno()) == identity
        assert session.browser_participant(target.endpoint_id) is participant
        assert session.live
    finally:
        remove_observer()
        unsubscribe()
        if boundary is not None:
            boundary.force_close()
        for task in state.tasks:
            if not task.done():
                task.cancel()
        if not transfer.done():
            transfer.cancel()
        await asyncio.gather(transfer, *state.tasks, return_exceptions=True)
