"""Entry-owned telephone Assist profiles and isolated live conversation tools."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.components import assist_pipeline, conversation
from homeassistant.components.conversation import agent_manager
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import chat_session, llm
from pytest_homeassistant.common import MockConfigEntry
import pytest

from custom_components.voip_stack.ha.assist import receptionist
from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation
from custom_components.voip_stack.ha.assist.transfer_policy import destination_choices, transfer_allowed
from custom_components.voip_stack.ha.configuration.assist_profiles import (
    ASSIST_LIMIT, ASSIST_SUBENTRY, AssistProfile, profile_for_entry, profiles,
)
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.directory.entries import assemble_directory_entries
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.account.phone_policy import PhoneDestination, PhonePolicy
from custom_components.voip_stack.pbx.call.origin import CallOrigin, CallPermissions
from custom_components.voip_stack.pbx.plan.directory import DirectoryService, GroupDestination, GroupKind, ServiceDestination
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.plan.router import resolve_ha_router

from .support.ha_frontend import prepare_frontend_dependency
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab
from .test_queue_call_ha import queue_lab as queue_lab, lab as lab, trunks as trunks, wait_for_bridge
from .test_sip_capabilities_ha import wait_until

pytestmark = pytest.mark.ha


def profile_data(name="Office", extension="403", **options):
    return {"name": name, "extension": extension, "pipeline": "office", "mode": "internal",
            "allow_external": False, "advanced_call_context": False, "tools": ["status"],
            "destinations": [], "max_calls": 1, **options}


def add_profile(hass, **options):
    data = profile_data(**options)
    entry = config_entry(hass)
    subentry = ConfigSubentry(subentry_type=ASSIST_SUBENTRY, title=data["name"], data=data, unique_id=None)
    hass.config_entries.async_add_subentry(entry, subentry)
    return AssistProfile.from_data(subentry.subentry_id, data)


class AgentFixture:
    """One offline provider with HA's native conversation and LLM interfaces."""

    entity_id = "conversation.reception"

    def __init__(self, hass):
        self.hass = hass
        self.entry = MockConfigEntry(domain="openai_conversation")
        self.entry.add_to_hass(hass)
        self.subentry = ConfigSubentry(subentry_type="conversation", title="Reception", unique_id=None,
            data={CONF_LLM_HASS_API: [receptionist.API_ID]})
        hass.config_entries.async_add_subentry(self.entry, self.subentry)
        self.entry.mock_state(hass, ConfigEntryState.LOADED)
        self.inputs = []

    async def async_process(self, user_input):
        with (
            chat_session.async_get_chat_session(self.hass, user_input.conversation_id, context=user_input.context) as session,
            conversation.async_get_chat_log(self.hass, session, user_input) as chat_log,
        ):
            settings = self.subentry.data
            await chat_log.async_provide_llm_data(user_input.as_llm_context(self.entry.domain),
                settings[CONF_LLM_HASS_API], settings.get(CONF_PROMPT), user_input.extra_system_prompt)
            self.inputs.append((user_input, chat_log.llm_api))
            chat_log.async_add_assistant_content_without_tools(conversation.AssistantContent(
                agent_id=self.entity_id, content="Welcome"))
            return conversation.async_get_result_from_chat_log(user_input, chat_log)


@pytest.fixture
def provider(hass, monkeypatch):
    agent = AgentFixture(hass)
    pipeline = SimpleNamespace(id="reception", conversation_engine=agent.entity_id, prefer_local_intents=False,
        stt_engine="stt.fixture", tts_engine="tts.fixture", stt_language="it", tts_language="it-IT",
        language="it", conversation_language="*")
    monkeypatch.setitem(receptionist._AGENT_TYPES, (AgentFixture.__module__, AgentFixture.__name__), agent.entry.domain)
    native_agent = agent_manager.async_get_agent

    def resolve_agent(hass, entity_id):
        return agent if entity_id == agent.entity_id else native_agent(hass, entity_id)

    for module in (conversation, agent_manager):
        monkeypatch.setattr(module, "async_get_agent", resolve_agent)
    monkeypatch.setattr(assist_pipeline, "async_get_pipeline", lambda hass, pipeline_id=None: pipeline)
    unregister = llm.async_register_api(hass, receptionist.TelephoneAPI(hass))
    yield SimpleNamespace(agent=agent, pipeline=pipeline)
    unregister()
    agent.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


@pytest.fixture
def assistant_flow(phone_lab, provider, monkeypatch):
    lab = phone_lab
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    monkeypatch.setattr(lab.hass.config_entries, "async_reload", AsyncMock())
    return lab


