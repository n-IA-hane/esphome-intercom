"""The public park result includes a ready owner in the native phone stream."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from
from .native_document_test_inputs import begin_call, drain_tasks, register_documents
import asyncio
import json
from copy import deepcopy

import pytest

from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_queue_call_ha import queue_lab as queue_lab, wait_until
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_phone_monitor_ha import subscribe

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_public_park_commits_installed_application_before_phone_monitor_delivery(queue_lab, tmp_path, hass_admin_user):
    runtime = queue_lab
    operator = PhoneEndpoint(
        endpoint_id="parking-ready-operator", username="parking-ready-operator",
        name="Operator", device_id="parking-ready-operator-device",
        kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "dtmf"}),
    )
    runtime.runtime.endpoints.register(operator)
    runtime.roster.append(RosterEntry(operator.username, name=operator.name,
        metadata={"local_ha": True, "endpoint_id": operator.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    context = await register_documents(runtime, (operator,), hass_admin_user,
        ("parking-ready-client",))
    retained_id = "bedroom0"
    retained = runtime.runtime.endpoints.update(retained_id, device_id="parking-ready-retained-device")
    entities = []
    for identity in (operator.endpoint_id, retained_id, "source"):
        entity = "sensor." + identity.replace("-", "_")
        endpoint = runtime.runtime.endpoints.require(identity)
        runtime.runtime.endpoints.update(identity, entity_ids=(*endpoint.entity_ids, entity))
        entities.append(entity)
    connection = subscribe(runtime.hass, *entities)
    pickup_watcher = None
    tasks = []
    try:
        session, _document, command = await begin_call(runtime, operator, retained_id,
            "parking-ready-client", context, tasks)
        await command
        call_id = session.call_id
        await wait_until(lambda: session.state == "in_call")
        generation = session.generation
        original_client = sip_calls.sip_client_for(runtime.calls, runtime.calls.bridge_link_for(call_id))
        original_dialog = original_client.dialog
        original_dialog_ids = original_client.dialog_ids
        result = await runtime.hass.services.async_call("voip_stack", "park", {
            "device_id": operator.device_id, "call_id": call_id,
        }, blocking=True, return_response=True, context=context)
        fresh = await runtime.hass.services.async_call("voip_stack", "get_phone_state", {
            "device_id": retained.device_id,
        }, blocking=True, return_response=True)
        current = {}
        for _msg_id, event in connection.events:
            if event["kind"] == "snapshot":
                current.clear()
            current.update((phone["endpoint_id"], phone) for phone in event.get("phones", []))
            for identity in event.get("removed", []):
                current.pop(identity, None)
        application = runtime.calls.resource_for(call_id, "parking")
        owner = {
            "owner": session.owner,
            "generation": session.generation,
            "phase": str(session.phase),
            "claims": dict(session.endpoint_claims),
            "source_endpoint_id": session.metadata.get("source_endpoint_id"),
            "dest_endpoint_id": session.metadata.get("dest_endpoint_id"),
            "application_installed": application is not None,
            "application_answered": application.answered if application else None,
            "application_contact": application.contact.display_name if application else None,
            "slot": application.parked.slot if application else None,
            "same_wire_dialog": original_client.dialog is original_dialog,
        }
        witness = {"park_result": result, "fresh_get_phone_state": fresh,
            "monitor_phone": current[retained_id], "owner": owner,
            "monitor_events": deepcopy(connection.events)}
        (tmp_path / "parking-ready-witness.json").write_text(json.dumps(witness, indent=2) + "\n")
        assert session.generation == generation and original_client.dialog is original_dialog
        assert owner["owner"] == "parking" and owner["application_installed"]
        assert owner["application_answered"] and owner["claims"] == {retained_id: "destination"}
        expected = "Parking " + result["slot"]
        assert fresh["state"] == "in_call"
        assert fresh["calls"][0]["peer_name"] == expected
        assert fresh["calls"][0]["peer_endpoint_id"] == ""
        assert current[retained_id]["state"] == "in_call"
        assert current[retained_id]["calls"][0]["peer_name"] == expected
        assert current[retained_id]["calls"][0]["peer_endpoint_id"] == ""
        picker = runtime.runtime.endpoints.require("source")
        caller, _audio = await runtime.caller()
        pickup_state = await caller.invite(target=result["slot"], remote_host="127.0.0.1",
            remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3)
        if pickup_state == "ringing":
            pickup_state = await caller.wait_for_final(timeout=3)
        assert pickup_state == "in_call"
        pickup_watcher = asyncio.create_task(caller.wait_for_dialog_termination())
        recovered = await runtime.hass.services.async_call("voip_stack", "get_phone_state", {
            "device_id": retained.device_id,
        }, blocking=True, return_response=True)
        current.clear()
        for _msg_id, event in connection.events:
            if event["kind"] == "snapshot":
                current.clear()
            current.update((phone["endpoint_id"], phone) for phone in event.get("phones", []))
            for identity in event.get("removed", []):
                current.pop(identity, None)
        witness["after_pickup"] = {"fresh": recovered, "monitor": current[retained_id],
            "owner": session.owner, "generation": session.generation,
            "claims": dict(session.endpoint_claims), "same_wire_dialog_ids": original_client.dialog_ids == original_dialog_ids}
        (tmp_path / "parking-ready-witness.json").write_text(json.dumps(witness, indent=2) + "\n")
        assert session.generation == generation and original_client.dialog_ids == original_dialog_ids
        assert session.control.application is None
        session.control.require_current()
        assert runtime.calls.resource_for(call_id, "parking") is None
        connection_owner = runtime.calls.resource_for(call_id, "relay")
        assert connection_owner.connected
        assert session.participants.source_endpoint_id == retained_id
        assert session.participants.dest_endpoint_id == picker.endpoint_id
        for phone in (recovered, current[retained_id]):
            assert phone["state"] == "in_call"
            assert phone["calls"][0]["peer_endpoint_id"] == picker.endpoint_id
            assert phone["calls"][0]["peer_name"] == picker.name
    finally:
        connection.subscriptions.pop(20)()
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        if pickup_watcher is not None:
            pickup_watcher.cancel()
            await asyncio.gather(pickup_watcher, return_exceptions=True)
        await drain_tasks(tasks)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
