"""One receptionist may try an approved account without following its personal rules."""

import asyncio
from dataclasses import replace

from homeassistant.helpers import llm
from homeassistant.helpers.translation import async_get_translations
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.assist import receptionist
from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
from custom_components.voip_stack.ha.configuration.assist_profiles import ASSIST_SUBENTRY
from custom_components.voip_stack.pbx.account.phone_policy import PhoneDestination, PhonePolicy

from .test_assist_profiles_ha import (
    assistant_flow as assistant_flow, call_context, conversations as conversations,
    custom_integration_path as custom_integration_path, dial, lab as lab, phone_lab as phone_lab,
    provider as provider, queue_lab as queue_lab, trunks as trunks, wait_for_bridge, wait_until,
)
from .test_automation_originate_ha import assert_call_resources_released
from .test_peer_trunk_ingress_ha import bind_peer, peer_client

pytestmark = pytest.mark.ha


async def test_forwarding_selector_is_localized_only_for_receptionists(assistant_flow):
    lab = assistant_flow
    flow = lab.hass.config_entries.subentries
    form = await flow.async_init((lab.entry.entry_id, ASSIST_SUBENTRY), context={"source": "user"})
    assert "follow_account_forwarding" not in form["data_schema"].schema
    options = await flow.async_configure(form["flow_id"], {
        "name": "Reception", "mode": "receptionist", "extension": "404", "pipeline": "reception"})
    assert options["step_id"] == "receptionist"
    assert options["data_schema"]({})["follow_account_forwarding"] is True
    flow.async_abort(form["flow_id"])
    prefix = "component.voip_stack.config_subentries.assist_phone.step.receptionist."
    for language in ("ar", "cs", "de", "en", "fr", "it", "pt-BR"):
        forms = await async_get_translations(lab.hass, language, "config_subentries", ["voip_stack"])
        label = forms[prefix + "data.follow_account_forwarding"]
        assert label and forms[prefix + "data_description.follow_account_forwarding"]
        if language == "it":
            assert label == "Segui le deviazioni dell'account"


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("case", ["legacy", "enabled", "answered", "timeout", "busy", "dnd", "revoked"])
async def test_receptionist_may_try_405_without_granting_its_forward_to_401(conversations, case):
    lab = conversations
    approved = "phone:" + lab.runtime.endpoints.subentry_ids["bedroom0"]
    profile = lab.entry.subentries[lab.public.identity]
    values = {**profile.data, "destinations": [approved, "ring:sales"]}
    if case != "legacy":
        values["follow_account_forwarding"] = case == "enabled"
    lab.hass.config_entries.async_update_subentry(lab.entry, profile, data=values)
    lab.roster[:] = [replace(row, extension="405") if row.reference.endpoint_id == "bedroom0" else row
                     for row in lab.roster]
    lab.runtime.directory.replace(lab.roster)
    diversion = PhoneDestination("contact", "401")
    lab.runtime.endpoints.update("bedroom0", dnd=case == "dnd",
        policy=PhonePolicy(always=diversion, busy=diversion, no_answer=diversion, ringing_timeout=1))
    desk, other = lab.phones
    desk.auto_answer = case != "timeout"
    if case == "busy":
        desk.final_status = 486
    caller, result = await dial(lab, "404")
    assert result == "in_call"
    call_id = caller.dialog_ids.call_id
    session = lab.calls.get_session(call_id)
    application = session.control.application
    conversation = application.conversation
    context = call_context(conversation.context)
    api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
    tool = next(tool for tool in api.tools if tool.action == "transfer")

    async def transfer(target):
        return (await asyncio.wait_for(tool.async_call(lab.hass, llm.ToolInput(
            tool.name, {"destination": target}), context), 4)).data

    assert await transfer("401") == {"error": "destination_not_allowed"}
    assert await transfer("bedroom1") == {"error": "destination_not_allowed"}
    # A group's member and fallback checks remain independent of this preference.
    assert await transfer("409") == {"error": "destination_not_allowed"}
    assert not desk.invites and not other.invites
    if case == "revoked":
        profile = lab.entry.subentries[lab.public.identity]
        lab.hass.config_entries.async_update_subentry(lab.entry, profile,
            data={**profile.data, "follow_account_forwarding": True})
        assert await transfer("405") == {"error": "call_context_expired"}
        assert not current_call_tools(lab.hass, context.context, telephone_only=True)
    else:
        response = await transfer("405")
        if case in {"legacy", "enabled"}:
            assert response == {"error": "destination_not_allowed"}
        elif case == "answered":
            assert response == {"status": "connected"}
            assert await wait_for_bridge(lab, call_id) is session
            assert desk.answered.is_set() and conversation.detached
        else:
            assert response == {"status": "not_answered", "resumed": True}
            assert session.control.application is application
            assert application.conversation is conversation and not conversation.detached
            assert await transfer("401") == {"error": "destination_not_allowed"}
    expected = ["bedroom0"] if case in {"answered", "timeout", "busy"} else []
    assert [sip.parse_sip_uri(request.uri).user for request in desk.invites] == expected
    assert not other.invites and not lab.queue_events
    assert session.routing_permissions.allowed_routes == {approved, "ring:sales"}
    await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("edit", "status"), [
    ("remove_destination", None), ("stop_forwarding", 486), ("delete_profile", 503), ("other_profile", 486),
])
async def test_receptionist_rechecks_its_profile_before_a_personal_diversion(conversations, edit, status):
    """The first phone is already ringing when an administrator edits the profile."""
    lab = conversations
    profile = lab.entry.subentries[lab.public.identity]
    routes = ["phone:" + lab.runtime.endpoints.subentry_ids[name] for name in ("bedroom0", "bedroom1")]
    lab.hass.config_entries.async_update_subentry(lab.entry, profile, data={**profile.data, "destinations": routes})
    diversion = PhoneDestination("contact", "bedroom1")
    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy(
        no_answer=diversion, busy=diversion, unavailable=diversion, ringing_timeout=1))
    desk, other = lab.phones
    desk.auto_answer = False
    bind_peer(lab)
    caller = peer_client("UDP")
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        state = await caller.invite(target="404", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if state == "ringing":
            state = await caller.wait_for_final(timeout=3)
        assert state == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session.routing_origin.inbound_trunk_id == "remote" and session.routing_permissions.external_participant
        application = session.control.application
        context = call_context(application.conversation.context)
        api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
        tool = next(tool for tool in api.tools if tool.action == "transfer")
        transfer = asyncio.create_task(tool.async_call(lab.hass, llm.ToolInput(
            tool.name, {"destination": "bedroom0"}), context))
        await asyncio.wait_for(desk.invited.wait(), 2)
        assert not other.invites
        profile = lab.entry.subentries[lab.public.identity]
        if edit == "other_profile":
            lab.hass.config_entries.async_remove_subentry(lab.entry, lab.office.identity)
        elif edit == "delete_profile":
            lab.hass.config_entries.async_remove_subentry(lab.entry, profile.subentry_id)
        else:
            change = {"destinations": routes[:1]} if edit == "remove_destination" else {"follow_account_forwarding": False}
            lab.hass.config_entries.async_update_subentry(lab.entry, profile, data={**profile.data, **change})
        if status:
            desk.final_status = status
            desk.answer()
        result = (await asyncio.wait_for(transfer, 4)).data
        assert len(desk.invites) == 1
        if edit == "other_profile":
            assert result == {"status": "connected"}
            assert await wait_for_bridge(lab, session.call_id) is session
            assert [sip.parse_sip_uri(request.uri).user for request in other.invites] == ["bedroom1"]
        else:
            assert not other.invites
            assert result == {"status": "not_answered", "resumed": True}
            assert session.control.application is application and not application.conversation.detached
            assert not current_call_tools(lab.hass, context.context, telephone_only=True)
    finally:
        await caller.terminate()
        await caller.close()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_receptionist_preference_leaves_an_approved_queue_in_charge(conversations):
    lab = conversations
    profile = lab.entry.subentries[lab.public.identity]
    queue = "queue:" + lab.identity
    lab.hass.config_entries.async_update_subentry(lab.entry, profile, data={
        **profile.data, "destinations": [queue], "follow_account_forwarding": False})
    lab.manager.agent_states[lab.identity]["bedroom1"] = "logged_out"
    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy(always=PhoneDestination("contact", "bedroom1")))
    caller, result = await dial(lab, "404")
    assert result == "in_call"
    session = lab.calls.get_session(caller.dialog_ids.call_id)
    context = call_context(session.control.application.conversation.context)
    api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
    tool = next(tool for tool in api.tools if tool.action == "transfer")
    assert (await tool.async_call(lab.hass, llm.ToolInput(
        tool.name, {"destination": "bedroom0"}), context)).data == {"error": "destination_not_allowed"}
    response = (await tool.async_call(lab.hass, llm.ToolInput(tool.name, {"destination": "401"}), context)).data
    assert response["status"] in {"connected", "entered"}
    assert await wait_for_bridge(lab, session.call_id) is session
    assert session.routing_permissions.allowed_routes == {queue}
    assert len(lab.phones[0].invites) == 1 and not lab.phones[1].invites
    await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)