async def test_native_add_edit_conflicts_and_delete_leave_legacy_assistant(assistant_flow):
    from custom_components.voip_stack.ha.configuration.assist_profiles import profile_current

    lab = assistant_flow
    lab.runtime.assist_config.update(name="Home", assist_endpoint_enabled=True, assist_extension="402")
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "assist_endpoint_enabled": True, "assist_extension": "402"})
    flows = lab.hass.config_entries.subentries
    key = lab.entry.entry_id, ASSIST_SUBENTRY
    form = await flows.async_init(key, context={"source": "user"})
    assert form["type"] == "form" and form["step_id"] == "user"
    basic = {"name": "Office", "extension": "403", "pipeline": "office", "mode": "internal",
             "advanced_call_context": False}
    assert set(form["data_schema"].schema) == set(basic)
    assert form["data_schema"]({})["advanced_call_context"] is False
    for overrides, code in [
        ({"extension": "402"}, "assist_phone_conflict"),
        ({"extension": "call"}, "invalid_assist_phone"),
        ({"mode": "receptionist", "pipeline": "preferred"}, "assist_receptionist_pipeline"),
    ]:
        form = await flows.async_configure(form["flow_id"], {**basic, **overrides})
        assert form["errors"] == {"base": code}
    success = await flows.async_configure(form["flow_id"], basic)
    assert success["type"] == "create_entry"
    (record,) = profiles(lab.entry)
    assert record.limit is None and not record.external
    assert lab.entry.subentries[record.identity].data == basic
    entries = assemble_directory_entries(lab.hass, [], [])
    office = next(row for row in entries if row.extension == "403")
    assert profile_for_entry(lab.hass, office) == record
    assert profile_current(lab.hass, record)
    legacy = next(row for row in entries if row.extension == "402")
    assert not profile_for_entry(lab.hass, legacy).external
    form = await flows.async_init(key, context={"source": "user"})
    duplicate = await flows.async_configure(form["flow_id"], {**basic, "name": "Guest"})
    assert duplicate["errors"] == {"base": "assist_phone_conflict"}
    flows.async_abort(form["flow_id"])
    edit = await flows.async_init(key, context={"source": "reconfigure", "subentry_id": record.identity})
    assert set(edit["data_schema"].schema) == set(basic)
    reception = {"name": "Reception", "extension": "405", "pipeline": "reception", "mode": "receptionist"}
    options = await flows.async_configure(edit["flow_id"], {**reception, "advanced_call_context": True})
    conflict = await flows.async_configure(edit["flow_id"], {**options["data_schema"]({}), "greeting": "Hello"})
    assert conflict["errors"] == {"base": "assist_greeting_invalid"}
    flows.async_abort(edit["flow_id"])
    edit = await flows.async_init(key, context={"source": "reconfigure", "subentry_id": record.identity})
    options = await flows.async_configure(edit["flow_id"], reception)
    assert options["step_id"] == "receptionist"
    assert set(options["data_schema"].schema) == {
        "allow_external", "greeting", "waiting_tone", "tools", "destinations", "follow_account_forwarding", "max_calls"}
    assert options["data_schema"]({})["follow_account_forwarding"] is True
    assert "self_dnd" not in options["data_schema"].schema["tools"].config["options"]
    assert options["data_schema"]({})["tools"] == ["status", "hangup"]
    assert profile_current(lab.hass, record)
    for override, code in [
        ({"tools": ["transfer"]}, "assist_transfer_targets"),
        ({"tools": ["presence"]}, "assist_transfer_targets"),
    ]:
        options = await flows.async_configure(edit["flow_id"], {**options["data_schema"]({}), **override})
        assert options["errors"] == {"base": code}
    done = await flows.async_configure(edit["flow_id"], {
        "allow_external": True, "destinations": [], "tools": [],
        "max_calls": 2, "greeting": "Welcome", "waiting_tone": True, "follow_account_forwarding": False})
    assert done["type"] == "abort" and done["reason"] == "reconfigure_successful"
    (updated,) = profiles(lab.entry)
    assert updated.identity == record.identity and updated.limit == 2 and not updated.tools
    assert updated.greeting == "Welcome" and updated.waiting_tone
    assert updated.follow_account_forwarding is False
    assert profile_current(lab.hass, updated) and not profile_current(lab.hass, record)
    edit = await flows.async_init(key, context={"source": "reconfigure", "subentry_id": record.identity})
    settings = await flows.async_configure(edit["flow_id"], reception)
    defaults = settings["data_schema"]({})
    assert defaults["max_calls"] == 2 and defaults["allow_external"] and not defaults["tools"]
    assert defaults["follow_account_forwarding"] is False
    flows.async_abort(edit["flow_id"])
    edit = await flows.async_init(key, context={"source": "reconfigure", "subentry_id": record.identity})
    assert (await flows.async_configure(edit["flow_id"], basic))["type"] == "abort"
    assert lab.entry.subentries[record.identity].data == basic
    assert not profile_current(lab.hass, updated)
    lab.hass.config_entries.async_remove_subentry(lab.entry, record.identity)
    assert not profile_current(lab.hass, record)
    assert profile_current(lab.hass, profile_for_entry(lab.hass, legacy))
    with pytest.raises(ValueError, match="unknown_assist_phone"):
        profile_for_entry(lab.hass, office)
    assert profile_for_entry(lab.hass, legacy).extension == "402"


@pytest.mark.parametrize("bad", [
    {"allow_external": 1}, {"allow_external": True}, {"mode": "unknown"}, {"mode": "receptionist", "pipeline": ""},
    {"tools": ["unknown"]}, {"tools": ["transfer"], "destinations": ["service:menu"]},
    {"greeting": "Hello"}, {"waiting_tone": True}, {"tools": ["presence"]},
    {"mode": "receptionist", "tools": ["self_dnd"]},
    {"mode": "receptionist", "follow_account_forwarding": "false"},
    *({"mode": "receptionist", "max_calls": limit} for limit in (0, 17, 1.5, True)),
])
def test_invalid_profile_never_becomes_an_unrestricted_assistant(bad):
    with pytest.raises(ValueError):
        AssistProfile.from_data("record", profile_data(**bad))


@pytest.mark.parametrize("overrides", [
    {CONF_LLM_HASS_API: [llm.LLM_API_ASSIST]}, {CONF_LLM_HASS_API: [receptionist.API_ID, llm.LLM_API_ASSIST]},
    {CONF_LLM_HASS_API: []}, {"web_search": True}, {"code_interpreter": True}, {CONF_PROMPT: "{{ states }}"},
])
async def test_agent_check_fails_closed_after_provider_update(phone_lab, provider, overrides):
    hass, agent = phone_lab.hass, provider.agent
    profile = add_profile(hass, mode="receptionist", allow_external=True, pipeline="reception")
    bound = receptionist.telephone_agent(hass, profile)
    bound.verify(hass)
    hass.config_entries.async_update_subentry(agent.entry, agent.subentry, data={**agent.subentry.data, **overrides})
    with pytest.raises(ValueError, match="assist_receptionist_pipeline"):
        bound.verify(hass)
    agent.subentry = agent.entry.subentries[agent.subentry.subentry_id]
    with pytest.raises(ValueError, match="assist_receptionist_pipeline"):
        receptionist.telephone_agent(hass, profile)


async def test_wrong_pipeline_or_unverified_provider_cannot_start(phone_lab, provider, monkeypatch):
    hass = phone_lab.hass
    profile = add_profile(hass, mode="receptionist", pipeline="reception")
    with monkeypatch.context() as change:
        change.setattr(provider.pipeline, "id", AgentFixture.entity_id)
        with pytest.raises(ValueError, match="assist_receptionist_pipeline"):
            receptionist.telephone_agent(hass, replace(profile, pipeline=AgentFixture.entity_id))
    for field, value in [("prefer_local_intents", True), ("tts_engine", None), ("stt_engine", None),
                         ("conversation_engine", "homeassistant"), ("id", "replacement")]:
        with monkeypatch.context() as change:
            change.setattr(provider.pipeline, field, value)
            with pytest.raises(ValueError, match="assist_receptionist_pipeline"):
                receptionist.telephone_agent(hass, profile)
    monkeypatch.delitem(receptionist._AGENT_TYPES, (AgentFixture.__module__, AgentFixture.__name__))
    with pytest.raises(ValueError, match="assist_receptionist_pipeline"):
        receptionist.telephone_agent(hass, profile)
    inactive = await llm.async_get_api(hass, receptionist.API_ID, call_context(Context()))
    assert not inactive.tools and not inactive.api_prompt


