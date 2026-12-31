"""HA areas and shared SIP accounts on the real Assist call and transfer paths."""

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

from homeassistant.components.conversation.agent_manager import async_converse
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers.llm import LLMContext, ToolInput
from homeassistant.setup import async_setup_component
import pytest

from custom_components.voip_stack.ha.assist import assist_intents
from custom_components.voip_stack.ha.assist.area import resolve_area
from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
from custom_components.voip_stack.ha.assist.transfer_policy import transfer_allowed
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.pbx.account.phone_policy import PhoneDestination, PhonePolicy
from custom_components.voip_stack.pbx.call.origin import CallPermissions
from custom_components.voip_stack.pbx.plan.directory import GroupDestination, GroupKind
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_assist_call_forward_ha import enter_assist, lab as lab, queue_lab as queue_lab, trunks as trunks
from .test_assist_profiles_ha import call_context, conversations as conversations, dial, provider as provider
from .test_automation_originate_ha import assert_call_resources_released
from .test_sip_capabilities_ha import wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


def kitchen(lab, *, homonym=True):
    area = ar.async_get(lab.hass).async_create("Cucina")
    devices = dr.async_get(lab.hass)
    entry = config_entry(lab.hass)
    for index, name in enumerate(("Cucina" if homonym else "Desk", "Tablet")):
        identity = f"bedroom{index}"
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("voip_stack", identity)}, name=name)
        devices.async_update_device(device.id, area_id=area.id)
        lab.runtime.endpoints.update(identity, name=name, account_device_id=device.id)
        pos = next(i for i, row in enumerate(lab.roster) if row.id == identity)
        lab.roster[pos] = replace(lab.roster[pos], name=name)
    lab.runtime.directory.replace(lab.roster)
    return area


async def telephone(lab, monkeypatch):
    client, _ = await enter_assist(lab, monkeypatch)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    context = session.control.application.conversation.context
    return client, session, context


