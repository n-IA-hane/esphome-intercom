"""One phonebook search for Assist agents, sentences, satellites and text chats."""

from unittest.mock import AsyncMock

import pytest
from homeassistant.auth.const import GROUP_ID_READ_ONLY
from homeassistant.components.conversation.agent_manager import async_converse
from homeassistant.core import Context
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, ToolInput

from custom_components.voip_stack.ha.assist import assist_intents
from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
from custom_components.voip_stack.llm import async_get_tools

from .test_assist_spoken_commands_ha import setup_language
from .test_contact_actions_ha import SECRET, actions as actions
from .test_contacts_websocket_ha import book_lab as book_lab, lab as lab, ws as ws
from .test_linked_contacts_ha import account
from .test_person_name_routing_ha import HOME, MOBILE, OFFICE, calls as calls, number, person
from .test_trunk_access_ha import _custom_integrations as _custom_integrations

pytestmark = pytest.mark.ha
TOOL = "voip_stack__VoipFindContact"


@pytest.fixture
async def voice(actions, tmp_path, monkeypatch):
    """The real tool and sentences over a phonebook with one linked person."""
    async def language(code):
        await setup_language(actions.hass, monkeypatch, tmp_path, "account", code)

    await language("it")
    desk = account(actions, "dan", "418", "Dan desk")
    await actions.publish(
        person("d", "Dan Example", number(MOBILE, "cell"), number(SECRET, "home", private=True), links=[desk]),
        person("t", "Two Numbers", number(HOME, "home"), number(OFFICE, "fax")))

    async def search(target, *, device_id=None, context=None):
        request = LLMContext(platform="conversation", context=context or Context(), language="it",
                             assistant="conversation", device_id=device_id)
        tools = async_get_tools(actions.hass, request, LLM_API_ASSIST).tools
        tool = next(tool for tool in tools if tool.name == TOOL)
        assert tool.annotations.read_only and not tool.annotations.destructive
        return (await tool.async_call(actions.hass, ToolInput(tool.name, {"target": target}), request)).data, tools

    actions.language, actions.search = language, search
    return actions


async def test_a_text_chat_only_gets_the_search_and_reads_it_like_the_action(voice):
    result, tools = await voice.search("dan")
    assert [tool.name for tool in tools] == [TOOL]
    assert result["response_type"] == "query_answer"
    slots = result["speech_slots"]
    assert {key: slots[key] for key in ("contacts", "total")} == await voice.find("dan")
    assert slots["contacts"][0]["default_number"] == "418" and SECRET not in str(result)
    missing, _tools = await voice.search("nobody")
    assert "speech_slots" not in missing and "nobody" in missing["speech"]["plain"]["speech"]


async def test_a_long_result_is_cut_and_says_how_many_there_are(voice):
    await voice.publish(*(person(f"p{n}", f"Team {n}", number(f"+96115555{n:02}", "work")) for n in range(12)))
    slots = (await voice.search("team"))[0]["speech_slots"]
    assert (len(slots["contacts"]), slots["total"]) == (5, 12)
    answer = await async_converse(voice.hass, "cerca team in rubrica", None, Context(), language="it")
    speech = answer.response.speech["plain"]["speech"]
    assert speech.count("ufficio") == 5 and speech.endswith("Dimmi il nome completo.")


async def test_only_the_exact_satellite_account_adds_its_own_contacts(voice, monkeypatch):
    endpoint = voice.runtime.endpoints.by_username("dan")
    viewer = viewer_id(voice.entry, endpoint.endpoint_id)
    await voice.publish(person("p", "Personal Doctor", number("+9611555520", "work"), visible_to=(viewer,),
                               share_override="share"))
    phone = {"device_id": "satellite", "endpoint_id": endpoint.endpoint_id, "name": "Bedroom"}
    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[phone]))

    async def total(**options):
        return (await voice.search("doctor", **options))[0].get("speech_slots", {}).get("total", 0)

    assert await total(device_id="satellite") == 1
    assert await total() == 0
    # Another device in the same area may start calls on this phone, never read its contacts.
    monkeypatch.setattr(assist_intents, "_origin_device", AsyncMock(return_value=phone))
    assert await total(device_id="speaker-in-the-same-room") == 0


async def test_the_search_follows_the_phonebook_permission(voice):
    outsider = await voice.hass.auth.async_create_user("Nobody", group_ids=[])
    reader = await voice.hass.auth.async_create_user("Reader", group_ids=[GROUP_ID_READ_ONLY])
    assert "speech_slots" not in (await voice.search("dan", context=Context(user_id=outsider.id)))[0]
    assert (await voice.search("dan", context=Context(user_id=reader.id)))[0]["speech_slots"]["total"] == 1


@pytest.mark.parametrize(("language", "question", "missing", "labels"), [
    ("it", "qual è il numero di {}", "cerca {} in rubrica", ("interno", "cellulare", "casa", "fax")),
    ("en", "what is {}'s number", "look up {} in the phonebook", ("extension", "mobile", "home", "fax")),
    ("de", "sag mir die Nummer von {}", "suche {} im Telefonbuch", ("Nebenstelle", "Handy", "zu Hause", "Fax")),
    ("fr", "quel est le numéro de {}", "cherche {} dans le répertoire", ("poste", "portable", "domicile", "fax")),
    ("cs", "jaké je číslo na {}", "najdi {} v telefonním seznamu", ("linka", "mobil", "domů", "fax")),
    ("ar", "ما هو رقم {}", "ابحث عن {} في دليل الهاتف", ("التحويلة", "الجوال", "المنزل", "الفاكس")),
])
async def test_spoken_questions_need_no_language_model(voice, language, question, missing, labels):
    await voice.language(language)

    async def ask(text):
        response = (await async_converse(voice.hass, text, None, Context(), language=language)).response
        return response.speech["plain"]["speech"], response.error_code

    extension, mobile, home, fax = labels
    assert await ask(question.format("Dan Example")) == (f"Dan Example: {extension} 418, {mobile} {MOBILE}.", None)
    assert await ask(question.format("Two Numbers")) == (f"Two Numbers: {home} {HOME}, {fax} {OFFICE}.", None)
    speech, error = await ask(missing.format("Nobody"))
    assert "Nobody" in speech and "{" not in speech and error is not None
