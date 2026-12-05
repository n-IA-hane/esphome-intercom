"""A terminated transfer must settle its native HA WebSocket request."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.services import softphone_originate
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

from .native_document_test_inputs import (
    begin_call,
    drain_tasks,
    exchange_sip_pcm,
    register_documents,
)
from .test_browser_logical_availability_ha import resources
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


async def wait_for(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("cancellation", ["child", "caller"])
async def test_hangup_settles_pending_transfer_websocket_response(
    lab, hass_ws_client, hass_admin_user, monkeypatch, cancellation,
):
    """The real service returns a cancelled outcome when its child route ends."""
    runtime = lab
    phones = tuple(
        PhoneEndpoint(
            endpoint_id=name,
            username=name,
            device_id="device-" + name,
            name=name,
            kind=EndpointKind.BROWSER,
            availability="available",
            capabilities=frozenset({"audio", "dtmf"}),
        )
        for name in ("cancel-operator", "cancel-target")
    )
    documents = ("cancel-operator-owner", "cancel-target-owner")
    context = await register_documents(runtime, phones, hass_admin_user, documents)
    monkeypatch.setattr(
        softphone_originate, "_resolve_target_device", AsyncMock(return_value=None)
    )
    tasks = []
    call_id = ""
    client = None
    request_task = None
    try:
        session, operator_audio, originate = await begin_call(
            runtime, phones[0], "bedroom0", documents[0], context, tasks
        )
        await originate
        await wait_for(lambda: session.state == "in_call")
        call_id = session.call_id
        original_control = session.control
        original_connection = runtime.calls.resource_for(call_id, "relay")
        original_participant = find_document_participant(session, phones[0].endpoint_id)
        original_driver = original_participant.driver
        original_port = document_audio_port(original_participant)
        original_lease = original_port.document
        original_grant = session.controllers.document_grant_for(original_participant.leg_id)
        wire_id = runtime.phones[0].invites[-1].header("Call-ID")
        original_sip_client = sip_calls.sip_client_for(runtime.calls, wire_id)
        original_sip_leg = sip_calls.client_leg_for(runtime.calls, original_sip_client)
        original_sip_dialog = original_sip_client.dialog

        from custom_components.voip_stack.ha.services import transfer as call_transfer

        transfer_call = call_transfer.async_transfer_call
        cancellation_counts = []

        async def observe_cancellation(*args, **kwargs):
            try:
                return await transfer_call(*args, **kwargs)
            except asyncio.CancelledError:
                cancellation_counts.append(asyncio.current_task().cancelling())
                raise

        monkeypatch.setattr(call_transfer, "async_transfer_call", observe_cancellation)
        client = await hass_ws_client(runtime.hass)
        data = {
            "device_id": phones[0].device_id,
            "call_id": call_id,
            "destination": phones[1].endpoint_id,
        }
        if cancellation == "caller":
            request_task = asyncio.create_task(runtime.hass.services.async_call(
                "voip_stack", "transfer", data, blocking=True,
                return_response=True, context=context,
            ))
        else:
            await client.send_json({
                "id": 871,
                "type": "call_service",
                "domain": "voip_stack",
                "service": "transfer",
                "return_response": True,
                "service_data": data,
            })
        await wait_for(lambda: runtime.runtime.endpoints.require(
            phones[1].endpoint_id
        ).active_call_id == call_id)
        if cancellation == "caller":
            request_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request_task
            assert cancellation_counts == [1]
            assert runtime.calls.get_session(call_id).live
            assert runtime.calls.get_session(call_id).state == "in_call"
            assert runtime.calls.get_session(call_id) is session
            assert session.control is original_control
            assert runtime.calls.resource_for(call_id, "relay") is original_connection
            assert find_document_participant(session, phones[0].endpoint_id) is original_participant
            assert original_participant.driver is original_driver
            assert document_audio_port(original_participant) is original_port
            assert original_port.document is original_lease
            assert session.controllers.document_grant_for(
                original_participant.leg_id
            ) is original_grant
            assert session.legs.get(original_sip_leg.leg_id) is original_sip_leg
            assert original_sip_leg.dialog is original_sip_client
            assert original_sip_client.dialog is original_sip_dialog
            assert not operator_audio.socket.closed
            assert not operator_audio.worker.done()
            await exchange_sip_pcm(
                runtime, operator_audio.socket, original_sip_client, runtime.phones[0]
            )
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phones[0].device_id, "call_id": call_id,
            }, blocking=True, context=context)
        else:
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phones[0].device_id, "call_id": call_id,
            }, blocking=True, context=context)
            assert cancellation_counts == [0]
            # This is the public response, not a timeout that clears a UI flag.
            response = await asyncio.wait_for(client.receive_json(), 2)
            assert response["id"] == 871 and response["success"], response
            outcome = response["result"]["response"]
            assert (outcome["success"], outcome["status"], outcome["state"]) == (
                False, 487, "cancelled"
            )
            assert outcome["call_id"] == call_id
        await wait_for(lambda: resources(runtime)["call_scoped_quiescent"])
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        await asyncio.wait_for(asyncio.shield(operator_audio.worker), 2)
        assert original_lease.released.is_set()
        assert operator_audio.owner.released.is_set()
        assert original_port.closed
    finally:
        if request_task is not None and not request_task.done():
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        if client is not None:
            await client.close()
        if call_id and runtime.calls.get_session(call_id) is not None:
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phones[0].device_id, "call_id": call_id,
            }, blocking=True, context=context)
        await drain_tasks(tasks)