async def test_mcp_can_list_other_apis_outside_a_telephone_conversation(hass, provider):
    """The MCP server asks HA for a merged API when no call belongs to the client."""
    class Health(llm.Tool):
        name = "CheckHealth"
        description = "Read the service health"

        async def async_call(self, hass, tool_input, llm_context):
            return llm.ToolResult(data={"ok": True})

    class OtherAPI(llm.API):
        async def async_get_api_instance(self, llm_context):
            return llm.APIInstance(api=self, llm_context=llm_context, tools=[Health()], api_prompt="Health checks")

    context = llm.LLMContext(platform="mcp_server", context=Context(), language="*",
                             assistant="conversation", device_id=None)
    other = OtherAPI(hass=hass, id="independent", name="Other")
    unregister = llm.async_register_api(hass, other)
    try:
        for ids in ([other.id, receptionist.API_ID], [receptionist.API_ID, other.id]):
            merged = await llm.async_get_api(hass, ids, context)
            assert [tool.name for tool in merged.tools] == ["CheckHealth"]
            assert "Health checks" in merged.api_prompt
            assert "approved destinations" not in merged.api_prompt
    finally:
        unregister()


def call_context(context):
    return llm.LLMContext(platform="openai_conversation", context=context, language="it",
                          assistant="conversation", device_id=None, agent_id=AgentFixture.entity_id)