@pytest.mark.parametrize("clarification", [
    "chiama il contatto cucina", "chiama l'area cucina", "L'area", "L'area, L.", "Il contatto",
    "L\u2019area", "altra richiesta",
])
async def test_real_italian_area_question_and_explicit_choice(queue_lab, monkeypatch, tmp_path, clarification, hass_storage):
    state = queue_lab
    hass = state.hass
    hass.config.config_dir = str(tmp_path)
    path = Path(hass.config.path("custom_sentences", "it", "voip_stack.yaml"))
    path.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).parents[1] / "examples/home-assistant/custom_sentences/it/voip_stack.yaml"
    path.write_text(source.read_text())
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    assist_intents.async_register_assist_intents(hass)
    kitchen(state)
    from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation
    audio_turn = AssistConversation._run_audio_turn
    client, session, context = await telephone(state, monkeypatch)
    for phone in state.phones:
        phone.auto_answer = False
    try:
        result = await async_converse(hass, "chiama cucina", None, context, language="it")
        assert "Trovo Cucina come contatto e come area" in result.response.speech["plain"]["speech"]
        assert not any(phone.invites for phone in state.phones)
        assert state.calls.task_for(session.call_id, "forward") is None
        if clarification.startswith("chiama"):
            missing = await async_converse(hass, "chiama inesistente", None, context, language="it")
            assert "Non trovo un contatto VoIP" in missing.response.speech["plain"]["speech"]
            action = async_converse(hass, clarification, result.conversation_id, context, language="it")
        else:
            from types import SimpleNamespace
            from homeassistant.components import assist_pipeline, tts
            from homeassistant.components.assist_pipeline.pipeline import (
                STORAGE_KEY, STORAGE_VERSION, STORAGE_VERSION_MINOR,
            )
            pipeline = dict(id="test-it", name="Test", language="it",
                conversation_engine="conversation.home_assistant", conversation_language="it",
                prefer_local_intents=False, stt_engine="stt.fixture", stt_language="it",
                tts_engine="tts.fixture", tts_language="it-IT", tts_voice=None,
                wake_word_id=None, wake_word_entity=None)
            hass_storage[STORAGE_KEY] = {"version": STORAGE_VERSION, "minor_version": STORAGE_VERSION_MINOR,
                "data": {"preferred_item": "test-it", "items": [pipeline]}}
            assert await assist_pipeline.async_setup(hass, {})
            conversation = session.control.application.conversation
            assert conversation.area_question.name == "Cucina"

            async def audio(_reader):
                yield bytes(640)

            async def stt(_hass, **options):
                assert options["end_stage"] == assist_pipeline.PipelineStage.STT
                options["event_callback"](SimpleNamespace(type="stt-end",
                    data={"stt_output": {"text": clarification}}))

            def speech(*, hass, engine, language, options):
                return SimpleNamespace(engine=engine, token="fixture", content_type="audio/wav", url="/fixture",
                    media_source_id="fixture", async_set_message=lambda text: None, supports_streaming_input=False)

            monkeypatch.setattr(assist_pipeline, "async_pipeline_from_audio_stream", stt)
            monkeypatch.setattr(conversation, "_audio_stream", audio)
            monkeypatch.setattr(tts, "async_create_stream", speech)
            if clarification == "L\u2019area":
                session.set_routing(permissions=CallPermissions(allowed_routes=frozenset()))
            if clarification in {"L\u2019area", "altra richiesta"}:
                monkeypatch.setattr(conversation, "_stream_tts", AsyncMock())
                assert await audio_turn(conversation, result.conversation_id)
                await conversation._finish_tts_turn()
                assert conversation.area_question is None
                assert not any(phone.invites for phone in state.phones)
                assert session.live
                return
            action = audio_turn(conversation, result.conversation_id)
        command = asyncio.create_task(action)
        try:
            expected = 2 if "area" in clarification else 1
            await wait_until(lambda: sum(len(phone.invites) for phone in state.phones) == expected or command.done())
            assert [len(phone.invites) for phone in state.phones] == [1, expected - 1]
            state.phones[expected - 1].answer()
            await asyncio.wait_for(command, timeout=3)
            assert session.metadata["dest_endpoint_id"] == f"bedroom{expected - 1}"
            if expected == 2:
                await wait_until(lambda: any(r.method == "CANCEL" for r in state.phones[0].requests))
        finally:
            if not command.done():
                command.cancel()
            await asyncio.gather(command, return_exceptions=True)
    finally:
        await client.terminate()
        await wait_until(lambda: not state.calls.sessions)
    assert_call_resources_released(state)


@pytest.mark.parametrize("spoken", ["Cucina", "la cucina", "the Cucina"])
async def test_unambiguous_area_rings_both_phones_and_returns_to_assist_on_failure(queue_lab, monkeypatch, spoken):
    state = queue_lab
    kitchen(state, homonym=False)
    client, session, context = await telephone(state, monkeypatch)
    owner = session.control.application
    tool = next(t for t in current_call_tools(state.hass, context) if t.action == "transfer")
    llm = LLMContext(platform="conversation", context=context, language="it", assistant="conversation", device_id=None)
    for phone in state.phones:
        phone.final_status = 486
    try:
        result = (await tool.async_call(state.hass, ToolInput(tool.name, {"destination": spoken}), llm)).data
        assert result == {"status": "not_answered", "resumed": True}
        assert [len(phone.invites) for phone in state.phones] == [1, 1]
        assert session.live and session.control.application is owner and owner.conversation.context is context
        assert state.runtime.directory.resolve("Cucina") is None
    finally:
        await client.terminate()
        await wait_until(lambda: not state.calls.sessions)


