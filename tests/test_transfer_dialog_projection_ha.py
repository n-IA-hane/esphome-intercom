"""Retained direct SIP ownership remains visible while a card transfer rings."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

from .native_document_test_inputs import answer_call, begin_call, drain_tasks, register_documents
import asyncio
import json
from dataclasses import asdict, replace
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.presentation.phone_state import phone_states, phone_state_dto
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_queue_call_ha import queue_lab as queue_lab, wait_until
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_phone_monitor_ha import subscribe
import pytest

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("outcome", ["answer", "decline", "cancel"])
@pytest.mark.parametrize("witness", ["identity", "retained-dialog"])
async def test_pending_card_transfer_projects_existing_retained_dialog(
    queue_lab, monkeypatch, tmp_path, outcome, witness, hass_admin_user
):
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot_all

    runtime = queue_lab
    operator = PhoneEndpoint(
        endpoint_id="projection-operator",
        username="projection-operator",
        name="Operator card",
        extension="1101",
        device_id="projection-operator-device",
        kind=EndpointKind.BROWSER,
        availability="available",
        capabilities=frozenset({"audio", "dtmf"}),
    )
    recipient = PhoneEndpoint(
        endpoint_id="projection-recipient",
        username="projection-recipient",
        name="Target",
        extension="1102",
        device_id="projection-recipient-device",
        kind=EndpointKind.BROWSER,
        availability="available",
        capabilities=frozenset({"audio", "dtmf"}),
    )
    for endpoint in (operator, recipient):
        runtime.runtime.endpoints.register(endpoint)
        runtime.roster.append(
            RosterEntry(
                endpoint.username,
                name=endpoint.name,
                metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id},
            )
        )
    context = await register_documents(runtime, (operator, recipient), hass_admin_user,
        ("projection-operator-client", "projection-recipient-client"))
    runtime.runtime.endpoints.update("bedroom0", name="Hall phone", extension="1103")
    runtime.roster[:] = [
        replace(row, name="Hall phone", extension="1103")
        if row.id == "bedroom0"
        else row
        for row in runtime.roster
    ]
    runtime.runtime.directory.replace(runtime.roster)
    entities = []
    for identity in (operator.endpoint_id, recipient.endpoint_id, "bedroom0"):
        entity = "sensor.projection_" + identity.replace("-", "_")
        endpoint = runtime.runtime.endpoints.require(identity)
        runtime.runtime.endpoints.update(identity, entity_ids=(*endpoint.entity_ids, entity))
        entities.append(entity)
    connection = subscribe(runtime.hass, *entities)
    current = {}

    def stream():
        for _msg_id, event in connection.events:
            if event["kind"] == "snapshot":
                current.clear()
            for phone in event.get("phones", []):
                current[phone["endpoint_id"]] = phone
            for identity in event.get("removed", []):
                current.pop(identity, None)
        return dict(current)

    records = {}

    def observe(label):
        fresh = {
            key: phone_state_dto(value, peer_readable=lambda _: True)
            for key, value in phone_states(runtime.hass).items()
        }
        records[label] = {
            "fresh": fresh,
            "stream": stream(),
            "dialogs": {
                key: [asdict(x) for x in value]
                for key, value in snapshot_all(runtime.runtime).items()
            },
            "events": connection.events,
        }
        (tmp_path / "projection-witness.json").write_text(
            json.dumps(records, indent=2) + "\n"
        )
        return fresh

    original_receive = runtime.phones[0].datagram_received

    def receive(raw, address):
        message = sip.parse_message(raw)
        if message.method == "REFER":
            runtime.phones[0].transport.sendto(
                sip.build_uas_response(message, 405, "Method Not Allowed"), address
            )
        else:
            original_receive(raw, address)

    monkeypatch.setattr(runtime.phones[0], "datagram_received", receive)
    transfer = None
    tasks = []
    try:
        session, _document, command = await begin_call(runtime, operator, "bedroom0",
            "projection-operator-client", context, tasks)
        await command
        call_id = session.call_id
        await wait_until(lambda: session.state == "in_call")
        original_client = sip_calls.sip_client_for(runtime.calls, runtime.calls.bridge_link_for(call_id))
        original_dialog = original_client.dialog
        before = observe("original")
        assert before["bedroom0"]["state"] == "in_call"
        transfer = asyncio.create_task(
            runtime.hass.services.async_call(
                "voip_stack",
                "transfer",
                {
                    "device_id": operator.device_id,
                    "call_id": call_id,
                    "destination": recipient.username,
                },
                blocking=True,
                return_response=True,
                context=context,
            )
        )
        tasks.append(transfer)
        await wait_until(
            lambda: (
                runtime.runtime.browser_phone_states.get(recipient.endpoint_id, {}).get("state")
                == "ringing"
            )
        )
        await asyncio.sleep(0)
        pending = observe("pending")
        assert session.metadata["source_endpoint_id"] == operator.endpoint_id
        assert original_client.dialog is original_dialog
        for source in (pending, stream()):
            if witness == "identity":
                target = source[recipient.endpoint_id]["calls"][0]
                assert (target["peer_endpoint_id"], target["peer_name"]) == (
                    "bedroom0",
                    "Hall phone",
                )
                caller = source[operator.endpoint_id]["calls"][0]
                assert (caller["peer_endpoint_id"], caller["peer_name"]) == (
                    "bedroom0",
                    "Hall phone",
                )
            else:
                retained = source["bedroom0"]
                assert retained["state"] == "in_call" and len(retained["calls"]) == 1
                assert retained["calls"][0]["peer_endpoint_id"] == operator.endpoint_id
                assert retained["calls"][0]["peer_name"] == operator.name
        if outcome == "cancel":
            transfer.cancel()
            await asyncio.gather(transfer, return_exceptions=True)
        elif outcome == "decline":
            await runtime.hass.services.async_call(
                "voip_stack",
                "decline",
                {"device_id": recipient.device_id, "call_id": call_id},
                blocking=True, context=context,
            )
            response = await asyncio.wait_for(transfer, 8)
            assert not response["success"]
        else:
            await answer_call(runtime, session, recipient, "projection-recipient-client",
                context, tasks)
            response = await asyncio.wait_for(transfer, 8)
            assert response["success"]
        await asyncio.sleep(0)
        after = observe(outcome)
        assert original_client.dialog is original_dialog
        for source in (after, stream()):
            retained = source["bedroom0"]
            assert retained["state"] == "in_call"
            expected = recipient if outcome == "answer" else operator
            assert retained["calls"][0]["peer_endpoint_id"] == expected.endpoint_id
            assert retained["calls"][0]["peer_name"] == expected.name
            partner = source[expected.endpoint_id]
            assert partner["state"] == "in_call"
            assert partner["calls"][0]["peer_endpoint_id"] == "bedroom0"
            assert partner["calls"][0]["peer_name"] == "Hall phone"
            unused = source[
                operator.endpoint_id if outcome == "answer" else recipient.endpoint_id
            ]
            assert unused["state"] == "idle" and not unused["calls"]
        owner_endpoint = recipient if outcome == "answer" else operator
        await runtime.hass.services.async_call(
            "voip_stack",
            "hangup",
            {"device_id": owner_endpoint.device_id, "call_id": call_id},
            blocking=True, context=context,
        )
        await wait_until(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        observe("cleanup")
    finally:
        connection.subscriptions.pop(20)()
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(
                    session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup")
                )
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_parked_retained_sip_peer_projects_current_parking_application(
    queue_lab, tmp_path, hass_admin_user
):
    runtime = queue_lab
    operator = PhoneEndpoint(
        endpoint_id="parking-projection-operator",
        username="parking-projection-operator",
        name="Operator card",
        device_id="parking-projection-device",
        kind=EndpointKind.BROWSER,
        availability="available",
        capabilities=frozenset({"audio", "dtmf"}),
    )
    runtime.runtime.endpoints.register(operator)
    runtime.roster.append(
        RosterEntry(
            operator.username,
            name=operator.name,
            metadata={"local_ha": True, "endpoint_id": operator.endpoint_id},
        )
    )
    runtime.runtime.directory.replace(runtime.roster)
    context = await register_documents(runtime, (operator,), hass_admin_user,
        ("parking-projection-client",))
    tasks = []
    try:
        session, _document, command = await begin_call(runtime, operator, "bedroom0",
            "parking-projection-client", context, tasks)
        await command
        call_id = session.call_id
        await wait_until(lambda: session.state == "in_call")
        response = await runtime.hass.services.async_call(
            "voip_stack",
            "park",
            {"device_id": operator.device_id, "call_id": call_id},
            blocking=True, context=context,
            return_response=True,
        )
        expected = "Parking " + response["slot"]
        actual = phone_states(runtime.hass)
        (tmp_path / "parking-projection.json").write_text(
            json.dumps(actual, indent=2) + "\n"
        )
        assert actual[operator.endpoint_id]["state"] == "idle"
        retained = actual["bedroom0"]
        assert retained["state"] == "in_call"
        assert retained["calls"][0]["peer_endpoint_id"] == ""
        assert retained["calls"][0]["peer_name"] == expected
    finally:
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(
                    session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup")
                )
        await drain_tasks(tasks)