async def dial(lab, target, number=1):
    if number == 1:
        client, _ = await lab.caller()
    else:
        identity, address = f"caller{number}", f"127.0.0.{number + 1}"
        if lab.runtime.endpoints.get(identity) is None:
            lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=identity, name=identity, username=identity,
                kind=EndpointKind.SIP_ACCOUNT, availability="available"))
            lab.roster.append(RosterEntry(identity, address=address, metadata={"endpoint_id": identity}))
        client, _ = await lab.caller(name=identity, address=address)
    result = await client.invite(target=target, remote_host="127.0.0.1",
                                 remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if result == "ringing":
        result = await client.wait_for_final(timeout=3)
    return client, result


@pytest.fixture
def conversations(queue_lab, provider, monkeypatch):
    lab = queue_lab
    sessions = {}

    async def listen(conversation, conversation_id):
        sessions[conversation.context.id] = (conversation, conversation_id)
        await asyncio.Event().wait()

    lab.audio_turn = AssistConversation._run_audio_turn
    monkeypatch.setattr(AssistConversation, "_run_audio_turn", listen)
    lab.entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, ASSIST_LIMIT: 2})
    lab.roster.append(RosterEntry("Sales", name="Sales", extension="409", ha_bridge=True, metadata={"step_timeout": 15},
        group=GroupDestination(GroupKind.RING, ("bedroom0", "bedroom1"), identity="sales")))
    lab.runtime.directory.replace(lab.roster)
    lab.office = add_profile(lab.hass, tools=["status", "hangup"])
    lab.public = add_profile(lab.hass, name="Receptionist", extension="404", mode="receptionist",
        pipeline="reception", allow_external=True, tools=["transfer", "resume", "status"], max_calls=2,
        destinations=["phone:" + lab.runtime.endpoints.subentry_ids["bedroom0"], "queue:" + lab.identity, "ring:sales"])
    lab.roster.extend(profile.roster_entry() for profile in profiles(lab.entry))
    lab.runtime.directory.replace(lab.roster)
    lab.conversations = sessions
    return lab


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_internal_calls_bypass_saved_limits_and_keep_the_receptionist_slot(conversations):
    lab = conversations
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, ASSIST_LIMIT: 1})
    first, second = await asyncio.gather(dial(lab, "403"), dial(lab, "403", 2))
    try:
        assert [first[1], second[1]] == ["in_call", "in_call"]
        private = [lab.calls.get_session(phone.dialog_ids.call_id) for phone, _ in (first, second)]
        assert all(session.routing_permissions.allowed_routes is None for session in private)
        assert len({session.control.application.conversation.context.id for session in private}) == 2
        public, result = await dial(lab, "404", 3)
        assert result == "in_call"
        try:
            _, result = await dial(lab, "404", 4)
            assert result == "busy"
            await first[0].terminate()
            await wait_until(lambda: not private[0].live)
            assert private[1].live and not private[1].control.application.conversation.detached
        finally:
            await public.terminate()
    finally:
        await asyncio.gather(first[0].terminate(), second[0].terminate())
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_internal_extension_uses_assist_without_an_approved_list(conversations):
    lab = conversations
    legacy = add_profile(lab.hass, name="Internal", extension="1000", tools=["transfer"],
                         destinations=["phone:" + lab.runtime.endpoints.subentry_ids["bedroom0"]])
    lab.roster.append(legacy.roster_entry())
    lab.runtime.directory.replace(lab.roster)
    phone, result = await dial(lab, "1000")
    try:
        assert result == "in_call"
        session = lab.calls.get_session(phone.dialog_ids.call_id)
        application = session.control.application
        assert application.telephone_agent is None
        assert session.routing_permissions.allowed_routes is None
        tools = current_call_tools(lab.hass, application.conversation.context)
        assert {"hangup", "transfer"} <= {tool.action for tool in tools}
        assert {"status", "resume"}.isdisjoint(tool.action for tool in tools)
        transfer = next(tool for tool in tools if tool.action == "transfer")
        response = (await transfer.async_call(lab.hass, llm.ToolInput(transfer.name, {"destination": "bedroom1"}),
                                             call_context(application.conversation.context))).data
        assert response["status"] == "connected"
        assert lab.phones[1].invites and not lab.phones[0].invites
        await wait_for_bridge(lab, session.call_id)
    finally:
        await phone.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_two_live_profiles_isolate_context_history_tools_and_limits(conversations, provider):
    lab = conversations
    first, result = await dial(lab, "403")
    assert result == "in_call"
    second, result = await dial(lab, "404", 2)
    assert result == "in_call"
    await wait_until(lambda: len(lab.conversations) == 2)
    one = lab.calls.get_session(first.dialog_ids.call_id)
    two = lab.calls.get_session(second.dialog_ids.call_id)
    office, public = one.control.application.conversation, two.control.application.conversation
    assert (office.pipeline_id, public.pipeline_id) == ("office", "reception")
    assert one.routing_permissions.allowed_routes is None and two.routing_permissions.allowed_routes == lab.public.destinations
    assert office.context.id != public.context.id
    office_session, public_session = (lab.conversations[c.context.id][1] for c in (office, public))
    assert office_session != public_session
    assert not current_call_tools(lab.hass, public.context)
    private = current_call_tools(lab.hass, office.context)
    assert [tool.action for tool in private] == ["transfer", "hangup"]
    context = call_context(public.context)
    api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
    assert [tool.action for tool in api.tools] == ["status", "transfer"]
    unrelated = await llm.async_get_api(lab.hass, receptionist.API_ID, call_context(Context()))
    assert not unrelated.tools and not unrelated.api_prompt
    assert "bedroom0" in api.api_prompt and "bedroom1" not in api.api_prompt
    for wrong in (call_context(office.context), replace(context, agent_id="conversation.other"),
                  replace(context, platform="ollama"), replace(context, device_id="other")):
        with pytest.raises(HomeAssistantError):
            await llm.async_get_api(lab.hass, receptionist.API_ID, wrong)
    for tool, wrong in ((private[-1], context), (api.tools[0], call_context(office.context))):
        assert (await tool.async_call(lab.hass, llm.ToolInput(tool.name, {}), wrong)).data == {"error": "call_context_expired"}
    assert await public.telephone_agent.respond(lab.hass, public.context, public_session, "Hello") == "Welcome"
    [(user_input, agent_api)] = provider.agent.inputs
    assert user_input.context is public.context and user_input.conversation_id == public_session
    assert user_input.language == "it" and user_input.device_id is None and agent_api.api.id == receptionist.API_ID
    transfer = api.tools[1]
    for destination in ("bedroom1", "403", "+390001", "sip:someone@example.invalid", "media.speaker"):
        assert (await transfer.async_call(lab.hass, llm.ToolInput(transfer.name, {"destination": destination}),
            context)).data == {"error": "destination_not_allowed"}
    assert not any(phone.invites for phone in lab.phones)
    lab.hass.config_entries.async_remove_subentry(lab.entry, lab.public.identity)
    assert (await api.tools[0].async_call(lab.hass, llm.ToolInput(api.tools[0].name, {}), context)).data == {
        "error": "call_context_expired"}
    await second.terminate()
    await wait_until(lambda: not two.live)
    assert one.live and not office.detached
    await first.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_receptionist_without_transfer_does_not_read_the_directory(conversations, monkeypatch):
    lab = conversations
    profile = add_profile(lab.hass, name="Status", extension="408", mode="receptionist",
                          pipeline="reception", tools=["status"])
    lab.roster.append(profile.roster_entry())
    lab.runtime.directory.replace(lab.roster)
    phone, result = await dial(lab, "408")
    assert result == "in_call"
    session = lab.calls.get_session(phone.dialog_ids.call_id)
    context = call_context(session.control.application.conversation.context)
    monkeypatch.setattr(receptionist, "destination_choices", lambda _: pytest.fail("Unexpected directory query"))
    api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
    assert [tool.action for tool in api.tools] == ["status"]
    assert api.api_prompt.endswith("[]")
    await phone.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_transfer_policy_checks_diversions_members_fallbacks_and_origin(conversations):
    lab = conversations
    selected = lab.public.destinations
    assert selected <= destination_choices(lab.runtime).keys()
    lab.roster.append(RosterEntry("Admin", extension="407", ha_bridge=True,
                                 service=ServiceDestination(DirectoryService.AUTOMATION, "private")))
    lab.runtime.directory.replace(lab.roster)

    def permitted(destination):
        route = resolve_ha_router(destination, lab.roster, trunk_ready=False)
        return transfer_allowed(lab.runtime, route, selected)

    for target in ("bedroom0", "Sales", "401"):
        assert permitted(target)
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision

    group = GroupDestination(GroupKind.RING, ("bedroom0",))
    attempt = RouteDecision(RouteAction.GROUP, target="Reception",
        entry=RosterEntry("internal", group=group),
        selection=DestinationSelection.configured("Reception", queue_id=lab.identity))
    assert transfer_allowed(lab.runtime, attempt, selected)
    spoof = replace(attempt, selection=None, entry=replace(attempt.entry, id="queue-attempt:" + lab.identity))
    assert not transfer_allowed(lab.runtime, spoof, selected)
    outsider = replace(attempt, entry=replace(attempt.entry, group=replace(group, members=("source",))))
    assert not transfer_allowed(lab.runtime, outsider, selected)
    exited = replace(attempt, selection=replace(attempt.selection, queue_exit_reason="queue_key"))
    assert not transfer_allowed(lab.runtime, exited, selected)
    assert not any(permitted(target) for target in ("407", "403", "404", "bedroom1", "+3900"))
    for dest in (PhoneDestination("contact", "407"), PhoneDestination("contact", "bedroom1"),
                 PhoneDestination("mobile", "a" * 32), PhoneDestination("contact", "bedroom0")):
        lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy(no_answer=dest))
        for target in ("bedroom0", "Sales"):
            assert not permitted(target)
        # A queue offers only its own reserved members. Their personal
        # forwarding rules do not decide whether the queue can be called.
        assert permitted("401")
    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy())
    original = lab.manager.policies[lab.identity]
    from custom_components.voip_stack.ha.assist.transfer_policy import require_allowed_route
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
    permissions = CallPermissions(allowed_routes=selected)
    automation = resolve_ha_router("407", lab.roster, trunk_ready=False)
    for field in ("fallback_key", "fallback_join_empty", "fallback_no_agents", "fallback_timeout", "fallback_full",
                  "fallback_disabled", "fallback"):
        lab.manager.policies[lab.identity] = replace(original, **{field: "407"})
        assert permitted("401") and transfer_allowed(lab.runtime, attempt, selected)
        assert not permitted("407")
        reason = "queue_" + field.removeprefix("fallback_") if field != "fallback" else "queue_timeout"
        exit_choice = DestinationSelection.configured("407", queue_id=lab.identity, queue_exit_reason=reason)
        require_allowed_route(lab.runtime, replace(automation, selection=exit_choice), permissions)
        with pytest.raises(PlanAdmissionError):
            require_allowed_route(lab.runtime, replace(automation, selection=exit_choice,
                entry=replace(automation.entry, id="other")), permissions)
        for invalid in (None, DestinationSelection("407"), DestinationSelection.collected("407"),
                        replace(exit_choice, queue_id="unapproved"), replace(exit_choice, queue_exit_reason="fake"),
                        replace(exit_choice, destination="408")):
            with pytest.raises(PlanAdmissionError):
                require_allowed_route(lab.runtime, replace(automation, selection=invalid), permissions)
    lab.manager.policies[lab.identity] = original
    with pytest.raises(PlanAdmissionError):
        require_allowed_route(lab.runtime, replace(automation, selection=exit_choice), permissions)
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], fallback="bedroom0")
    assert permitted("401")
    queue = lab.manager.definitions[lab.identity]
    lab.manager.definitions[lab.identity] = replace(queue, members=(*queue.members, "+39000"))
    assert not permitted("401")
    session = lab.calls.upsert("origin", owner="bridge", state="in_call")
    session.set_routing(origin=CallOrigin(ingress="trunk", inbound_trunk_id="fixture"))
    session.set_routing(origin=CallOrigin(ingress="extension"), permissions=CallPermissions(allowed_routes=selected))
    assert session.routing_permissions.external_participant
    session.set_routing(permissions=CallPermissions())
    assert session.routing_permissions.allowed_routes == selected
    assert CallPermissions.inherit(session).external_participant


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("target", ["bedroom0", "Sales", "401"])
async def test_receptionist_offers_only_approved_endpoints_through_the_live_plan(conversations, target):
    lab = conversations
    phone, result = await dial(lab, "404")
    assert result == "in_call"
    call_id = phone.dialog_ids.call_id
    session = lab.calls.get_session(call_id)
    application = session.control.application
    context = call_context(application.conversation.context)
    api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
    transfer = next(tool for tool in api.tools if tool.action == "transfer")
    response = (await transfer.async_call(lab.hass, llm.ToolInput(transfer.name, {"destination": target}), context)).data
    assert response["status"] in {"connected", "entered"}
    await wait_until(lambda: bool(lab.phones[0].invites))
    await wait_for_bridge(lab, call_id)
    assert session.control.application is None and application.conversation.detached
    assert session.routing_permissions.allowed_routes == lab.public.destinations
    assert (await transfer.async_call(lab.hass, llm.ToolInput(transfer.name, {"destination": target}),
            context)).data == {"error": "call_context_expired"}
    await phone.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert not lab.manager.waiting and not lab.manager.reservations


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_receptionist_never_enters_a_privileged_fallback_or_other_pipeline(conversations):
    from custom_components.voip_stack.ha.composition.assist_application import prepare_assist_application
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
    from custom_components.voip_stack.pbx.plan.plan import ApplicationRequest

    lab = conversations
    local = add_profile(lab.hass, name="Test", extension="408", mode="receptionist", pipeline="reception")
    lab.roster.extend((local.roster_entry(),
        RosterEntry("Assist", extension="402", service=ServiceDestination(DirectoryService.ASSIST, "Assist"))))
    session = lab.calls.upsert("original", owner="bridge", state="in_call")
    source = SimpleNamespace(received_via_trunk=False, trunk_id="")
    session.set_routing(origin=CallOrigin(ingress="extension", origin="ha"))

    async def preflight(target):
        decision = resolve_ha_router(target, lab.roster, trunk_ready=False)
        await prepare_assist_application(lab.hass, ApplicationRequest(session, source, decision))

    await preflight("408")
    await preflight("403")
    await preflight("402")
    source.received_via_trunk = True
    with pytest.raises(PlanAdmissionError) as denied:
        await preflight("403")
    assert denied.value.code == "assist_internal_only"
    source.received_via_trunk = False
    session.set_routing(origin=CallOrigin(ingress="trunk", origin="trunk", inbound_trunk_id="fixture"))
    await preflight("404")
    for destination in ("402", "403", "408"):
        with pytest.raises(PlanAdmissionError) as denied:
            await preflight(destination)
        assert denied.value.code == "assist_internal_only"
    session.set_routing(origin=CallOrigin(ingress="extension", origin="ha"), permissions=CallPermissions())
    with pytest.raises(PlanAdmissionError) as denied:
        await preflight("403")
    assert denied.value.code == "assist_internal_only"


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_provider_reconfiguration_before_answer_refuses_reception_only(conversations, provider):
    lab = conversations
    provider.pipeline.prefer_local_intents = True
    _, refused = await dial(lab, "404")
    assert refused != "in_call" and not lab.conversations and not provider.agent.inputs
    await wait_until(lambda: not lab.calls.sessions)
    private, result = await dial(lab, "403")
    assert result == "in_call"
    await private.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_receptionist_rejects_redirect_without_detaching_caller(conversations, monkeypatch):
    from .test_local_redirect_ha import _redirect_phone

    lab = conversations
    port = lab.runtime.transport_config["sip_port"]
    _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"])
    client, result = await dial(lab, "404")
    assert result == "in_call"
    call_id = client.dialog_ids.call_id
    session = lab.calls.get_session(call_id)
    application = session.control.application
    context = call_context(application.conversation.context)
    api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
    transfer = next(tool for tool in api.tools if tool.action == "transfer")
    response = (await transfer.async_call(lab.hass, llm.ToolInput(transfer.name, {"destination": "bedroom0"}), context)).data
    assert response == {"status": "not_answered", "resumed": True}
    assert len(lab.phones[0].invites) == 1 and not lab.phones[1].invites
    assert session.control.application is application and not application.conversation.detached
    await client.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_telephone_only_native_stt_chat_log_and_tts_skip_generic_intents(
    conversations, provider, monkeypatch, tmp_path, hass_storage,
):
    from homeassistant.components import stt, tts
    from homeassistant.components.assist_pipeline.pipeline import (
        PipelineInput, STORAGE_KEY, STORAGE_VERSION, STORAGE_VERSION_MINOR, async_get_pipeline,
    )
    from custom_components.voip_stack import llm as voip_llm

    lab = conversations
    lab.hass.config.config_dir = str(tmp_path)
    pipeline = {**vars(provider.pipeline), "name": "Reception", "tts_voice": "fixture-voice",
                "wake_word_id": None, "wake_word_entity": None}
    hass_storage[STORAGE_KEY] = {"version": STORAGE_VERSION, "minor_version": STORAGE_VERSION_MINOR,
        "data": {"preferred_item": "reception", "items": [pipeline]}}
    monkeypatch.setattr(assist_pipeline, "async_get_pipeline", async_get_pipeline)
    assert await assist_pipeline.async_setup(lab.hass, {})
    client, result = await dial(lab, "404")
    assert result == "in_call"
    await wait_until(lambda: len(lab.conversations) == 1)
    (current, conversation_id), = lab.conversations.values()
    messages, stages, played = [], [], []
    execute = PipelineInput.execute

    async def execute_stage(self, validate=False):
        stages.append((self.run.start_stage, self.run.end_stage))
        return await execute(self, validate=validate)

    async def audio(_reader):
        yield bytes(640)

    class SpeechFixture(stt.SpeechToTextEntity):
        """Use Core's processing contract, including metadata-aware audio settings."""

        supported_languages = ["it"]
        supported_formats = [stt.AudioFormats.WAV]
        supported_codecs = [stt.AudioCodecs.PCM]
        supported_bit_rates = [stt.AudioBitRates.BITRATE_16]
        supported_sample_rates = [stt.AudioSampleRates.SAMPLERATE_16000]
        supported_channels = [stt.AudioChannels.CHANNEL_MONO]
        audio_processing = stt.SpeechAudioProcessing(False, False, False)

        async def async_process_audio_stream(self, metadata, stream):
            assert metadata.language == "it"
            assert await anext(stream)
            return stt.SpeechResult("Please connect Sales", stt.SpeechResultState.SUCCESS)

    def synthesize(*, hass, engine, language, options):
        assert hass is lab.hass and engine == "tts.fixture" and language == "it-IT"
        assert options[tts.ATTR_VOICE] == "fixture-voice"
        return SimpleNamespace(engine=engine, token="fixture", content_type="audio/wav", url="/fixture",
            media_source_id="fixture", async_set_message=messages.append, supports_streaming_input=False)

    async def play(token):
        played.append(token)

    recognizer = SpeechFixture()
    recognizer.entity_id = "stt.fixture"
    monkeypatch.setattr(recognizer, "async_write_ha_state", lambda: None)
    monkeypatch.setattr(PipelineInput, "execute", execute_stage)
    monkeypatch.setattr(stt, "async_get_speech_to_text_engine", lambda hass, engine: recognizer)
    monkeypatch.setattr(tts, "async_create_stream", synthesize)
    monkeypatch.setattr(current, "_audio_stream", audio)
    monkeypatch.setattr(current, "_stream_tts", play)
    for _ in range(2):
        assert await lab.audio_turn(current, conversation_id)
        await current._finish_tts_turn()
    stage = assist_pipeline.PipelineStage
    assert stages == [(stage.STT, stage.STT), (stage.TTS, stage.TTS)] * 2
    assert messages == ["Welcome", "Welcome"] and played == ["fixture", "fixture"]
    assert len(provider.agent.inputs) == 2
    for user_input, api in provider.agent.inputs:
        assert user_input.conversation_id == conversation_id and user_input.text == "Please connect Sales"
        assert [tool.action for tool in api.tools] == ["status", "transfer"]
        assert api.llm_context.context is current.context
        assert voip_llm.async_get_tools(lab.hass, api.llm_context, llm.LLM_API_ASSIST) is None
        with pytest.raises(HomeAssistantError):
            await api.async_call_tool(llm.ToolInput("HassTurnOn", {}))
    await client.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_two_parallel_receptionist_histories_never_share_cached_context_or_tools(conversations, provider):
    lab = conversations
    calls = await asyncio.gather(dial(lab, "404"), dial(lab, "404", 2))
    assert all(result == "in_call" for _, result in calls)
    await wait_until(lambda: len(lab.conversations) == 2)
    sessions = list(lab.conversations.values())
    for i in range(2):
        await asyncio.gather(*(current.telephone_agent.respond(lab.hass, current.context, session, f"Caller {j} turn {i}")
                               for j, (current, session) in enumerate(sessions)))
    assert len(provider.agent.inputs) == 4
    first, second = [next(api for text, api in provider.agent.inputs if text.conversation_id == session)
                     for _, session in sessions]
    assert first is not second
    for own, other in ((first, second), (second, first)):
        tool = own.tools[0]
        assert (await tool.async_call(lab.hass, llm.ToolInput(tool.name, {}), other.llm_context)).data == {
            "error": "call_context_expired"}
        assert "state" in (await tool.async_call(lab.hass, llm.ToolInput(tool.name, {}), own.llm_context)).data
    await asyncio.gather(*(client.terminate() for client, _ in calls))
    await wait_until(lambda: not lab.calls.sessions)


