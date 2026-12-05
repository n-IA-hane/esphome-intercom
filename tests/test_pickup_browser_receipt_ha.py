"""A retired pickup cannot consume a successor's exact admission resources."""

from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_audio, document_audio_port


from custom_components.voip_stack.drivers.ws.participants import bind_document_controller, find_document_participant


import asyncio

import pytest
from homeassistant.core import ServiceCall

from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.ws.dial import BrowserOffer
from custom_components.voip_stack.pbx.dial.dial_fork import LegCloseMode
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission
from custom_components.voip_stack.pbx.dial.pickup_offers import PickupOfferPreparation
from custom_components.voip_stack.ha.services.pickup_receiver import pickup_receiver
from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
from custom_components.voip_stack.pbx.call.session import SessionHandoff

from .test_group_pickup_regressions_ha import prepare_browser_group
from .test_trunk_calls_ha import lab as lab, trunks as trunks


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("replacement", ["grant", "claim", "control", "media"])
async def test_late_browser_pickup_close_preserves_same_leg_successor(
    trunks, hass_admin_user, monkeypatch, replacement
):
    """Pause old cleanup, replace one owner, then release the exact old wait."""
    runtime = trunks
    async with prepare_browser_group(runtime, hass_admin_user) as group:
        session = group.session
        endpoint = group.endpoints[2]
        document_id = group.documents[endpoint.endpoint_id]
        entered, release = asyncio.Event(), asyncio.Event()
        native_close = BrowserOffer.close

        async def paused_close(offer, mode):
            await native_close(offer, mode)
            if offer.leg.endpoint_id == endpoint.endpoint_id:
                entered.set()
                await release.wait()

        monkeypatch.setattr(BrowserOffer, "close", paused_close)
        call = ServiceCall(runtime.hass, "voip_stack", "pickup", {
            "device_id": endpoint.device_id,
            "media_client_id": document_id,
        }, context=group.context)
        receiver = pickup_receiver(call, endpoint)
        admission = PickupAdmission.for_receiver(session, receiver)
        admission.install(runtime.calls, session, close=lambda _reason: None)
        operation = PickupOfferPreparation(session, group.dial, admission)
        offer = await receiver.prepare(operation)
        candidate = offer.candidate
        participant = find_document_participant(session, endpoint.endpoint_id)
        assert participant is not None
        original_phase = participant.phase
        closing = asyncio.create_task(candidate.close(LegCloseMode.CANCEL_OR_BYE))
        group.tasks.append(closing)
        audio = None
        try:
            async with asyncio.timeout(2):
                await entered.wait()
            with SessionHandoff(runtime.calls, session):
                if replacement == "grant":
                    bind_document_controller(runtime.calls, session.call_id,
                        leg_id=participant.leg_id, document_id=document_id,
                        user_id=hass_admin_user.id)
                elif replacement == "claim":
                    runtime.calls.release_endpoint_claim(session.call_id,
                        endpoint.endpoint_id, retain_participant=True)
                    runtime.calls.claim_endpoint(session.call_id,
                        endpoint.endpoint_id, role="group_candidate")
                elif replacement == "control":
                    session.install_conversation_control()
                else:
                    audio = FrameAudioPort(
                        input_format=AudioFormat(48000, "s16le", 1, 10),
                        output_format=AudioFormat(48000, "s16le", 1, 20),
                    )
                    assert document_audio_port(participant) is None
                    bind_document_audio(participant, audio)
                    runtime.calls.attach_leg_media(session.call_id,
                        participant.leg_id, "audio", audio)
            captured_control = session.control
            captured_controllers = session.controllers
            captured_participants = session.participants
            captured_resources = tuple(session.resources)
            captured_grant = session.controllers.document_grant_for(participant.leg_id)
            captured_claim = next(resource for resource in session.resources
                if resource.name == f"endpoint_claim:{endpoint.endpoint_id}")
            release.set()
            await closing
            await candidate.close(LegCloseMode.CLOSE)
            assert session.legs[participant.leg_id] is participant
            assert participant.phase is original_phase
            assert not participant.closed
            assert session.control is captured_control
            assert session.controllers is captured_controllers
            assert session.participants is captured_participants
            assert session.controllers.document_grant_for(participant.leg_id) is captured_grant
            assert tuple(session.resources) == captured_resources
            assert any(resource is captured_claim for resource in session.resources)
            assert runtime.runtime.endpoints.require(endpoint.endpoint_id).active_call_id == session.call_id
            if audio is not None:
                assert participant.media.audio is audio
                assert not audio.closed
        finally:
            admission.release(runtime.calls, session)
            release.set()
            await asyncio.gather(closing, return_exceptions=True)
