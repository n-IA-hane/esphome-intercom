"""Call a registered doorbell first, then answer its call from a browser account."""
import asyncio

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry
from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.ha.runtime.entry import integration_services

from .document_media_test_inputs import connected_document, document_context
from .native_document_test_inputs import DocumentBoundary, exchange_sip_pcm
from .test_browser_logical_availability_ha import browser_snapshot, open_browser_ws, resources, ws_request
from .test_managed_account_received_ha import attach_hardware
from .test_popup_closed_app_receiver_ha import (
    canonical_browser as canonical_browser,
    lab as lab,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_registered_doorbell_callback_reaches_answering_browser(
    canonical_browser, hass_ws_client, hass_admin_user, monkeypatch,
):
    lab = canonical_browser
    entry = config_entry(lab.hass)
    registry = lab.runtime.endpoints
    source = "bedroom0"
    receiver = "Famoes"
    _, source_device = attach_hardware(lab, source)
    registry.update(source, name="Doorbell")
    subentry = ConfigSubentry(subentry_type="phone", title=receiver, unique_id="phone:" + receiver,
        data={"kind": "sip_account", "name": receiver, "username": receiver, "enabled": True})
    lab.hass.config_entries.async_add_subentry(entry, subentry)
    registry.register(endpoint_from_subentry(entry, subentry))
    receiver_device = async_ensure_endpoint_device(lab.hass, entry, registry.require(receiver), registry)
    event = er.async_get(lab.hass).async_get_or_create("event", "voip_stack", "famoes-call",
        config_entry=entry, config_subentry_id=subentry.subentry_id, device_id=receiver_device.id)
    registry.update(receiver, entity_ids=(event.entity_id,))
    registrar = integration_services(lab.hass).get("registrar")
    assert registrar.registered_contacts(source) and not registrar.registered_contacts(receiver)
    await lab.runtime.ha_bindings.async_set_popup_binding(hass_admin_user.id, "doorbell-receiver-popup", receiver, True)
    lab.runtime.directory.replace(roster_from_peers(lab.hass, [], registrar.registered_roster_entries()))
    assert not lab.runtime.browser_documents.count(receiver)
    doorbell = lab.phones[0]
    assert doorbell.auto_answer
    milestones = []
    first_offer = asyncio.Event()
    real_response = doorbell.respond

    def trace_doorbell_response(request, address, status, body=b""):
        real_response(request, address, status, body)
        if request.method == "INVITE" and status == 200:
            milestones.append("doorbell-200")

    monkeypatch.setattr(doorbell, "respond", trace_doorbell_response)

    @callback
    def capture_offer(event):
        if event.data.get("event_type") == "account_offered" and event.data.get("dest_account_username") == receiver:
            milestones.append("browser-offered")
            first_offer.set()

    remove = lab.hass.bus.async_listen(CALL_EVENT, capture_offer)
    try:
        result = await lab.hass.services.async_call("voip_stack", "call", {
            "device_id": source_device.id, "destination": receiver, "ha_bridge": False,
        }, blocking=True, return_response=True)
        session = lab.calls.get_session(result["call"]["call_id"])
        await asyncio.wait_for(first_offer.wait(), 4)
        assert milestones == ["doorbell-200", "browser-offered"]
        assert len(doorbell.invites) == 1
        first = doorbell.invites[0]
        assert sip.parse_sip_uri(first.uri).user == source
        assert first.header("Answer-Mode") == "Auto"
        assert "answer-after=0" in first.header("Call-Info")
        caller_leg = session.legs[first.header("Call-ID")]
        assert caller_leg.endpoint_id == session.participants.source_endpoint_id == source
        assert session.metadata["called_number"] == receiver
        assert not session.answer_committed and not lab.runtime.browser_documents.count(receiver)
        client = await open_browser_ws(lab, hass_ws_client)
        try:
            document_id = "famoes-answering-browser"
            await ws_request(client, "voip_stack/subscribe_browser_terminal",
                endpoint_id=receiver, document_id=document_id, connection_epoch=1)
            incoming = await browser_snapshot(client, receiver)
            assert incoming["state"] == "ringing"
            assert incoming["auto_answer"] is False and incoming["answer_mode"] == ""
            assert incoming["call_id"] == session.call_id and incoming["generation"] == session.generation
            document = DocumentBoundary()
            command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": receiver_device.id, "call_id": session.call_id,
                "expected_generation": session.generation, "dial_id": incoming["dial_id"],
                "media_client_id": document_id,
            }, blocking=True, context=document_context(lab.runtime, receiver, document_id)))
            try:
                async with connected_document(lab, receiver, document_id,
                        command=command, call_id=session.call_id, boundary=document, ready=False):
                    async with asyncio.timeout(3):
                        while not document.contracts:
                            await asyncio.sleep(0)
                    assert not command.done() and not session.answer_committed
                    hello = document.contracts[-1]
                    assert hello["call_id"] == session.call_id and hello["media_transport"] == "websocket"
                    assert hello["audio_direction"] == "sendrecv"
                    document.send_ready()
                    await asyncio.wait_for(command, 4)
                    assert session.answer_committed and lab.calls.get_session(session.call_id) is session
                    assert session.legs[caller_leg.leg_id] is caller_leg
                    await exchange_sip_pcm(lab, document, caller_leg.driver.client, doorbell)
                    await lab.hass.services.async_call("voip_stack", "hangup", {
                        "device_id": receiver_device.id, "call_id": session.call_id,
                        "expected_generation": session.generation,
                    }, blocking=True, context=document_context(lab.runtime, receiver, document_id))
            finally:
                if not command.done():
                    command.cancel()
                await asyncio.gather(command, return_exceptions=True)
            await asyncio.wait_for(doorbell.bye.wait(), 3)
            await asyncio.wait_for(session.terminated.wait(), 3)
            assert resources(lab)["call_scoped_quiescent"]
        finally:
            await client.close()
    finally:
        remove()
        for active in tuple(lab.calls.sessions.values()):
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": source_device.id, "call_id": active.call_id}, blocking=True)
        await lab.runtime.ha_bindings.async_set_popup_binding(hass_admin_user.id, "doorbell-receiver-popup", receiver, False)