async def test_restricted_conversation_cannot_delegate_a_remote_replacement(hass):
    from custom_components.voip_stack.ha.sip.transfer import async_transfer_target
    from .test_trunk_transfer_access import close_plan, dialog_runtime, remote_replaces

    state = dialog_runtime(hass, blocked=False)
    try:
        state.session.set_routing(permissions=CallPermissions(allowed_routes=frozenset({"phone:desk"})))
        result = await async_transfer_target(state.runtime, state.operator.dialog_ids.call_id,
            remote_replaces("sip:unlisted@example.invalid"), source_client=state.operator)
        assert not result.accepted and result.status == 403
        state.operator.refer.assert_not_awaited()
        state.retained.refer.assert_not_awaited()
    finally:
        await close_plan(state)


@pytest.mark.parametrize("restricted", ["original", "consultation"])
async def test_restricted_consultation_cannot_move_between_calls(hass, restricted, monkeypatch):
    from custom_components.voip_stack.drivers.sip import replaces
    from custom_components.voip_stack.pbx.bridge.participation import select_participant
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.transfer import attended_transfer
    from .test_trunk_transfer_access import close_plan, dialog_runtime, remote_replaces

    state = dialog_runtime(hass, blocked=False)
    try:
        original = state.session
        consultation = state.calls.upsert("remote-consultation", owner="bridge", state="in_call")
        limited = original if restricted == "original" else consultation
        limited.set_routing(permissions=CallPermissions(allowed_routes=frozenset({"phone:desk"})))
        operator = select_participant(original, leg_id=original.call_id)
        result = await attended_transfer(original, operator, consultation)
        assert not result.accepted and result.cause is TerminalReason.FORBIDDEN
        assert original.live and consultation.live and not consultation.absorbed_into_call_id
        target = remote_replaces("sip:desk@example.invalid")
        monkeypatch.setattr(replaces, "matching_invite", lambda *_args: target)
        with pytest.raises(replaces.ReplacementRejected) as refused:
            replaces.prepare_replacement_grant(state.calls, (), original.call_id, target, state.operator)
        assert refused.value.status == 403
        assert state.calls.resource_for(consultation.call_id, "replacement_grant") is None
    finally:
        await close_plan(state)


