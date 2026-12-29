"""Call tools bind HA context, relay identity and generation without model IDs."""

from tests.terminal_test_inputs import legacy_intent_for


from types import SimpleNamespace
import asyncio

import pytest
from homeassistant.core import Context
from homeassistant.helpers.llm import LLMContext, ToolInput, LLM_API_ASSIST

from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


def add_assist(lab, identity="assist-call"):
    session = lab.calls.upsert(identity, state="in_call", owner="assist", route_kind="assist")
    context = Context()
    from custom_components.voip_stack.ha.assist.assist_application import AssistCall
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    application = AssistCall(lab.hass, session, None, RosterEntry("Assist"), "127.0.0.1",
        conversation=SimpleNamespace(context=context, detached=False))
    session.control.bind_application(application)
    return session, application, LLMContext(platform="conversation", context=context, language="en", assistant="conversation",
                                    device_id=None)


async def test_only_this_live_call_context_receives_current_call_tools(lab):
    from custom_components.voip_stack.llm import async_get_tools
    first, _media, context = add_assist(lab)
    other, _other_media, other_context = add_assist(lab, "other-call")
    tools = async_get_tools(lab.hass, context, LLM_API_ASSIST)
    assert {tool.name for tool in tools.tools} == {
        "voip_stack__VoipCurrentCallStatus", "voip_stack__VoipTransferCurrentCall",
        "voip_stack__VoipHangupCurrentCall", "voip_stack__VoipResumeCurrentCall",
    }
    assert all(tool.integration == "voip_stack" for tool in tools.tools)
    status = next(tool for tool in tools.tools if tool.action == "status")
    assert (await status.async_call(lab.hass, ToolInput(status.name, {}), context)).data["state"] == "in_call"
    assert (await status.async_call(lab.hass, ToolInput(status.name, {}), other_context)).data["error"] == "call_context_expired"
    stranger = LLMContext(platform="conversation", context=Context(), language="en", assistant="conversation", device_id=None)
    assert async_get_tools(lab.hass, stranger, LLM_API_ASSIST) is None
    await lab.calls.terminate_call_wait(first.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
    assert (await status.async_call(lab.hass, ToolInput(status.name, {}), context)).data["error"] == "call_context_expired"
    assert other.live


async def test_transfer_rejects_external_uri_unknown_and_model_supplied_identity(lab):
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    _session, _media, context = add_assist(lab)
    transfer = next(tool for tool in current_call_tools(lab.hass, context.context) if tool.action == "transfer")
    for destination in ("sip:attacker@example.org", "+390550000", "missing"):
        assert (await transfer.async_call(lab.hass, ToolInput(transfer.name, {"destination": destination}), context)).data["error"] == "destination_not_allowed"
    with pytest.raises(Exception):
        transfer.parameters({"destination": "bedroom0", "call_id": "other-call"})
    assert not any(phone.invites for phone in lab.phones)


async def test_hangup_only_terminates_the_bound_generation(lab):
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    session, _media, context = add_assist(lab)
    other, _other_media, _other_ctx = add_assist(lab, "unrelated")
    hangup = next(tool for tool in current_call_tools(lab.hass, context.context) if tool.action == "hangup")
    assert (await hangup.async_call(lab.hass, ToolInput(hangup.name, {}), context)).data == {"status": "ending"}
    await asyncio.sleep(0)
    assert not session.live and other.live


async def test_detached_or_replaced_relay_revokes_tool_authority(lab):
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    _session, media, context = add_assist(lab)
    tool = current_call_tools(lab.hass, context.context)[0]
    media.conversation.detached = True
    assert (await tool.async_call(lab.hass, ToolInput(tool.name, {}), context)).data["error"] == "call_context_expired"


@pytest.mark.parametrize("status", ["connected", "failed_resumed"])
@pytest.mark.parametrize("replace_call", [False, True])
async def test_transfer_result_after_hangup_does_not_mutate_ended_or_successor_call(lab, monkeypatch, status, replace_call):
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from custom_components.voip_stack.pbx.call.route_receipt import TransferResult
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory

    session, _media, context = add_assist(lab)
    lab.runtime.directory = PhoneDirectory(lab.roster)
    transfer = next(tool for tool in current_call_tools(lab.hass, context.context) if tool.action == "transfer")
    entered, release = asyncio.Event(), asyncio.Event()

    async def forward(**_kwargs):
        async def settle():
            entered.set()
            await release.wait()
            return TransferResult(status)
        return asyncio.create_task(settle())

    monkeypatch.setattr(lab.runtime, "forwarding", SimpleNamespace(forward=forward))
    task = asyncio.create_task(transfer.async_call(lab.hass,
        ToolInput(transfer.name, {"destination": "bedroom0"}), context))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "remote_hangup"))
        successor = None
        if replace_call:
            successor, _next_media, _next_context = add_assist(lab, session.call_id)
            assert successor.generation != session.generation
            successor.update_metadata(assist_transfer_result="successor_value")
        release.set()
        assert (await asyncio.wait_for(task, 1)).data == {"status": "ended"}
        if successor is not None:
            assert successor.metadata["assist_transfer_result"] == "successor_value"
            assert successor.live
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def account_context(lab):
    from custom_components.voip_stack.ha.assist.assist_intents import async_register_assist_intents
    from custom_components.voip_stack.ha.configuration.assist_profiles import profile_for_entry
    from custom_components.voip_stack.pbx.call.origin import CallOrigin

    session, media, context = add_assist(lab)
    media.profile = profile_for_entry(lab.hass, None)
    session.update_participants(source_endpoint_id="bedroom0")
    session.set_routing(origin=CallOrigin("extension", "extension", original_caller_account_username="bedroom0"))
    async_register_assist_intents(lab.hass)
    return session, media, context


