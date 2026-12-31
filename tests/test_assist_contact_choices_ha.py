"""One internal Assist conversation selects a published phonebook destination."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.conversation.agent_manager import async_converse
from homeassistant.helpers.llm import ToolInput

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.assist.account_commands import internal_caller
from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.ha.directory.entries import registered_roster_entries
from custom_components.voip_stack.pbx.contacts.model import AccountLink, Contact, ContactNumber

from .test_assist_profiles_ha import (
    add_profile, call_context, conversations as conversations, dial, provider as provider,
)
from .test_assist_spoken_commands_ha import setup_language
from .test_automation_originate_ha import (
    PHONE_CAPABILITIES, assert_call_resources_released, register_client_capabilities, register_shared_phone,
)
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_esphome_origination_ha import connected, esp_phones as esp_phones, idle
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]

CELL = "+393331234567"
HOME = "+390212345678"
WORK = "+390212345679"


def publish(state, numbers, *, linked=False, name="Alex", identity="alex", **settings):
    owner = phone_subentry_by_endpoint_id(state.entry, "bedroom0")
    contact = Contact(identity, "manual", name, numbers=tuple(numbers),
        account_links=(AccountLink(state.entry.entry_id, owner.subentry_id),) if linked else (), **settings)
    state.store.upsert_manual([contact])
    state.roster[:] = compose_directory_entries(state.hass, [], registered_roster_entries(state.hass))
    state.runtime.directory.replace(state.roster)
    if linked:
        row = state.runtime.directory.resolve("bedroom0")
        assert row.linked_contact_id == identity


@pytest.fixture
async def office(queue_lab, book_lab, tmp_path, monkeypatch, request):
    state = queue_lab
    state.store, state.entry = book_lab.store, book_lab.entry
    state.store.update_settings(home_region="IT")
    await setup_language(state.hass, monkeypatch, tmp_path, "caller")
    profile = add_profile(state.hass, extension="1000", pipeline="preferred", tools=["status", "transfer"])
    state.roster.append(profile.roster_entry())
    state.runtime.directory.replace(state.roster)
    started = asyncio.Event()
    state.audio_turn = AssistConversation._run_audio_turn
    async def listen(_conversation, _conversation_id):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(AssistConversation, "_run_audio_turn", listen)
    options = getattr(request, "param", {})
    caller = options.get("caller", "bedroom1")
    if caller == "bedroom1":
        await register_shared_phone(state, 1, network=True, expires=0)
    client, state.caller_audio = await state.caller(caller)
    if caller == "bedroom1":
        await register_client_capabilities(state, 1, client, PHONE_CAPABILITIES)
    if line := options.get("line"):
        from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
        state.runtime.endpoints.update(caller, policy=PhonePolicy(outbound_trunk_id=line))
    result = await client.invite(target="1000", remote_host="127.0.0.1",
        remote_sip_port=state.runtime.transport_config["sip_port"], timeout=3)
    if result == "ringing":
        result = await client.wait_for_final(timeout=3)
    assert result == "in_call"
    await asyncio.wait_for(started.wait(), 2)
    session = state.calls.get_session(client.dialog_ids.call_id)
    application = session.control.application
    assert internal_caller(state.hass, session, application).endpoint_id == caller
    state.client, state.session, state.conversation = client, session, application.conversation
    state.context = application.conversation.context
    state.transfer = next(t for t in current_call_tools(state.hass, state.context) if t.action == "transfer")
    try:
        yield state
    finally:
        if client.dialog is not None:
            await client.terminate()
        await wait_until(lambda: not state.calls.sessions)
        assert_call_resources_released(state)


async def invoke(state, target, **extra):
    return (await state.transfer.async_call(state.hass,
        ToolInput(state.transfer.name, {"destination": target, **extra}), call_context(state.context))).data


async def test_two_numbers_need_a_choice_without_exposing_digits(office):
    publish(office, [ContactNumber(HOME, label="home"), ContactNumber(CELL, label="cell")])
    result = await async_converse(office.hass, "chiama Alex", None, office.context, language="it")
    text = result.response.speech["plain"]["speech"]
    assert "casa" in text and "cellulare" in text
    assert "ufficio" not in text and "interno" not in text
    assert not any(c.isdigit() for c in text)
    assert not any(phone.invites for phone in office.phones)


async def test_explicit_mobile_dials_the_actual_number(office, caplog):
    publish(office, [ContactNumber(HOME, label="home", preferred=True), ContactNumber(CELL, label="cell")])
    result = await invoke(office, "Alex al cellulare")
    assert result == {"status": "connected"}
    assert sip.parse_sip_uri(office.phones[0].invites[-1].uri).user == CELL
    assert not [r.name for r in caplog.records if ".assist." in r.name and CELL in r.getMessage()]


@pytest.mark.parametrize(("numbers", "requested", "expected"), [
    ([ContactNumber(CELL, label="cell")], {}, CELL),
    ([ContactNumber(WORK, label="work", preferred=True), ContactNumber(CELL, label="cell")], {}, WORK),
    ([ContactNumber(HOME, label="home"), ContactNumber(CELL, label="cell", private=True)], {}, HOME),
    ([ContactNumber(HOME, label="home"), ContactNumber(CELL, label="cell")], {"number_type": "mobile"}, CELL),
])
async def test_single_or_selected_public_number(office, numbers, requested, expected):
    publish(office, numbers)
    assert await invoke(office, "Alex", **requested) == {"status": "connected"}
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == expected


@pytest.mark.parametrize("requested", [{}, {"number_type": "extension"}])
async def test_a_linked_person_answers_on_the_extension_and_a_missing_type_lists_the_others(office, requested):
    publish(office, [ContactNumber(HOME, label="home"), ContactNumber(CELL, label="cell")], linked=True)
    result = await invoke(office, "Alex", number_type="work")
    assert result == {"error": "contact_number_missing", "target": "Alex", "number_type": "work",
                      "choices": ["home", "mobile", "extension"]}
    assert not any(phone.invites for phone in office.phones)
    assert await invoke(office, "Alex", **requested) == {"status": "connected"}
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == "bedroom0"


async def test_private_number_or_missing_type_does_not_call_the_extension(office):
    publish(office, [ContactNumber(HOME, label="home"), ContactNumber(CELL, label="cell", private=True)], linked=True)
    result = await invoke(office, "Alex", number_type="mobile")
    assert result == {"error": "contact_number_missing", "target": "Alex", "number_type": "mobile",
                      "choices": ["home", "extension"]}
    assert office.conversation.area_question.complete("all\u2019interno") == "chiama il contatto Alex all'interno"
    assert not any(phone.invites for phone in office.phones)


async def test_ambiguous_names_and_duplicate_types_are_never_dialled(office):
    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="cell")])
    for args in ({}, {"number_type": "mobile"}):
        assert (await invoke(office, "Alex", **args))["error"] == "ambiguous_number"
    publish(office, [ContactNumber(WORK, label="work")], identity="other")
    assert (await invoke(office, "Alex", number_type="work"))["error"] == "ambiguous_contact"
    assert not any(phone.invites for phone in office.phones)


@pytest.mark.parametrize("office", [{"line": "work"}], indirect=True)
async def test_selected_contact_uses_the_callers_line_and_exact_number_exception(office):
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
    from custom_components.voip_stack.pbx.plan.trunk_policy import (
        EXTERNAL_CALL_ALLOWED_NUMBERS, EXTERNAL_CALL_BLOCKED_ENDPOINTS,
    )
    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="home")], linked=True)
    assert office.session.policy.outbound_trunk_id == "work"
    office.runtime.endpoints.update("bedroom0", policy=PhonePolicy(outbound_trunk_id="home"))
    office.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom1"]
    office.runtime.transport_config[EXTERNAL_CALL_ALLOWED_NUMBERS] = {"bedroom1": [CELL]}
    assert (await invoke(office, "Alex", number_type="home")).get("error")
    assert not any(phone.invites for phone in office.phones)
    assert await invoke(office, "Alex", number_type="mobile") == {"status": "connected"}
    assert sip.parse_sip_uri(office.phones[1].invites[-1].uri).user == CELL
    assert not office.phones[0].invites


@pytest.mark.parametrize("restriction", ["edited", "account", "line", "registration", "external", "routes"])
async def test_transfer_rechecks_access_and_cannot_dial_freeform_numbers(office, restriction):
    from custom_components.voip_stack.pbx.call.origin import CallPermissions
    from custom_components.voip_stack.pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS
    from custom_components.voip_stack.ha.runtime.entry import sip_trunk

    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="home")])
    question = await invoke(office, "Alex")
    assert question["error"] == "contact_number" and CELL not in str(question)
    for target in (CELL, "sip:alex@example.org", "trunk.home." + CELL):
        assert (await invoke(office, target)).get("error")
    if restriction == "edited":
        publish(office, [ContactNumber(HOME, label="home")])
    elif restriction == "account":
        office.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom1"]
    elif restriction == "line":
        await sip_trunk(office.hass, "home").stop()
    else:
        permissions = {"registration": CallPermissions(registration_only_caller="bedroom1"),
                       "external": CallPermissions(external_participant=True),
                       "routes": CallPermissions(allowed_routes=frozenset())}
        office.session.set_routing(permissions=permissions[restriction])
    assert (await invoke(office, "Alex", number_type="mobile")).get("error")
    assert not any(phone.invites for phone in office.phones)


async def test_ended_call_and_old_tool_cannot_complete_a_second_request(office):
    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="home")])
    first = await invoke(office, "Alex")
    assert first["error"] == "contact_number" and await invoke(office, "Alex") == first
    await office.client.terminate()
    await asyncio.wait_for(office.session.terminated.wait(), 3)
    assert await invoke(office, "Alex", number_type="mobile") == {"error": "call_context_expired"}
    assert not current_call_tools(office.hass, office.context)
    assert office.conversation.area_question is None
    assert not any(phone.invites for phone in office.phones)


async def test_receptionist_transfer_schema_does_not_offer_or_accept_number_type(conversations, book_lab):
    from homeassistant.helpers import llm
    from custom_components.voip_stack.ha.assist.receptionist import API_ID

    state = conversations
    book_lab.store.upsert_manual([Contact("alex", "manual", "Alex", numbers=(ContactNumber(CELL, label="cell"),))])
    client, result = await dial(state, "404")
    assert result == "in_call"
    try:
        session = state.calls.get_session(client.dialog_ids.call_id)
        context = call_context(session.control.application.conversation.context)
        api = await llm.async_get_api(state.hass, API_ID, context)
        transfer = next(t for t in api.tools if t.action == "transfer")
        assert "number_type" not in transfer.description and CELL not in api.api_prompt
        arguments = {"destination": "bedroom0", "number_type": "mobile"}
        with pytest.raises(Exception):
            transfer.parameters(arguments)
        for args in (arguments, {"destination": "Alex"}):
            result = (await transfer.async_call(state.hass, ToolInput(transfer.name, args), context)).data
            assert result == {"error": "destination_not_allowed"}
        assert not any(phone.invites for phone in state.phones)
    finally:
        await client.terminate()
        await wait_until(lambda: not state.calls.sessions)


@pytest.mark.parametrize("owner", ["bedroom1", "bedroom0"])
async def test_visible_first_name_uses_the_callers_own_directory(office, owner):
    viewer = phone_subentry_by_endpoint_id(office.entry, owner)
    publish(office, [ContactNumber(CELL, label="cell")], name="Chiara Esempio",
            share_override="share", visible_to=(viewer.subentry_id,))
    result = await invoke(office, "Chiara", number_type="mobile")
    if owner == "bedroom1":
        assert result == {"status": "connected"}
        assert sip.parse_sip_uri(office.phones[0].invites[-1].uri).user == CELL
    else:
        assert result == {"error": "destination_not_allowed"}
        assert not any(phone.invites for phone in office.phones)


async def test_same_first_name_requires_surname_even_with_different_number_types(office):
    publish(office, [ContactNumber(CELL, label="cell")], name="Chiara Esempio")
    publish(office, [ContactNumber(HOME, label="home")], name="Chiara Rossi", identity="other")
    assert (await invoke(office, "Chiara", number_type="mobile"))["error"] == "ambiguous_contact"
    assert not any(phone.invites for phone in office.phones)
    assert await invoke(office, "Chiara Esempio", number_type="mobile") == {"status": "connected"}


@pytest.mark.parametrize(("kind", "expected"), [("work", WORK), ("extension", "bedroom0")])
async def test_work_number_and_linked_extension_are_independent(office, kind, expected):
    publish(office, [ContactNumber(CELL, label="cell", preferred=True), ContactNumber(WORK, label="work")],
            linked=True)
    assert await invoke(office, "Alex", number_type=kind) == {"status": "connected"}
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == expected


async def test_missing_work_number_never_falls_back_to_the_extension(office):
    publish(office, [ContactNumber(CELL, label="cell")], linked=True)
    result = await invoke(office, "Alex", number_type="work")
    assert result["error"] == "contact_number_missing"
    assert set(result["choices"]) == {"mobile", "extension"}
    assert office.conversation.area_question.complete("in ufficio") == "in ufficio"
    assert not any(phone.invites for phone in office.phones)


async def test_no_answer_returns_to_the_same_conversation_without_starting_a_duplicate(office):
    publish(office, [ContactNumber(CELL, label="cell")])
    office.runtime.transport_config["default_ringing_timeout"] = 1
    office.phones[0].auto_answer = False
    task = asyncio.create_task(invoke(office, "Alex"))
    try:
        await asyncio.wait_for(office.phones[0].invited.wait(), 2)
        assert await invoke(office, "Alex") == {"error": "transfer_in_progress"}
        assert await asyncio.wait_for(task, 4) == {"status": "not_answered", "resumed": True}
        assert office.session.control.application.conversation is office.conversation
        assert not office.conversation.detached
        assert len(office.phones[0].invites) == 1
        assert office.session.metadata["assist_transfer_destination"] == "Alex"
        assert office.session.metadata["assist_transfer_result"] == "not_answered"
        assert not any(t.action in {"status", "resume"} for t in current_call_tools(office.hass, office.context))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("text", ["Chiama Chiara al cellulare", "Mi passi Chiara al cellulare"])
async def test_italian_transfer_chooses_requested_type_over_explicit_preference(office, text):
    publish(office, [ContactNumber(HOME, label="home", preferred=True),
                     ContactNumber(CELL, label="cell")], name="Chiara Esempio")
    result = await async_converse(office.hass, text, None, office.context, language="it")
    assert CELL not in str(result.response.as_dict())
    assert sip.parse_sip_uri(office.phones[0].invites[-1].uri).user == CELL


@pytest.mark.parametrize("reply", ["Al cellulare", "a casa", "all'interno", "un'altra domanda", "Il secondo."])
async def test_real_followup_consumes_just_one_turn(office, monkeypatch, hass_storage, reply):
    from homeassistant.components import assist_pipeline, tts
    from homeassistant.components.assist_pipeline.pipeline import (
        STORAGE_KEY, STORAGE_VERSION, STORAGE_VERSION_MINOR,
    )

    ordered = reply == "Il secondo."
    numbers = [ContactNumber(HOME, label="home"), ContactNumber(CELL, label="cell")]
    if ordered:
        numbers.append(ContactNumber(WORK, label="cell"))
    publish(office, numbers, linked=True)
    command = "Mi passi Alex al cellulare" if ordered else "Mi passi Alex in ufficio"
    ask = await async_converse(office.hass, command, None, office.context, language="it")
    text = ask.response.speech["plain"]["speech"]
    expected = ("primo", "secondo") if ordered else ("cellulare", "casa", "interno")
    assert all(kind in text for kind in expected) and "ufficio" not in text
    assert office.conversation.area_question.name == "Alex"
    pipeline = dict(id="test-it", name="Test", language="it",
        conversation_engine="conversation.home_assistant", conversation_language="it",
        prefer_local_intents=False, stt_engine="stt.fixture", stt_language="it",
        tts_engine="tts.fixture", tts_language="it-IT", tts_voice=None, wake_word_id=None, wake_word_entity=None)
    hass_storage[STORAGE_KEY] = {"version": STORAGE_VERSION, "minor_version": STORAGE_VERSION_MINOR,
        "data": {"preferred_item": "test-it", "items": [pipeline]}}
    assert await assist_pipeline.async_setup(office.hass, {})

    async def audio(_reader):
        yield bytes(640)

    results = iter([None, None, reply])

    async def stt(_hass, **options):
        assert options["end_stage"] == assist_pipeline.PipelineStage.STT
        text = next(results)
        if text is None:
            options["event_callback"](SimpleNamespace(type="error", data={"code": "stt-no-text-recognized"}))
            return
        options["event_callback"](SimpleNamespace(type="stt-end", data={"stt_output": {"text": text}}))

    def speech(*, hass, engine, language, options):
        return SimpleNamespace(engine=engine, token="fixture", content_type="audio/wav", url="/fixture",
            media_source_id="fixture", async_set_message=lambda text: None, supports_streaming_input=False)

    monkeypatch.setattr(assist_pipeline, "async_pipeline_from_audio_stream", stt)
    monkeypatch.setattr(office.conversation, "_audio_stream", audio)
    monkeypatch.setattr(tts, "async_create_stream", speech)
    monkeypatch.setattr(office.conversation, "_stream_tts", AsyncMock())
    question = office.conversation.area_question
    for _ in range(2):
        assert await asyncio.wait_for(office.audio_turn(office.conversation, ask.conversation_id), 4)
        await office.conversation._finish_tts_turn()
        assert office.conversation.area_question is question
        assert office.session.live and not any(phone.invites for phone in office.phones)
        office.conversation._stream_tts.assert_not_called()
    await asyncio.wait_for(office.audio_turn(office.conversation, ask.conversation_id), 4)
    assert office.conversation.area_question is None
    if reply == "un'altra domanda":
        await office.conversation._finish_tts_turn()
        assert not any(phone.invites for phone in office.phones)
        assert office.session.live
        return
    invite, = office.phones[0].invites
    target = {"Al cellulare": CELL, "a casa": HOME, "all'interno": "bedroom0", "Il secondo.": WORK}
    assert sip.parse_sip_uri(invite.uri).user == target[reply]


def install_alias(state, *, two_mobiles=False):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    numbers = [ContactNumber(CELL, label="cell"), ContactNumber(WORK, label="work")]
    if two_mobiles:
        numbers.insert(0, ContactNumber(HOME, label="cell"))
    publish(state, numbers, directory_only=True)
    host, port = state.phones[0].transport.get_extra_info("sockname")
    state.roster.append(RosterEntry(CELL, account_username=CELL, sip_uri=f"sip:wrong@{host}:{port}"))
    state.runtime.directory.replace(state.roster)
    assert resolve_ha_router(CELL, state.roster, trunk_ready=True).action is not RouteAction.TRUNK


@pytest.mark.parametrize("source", ["sentence", "tool"])
@pytest.mark.parametrize("two_mobiles", [False, True])
async def test_satellite_phone_dials_the_selected_line_not_a_matching_alias(
        trunks, esp_phones, book_lab, tmp_path, monkeypatch, source, two_mobiles):
    from homeassistant.core import Context
    from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext
    from custom_components.voip_stack.ha.assist import assist_intents
    from custom_components.voip_stack.llm import async_get_tools

    state = book_lab
    phone = esp_phones[0]
    await setup_language(state.hass, monkeypatch, tmp_path, phone.endpoint.ha_device_id)
    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[phone.device]))
    install_alias(state, two_mobiles=two_mobiles)
    context = Context()
    llm = LLMContext(platform="conversation", context=context, language="it",
                     assistant="conversation", device_id=phone.endpoint.device_id)
    api = async_get_tools(state.hass, llm, LLM_API_ASSIST)
    tool = next(t for t in api.tools if t.name == "voip_stack__VoipCall")
    assert CELL not in api.prompt and CELL not in tool.description
    choice = await tool.async_call(state.hass, ToolInput(tool.name, {"target": "Alex"}), llm)
    assert not phone.delivered and CELL not in str(choice.data) and choice.data["response_type"] == "query_answer"
    args = {"target": "Alex", "number_type": "mobile"}
    if two_mobiles:
        prompt = await tool.async_call(state.hass, ToolInput(tool.name, args), llm)
        assert not phone.delivered and prompt.data["response_type"] == "query_answer"
        assert CELL not in str(prompt.data) and HOME not in str(prompt.data)
        args["mobile_position"] = 2
    if source == "tool":
        outcome = await tool.async_call(state.hass, ToolInput(tool.name, args), llm)
        assert CELL not in str(outcome.data)
    else:
        phrase = "Chiama Alex al secondo cellulare" if two_mobiles else "Chiama Alex al cellulare"
        response = await async_converse(state.hass, phrase, None, context,
            language="it", device_id=phone.endpoint.device_id)
        assert CELL not in str(response.response.as_dict())
    assert phone.delivered[0]["dest"] == "trunk.work." + CELL
    caller = await connected(phone)
    try:
        assert sip.parse_sip_uri(state.phones[1].invites[-1].uri).user == CELL
        assert not state.phones[0].invites
    finally:
        await caller.terminate()
        await idle(state)


async def test_same_kind_prefers_only_an_explicitly_selected_number(office):
    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(WORK, label="cell", preferred=True)])
    assert await invoke(office, "Alex", number_type="mobile") == {"status": "connected"}
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == WORK


@pytest.mark.parametrize("reply,expected", [("il primo", CELL), ("il secondo", WORK)])
async def test_two_public_mobiles_ask_once_and_dial_only_the_spoken_choice(office, reply, expected):
    publish(office, [ContactNumber(HOME, label="cell", private=True), ContactNumber(CELL, label="cell"),
                     ContactNumber(WORK, label="cell")], linked=True, name="Chiara Esempio")
    response = await async_converse(office.hass, "Chiama Chiara al cellulare", None, office.context, language="it")
    speech = response.response.speech["plain"]["speech"].casefold()
    assert "primo" in speech and "secondo" in speech
    assert not any(c.isdigit() for c in speech)
    assert not any(phone.invites for phone in office.phones)
    question = office.conversation.area_question
    resolved = await async_converse(office.hass, question.complete(reply), response.conversation_id,
                                    office.context, language="it")
    assert not resolved.response.error_code
    assert all(value not in str(resolved.response.as_dict()) for value in (CELL, WORK, HOME))
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == expected


async def test_mobile_position_is_scoped_to_the_public_mobiles_only(office):
    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="home"),
                     ContactNumber(WORK, label="cell")])
    prompt = await invoke(office, "Alex", number_type="mobile")
    assert prompt["error"] == "ambiguous_number" and prompt["mobile_count"] == 2
    assert all(value not in str(prompt) for value in (CELL, WORK, HOME))
    for kind, position in (("mobile", 0), ("mobile", 3), ("home", 1), ("extension", 2)):
        result = await invoke(office, "Alex", number_type=kind, mobile_position=position)
        assert result.get("error")
    assert not any(phone.invites for phone in office.phones)
    assert await invoke(office, "Alex", number_type="mobile", mobile_position=2) == {"status": "connected"}
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == WORK


async def test_removing_permission_cannot_move_a_different_mobile_into_the_chosen_position(office):
    from custom_components.voip_stack.pbx.plan.trunk_policy import (
        EXTERNAL_CALL_ALLOWED_NUMBERS, EXTERNAL_CALL_BLOCKED_ENDPOINTS,
    )
    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(WORK, label="cell")])
    assert (await invoke(office, "Alex", number_type="mobile"))["mobile_count"] == 2
    office.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom1"]
    office.runtime.transport_config[EXTERNAL_CALL_ALLOWED_NUMBERS] = {"bedroom1": [WORK]}
    first = await invoke(office, "Alex", number_type="mobile", mobile_position=1)
    assert first["error"] == "destination_not_allowed"
    assert not any(phone.invites for phone in office.phones)
    second = await invoke(office, "Alex", number_type="mobile", mobile_position=2)
    assert second == {"status": "connected"}
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == WORK


async def test_no_mobile_on_a_published_phone_requires_a_new_choice(office):
    publish(office, [ContactNumber(CELL, label="cell", private=True)], linked=True)
    result = await invoke(office, "bedroom0", number_type="mobile")
    assert result["error"] == "contact_number_missing" and result["choices"] == ["extension"]
    assert CELL not in str(result) and not any(phone.invites for phone in office.phones)


async def test_an_edit_revokes_a_pending_number_question(office):
    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="home")])
    assert (await invoke(office, "Alex"))["error"] == "contact_number"
    question = office.conversation.area_question
    publish(office, [ContactNumber(WORK, label="cell")])
    assert question.complete("al cellulare") == "al cellulare"
    assert not any(phone.invites for phone in office.phones)


@pytest.mark.parametrize("linked", [False, True])
async def test_imported_card_calls_the_extension_or_asks_but_never_assumes_a_mobile(office, linked):
    publish(office, [ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="home")],
            linked=linked, directory_only=True, name="Chiara Esempio")
    ask = await async_converse(office.hass, "Chiama Chiara", None, office.context, language="it")
    text = ask.response.speech["plain"]["speech"]
    if linked:
        assert CELL not in text and sip.parse_sip_uri(office.phones[0].invites[-1].uri).user == "bedroom0"
        return
    assert all(kind in text for kind in ("cellulare", "casa")) and "interno" not in text and "ufficio" not in text
    assert CELL not in text and HOME not in text
    assert not any(phone.invites for phone in office.phones)
    assert await invoke(office, "Chiara", number_type="mobile") == {"status": "connected"}
    assert sip.parse_sip_uri(office.phones[0].invites[-1].uri).user == CELL


@pytest.mark.parametrize("login", ["bedroom0", "205"])
@pytest.mark.parametrize(("name", "requested"), [
    ("Lina", ""), ("Lina", "work"), ("Lina Fittizia", "mobile"), ("Lina", "extension"),
])
async def test_visible_account_alias_identifies_one_imported_card_with_several_lines(
        office, name, requested, login):
    from .test_trunk_calls_ha import sip_test_account

    aliases = {"bedroom0": "Lina Fittizia", "bedroom1": "Portatile della sede"}
    links = tuple(AccountLink(office.entry.entry_id,
        phone_subentry_by_endpoint_id(office.entry, key).subentry_id) for key in aliases)
    if login != "bedroom0":
        await register_shared_phone(office, 0, network=True, expires=0)
        office.runtime.endpoints.update("bedroom0", username=login)
        sip_test_account(office, "bedroom0")
        await register_shared_phone(office, 0, network=True, username=login)
    for index, (identity, title) in enumerate(aliases.items()):
        office.runtime.endpoints.update(identity, name=title, extension=str(205 + index))
    office.store.upsert_manual([
        Contact("studio", "manual", "STUDIO FITTIZIA LINA", account_links=links, directory_only=True,
            numbers=(ContactNumber("205", label="work", preferred=True),
                     ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="home"))),
        Contact("other", "manual", "Azienda Lina", numbers=(ContactNumber(HOME, label="home"),)),
    ])
    office.roster[:] = compose_directory_entries(office.hass, [], registered_roster_entries(office.hass))
    office.runtime.directory.replace(office.roster)
    assert all(office.runtime.directory.resolve(key).linked_contact_id == "studio" for key in (login, "bedroom1"))
    if requested == "work":
        result = await invoke(office, name, number_type=requested)
        assert result["error"] == "contact_number_missing" and "work" not in result["choices"]
        assert not any(phone.invites for phone in office.phones)
        return
    text = "Chiama " + name + {"": "", "extension": " all'interno", "mobile": " al cellulare"}[requested]
    result = await async_converse(office.hass, text, None, office.context, language="it")
    assert CELL not in str(result.response.as_dict())
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == (CELL if requested == "mobile" else login)
    if requested != "mobile":
        assert office.session.participants.dest_endpoint_id == "bedroom0"


# Leave both target phones registered and idle while a third account talks to Assist.
@pytest.mark.parametrize("office", [{"caller": "source"}], indirect=True)
@pytest.mark.parametrize(("second_name", "name", "kind", "endpoint"), [
    ("Portatile della sede", "Lina", "", "bedroom0"),
    ("Portatile della sede", "Lina", "extension", "bedroom0"),
    ("Portatile della sede", "Portatile della sede", "", "bedroom1"),
    ("Portatile della sede", "Portatile della sede", "extension", "bedroom1"),
    ("Lina portatile", "Lina", "extension", "bedroom0"),
    ("Lina portatile", "Lina portatile", "extension", "bedroom1"),
])
async def test_two_named_extensions_remain_separately_callable_without_duplicate_tel_fields(
        office, second_name, name, kind, endpoint):
    aliases = {"bedroom0": "Lina Fittizia", "bedroom1": second_name}
    for index, (identity, title) in enumerate(aliases.items()):
        office.runtime.endpoints.update(identity, name=title, extension=str(205 + index))
    links = tuple(AccountLink(office.entry.entry_id,
        phone_subentry_by_endpoint_id(office.entry, key).subentry_id) for key in aliases)
    office.store.upsert_manual([Contact("studio", "manual", aliases["bedroom0"], account_links=links,
        directory_only=True, numbers=(ContactNumber(CELL, label="cell"), ContactNumber(HOME, label="home")))])
    office.roster[:] = compose_directory_entries(office.hass, [], registered_roster_entries(office.hass))
    office.runtime.directory.replace(office.roster)
    assert office.session.participants.source_endpoint_id not in aliases
    for identity in aliases:
        assert office.runtime.directory.resolve(identity).sip_contacts.registered
        assert not office.runtime.endpoints.require(identity).active_call_id
    result = await invoke(office, name, **({"number_type": kind} if kind else {}))
    assert result == {"status": "connected"}
    assert office.session.participants.dest_endpoint_id == endpoint
    invite, = [message for phone in office.phones for message in phone.invites]
    assert sip.parse_sip_uri(invite.uri).user == endpoint


@pytest.mark.parametrize("blocked", [False, True])
async def test_satellite_account_callback_carries_only_the_selected_number(
        trunks, book_lab, tmp_path, monkeypatch, blocked):
    from homeassistant.core import Context
    from custom_components.voip_stack.ha.assist import assist_intents
    from custom_components.voip_stack.pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS

    state = book_lab
    source = state.runtime.endpoints.require("bedroom1")
    device = {"device_id": source.ha_device_id, "endpoint_id": source.endpoint_id, "name": source.name}
    await setup_language(state.hass, monkeypatch, tmp_path, source.ha_device_id)
    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[device]))
    install_alias(state)
    if blocked:
        state.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = [source.endpoint_id]
    result = await async_converse(state.hass, "Chiama Alex al cellulare", None, Context(),
                                  language="it", device_id=source.ha_device_id)
    assert CELL not in str(result.response.as_dict())
    if blocked:
        assert result.response.error_code
        assert not any(phone.invites for phone in state.phones)
        return
    assert not result.response.error_code
    target, caller = state.phones
    try:
        await asyncio.wait_for(target.invited.wait(), 3)
        assert sip.parse_sip_uri(caller.invites[-1].uri).user == source.username
        assert sip.parse_sip_uri(target.invites[-1].uri).user == CELL
        await wait_until(lambda: any(message.method == "ACK" for message in target.requests))
    finally:
        if caller.invites:
            caller.remote_hangup()
        await idle(state)


async def test_fax_and_other_numbers_can_be_chosen_by_type(office):
    publish(office, [ContactNumber(HOME, label="fax"), ContactNumber(WORK, label="pager")])
    assert await invoke(office, "Alex") == {"error": "contact_number", "target": "Alex", "number_type": "",
                                            "choices": ["fax", "other"]}
    assert not any(phone.invites for phone in office.phones)
    assert await invoke(office, "Alex", number_type="other") == {"status": "connected"}
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == WORK


async def test_a_saved_name_that_ends_like_a_number_type_is_that_person(office):
    publish(office, [ContactNumber(HOME, label="work")], name="Studio Fax", identity="studio")
    assert await invoke(office, "Studio Fax") == {"status": "connected"}
    invite, = office.phones[0].invites
    assert sip.parse_sip_uri(invite.uri).user == HOME


async def test_a_caller_searches_the_phonebook_with_its_own_contacts(office):
    from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id

    caller = office.session.participants.source_endpoint_id
    publish(office, [ContactNumber(CELL, label="cell")], visible_to=(viewer_id(office.entry, caller),),
            share_override="share")
    tool = next(t for t in current_call_tools(office.hass, office.context) if t.action == "find_contact")

    async def search():
        return (await tool.async_call(office.hass, ToolInput(tool.name, {"target": "Alex"}),
                                      call_context(office.context))).data

    found = {"name": "Alex", "default": "mobile", "default_number": CELL,
             "numbers": [{"type": "mobile", "number": CELL}]}
    assert await search() == {"contacts": [found], "total": 1}
    result = await async_converse(office.hass, "che numero ha Alex", None, office.context, language="it")
    assert result.response.speech["plain"]["speech"] == f"Alex: cellulare {CELL}."
    publish(office, [ContactNumber(CELL, label="cell")], visible_to=("someone-else",), share_override="share")
    assert await search() == {"error": "not_found"}