async def test_trial_receptionist_can_choose_one_account_without_affecting_other_pipelines(assistant_flow, provider):
    from custom_components.voip_stack.ha.configuration.phone_config import (
        _add_phone_subentry, sip_account_phone_data, sync_registry_from_entry,
    )
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory

    lab = assistant_flow
    data = sip_account_phone_data({"username": "sales", "password": "test-only", "display_name": "Sales",
                                  "extension": "501"}, endpoint_id="sales")
    _add_phone_subentry(lab.hass, lab.entry, data=data, title="Sales")
    sync_registry_from_entry(lab.hass, lab.entry)
    lab.runtime.directory = PhoneDirectory(compose_directory_entries(lab.hass, [], []))
    key = "phone:" + lab.runtime.endpoints.subentry_ids["sales"]
    assert key in destination_choices(lab.runtime)
    flows = lab.hass.config_entries.subentries
    flow = lab.entry.entry_id, ASSIST_SUBENTRY
    form = await flows.async_init(flow, context={"source": "user"})
    data = profile_data(name="Trial", mode="receptionist", pipeline="reception",
                        tools=["transfer"], destinations=[key])
    options = await flows.async_configure(form["flow_id"],
        {key: data.pop(key) for key in ("name", "extension", "mode", "pipeline", "advanced_call_context")})
    assert options["step_id"] == "receptionist"
    result = await flows.async_configure(options["flow_id"], data)
    assert result["type"] == "create_entry"
    (trial,) = profiles(lab.entry)
    assert trial.destinations == {key} and not trial.external
    provider.pipeline.prefer_local_intents = True
    second = await flows.async_init(flow, context={"source": "user"})
    result = await flows.async_configure(second["flow_id"], {"name": "Office", "mode": "internal", "extension": "405"})
    assert result["type"] == "create_entry"
    assert len(tuple(profiles(lab.entry))) == 2
    entries = compose_directory_entries(lab.hass, [], [])
    service_rows = [row for row in entries if row.service and row.service.kind is DirectoryService.ASSIST]
    assert len({row.reference.endpoint_id for row in service_rows}) == 2
    assert {profile_for_entry(lab.hass, row).extension for row in service_rows} == {"403", "405"}