async def test_internal_assist_caller_dnd_is_authenticated_and_revocable(lab):
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from custom_components.voip_stack.ha.assist.assist_intents import async_unregister_assist_intents
    from custom_components.voip_stack.ha.services.service_handlers import _handle_set_dnd_service

    session, _, context = account_context(lab)
    lab.hass.services.async_register("voip_stack", "set_dnd", _handle_set_dnd_service)
    tools = current_call_tools(lab.hass, context.context)
    dnd = next(tool for tool in tools if tool.name == "VoipSetCallerDnd")
    with pytest.raises(Exception):
        dnd.parameters({"enabled": True, "device_id": "device-bedroom1"})
    for enabled in (True, False):
        result = (await dnd.async_call(lab.hass, ToolInput(dnd.name, {"enabled": enabled}), context)).data
        assert result == {"dnd": enabled}
        assert lab.runtime.endpoints.get("bedroom0").dnd is enabled
        assert not lab.runtime.endpoints.get("bedroom1").dnd

    session.update_participants(source_endpoint_id="bedroom1")
    assert (await dnd.async_call(lab.hass, ToolInput(dnd.name, {"enabled": True}), context)).data == {
        "error": "call_context_expired"}
    session.update_participants(source_endpoint_id="bedroom0")
    async_unregister_assist_intents(lab.hass)
    assert (await dnd.async_call(lab.hass, ToolInput(dnd.name, {"enabled": True}), context)).data == {
        "error": "call_context_expired"}


async def test_phone_availability_uses_registration_and_account_not_location(lab):
    from dataclasses import replace
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools

    _, _, context = account_context(lab)
    lookup = next(tool for tool in current_call_tools(lab.hass, context.context) if tool.action == "availability")
    directory = lab.runtime.directory
    row = directory.get("bedroom1")
    row = replace(row, name="Marco", extension="205")
    directory.replace([row])

    async def check(name):
        return (await lookup.async_call(lab.hass, ToolInput(lookup.name, {"target": name}), context)).data

    for name in ("Marco", "205"):
        assert await check(name) == {"target": "Marco", "phone_status": "registered", "registered": True,
                                     "busy": False, "dnd": False}
    lab.runtime.endpoints.update("bedroom1", dnd=True)
    assert (await check("Marco"))["phone_status"] == "dnd"
    directory.replace([replace(row, metadata={**row.metadata, "directory_shared": False})])
    assert await check("Marco") == {"error": "not_found"}


async def test_telephone_only_or_external_context_never_gets_account_commands(lab):
    from dataclasses import replace
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from custom_components.voip_stack.ha.configuration.assist_profiles import AssistProfile, INTERNAL_TOOLS
    from custom_components.voip_stack.pbx.call.origin import CallPermissions

    session, media, context = account_context(lab)
    media.profile = replace(media.profile, receptionist=True)
    for action in INTERNAL_TOOLS:
        with pytest.raises(ValueError):
            AssistProfile.from_data("public", {"mode": "receptionist", "name": "Reception", "extension": "404",
                                              "tools": [action], "pipeline": "reception"})
    assert not set(INTERNAL_TOOLS).intersection(
        tool.action for tool in current_call_tools(lab.hass, context.context, telephone_only=True))
    media.profile = replace(media.profile, receptionist=False)
    session.set_routing(permissions=CallPermissions(external_participant=True))
    assert not set(INTERNAL_TOOLS).intersection(
        tool.action for tool in current_call_tools(lab.hass, context.context))
