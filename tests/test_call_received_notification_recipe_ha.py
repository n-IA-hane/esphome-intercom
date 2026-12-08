"""The documented notification recipe receives one canonical incoming account."""

from copy import deepcopy
import asyncio
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from homeassistant.setup import async_setup_component
import pytest
import yaml
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.ha.automation.automation_context import current_execution
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.trigger import VoipCallTrigger
from .terminal_test_inputs import legacy_intent_from
from .test_group_configuration_native_ha import add_account
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
)
from .test_popup_closed_app_receiver_ha import (
    closed_popup_receiver as closed_popup_receiver,
    canonical_browser as canonical_browser,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
    lab as lab,
)
from .test_browser_logical_availability_ha import public_phone, end_call, resources

pytestmark = pytest.mark.ha


def documented_notification_recipe():
    guide = (Path(__file__).resolve().parents[1] / "docs/AUTOMATION_DIALPLAN.md").read_text()
    section = guide.split("## Actionable doorbell notification\n", 1)[1]
    return yaml.safe_load(re.search(r"```yaml\n(.*?)\n```", section, re.S)[1])


def substitute_notify_action(configured):
    for branch in configured["actions"][0]["choose"]:
        branch["sequence"][0]["action"] = "notify.mobile_app_recipe_receiver"


@pytest.mark.parametrize("receiver", ["Home phone", "Reception @ 100%"])
async def test_exact_documented_recipe_notifies_once_with_canonical_receiving_account(
    phone_lab, receiver, tmp_path, record_property,
):
    lab = phone_lab
    _row, device = add_account(lab, receiver, extension="301")
    legacy = "browser:legacy-receiver"
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "legacy_phone_references": {legacy: receiver}})
    session = lab.runtime.sip.upsert("documented-notification-call", state="ringing",
        owner="router", caller="Front Door", callee=receiver, dest_endpoint_id=receiver)
    await lab.hass.async_block_till_done()
    notices = []
    executions = []

    async def notify(call):
        notices.append(deepcopy(dict(call.data)))
        execution = current_execution.get()
        executions.append(deepcopy(execution.snapshot) if execution is not None else None)

    lab.hass.services.async_register("notify", "mobile_app_recipe_receiver", notify)
    configured = documented_notification_recipe()
    configured["id"] = "documented_call_received_account"
    # These are precisely the user substitutions required by the recipe.
    configured["triggers"][0]["options"]["destination"] = receiver
    substitute_notify_action(configured)
    assert await async_setup_component(lab.hass, "automation", {"automation": [configured]})
    await lab.hass.async_block_till_done()
    raw = []
    detach = lab.hass.bus.async_listen(CALL_EVENT, lambda event: raw.append(dict(event.data)))
    common = {"call_id": session.call_id, "generation": session.generation,
        "state": "ringing", "sip_state": "ringing", "event_type": "ringing",
        "direction": "incoming", "caller": "Front Door", "callee": receiver,
        "target": receiver, "source_endpoint_id": "front-door-account",
        "source_account_username": "front-door-account", "route_history": []}
    ingress = {**common, "scope": "sip_bridge", "sequence": 2, "route_kind": "group"}
    recipient = {**common, "scope": "session", "event_type": "account_offered", "dest_account_username": receiver, "sequence": 7, "route_kind": "direct",
        "role": "callee", "endpoint_id": legacy, "target_endpoint_id": legacy,
        "account_username": receiver, "target_account_username": receiver,
        "target_account_device_id": device.id}
    try:
        # Two actual native HA bus deliveries reproduce the distinct ingress and
        # recipient projections from one Call, without changing either payload.
        lab.hass.bus.async_fire(CALL_EVENT, ingress)
        await lab.hass.async_block_till_done()
        lab.hass.bus.async_fire(CALL_EVENT, recipient)
        await lab.hass.async_block_till_done()
        witness = {"receiver": receiver, "notifications": notices,
            "decoded_queries": [parse_qs(urlsplit(n["data"]["actions"][0]["uri"]).query,
                keep_blank_values=True) for n in notices], "raw_scopes": raw}
        (tmp_path / "documented-notification-witness.json").write_text(
            json.dumps(witness, indent=2) + "\n")
        record_property("documented_notification_witness", json.dumps(witness))
        assert len(notices) == 1, witness
        action, = notices[0]["data"]["actions"]
        assert action["action"] == "URI" and action["title"] == "Answer"
        assert urlsplit(action["uri"]).path == "/"
        assert parse_qs(urlsplit(action["uri"]).query) == {
            "voip_answer": ["1"],
        }
        assert executions[0]["endpoint_id"] == receiver
        assert executions[0]["call_id"] == session.call_id
        assert executions[0]["generation"] == session.generation
        assert raw == [ingress, recipient]
        assert "endpoint_id" not in raw[0] and raw[1]["endpoint_id"] == legacy
        lab.hass.bus.async_fire(CALL_EVENT, {**recipient, "sequence": 8})
        await lab.hass.async_block_till_done()
        assert len(notices) == 1
        # Forwarding changes the final destination; the recipe deliberately
        # leaves its ended trigger unfiltered and clears the original tag.
        lab.runtime.sip.record_route(session.call_id, action="forward", destination="Other destination")
        lab.runtime.sip.transition(session.call_id, callee="Other destination")
        await lab.runtime.sip.request_termination(session.call_id,
            legacy_intent_from(TerminationIntent, "test_done"))
        context = lab.runtime.sip.event_context(session.call_id)
        lab.hass.bus.async_fire(CALL_EVENT, {**common, "scope": "session", "state": "idle",
            "event_type": "ended", "callee": "Other destination", "sequence": context.sequence})
        await lab.hass.async_block_till_done()
        assert len(notices) == 2
        assert notices[1]["message"] == "clear_notification"
        assert notices[0]["data"]["tag"] == notices[1]["data"]["tag"] == "voip_" + session.call_id
    finally:
        detach()
        await lab.runtime.sip.shutdown()