async def test_area_rechecks_current_call_limits_after_tool_creation(queue_lab, monkeypatch):
    state = queue_lab
    kitchen(state, homonym=False)
    client, session, context = await telephone(state, monkeypatch)
    tool = next(t for t in current_call_tools(state.hass, context) if t.action == "transfer")
    llm = LLMContext(platform="conversation", context=context, language="it", assistant="conversation", device_id=None)
    request = ToolInput(tool.name, {"destination": "area Cucina"})
    for phone in state.phones:
        phone.final_status = 486
    try:
        owner = state.runtime.endpoints.subentry_ids.get("bedroom1", "bedroom1")
        session.set_routing(permissions=CallPermissions(allowed_routes=frozenset({"phone:" + owner})))
        assert (await tool.async_call(state.hass, request, llm)).data == {"status": "not_answered", "resumed": True}
        assert [len(phone.invites) for phone in state.phones] == [0, 1]
        session.set_routing(permissions=CallPermissions(external_participant=True))
        assert (await tool.async_call(state.hass, request, llm)).data == {"error": "destination_not_allowed"}
        assert [len(phone.invites) for phone in state.phones] == [0, 1]
    finally:
        await client.terminate()
        await wait_until(lambda: not state.calls.sessions)


async def test_area_filters_unpublished_rows_and_requires_every_current_approval(queue_lab):
    state = queue_lab
    kitchen(state)
    runtime = state.runtime
    entries = runtime.directory.snapshot()
    selected = frozenset("phone:" + runtime.endpoints.subentry_ids.get(f"bedroom{i}", f"bedroom{i}") for i in range(2))
    area = resolve_area(state.hass, runtime, "cucina", entries)
    assert area.members == ("bedroom0", "bedroom1")
    route = area.ring_decision(state.hass)
    assert transfer_allowed(runtime, route, selected)
    assert not transfer_allowed(runtime, route, {"ring:Cucina", "queue:secret"})
    for key in selected:
        assert not transfer_allowed(runtime, route, {key})
        assert len(resolve_area(state.hass, runtime, "Cucina", entries, approved={key}).members) == 1
    # A hand-crafted roster record does not acquire the area's individual permissions.
    fake = RosterEntry("Cucina", group=GroupDestination(GroupKind.RING, area.members))
    assert not transfer_allowed(runtime, replace(route, entry=fake), selected)
    for changed in ({"enabled": False}, {"visible_to": ("other",)}, {"listing_revision": "stale"}):
        rows = [replace(row, **changed) if row.id == "bedroom1" else row for row in entries]
        assert resolve_area(state.hass, runtime, "Cucina", rows).members == ("bedroom0",)
    runtime.endpoints.update("bedroom1", policy=PhonePolicy(no_answer=PhoneDestination("contact", "source")))
    assert not transfer_allowed(runtime, route, selected)
    runtime.endpoints.update("bedroom1", policy=PhonePolicy())
    runtime.endpoints.subentry_ids["bedroom1"] = "replacement"
    assert not transfer_allowed(runtime, route, selected)


async def test_named_internal_assistant_rings_shared_area_accounts_despite_old_approvals(conversations):
    state = conversations
    kitchen(state, homonym=False)
    record = state.entry.subentries[state.office.identity]
    allowed = ["phone:" + state.runtime.endpoints.subentry_ids["bedroom0"]]
    state.hass.config_entries.async_update_subentry(
        state.entry, record, data={**record.data, "tools": ["transfer"], "destinations": allowed})
    client, result = await dial(state, "403")
    assert result == "in_call"
    try:
        session = state.calls.get_session(client.dialog_ids.call_id)
        context = session.control.application.conversation.context
        tool = next(t for t in current_call_tools(state.hass, context) if t.action == "transfer")
        llm = LLMContext(platform="conversation", context=context, language="it", assistant="conversation", device_id=None)
        for phone in state.phones:
            phone.final_status = 486
        result = (await tool.async_call(state.hass, ToolInput(tool.name, {"destination": "area Cucina"}), llm)).data
        assert result == {"status": "not_answered", "resumed": True}
        assert [len(phone.invites) for phone in state.phones] == [1, 1]
        assert session.routing_permissions.allowed_routes is None
    finally:
        await client.terminate()
        await wait_until(lambda: not state.calls.sessions)