async def test_profile_and_global_limit_refresh_in_place_without_stopping_calls(lab, monkeypatch, tmp_path):
    from custom_components.voip_stack.ha.composition.config_entry_runtime import (
        async_config_entry_updated, entry_runtime_signature,
    )
    from custom_components.voip_stack.ha.composition.phonebook import PhonebookCoordinator
    from custom_components.voip_stack.ha.composition import physical_phone_runtime

    lab.hass.config.config_dir = str(tmp_path)
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    entry = config_entry(lab.hass)
    lab.runtime.phonebook = PhonebookCoordinator(lab.hass, lab.runtime)
    monkeypatch.setattr(physical_phone_runtime, "async_reconcile_physical_phone_runtime", AsyncMock())

    async def open_settings():
        flows = lab.hass.config_entries.flow
        menu = await flows.async_init("voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id})
        return await flows.async_configure(menu["flow_id"], {"next_step_id": "user"})

    # The SIP fixture starts with a minimal entry. Persist the ordinary HA
    # wizard defaults once before testing a change to the limit alone.
    initial = await open_settings()
    assert ASSIST_LIMIT not in initial["data_schema"].schema
    flows = lab.hass.config_entries.flow
    await flows.async_configure(initial["flow_id"], initial["data_schema"]({}))
    lab.runtime.entry_runtime_signature = entry_runtime_signature(entry)
    reload = AsyncMock()
    monkeypatch.setattr(lab.hass.config_entries, "async_reload", reload)
    session = lab.calls.upsert("in-progress", state="in_call", owner="bridge")
    record = add_profile(lab.hass, mode="receptionist", pipeline="reception")
    await async_config_entry_updated(lab.hass, entry)
    assert any(row.extension == "403" for row in lab.runtime.directory.snapshot())
    form = await open_settings()
    values = form["data_schema"]({})
    assert values[ASSIST_LIMIT] == 4
    result = await flows.async_configure(form["flow_id"], {**values, ASSIST_LIMIT: 3})
    assert result["type"] == "abort" and entry.data[ASSIST_LIMIT] == 3
    assert entry_runtime_signature(entry) == lab.runtime.entry_runtime_signature
    await async_config_entry_updated(lab.hass, entry)
    lab.hass.config_entries.async_remove_subentry(entry, record.identity)
    await async_config_entry_updated(lab.hass, entry)
    assert all(row.extension != "403" for row in lab.runtime.directory.snapshot())
    assert session.live and lab.calls.get_session(session.call_id) is session
    reload.assert_not_called()
    await lab.runtime.phonebook.async_close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("same_profile", [True, False])
async def test_simultaneous_dials_share_one_remaining_slot_and_release_it(conversations, same_profile):
    lab = conversations
    if not same_profile:
        lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, ASSIST_LIMIT: 1})
    extra = add_profile(lab.hass, name="Second desk", extension="408", mode="receptionist", pipeline="reception")
    lab.roster.append(extra.roster_entry())
    lab.runtime.directory.replace(lab.roster)
    attempts = await asyncio.gather(dial(lab, "408"), dial(lab, "408" if same_profile else "404", 2))
    connected = [client for client, result in attempts if result == "in_call"]
    assert len(connected) == 1
    await connected[0].terminate()
    await wait_until(lambda: not lab.calls.sessions)
    next_call, result = await dial(lab, "408", 3)
    assert result == "in_call"
    await next_call.terminate()
    await wait_until(lambda: not lab.calls.sessions)


async def test_native_entry_failure_retry_reload_and_late_release_own_exactly_one_api(hass, monkeypatch, tmp_path):
    """Use Core's entry manager and callbacks with an offline SIP transport."""
    from unittest.mock import MagicMock

    from custom_components.voip_stack.config_flow import VoipStackConfigFlow
    from custom_components.voip_stack.ha.composition import integration, physical_phone_runtime
    from custom_components.voip_stack.ha.device import phone_services
    from custom_components.voip_stack.ha.runtime.entry import call_runtime_artifacts

    hass.config.config_dir = str(tmp_path)
    hass.http = MagicMock()
    hass.config.components.add("voip_stack")
    hass.data.setdefault("voip_stack", {})
    entry = MockConfigEntry(domain="voip_stack", data={}, version=VoipStackConfigFlow.VERSION,
                            minor_version=VoipStackConfigFlow.MINOR_VERSION)
    entry.add_to_hass(hass)
    for name in ("_async_setup_shared", "_async_start_sip_trunk", "_initialize_directory"):
        monkeypatch.setattr(integration, name, AsyncMock())
    monkeypatch.setattr(phone_services, "async_setup_phone_services", AsyncMock())
    monkeypatch.setattr(physical_phone_runtime, "async_reconcile_physical_phone_runtime", AsyncMock())
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True))
    acquired = []

    def registered():
        return [api for api in llm.async_get_apis(hass) if api.id == receptionist.API_ID]

    async def start_transport(hass):
        (api,) = registered()
        acquired.append((api, entry.runtime_data.assist_api_unsub))
        if len(acquired) == 1:
            return False
        call_runtime_artifacts(hass).activate()
        return True

    monkeypatch.setattr(integration, "_async_start_sip_endpoint", start_transport)
    assert not registered()
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR and len(acquired) == 1
    assert not registered()
    await hass.async_block_till_done(wait_background_tasks=True)
    try:
        for index in (1, 2):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert entry.state is ConfigEntryState.LOADED and len(acquired) == index + 1
            previous, old_release = acquired[index - 1]
            current, _ = acquired[index]
            assert current is not previous and isinstance(current, receptionist.TelephoneAPI)
            old_release()
            (active,) = registered()
            assert active is current
    finally:
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
    assert not registered()


