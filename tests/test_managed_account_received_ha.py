"""Receive a native account-device trigger for an ESP-associated registered SIP account."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
import json

import pytest
from homeassistant.core import callback
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.automation.automation_context import current_execution
from custom_components.voip_stack.ha.configuration.account_references import ha_account_username
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind
from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
from .test_forward_admission_owner_ha import admission_lab as admission_lab
from .test_trunk_route_outcomes_ha import incoming, invite
from .document_media_test_inputs import connected_document, document_context
from .test_browser_logical_availability_ha import end_call, open_browser_ws, resources, ws_request
from .test_popup_closed_app_receiver_ha import (
    canonical_browser as canonical_browser, logical_browser as logical_browser,
    registered_phones as registered_phones, trunks as trunks, lab as lab,
)

pytestmark = pytest.mark.ha


def attach_hardware(lab, username):
    entry = config_entry(lab.hass)
    origin = MockConfigEntry(domain="esphome", title="Managed desk phone", data={})
    origin.add_to_hass(lab.hass)
    device_registry = dr.async_get(lab.hass)
    hardware = device_registry.async_get_or_create(config_entry_id=origin.entry_id,
        identifiers={("esphome", f"fixture-{username}")}, name="Managed desk phone")
    registry = lab.runtime.endpoints
    previous = registry.require(username)
    row = next((item for item in entry.subentries.values()
                if item.subentry_type == "phone" and item.data.get("username") == username), None)
    if row is None:
        row = ConfigSubentry(subentry_type="phone", title=username, unique_id=f"phone:{username}",
            data={"name": username, "kind": "sip_account", "username": username, "password": "isolated-test-only"})
        lab.hass.config_entries.async_add_subentry(entry, row)
    lab.hass.config_entries.async_update_subentry(entry, row, data={**row.data,
        "device_id": hardware.id, "origin_entry_id": origin.entry_id, "managed_esphome": True})
    registry.subentry_ids[username] = row.subentry_id
    current = endpoint_from_subentry(entry, row)
    registry.upsert(replace(current, availability=previous.availability))
    account = async_ensure_endpoint_device(lab.hass, entry, registry.require(username), registry)
    target = registry.require(username)
    assert target.kind is EndpointKind.SIP_ACCOUNT and target.supports_ha_client
    assert target.device_id == hardware.id and target.account_device_id == account.id != hardware.id
    assert account.config_subentry_id == row.subentry_id
    assert ha_account_username(lab.hass, account.id) == ha_account_username(lab.hass, hardware.id) == username
    return hardware, account


async def collect_automation_runs(lab, username, hardware, account, *, forward, runs, events, group):
    @callback
    def observe(event):
        events.append(dict(event.data))

    async def record(call):
        runs.append((call.data["selector"], dict(current_execution.get().snapshot)))

    selectors = {"account": {"destination_account": account.id}}
    if group:
        selectors.update(group={"destination": group["name"]}, extension={"destination": group["extension"]})
    if not forward:
        selectors.update(name={"destination": username}, hardware={"destination_account": hardware.id})
    lab.hass.services.async_register("test", "record_receiving", record)
    configs = []
    for label, options in selectors.items():
        actions = [{"action": "test.record_receiving", "data": {"selector": label}}]
        if forward and label == "account":
            actions.append({"action": "voip_stack.forward", "data": {"destination": "transfer_c"}})
        configs.append({"id": "managed_received_" + label, "triggers": [
            {"trigger": "voip_stack.call_received", "options": options}], "actions": actions})
    assert await async_setup_component(lab.hass, "automation", {"automation": configs})
    await lab.hass.async_block_till_done()
    enabled = {state.attributes.get("id") for state in lab.hass.states.async_all("automation") if state.state == "on"}
    assert {"managed_received_" + label for label in selectors} <= enabled
    return selectors, lab.hass.bus.async_listen(CALL_EVENT, observe)


def set_esp_responses(target, mode, responses, monkeypatch):
    from custom_components.voip_stack.core import sip

    target.auto_answer = mode != "forward-before-final"
    respond = target.respond

    def send(request, address, status, body=b""):
        if request.method == "INVITE":
            if status == 180 and mode != "ringing-then-ok":
                if mode != "progress-then-ok":
                    responses.append(100)
                    target.transport.sendto(sip.build_uas_response(request, 100, "Trying"), address)
                return
            if status == 200 and mode == "progress-then-ok":
                host, port = target.transport.get_extra_info("sockname")
                target.transport.sendto(sip.build_uas_response(request, 183, "Session Progress",
                    to_tag="bedroom", contact_uri=f"sip:bedroom@{host}:{port}", body=body,
                    extra_headers=(("Content-Type", "application/sdp"),)), address)
                responses.append(183)
            responses.append(status)
        return respond(request, address, status, body)

    monkeypatch.setattr(target, "respond", send)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones,mode", [
    pytest.param({}, "baresip-selectors", id="registered-sip-contact"),
    pytest.param({"manual": "transfer_b"}, "baresip-forward", id="registered-sip-forward"),
    pytest.param({}, "trying-then-ok", id="esp-autoanswer-no-180"),
    pytest.param({}, "ringing-then-ok", id="esp-ringing-then-answer"),
    pytest.param({}, "progress-then-ok", id="esp-session-progress-before-ok"),
    pytest.param({}, "forward-before-final", id="esp-forward-without-180-or-200"),
], indirect=["registered_phones"])
@pytest.mark.parametrize("origin", ["sip", "browser", "trunk"], ids=["from-sip", "from-browser", "from-trunk"])
@pytest.mark.parametrize("group_route", [False, True], ids=["account", "ring-group"])
async def test_registered_managed_account_received(
    canonical_browser, registered_phones, hass_ws_client, tmp_path, monkeypatch, origin, mode, group_route,
):
    lab = canonical_browser
    caller, registered_target, destination = registered_phones
    forward = mode in {"baresip-forward", "forward-before-final"}
    use_sip_peer = mode.startswith("baresip")
    username = "transfer_b" if use_sip_peer else "bedroom1"
    hardware, account = attach_hardware(lab, username)
    attach_hardware(lab, "transfer_a")
    if origin != "trunk":
        source_id = "transfer_a" if origin == "sip" else lab.browser_endpoint_id
        preference = replace(lab.runtime.endpoints.require(source_id).policy, outbound_trunk_id="work")
        lab.runtime.endpoints.update(source_id, policy=preference)
    group = None
    if group_route:
        lab.phones[0].auto_answer = False
        # A first-member forward must never launch the next sequential member.
        strategy = "sequential" if forward else "parallel"
        group = normalize_group_data({"kind": "ring", "name": "Incoming team", "extension": "551",
            "members": [username, "bedroom0"], "policy": {"strategy": strategy, "step_timeout": 9,
                "member_tiers": {username: 0, "bedroom0": 1} if forward else {}}})
        entry = config_entry(lab.hass)
        lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="group", title=group["name"], unique_id="group:" + group["group_id"], data=group))
    dialed = group["extension"] if group else username
    registrar = integration_services(lab.hass).get("registrar")
    assert registrar.registered_contacts(username)
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    responses, events, runs = [], [], []
    if not use_sip_peer:
        set_esp_responses(lab.phones[1], mode, responses, monkeypatch)
    selectors, remove = await collect_automation_runs(
        lab, username, hardware, account, forward=forward, runs=runs, events=events, group=group)

    async def connected():
        if forward or use_sip_peer:
            peer = destination if forward else registered_target
            await asyncio.to_thread(peer.wait_for, "Call established", 5)
        else:
            await asyncio.wait_for(lab.phones[1].answered.wait(), 4)

    call_id = ""
    client = None
    trunk_stack = AsyncExitStack()
    try:
        if origin == "sip":
            await asyncio.to_thread(caller.command, "/dial " + dialed)
            await asyncio.to_thread(caller.wait_for, "Call established", 5)
            await connected()
        elif origin == "trunk":
            provider, _ = await trunk_stack.enter_async_context(incoming(lab, "UDP", destination=dialed))
            result = await invite(lab, provider, target="450")
            if result in {"progress", "ringing"}:
                result = await provider.wait_for_final(timeout=5)
            assert result == "in_call", provider.last_sip_status_code
            await connected()
        else:
            client = await open_browser_ws(lab, hass_ws_client)
            document = "managed-recipient"
            await ws_request(client, "voip_stack/subscribe_browser_terminal",
                             endpoint_id=lab.browser_endpoint_id, document_id=document, connection_epoch=1)
            command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
                "device_id": "browser-casa", "destination": dialed, "media_client_id": document,
            }, blocking=True, return_response=True,
                context=document_context(lab.runtime, lab.browser_endpoint_id, document)))
            async with connected_document(lab, lab.browser_endpoint_id, document, command=command):
                reply = await command
                call_id = reply["call"]["call_id"]
                await connected()
                async with asyncio.timeout(4):
                    while lab.calls.get_session(call_id).state != "in_call":
                        await asyncio.sleep(.01)
                await lab.hass.async_block_till_done()
        await lab.hass.async_block_till_done()
        if mode == "trying-then-ok":
            assert responses == [100, 200]
        if mode == "ringing-then-ok":
            assert responses == [180, 200]
        if mode == "progress-then-ok":
            assert responses == [183, 200]
        if mode == "forward-before-final":
            assert 180 not in responses and 200 not in responses
        assert sorted(label for label, _ in runs) == sorted(selectors)
        offers = [event for event in events if event["event_type"] == "account_offered"]
        assert all("outbound_trunk_id" not in event and "outbound_trunk_name" not in event for event in offers)
        assert all("outbound_trunk_id" not in payload for _label, payload in runs)
        offered = [event["dest_account_username"] for event in offers]
        assert offered.count(username) == 1
        assert "transfer_a" not in offered and lab.browser_endpoint_id not in offered
        for label, payload in runs:
            if label in {"group", "extension"}:
                assert payload["offered_group"] == group["name"]
                continue
            assert payload["direction"] == "incoming" and payload["dest_account_username"] == username
            for field in ("account_device_id", "dest_account_device_id", "target_account_device_id"):
                assert payload[field] == account.id
            for field in ("device_id", "hardware_device_id", "dest_hardware_device_id"):
                assert payload[field] == hardware.id
        if group:
            assert offered.count("bedroom0") == (0 if forward else 1)
        if origin == "trunk":
            assert all(event["called_number"] == "450" and event["inbound_trunk_id"] == "outcomes"
                       for event in offers)
    finally:
        try:
            if origin == "sip":
                await end_call(lab, caller)
            elif call_id:
                await lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": "browser-casa", "call_id": call_id}, blocking=True)
            if client is not None:
                await client.close()
            await trunk_stack.aclose()
        finally:
            remove()
            witness = {"source": origin, "mode": mode, "native_trigger_runs": runs, "raw_events": events,
                       "wire_responses_before_cleanup": responses, "account_device": account.id,
                       "hardware_device": hardware.id, "third_peer_connected": "Call established" in destination.read(),
                       "resources": resources(lab)}
            (tmp_path / "managed-received.json").write_text(json.dumps(witness, indent=2))
    assert resources(lab)["call_scoped_quiescent"]


@pytest.mark.asyncio
async def test_receiving_offer_admission_rollback_and_multiple_contacts(admission_lab):
    from custom_components.voip_stack.drivers.ws.dial import DocumentOffers
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.pbx.call.activity import CallActivityKind
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt

    session = admission_lab.session
    registry = admission_lab.registry
    for username, role in (("desk", "group_candidate"), ("source", "source")):
        registry.endpoint_registry.register(PhoneEndpoint(username, username, EndpointKind.SIP_ACCOUNT))
        assert registry.claim_endpoint(session.call_id, username, role=role)
    desk = registry.endpoint_claim_receipt(session.call_id, "desk")
    source = registry.endpoint_claim_receipt(session.call_id, "source")
    owner = DialAttempt(session, offers=DocumentOffers(current=lambda _leg: True), claims=(desk, source))
    def recipients():
        return [item.endpoint_id for item in session.call_activities if item.kind is CallActivityKind.ACCOUNT_OFFERED]

    try:
        assert owner.account_offered("source")
        assert owner.account_offered("sip:external@example.invalid")
        assert not recipients()
        with pytest.raises(RuntimeError, match="abort recipient offer"):
            with session.mutation_transaction():
                assert owner.account_offered("desk")
                raise RuntimeError("abort recipient offer")
        assert not recipients()
        assert owner.account_offered("desk")
        assert owner.account_offered("desk")
        assert recipients() == ["desk"]
        assert desk.release_if_current()
        assert not owner.account_offered("desk")
        assert recipients() == ["desk"]
    finally:
        await registry.shutdown()
