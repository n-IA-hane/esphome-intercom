"""A terminated transfer must settle its native HA WebSocket request."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack import softphone_originate
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from custom_components.voip_stack.store import config_entry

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
    from homeassistant.helpers import entity_registry as er

    for name in ("cancel-operator", "cancel-target"):
        entity = er.async_get(runtime.hass).async_get_or_create(
            "event", "voip_stack", "transfer-cancel-" + name,
            config_entry=config_entry(runtime.hass), suggested_object_id=name + "_call",
        )
        runtime.runtime.endpoints.register(PhoneEndpoint(
            endpoint_id=name, username=name, device_id="device-" + name,
            name=name, kind=EndpointKind.BROWSER, availability="available",
            capabilities=frozenset({"audio", "dtmf"}),
            entity_ids=(entity.entity_id,),
        ))
        runtime.roster.append(RosterEntry(name, name=name, metadata={
            "local_ha": True, "endpoint_id": name, "endpoint_kind": "browser",
        }))
    runtime.runtime.directory.replace(runtime.roster)
    monkeypatch.setattr(softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(softphone_originate, "_resolve_target_device", AsyncMock(return_value=None))
    await runtime.hass.services.async_call("voip_stack", "call", {
        "device_id": "device-cancel-operator", "destination": "bedroom0",
        "media_client_id": "cancel-operator-owner",
    }, blocking=True)
    await wait_for(lambda: (session := runtime.calls.get_session(
        runtime.runtime.endpoints.require("cancel-operator").active_call_id
    )) is not None and session.state == "in_call")
    call_id = runtime.runtime.endpoints.require("cancel-operator").active_call_id
    from custom_components.voip_stack import call_transfer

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
    request_task = None
    try:
        data = {"device_id": "device-cancel-operator", "call_id": call_id,
                "destination": "cancel-target"}
        if cancellation == "caller":
            request_task = asyncio.create_task(runtime.hass.services.async_call(
                "voip_stack", "transfer", data, blocking=True, return_response=True,
            ))
        else:
            await client.send_json({
                "id": 871, "type": "call_service", "domain": "voip_stack",
                "service": "transfer", "return_response": True, "service_data": data,
            })
        await wait_for(lambda: runtime.runtime.endpoints.require("cancel-target").active_call_id == call_id)
        if cancellation == "caller":
            request_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request_task
            assert cancellation_counts == [1]
            assert runtime.calls.get_session(call_id).live
            assert runtime.calls.get_session(call_id).state == "in_call"
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "device-cancel-operator", "call_id": call_id,
            }, blocking=True)
        else:
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "device-cancel-operator", "call_id": call_id,
            }, blocking=True)
            assert cancellation_counts == [0]
            # This is the public response, not a timeout that clears a UI flag.
            response = await asyncio.wait_for(client.receive_json(), 2)
            assert response["id"] == 871 and response["success"], response
            outcome = response["result"]["response"]
            assert (outcome["success"], outcome["status"], outcome["state"]) == (False, 487, "cancelled")
            assert outcome["call_id"] == call_id
        await wait_for(lambda: resources(runtime)["call_scoped_quiescent"])
        assert not runtime.runtime.rtp_port_pool.get("used")
    finally:
        if request_task is not None and not request_task.done():
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        await client.close()
        if runtime.calls.get_session(call_id) is not None:
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "device-cancel-operator", "call_id": call_id,
            }, blocking=True)