async def test_receptionist_cannot_discover_or_expand_an_area(conversations):
    state = conversations
    kitchen(state, homonym=False)
    client, result = await dial(state, "404")
    assert result == "in_call"
    try:
        session = state.calls.get_session(client.dialog_ids.call_id)
        context = call_context(session.control.application.conversation.context)
        tools = current_call_tools(state.hass, context.context, telephone_only=True)
        transfer = next(tool for tool in tools if tool.action == "transfer")
        for target in ("area Cucina", "Cucina", "Tablet", "+390001", "sip:bedroom0@example.org"):
            result = (await transfer.async_call(state.hass, ToolInput(transfer.name, {"destination": target}), context)).data
            assert result == {"error": "destination_not_allowed"}
        assert not any(phone.invites for phone in state.phones)
    finally:
        await client.terminate()
        await wait_until(lambda: not state.calls.sessions)


async def test_satellite_cannot_choose_one_member_or_borrow_a_different_group(queue_lab, monkeypatch):
    state = queue_lab
    kitchen(state)
    hass = state.hass
    directory = state.runtime.directory
    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[]))
    resolve = assist_intents._resolve_contact_or_area
    assert (await resolve(hass, "Cucina")).error == "contact_or_area"
    assert (await resolve(hass, "il contatto Cucina")).canonical == "Cucina"
    assert (await resolve(hass, "l'area Cucina")).error == "ambiguous_area_device"
    group = RosterEntry("Team", extension="409", ha_bridge=True, metadata={"step_timeout": 15},
                        group=GroupDestination(GroupKind.RING, ("bedroom0", "bedroom1"), identity="team"))
    for rejected in (replace(group, visible_to=("private",)),
                     replace(group, metadata={**group.metadata, "fallback_destination": "source"}),
                     replace(group, metadata={**group.metadata, "strategy": "sequential"}),
                     replace(group, metadata={**group.metadata, "tier_strategies": {"0": "sequential"}}),
                     replace(group, group=replace(group.group, members=("bedroom0", "source")))):
        directory.replace([*state.roster, rejected])
        assert (await resolve(hass, "area Cucina")).error == "ambiguous_area_device"
    directory.replace([*state.roster, group])
    assert (await resolve(hass, "l\u2019area Cucina")).destination == "409"
    dr.async_get(hass).async_update_device(state.runtime.endpoints.require("bedroom1").ha_device_id, area_id=None)
    assert (await resolve(hass, "area Cucina")).destination == "bedroom0"


async def test_area_aliases_must_be_unique_even_when_also_a_contact(queue_lab, monkeypatch):
    state = queue_lab
    kitchen(state)
    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[]))
    areas = ar.async_get(state.hass)
    areas.async_create("Sala", aliases={"Cucina"})
    assert (await assist_intents._resolve_contact_or_area(state.hass, "area Cucina")).error == "ambiguous_area"
    assert (await assist_intents._resolve_contact_or_area(state.hass, "contatto Cucina")).canonical == "Cucina"


async def test_approved_person_alias_cannot_choose_between_two_lines_or_survive_revocation(queue_lab):
    from custom_components.voip_stack.ha.assist.transfer_policy import approved_account
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id

    state = queue_lab
    kitchen(state)
    entry = config_entry(state.hass)
    approved = set()
    for username in ("bedroom0", "bedroom1"):
        row = phone_subentry_by_endpoint_id(entry, username)
        person = "person." + username
        state.hass.states.async_set(person, "home", {"friendly_name": "Marco"})
        state.hass.config_entries.async_update_subentry(entry, row, data={**row.data, "person": person})
        approved.add("phone:" + row.subentry_id)
        assert approved_account(state.runtime, "person." + username, approved, hass=state.hass) is None
        if username == "bedroom0":
            assert approved_account(state.runtime, "Marco", approved, hass=state.hass).username == username
    assert approved_account(state.runtime, "Marco", approved, hass=state.hass) is None
    approved.remove("phone:" + row.subentry_id)
    assert approved_account(state.runtime, "Marco", approved, hass=state.hass).username == "bedroom0"
    approved.clear()
    assert approved_account(state.runtime, "Marco", approved, hass=state.hass) is None
