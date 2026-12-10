"""Call the source account first and retain its answering document as the caller."""
import asyncio

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry
from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.ha.runtime.entry import integration_services

from .document_media_test_inputs import connected_document, document_context
from .native_document_test_inputs import DocumentBoundary, exchange_sip_pcm
from .test_browser_logical_availability_ha import browser_snapshot, open_browser_ws, resources, ws_request
from .test_popup_closed_app_receiver_ha import (
    canonical_browser as canonical_browser,
    lab as lab,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("auto_answer", [True, False])
async def test_offer_calling_account_before_inviting_doorbell(
    canonical_browser, hass_ws_client, hass_admin_user, auto_answer,
):
    lab = canonical_browser
    entry = config_entry(lab.hass)
    registry = lab.runtime.endpoints
    source = "Famoes"
    subentry = ConfigSubentry(subentry_type="phone", title=source, unique_id="phone:" + source,
        data={"kind": "sip_account", "name": source, "username": source, "enabled": True})
    lab.hass.config_entries.async_add_subentry(entry, subentry)
    registry.register(endpoint_from_subentry(entry, subentry))
    device = async_ensure_endpoint_device(lab.hass, entry, registry.require(source), registry)
    event = er.async_get(lab.hass).async_get_or_create("event", "voip_stack", "famoes-call",
        config_entry=entry, config_subentry_id=subentry.subentry_id, device_id=device.id)
    registry.update(source, entity_ids=(event.entity_id,))
    registry.update("bedroom0", name="Doorbell")
    registrar = integration_services(lab.hass).get("registrar")
    assert registrar.registered_contacts("bedroom0") and not registrar.registered_contacts(source)
    await lab.runtime.ha_bindings.async_set_popup_binding(hass_admin_user.id, "famoes-account-callback-popup", source, True)
    lab.runtime.directory.replace(roster_from_peers(lab.hass, [], registrar.registered_roster_entries()))
    assert not lab.runtime.browser_documents.count(source)
    doorbell = lab.phones[0]
    doorbell.auto_answer = auto_answer
    offers = []

    @callback
    def capture(event):
        if event.data.get("event_type") == "account_offered":
            offers.append(event.data["dest_account_username"])

    detach = lab.hass.bus.async_listen(CALL_EVENT, capture)
    client = await open_browser_ws(lab, hass_ws_client)
    try:
        result = await lab.hass.services.async_call("voip_stack", "call", {
            "device_id": device.id, "destination": "Doorbell", "ha_bridge": False,
        }, blocking=True, return_response=True)
        session = lab.calls.get_session(result["call"]["call_id"])
        assert result["call"]["state"] == "calling"
        async with asyncio.timeout(3):
            while not (dial := session.artifacts.dial_attempt) or not any(
                    offer.started for offer in dial.offers.pending.values()):
                await asyncio.sleep(.005)
        assert not doorbell.invites and not session.answer_committed and not offers
        assert session.participants.source_endpoint_id == source
        document_id = "famoes-answering-callback"
        await ws_request(client, "voip_stack/subscribe_browser_terminal",
            endpoint_id=source, document_id=document_id, connection_epoch=1)
        incoming = await browser_snapshot(client, source)
        assert incoming["state"] == "ringing" and incoming["can_answer"], incoming
        assert incoming["peer_name"] == "Doorbell"
        assert incoming["auto_answer"] is False
        assert incoming["answer_mode"] == "auto"
        assert incoming["call_id"] == session.call_id and incoming["generation"] == session.generation
        document = DocumentBoundary()
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": device.id, "call_id": session.call_id, "expected_generation": session.generation,
            "dial_id": incoming["dial_id"], "media_client_id": document_id,
        }, blocking=True, context=document_context(lab.runtime, source, document_id)))
        try:
            async with connected_document(lab, source, document_id,
                    command=command, call_id=session.call_id, boundary=document, ready=False):
                async with asyncio.timeout(3):
                    while not document.contracts:
                        await asyncio.sleep(0)
                assert not command.done() and not doorbell.invites
                document.send_ready()
                await asyncio.wait_for(command, 4)
                await asyncio.wait_for(doorbell.invited.wait(), 4)
                if not auto_answer:
                    assert not session.answer_committed and not doorbell.answered.is_set()
                    assert session.legs["browser:" + source].media_client_id == document_id
                    doorbell.answer()
                async with asyncio.timeout(4):
                    while not session.answer_committed:
                        await asyncio.sleep(.005)
                assert offers == ["bedroom0"]
                assert session.participants.source_endpoint_id == source
                source_leg = session.legs["browser:" + source]
                assert source_leg.media_client_id == document_id and source_leg.role == "caller"
                target_leg = session.legs[doorbell.invites[0].header("Call-ID")]
                assert lab.calls.get_session(session.call_id) is session
                await exchange_sip_pcm(lab, document, target_leg.driver.client, doorbell)
                await lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": device.id, "call_id": session.call_id,
                    "expected_generation": session.generation,
                }, blocking=True, context=document_context(lab.runtime, source, document_id))
        finally:
            if not command.done():
                command.cancel()
            await asyncio.gather(command, return_exceptions=True)
        await asyncio.wait_for(doorbell.bye.wait(), 3)
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert resources(lab)["call_scoped_quiescent"]
    finally:
        detach()
        await client.close()
        for active in tuple(lab.calls.sessions.values()):
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": device.id, "call_id": active.call_id}, blocking=True)
        await lab.runtime.ha_bindings.async_set_popup_binding(hass_admin_user.id, "famoes-account-callback-popup", source, False)
