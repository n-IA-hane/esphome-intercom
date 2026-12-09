"""Mixed registered SIP and real document offers share one callback winner."""

import asyncio
from dataclasses import replace

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind

from .document_media_test_inputs import connected_document, document_context
from .test_browser_logical_availability_ha import open_browser_ws, resources, ws_request
from .test_phone_callback_ha import _hangup, _start, _until, lab as lab
from .test_automation_originate_ha import assert_call_resources_released

pytestmark = pytest.mark.ha


async def _documents(lab, hass_ws_client):
    registry = lab.runtime.endpoints
    registry.update("bedroom0", kind=EndpointKind.SIP_ACCOUNT)
    entry = config_entry(lab.hass)
    device = async_ensure_endpoint_device(lab.hass, entry, registry.require("bedroom0"), registry)
    event = er.async_get(lab.hass).async_get_or_create("event", "voip_stack", "callback-race-call",
        config_entry=entry, device_id=device.id)
    registry.update("bedroom0", entity_ids=(event.entity_id,))
    clients = []
    for document_id in ("callback-race-one", "callback-race-two"):
        client = await open_browser_ws(lab, hass_ws_client)
        clients.append(client)
        await ws_request(client, "voip_stack/subscribe_browser_terminal",
            endpoint_id="bedroom0", document_id=document_id, connection_epoch=1)
    return clients


async def _answer(lab, session, document_id):
    source = lab.runtime.endpoints.require("bedroom0")
    await lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": source.account_device_id or source.device_id,
        "call_id": session.call_id, "expected_generation": session.generation,
        "media_client_id": document_id,
    }, blocking=True, context=document_context(lab.runtime, "bedroom0", document_id))


@pytest.mark.parametrize("winner", ["browser", "sip"])
async def test_mixed_callback_has_one_source_winner_before_b(lab, hass_ws_client, winner):
    clients = await _documents(lab, hass_ws_client)
    caller, target = lab.phones
    caller.auto_answer = target.auto_answer = False
    command = None
    session = None
    try:
        result = await _start(lab)
        session = lab.calls.get_session(result["call"]["call_id"])
        await asyncio.wait_for(caller.invited.wait(), 2)
        first_wire_id = caller.invites[0].header("Call-ID")
        first_leg = session.legs[first_wire_id]
        dial = session.artifacts.dial_attempt
        await _until(lambda: len(dial.offers.pending) == 2 and all(
            offer.started for offer in dial.offers.pending.values()))
        assert not target.invites
        if winner == "browser":
            command = asyncio.create_task(_answer(lab, session, "callback-race-one"))
            async with connected_document(lab, "bedroom0", "callback-race-one",
                    command=command, call_id=session.call_id, ready=False) as media:
                await _until(lambda: bool(media.socket.contracts))
                assert not command.done() and not target.invites
                media.socket.send_ready()
                await asyncio.wait_for(command, 4)
                await asyncio.wait_for(target.invited.wait(), 4)
                source = session.legs["browser:bedroom0"]
                assert source.role == "caller" and source.media_client_id == "callback-race-one"
                assert first_wire_id not in session.legs
                cancels = [request for request in caller.requests if request.method == "CANCEL"]
                assert len(cancels) == 1 and cancels[0].header("Call-ID") == first_wire_id
                await _finish(lab, session, target, dial, source)
        else:
            caller.answer()
            await asyncio.wait_for(target.invited.wait(), 4)
            assert session.legs[first_wire_id] is first_leg
            await _finish(lab, session, target, dial, first_leg)
        assert_call_resources_released(lab)
        assert resources(lab)["call_scoped_quiescent"]
    finally:
        if command is not None and not command.done():
            command.cancel()
        if command is not None:
            await asyncio.gather(command, return_exceptions=True)
        if session is not None and session.live:
            await _hangup(lab, session)
            await asyncio.wait_for(session.terminated.wait(), 3)
        for client in clients:
            await client.close()


async def _finish(lab, session, target, dial, source):
    assert lab.calls.get_session(session.call_id) is session
    assert session.participants.source_endpoint_id == "bedroom0"
    assert len(dial.adoptions) == 1
    assert not dial.accepting
    with pytest.raises(ServiceValidationError):
        await _answer(lab, session, "callback-race-two")
    target.answer()
    await _until(lambda: session.answer_committed)
    assert session.legs[source.leg_id] is source
    assert len(target.invites) == 1
    await _hangup(lab, session)
    await asyncio.wait_for(session.terminated.wait(), 3)


@pytest.mark.parametrize("ending", ["cancel", "timeout"])
async def test_mixed_callback_before_answer_never_invites_b(lab, hass_ws_client, ending):
    clients = await _documents(lab, hass_ws_client)
    caller, target = lab.phones
    caller.auto_answer = target.auto_answer = False
    if ending == "timeout":
        source = lab.runtime.endpoints.require("bedroom0")
        lab.runtime.endpoints.update("bedroom0", policy=replace(source.policy, ringing_timeout=.2))
    session = None
    try:
        result = await _start(lab)
        session = lab.calls.get_session(result["call"]["call_id"])
        await asyncio.wait_for(caller.invited.wait(), 2)
        if ending == "cancel":
            await _hangup(lab, session)
        await asyncio.wait_for(session.terminated.wait(), 4)
        assert not target.invites
        assert len(caller.invites) == 1
        assert len([request for request in caller.requests if request.method == "CANCEL"]) == 1
        assert_call_resources_released(lab)
        assert resources(lab)["call_scoped_quiescent"]
    finally:
        if session is not None and session.live:
            await _hangup(lab, session)
            await asyncio.wait_for(session.terminated.wait(), 3)
        for client in clients:
            await client.close()