async def test_telephone_api_registration_cannot_take_over_an_existing_owner(phone_lab):
    hass = phone_lab.hass
    existing = receptionist.TelephoneAPI(hass)
    release = llm.async_register_api(hass, existing)
    try:
        with pytest.raises(HomeAssistantError):
            receptionist.register_telephone_api(hass, phone_lab.entry)
        assert phone_lab.runtime.assist_api_unsub is None
        (active,) = [api for api in llm.async_get_apis(hass) if api.id == receptionist.API_ID]
        assert active is existing
    finally:
        release()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_receptionist_checks_only_selected_accounts_without_general_assist(conversations):
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    lab = conversations
    row = phone_subentry_by_endpoint_id(lab.entry, "bedroom0")
    person = "person.staff"
    lab.hass.states.async_set(person, "Private Zone", {"latitude": 51.2, "friendly_name": "Private Name"})
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data={**row.data, "person": person})
    profile = lab.entry.subentries[lab.public.identity]
    lab.hass.config_entries.async_update_subentry(lab.entry, profile, data={
        **profile.data, "tools": ["availability", "presence"]})
    client, result = await dial(lab, "404")
    try:
        assert result == "in_call"
        session = lab.calls.get_session(client.dialog_ids.call_id)
        assert session.routing_permissions.allowed_routes == frozenset()
        context = call_context(session.control.application.conversation.context)
        api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
        tools = {t.action: t for t in api.tools}
        assert set(tools) == {"availability", "presence"}
        assert "bedroom0" in api.api_prompt
        for forbidden in ("bedroom1", "Private Zone", "Private Name", "person.staff", "Sales"):
            assert forbidden not in api.api_prompt

        async def check(action, target):
            tool = tools[action]
            return (await tool.async_call(lab.hass, llm.ToolInput(tool.name, {"target": target}), context)).data

        for target in ("bedroom1", "person.staff", "401", "Sales", "*97", "voicemail+3000", "unknown"):
            for action in tools:
                assert await check(action, target) == {"error": "destination_not_allowed"}
        assert await check("presence", "Private Name") == {"presence": "away"}
        assert await check("presence", "Private") == {"error": "destination_not_allowed"}
        assert await check("presence", "bedroom0") == {"presence": "away"}
        lab.hass.states.async_set(person, "home")
        assert await check("presence", "bedroom0") == {"presence": "present"}
        lab.runtime.endpoints.update("bedroom0", dnd=True)
        assert await check("availability", "bedroom0") == {"phone_status": "dnd"}
        lab.hass.states.async_remove(person)
        assert await check("presence", "bedroom0") == {"presence": "unknown"}
        assert not any(phone.invites for phone in lab.phones)
        lab.hass.config_entries.async_remove_subentry(lab.entry, profile.subentry_id)
        assert await check("presence", "bedroom0") == {"error": "call_context_expired"}
    finally:
        await client.terminate()
        await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("hangup_during_cue", [False, True])
async def test_reception_greeting_is_tts_only_and_slow_agent_cue_uses_the_call(
    conversations, provider, monkeypatch, tmp_path, hass_storage, hangup_during_cue,
):
    from homeassistant.components import tts
    from homeassistant.components.assist_pipeline.pipeline import (
        STORAGE_KEY, STORAGE_VERSION, STORAGE_VERSION_MINOR, async_get_pipeline,
    )
    from custom_components.voip_stack.core import rtp

    state = conversations
    hass = state.hass
    hass.config.config_dir = str(tmp_path)
    pipeline = {**vars(provider.pipeline), "name": "Reception", "tts_voice": "fixture-voice",
                "wake_word_id": None, "wake_word_entity": None}
    hass_storage[STORAGE_KEY] = {"version": STORAGE_VERSION, "minor_version": STORAGE_VERSION_MINOR,
        "data": {"preferred_item": "reception", "items": [pipeline]}}
    monkeypatch.setattr(assist_pipeline, "async_get_pipeline", async_get_pipeline)
    assert await assist_pipeline.async_setup(hass, {})
    greeting = "Buongiorno, come posso aiutarla?"
    profile = add_profile(hass, name="Front desk", extension="408", mode="receptionist",
        pipeline="reception", greeting=greeting, waiting_tone=True)
    state.roster.append(profile.roster_entry())
    state.runtime.directory.replace(state.roster)
    messages = []

    async def output():
        yield bytes(640)

    def synthesize(*, hass, engine, language, options):
        assert language == "it-IT" and engine == "tts.fixture" and options[tts.ATTR_VOICE] == "fixture-voice"
        return SimpleNamespace(engine=engine, token="fixture", content_type="audio/wav", url="/fixture",
            media_source_id="fixture", async_set_message=messages.append, supports_streaming_input=False,
            async_stream_result=output)

    monkeypatch.setattr(tts, "async_create_stream", synthesize)
    monkeypatch.setattr(tts, "async_get_stream", lambda *args: SimpleNamespace(async_stream_result=output))
    client, audio = await state.caller()
    pending = None
    try:
        result = await client.invite(target="408", remote_host="127.0.0.1",
            remote_sip_port=state.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await client.wait_for_final(timeout=3)
        assert result == "in_call"
        await wait_until(lambda: len(state.conversations) == 1)
        (current, conversation_id), = state.conversations.values()
        assert messages == [greeting] and not provider.agent.inputs
        finish = asyncio.Event()
        real_process = provider.agent.async_process

        async def slow(user_input):
            await finish.wait()
            return await real_process(user_input)

        monkeypatch.setattr(provider.agent, "async_process", slow)
        turn = current.begin_turn(listen=False)
        pending = asyncio.create_task(current._text_turn(conversation_id, "Buongiorno", turn))
        async with asyncio.timeout(3):
            while True:
                packet = rtp.parse_packet(await hass.loop.sock_recv(audio, 4096))
                if any(packet.payload):
                    break
        assert messages == [greeting] and not pending.done()
        if hangup_during_cue:
            cue_task = turn.waiting
            await client.terminate()
            await wait_until(lambda: not state.calls.sessions)
            assert cue_task.done() and turn.waiting is None
            assert messages == [greeting] and not provider.agent.inputs
            return
        finish.set()
        await asyncio.wait_for(pending, 2)
        await current._finish_tts_turn()
        assert messages == [greeting, "Welcome"]
        assert turn.waiting is None and current.media.output_playback.active is None
        assert len(provider.agent.inputs) == 1
        assert provider.agent.inputs[0][0].text == "Buongiorno"
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await client.terminate()
        await wait_until(lambda: not state.calls.sessions)