async def test_receiving_occurrence_allows_forward_return_and_new_generation(phone_lab):
    lab = phone_lab
    add_account(lab, "Lobby", extension="301")
    add_account(lab, "Office", extension="302")
    session = lab.runtime.sip.upsert("returning-call", state="ringing", owner="router",
        caller="Front Door", callee="Lobby", dest_endpoint_id="Lobby")
    seen = []

    def run(payload, *_args):
        seen.append(dict(payload["call"]))
        done = lab.hass.loop.create_future()
        done.set_result(None)
        return done

    subject = VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
        options={"destination": "Lobby"}))
    remove = await subject.async_attach_runner(run)

    async def publish(account, sequence, generation=None):
        lab.hass.bus.async_fire(CALL_EVENT, {"call_id": session.call_id,
            "generation": generation if generation is not None else session.generation,
            "scope": "session", "direction": "incoming", "role": "callee",
            "event_type": "account_offered", "state": "ringing", "sequence": sequence, "dest_account_username": account,
            "caller": "Front Door", "callee": account, "account_username": account,
            "target_account_username": account, "endpoint_id": "browser:legacy"})
        await lab.hass.async_block_till_done()

    try:
        await publish("Lobby", 2)
        await publish("Lobby", 7)
        assert len(seen) == 1 and seen[0]["endpoint_id"] == "Lobby"
        lab.runtime.sip.record_route(session.call_id, action="forward", destination="Office")
        lab.runtime.sip.transition(session.call_id, callee="Office", dest_endpoint_id="Office")
        await publish("Office", 10)
        assert len(seen) == 1
        lab.runtime.sip.record_route(session.call_id, action="forward", destination="Lobby")
        lab.runtime.sip.transition(session.call_id, callee="Lobby", dest_endpoint_id="Lobby")
        await publish("Lobby", 12)
        await publish("Lobby", 13)
        assert len(seen) == 2
        previous_generation = session.generation
        await lab.runtime.sip.request_termination(session.call_id,
            legacy_intent_from(TerminationIntent, "test_done"))
        session = lab.runtime.sip.upsert("returning-call", state="ringing", owner="router",
            caller="Front Door", callee="Lobby", dest_endpoint_id="Lobby")
        assert session.generation > previous_generation
        # A registry ringing update has no recipient launch in this generation.
        await lab.hass.async_block_till_done()
        assert len(seen) == 2
        await publish("Lobby", 2, previous_generation)
        assert len(seen) == 2
        await publish("Lobby", 2)
        assert len(seen) == 3
    finally:
        remove()
        await lab.runtime.sip.shutdown()


async def test_connected_trigger_keeps_legacy_raw_endpoint_surface(phone_lab):
    lab = phone_lab
    add_account(lab, "Receiving account", extension="301")
    session = lab.runtime.sip.upsert("connected-event", state="in_call", owner="router",
        caller="Front Door", callee="Receiving account", dest_endpoint_id="Receiving account")
    seen = []

    def run(payload, *_args):
        seen.append(payload["call"]["endpoint_id"])
        done = lab.hass.loop.create_future()
        done.set_result(None)
        return done

    remove = await VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_connected",
        options={})).async_attach_runner(run)
    try:
        lab.hass.bus.async_fire(CALL_EVENT, {"call_id": session.call_id,
            "generation": session.generation, "sequence": session.event_context.sequence,
            "scope": "session", "direction": "incoming", "event_type": "connected",
            "state": "in_call", "callee": "Receiving account", "account_username": "Receiving account",
            "target_account_username": "Receiving account", "endpoint_id": "browser:legacy"})
        await lab.hass.async_block_till_done()
        assert seen == ["browser:legacy"]
    finally:
        remove()
        await lab.runtime.sip.shutdown()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 8}], indirect=True)
async def test_real_sip_recipient_runs_exact_notification_recipe_once(
    closed_popup_receiver, registered_phones,
):
    import asyncio

    lab = closed_popup_receiver
    caller = registered_phones[0]
    notices = []
    executions = []

    async def notify(call):
        notices.append(deepcopy(dict(call.data)))
        execution = current_execution.get()
        executions.append(deepcopy(execution.snapshot) if execution is not None else None)

    lab.hass.services.async_register("notify", "mobile_app_recipe_receiver", notify)
    configured = documented_notification_recipe()
    configured["id"] = "sip_documented_notification"
    configured["triggers"][0]["options"]["destination"] = lab.browser_endpoint_id
    configured["triggers"][0]["options"]["caller"] = lab.runtime.endpoints.require("transfer_a").name
    substitute_notify_action(configured)
    assert await async_setup_component(lab.hass, "automation", {"automation": [configured]})
    await lab.hass.async_block_till_done()
    try:
        assert lab.runtime.browser_documents.count(lab.browser_endpoint_id) == 0
        await asyncio.to_thread(caller.command,
            f'/dial sip:221@127.0.0.1:{lab.runtime.transport_config["sip_port"]}')
        async with asyncio.timeout(4):
            while not notices:
                await asyncio.sleep(.01)
        await lab.hass.async_block_till_done()
        phone = await public_phone(lab)
        assert phone["state"] == "ringing"
        assert len(notices) == 1
        uri = notices[0]["data"]["actions"][0]["uri"]
        assert parse_qs(urlsplit(uri).query) == {
            "voip_answer": ["1"],
        }
        assert executions[0]["endpoint_id"] == lab.browser_endpoint_id
        assert executions[0]["call_id"] == phone["calls"][0]["call_id"]
        assert lab.runtime.browser_documents.count(lab.browser_endpoint_id) == 0
        assert "Call established" not in caller.read()
    finally:
        await end_call(lab, caller)
        assert resources(lab)["call_scoped_quiescent"]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": ("transfer_b",)}, {}],
                         ids=["manual-answer", "auto-answer"], indirect=True)
async def test_registered_sip_only_recipient_notifies_once_without_frontend(
    trunks, registered_phones, tmp_path,
):
    import asyncio

    lab = trunks
    caller, recipient, _other = registered_phones
    target = lab.runtime.endpoints.require("transfer_b")
    notices, executions, events = [], [], []

    async def notify(call):
        notices.append(deepcopy(dict(call.data)))
        execution = current_execution.get()
        executions.append(deepcopy(execution.snapshot) if execution else None)

    lab.hass.services.async_register("notify", "mobile_app_recipe_receiver", notify)
    configured = documented_notification_recipe()
    configured["id"] = "sip_only_documented_notification"
    configured["triggers"][0]["options"]["destination"] = target.username
    configured["triggers"][0]["options"]["caller"] = lab.runtime.endpoints.require("transfer_a").name
    substitute_notify_action(configured)
    assert await async_setup_component(lab.hass, "automation", {"automation": [configured]})
    await lab.hass.async_block_till_done()
    remove = lab.hass.bus.async_listen(CALL_EVENT, lambda event: events.append(dict(event.data)))
    try:
        assert lab.runtime.browser_documents.count(target.endpoint_id) == 0
        assert not (lab.runtime.ha_bindings
            and lab.runtime.ha_bindings.has_popup_binding(target.endpoint_id))
        await asyncio.to_thread(caller.command, "/dial transfer_b")
        async with asyncio.timeout(4):
            while not any(text in recipient.read() for text in ("Incoming call", "Call established")):
                await asyncio.sleep(.01)
        await lab.hass.async_block_till_done()
        (tmp_path / "sip-only-notification-witness.json").write_text(json.dumps({
            "recipient_received_real_INVITE": True, "target_username": target.username,
            "browser_documents": lab.runtime.browser_documents.count(target.endpoint_id),
            "notifications": notices, "executions": executions, "raw_events": events,
        }, indent=2) + "\n")
        assert len(notices) == 1
        assert executions[0]["endpoint_id"] == target.username
        assert executions[0]["call_id"]
        assert notices[0]["data"]["actions"][0]["uri"] == "/?voip_answer=1"
        assert lab.runtime.browser_documents.count(target.endpoint_id) == 0
    finally:
        remove()
        await end_call(lab, caller)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("forward", [False, True])
async def test_browser_call_to_registered_sip_account_receives_once(
    canonical_browser, registered_phones, hass_ws_client, tmp_path, forward,
):
    from homeassistant.core import callback
    from homeassistant.helpers.script import Script
    from .document_media_test_inputs import connected_document, document_context
    from .test_browser_logical_availability_ha import open_browser_ws, ws_request

    lab = canonical_browser
    target = lab.runtime.endpoints.require("transfer_b")
    received, events = [], []
    script = Script(lab.hass, [{"action": "voip_stack.forward",
        "data": {"destination": "transfer_c"}}], "Forward receiving SIP account", "automation")
    runs = []

    def run(payload, _description, context):
        received.append(dict(payload["call"]))
        if forward:
            task = lab.hass.async_create_task(script.async_run({"trigger": payload}, context))
            runs.append(task)
            return task
        done = lab.hass.loop.create_future()
        done.set_result(None)
        return done

    @callback
    def observed(event):
        events.append(dict(event.data))

    subject = VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
        options={"destination": target.username}))
    detach = await subject.async_attach_runner(run)
    remove = lab.hass.bus.async_listen(CALL_EVENT, observed)
    client = await open_browser_ws(lab, hass_ws_client)
    document = "browser-to-sip-receiving-account"
    await ws_request(client, "voip_stack/subscribe_browser_terminal",
        endpoint_id=lab.browser_endpoint_id, document_id=document, connection_epoch=1)
    command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
        "device_id": "browser-casa", "destination": target.username, "media_client_id": document,
    }, blocking=True, return_response=True,
        context=document_context(lab.runtime, lab.browser_endpoint_id, document)))
    call_id = ""
    try:
        async with connected_document(lab, lab.browser_endpoint_id, document, command=command):
            reply = await command
            call_id = reply["call"]["call_id"]
            await asyncio.to_thread(registered_phones[2 if forward else 1].wait_for, "Call established", 4)
            if runs:
                await asyncio.gather(*runs)
            await lab.hass.async_block_till_done()
            (tmp_path / "browser-to-sip-received.json").write_text(json.dumps({
                "events": events, "executions": received,
            }, indent=2) + "\n")
            assert len(received) == 1, events
            assert received[0]["dest_account_username"] == target.username
    finally:
        if call_id:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "browser-casa", "call_id": call_id,
            }, blocking=True)
        await client.close()
        detach()
        remove()


async def test_interleaved_receiving_accounts_each_notify_once_per_route(phone_lab):
    lab = phone_lab
    for name in ("Lobby", "Office"):
        add_account(lab, name)
    session = lab.runtime.sip.upsert("fork-receiver-call", state="ringing", owner="router",
        caller="Front Door", callee="Reception group")
    seen = []

    def run(payload, *_args):
        seen.append(payload["call"]["endpoint_id"])
        done = lab.hass.loop.create_future()
        done.set_result(None)
        return done

    remove = await VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
        options={})).async_attach_runner(run)

    async def publish(account, sequence):
        lab.hass.bus.async_fire(CALL_EVENT, {"call_id": session.call_id,
            "generation": session.generation, "scope": "session", "direction": "incoming",
            "role": "callee", "state": "ringing", "event_type": "account_offered", "sequence": sequence,
            "dest_account_username": account,
            "callee": account, "route_kind": "group", "account_username": account,
            "target_account_username": account, "endpoint_id": "browser:legacy-" + account})
        await lab.hass.async_block_till_done()

    try:
        await publish("Lobby", 2)
        await publish("Office", 3)
        await publish("Lobby", 4)
        await publish("Office", 5)
        assert seen == ["Lobby", "Office"]
        lab.runtime.sip.record_route(session.call_id, action="forward", destination="Lobby")
        await publish("Lobby", 6)
        await publish("Lobby", 7)
        assert seen == ["Lobby", "Office", "Lobby"]
    finally:
        remove()
        await lab.runtime.sip.shutdown()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("forward", [False, True])
async def test_real_direct_recipient_without_account_plan(trunks, registered_phones, tmp_path, forward):
    from homeassistant.core import callback
    from homeassistant.helpers.script import Script
    from custom_components.voip_stack.ha.runtime.entry import integration_services
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries
    from custom_components.voip_stack.ha.composition.routing.endpoint_routing import ha_router_decision
    from custom_components.voip_stack.ha.directory.account_dialing import account_dial_decision
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind, EndpointAvailability
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    lab = trunks
    caller, recipient, _ = registered_phones
    registrar = integration_services(lab.hass).get("registrar")
    contact = registrar.registered_contacts("transfer_b")[0].contact_uri
    account = "direct-recipient"
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=account, username=account,
        name=account, kind=EndpointKind.SIP_ACCOUNT, availability=EndpointAvailability.AVAILABLE))
    row = RosterEntry(account, name=account, sip_uri=contact,
        metadata={"endpoint_id": account})
    store_manual_roster_entries(lab.hass, [row])
    lab.roster.append(row)
    lab.runtime.directory.replace(lab.roster)
    decision = ha_router_decision(lab.hass, account, lab.roster, source_endpoint_id="transfer_a")
    selected = account_dial_decision(lab.hass, decision, all_transports=True)
    assert selected.entry.reference.endpoint_id == account
    assert selected.account is None
    assert not registrar.registered_contacts(account)
    assert lab.runtime.browser_documents.count(account) == 0
    events, executions = [], []

    script = Script(lab.hass, [{"action": "voip_stack.forward",
        "data": {"destination": "transfer_c"}}], "Forward direct SIP recipient", "automation")
    runs = []

    def run(payload, _description, context):
        executions.append(dict(payload["call"]))
        if forward:
            task = lab.hass.async_create_task(script.async_run({"trigger": payload}, context))
            runs.append(task)
            return task
        done = lab.hass.loop.create_future()
        done.set_result(None)
        return done

    remove = await VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
        options={"destination": account})).async_attach_runner(run)
    @callback
    def observed(event):
        events.append(dict(event.data))

    detach = lab.hass.bus.async_listen(CALL_EVENT, observed)
    try:
        await asyncio.to_thread(caller.command, "/dial " + account)
        await asyncio.to_thread(recipient.wait_for, "Incoming call", 4)
        if forward:
            await asyncio.to_thread(registered_phones[2].wait_for, "Call established", 4)
            await asyncio.gather(*runs)
        await lab.hass.async_block_till_done()
        witness = {"target": account, "decision_account": None, "uri": contact,
            "recipient_received_INVITE": True, "executions": executions, "events": events}
        (tmp_path / "direct-recipient-witness.json").write_text(json.dumps(witness, indent=2) + "\n")
        assert len(executions) == 1, witness
        assert executions[0]["endpoint_id"] == account
        assert executions[0]["direction"] == "incoming"
    finally:
        detach()
        remove()
        await end_call(lab, caller)
    assert resources(lab)["call_scoped_quiescent"]
