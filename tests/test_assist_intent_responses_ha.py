"""VoIP responses through HA sentence recognition and template rendering."""

from pathlib import Path
from unittest.mock import AsyncMock

from homeassistant.core import Context
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, ToolInput
from homeassistant.setup import async_setup_component
from homeassistant.components.conversation.agent_manager import async_converse
import pytest
from pytest_homeassistant.common import MockConfigEntry
import yaml

from custom_components.voip_stack.ha.assist import assist_intents
from custom_components.voip_stack.llm import async_get_tools
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

pytestmark = pytest.mark.ha
EXAMPLES = Path(__file__).parents[1] / "examples/home-assistant/custom_sentences"


@pytest.fixture(autouse=True)
def isolated_sentence_directory(hass, tmp_path):
    """Keep generated sentence variants out of the checked-in HA fixture."""
    hass.config.config_dir = str(tmp_path)


@pytest.fixture
def contact_directory(hass, monkeypatch):
    """Use native HA areas and phonebook state with a bounded ESP inventory."""
    def configure(entries=(), *, device_count=1):
        area = ar.async_get(hass).async_create("Casa")
        entry = MockConfigEntry(domain="esphome")
        entry.add_to_hass(hass)
        registry = dr.async_get(hass)
        devices = []
        for name in ("Spotpear", "Box")[:device_count]:
            device = registry.async_get_or_create(
                config_entry_id=entry.entry_id, identifiers={("esphome", name)}, name=name)
            registry.async_update_device(device.id, area_id=area.id)
            devices.append({"device_id": device.id, "name": name, "route_id": name.lower()})
        monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=devices))
        # Assist reads the live directory, not the phonebook sensor attribute.
        voip = MockConfigEntry(domain="voip_stack")
        voip.add_to_hass(hass)
        voip.runtime_data = VoipStackRuntime(
            transport_config={}, assist_config={}, trunk_config={},
            endpoints=EndpointRegistry(), phones=None, directory=PhoneDirectory(entries))
        return devices

    return configure


async def test_exact_contact_wins_over_device_area(hass, contact_directory):
    contact_directory([RosterEntry("Casa"), RosterEntry("paging-casa", name="Paging Group Casa")])
    resolution = await assist_intents._resolve_contact_or_area(hass, "Casa")
    assert resolution == assist_intents.ContactResolution(
        canonical="Casa", matches=("Casa",), source="phonebook")


@pytest.mark.parametrize("device_count", [1, 2])
async def test_area_only_target_uses_area_owner(hass, contact_directory, device_count):
    contact_directory(device_count=device_count)
    resolution = await assist_intents._resolve_contact_or_area(hass, "Casa")
    if device_count == 1:
        assert resolution == assist_intents.ContactResolution(
            canonical="Spotpear", matches=("Spotpear",), source="area")
    else:
        assert resolution == assist_intents.ContactResolution(
            error="ambiguous_area_device", matches=("Spotpear", "Box"), source="area")


async def test_explicit_contact_alias_ambiguity_is_preserved(hass, contact_directory):
    contact_directory([
        RosterEntry("desk", name="Desk", metadata={"aliases": ["Family"]}),
        RosterEntry("mobile", name="Mobile", metadata={"alias": "Family"}),
    ])
    resolution = await assist_intents._resolve_contact_or_area(hass, "Family")
    assert resolution == assist_intents.ContactResolution(error="ambiguous", matches=("Desk", "Mobile"))


async def test_satellite_llm_call_uses_exact_contact_and_origin_context(hass, contact_directory):
    devices = contact_directory([RosterEntry("Casa")])
    hass.config.location_name = "Casa"
    assist_intents.async_register_assist_intents(hass)
    records = []

    async def action(call):
        records.append(call)

    # This local recorder is the native ESP API boundary, never a real call.
    hass.services.async_register("esphome", "spotpear_start_call", action)
    context = Context()
    llm_context = LLMContext(platform="conversation", context=context, language="it",
                             assistant="conversation", device_id=devices[0]["device_id"])
    tools = async_get_tools(hass, llm_context, LLM_API_ASSIST)
    assert tools is not None
    assert {tool.name for tool in tools.tools} == {f"voip_stack__{t}" for t in assist_intents.INTENT_TYPES}
    call = next(tool for tool in tools.tools if tool.name == "voip_stack__VoipCall")
    result = await call.async_call(hass, ToolInput(call.name, {"target": "Casa"}), llm_context)
    assert result.data["response_type"] == "action_done"
    assert result.data["speech"]["plain"]["speech"] == "Calling Casa."
    assert len(records) == 1
    assert records[0].domain == "esphome"
    assert records[0].service == "spotpear_start_call"
    assert records[0].data == {"dest": "Casa"}
    assert records[0].context is context


async def prepare(hass, monkeypatch, language, *, legacy=False, silent=False):
    data = yaml.safe_load((EXAMPLES / language / "voip_stack.yaml").read_text())
    if legacy:
        data.pop("responses")
        for definition in data["intents"].values():
            for group in definition["data"]:
                group.pop("slots")
                group.pop("response")
        data["intents"]["VoipCall"]["data"][0]["sentences"] = ["telephone {target} now"]
    if silent:
        data["responses"]["intents"]["VoipCall"]["default"] = "{{ '' }}"
    path = Path(hass.config.path("custom_sentences", language, "voip_stack.yaml"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    assist_intents.async_register_assist_intents(hass)
    monkeypatch.setattr(assist_intents, "_origin_device", AsyncMock(return_value={"device_id": "desk", "name": "Desk"}))
    resolve = AsyncMock(return_value=assist_intents.ContactResolution(canonical="Kitchen phone"))
    monkeypatch.setattr(assist_intents, "_resolve_contact_or_area", resolve)
    records = []

    async def action(call):
        records.append(call)

    for service in ("call", "hangup", "answer", "decline"):
        hass.services.async_register("voip_stack", service, action)
    return resolve, records


@pytest.mark.parametrize("language,text,expected", [
    ("cs", "zavolej kuchyn", "Volám Kitchen phone."),
    ("en", "call kitchen", "Calling Kitchen phone."),
    ("it", "chiama cucina", "Chiamo Kitchen phone."),
    ("de", "rufe küche an", "Ich rufe Kitchen phone an."),
    ("fr", "appelle cuisine", "J'appelle Kitchen phone."),
])
async def test_localized_success_uses_resolved_contact(hass, monkeypatch, language, text, expected):
    _resolve, records = await prepare(hass, monkeypatch, language)
    result = await async_converse(hass, text, None, Context(), language=language)
    assert result.response.speech["plain"]["speech"] == expected
    assert records[0].data["destination"] == "Kitchen phone"
    assert result.response.as_dict()["response_type"] == "action_done"


@pytest.mark.parametrize(("language", "command", "first", "second", "number", "pair", "order"), [
    ("it", "chiama Nila {}", "al primo cellulare", "al secondo cellulare",
     "al cellulare numero {}", "il primo o il secondo", "rubrica"),
    ("en", "call Nila {}", "on the first mobile", "on the second mobile",
     "on mobile number {}", "the first or the second", "phonebook"),
    ("de", "ruf Nila {} an", "auf dem ersten Handy", "auf dem zweiten Handy",
     "auf Handy Nummer {}", "die erste oder die zweite", "Telefonbuch"),
    ("fr", "appelle Nila {}", "sur son premier portable", "sur son deuxième portable",
     "sur son portable numéro {}", "le premier ou le deuxième", "répertoire"),
    ("cs", "zavolej Nila {}", "na první mobil", "na druhý mobil",
     "na mobil číslo {}", "první, nebo druhé", "telefonním seznamu"),
    ("ar", "اتصل بنيلا {}", "على الجوال الأول", "على الجوال الثاني",
     "على الجوال رقم {}", "الأول أم الثاني", "دليل الهاتف"),
])
async def test_mobile_position_is_separate_from_the_spoken_name(
        hass, monkeypatch, language, command, first, second, number, pair, order):
    resolve, records = await prepare(hass, monkeypatch, language)
    name = "نيلا" if language == "ar" else "Nila"
    plain = command.replace(" {}", "")
    for count in (2, 3):
        resolve.return_value = assist_intents.ContactResolution(
            canonical=name, error="ambiguous_number", number_type="mobile", mobile_count=count)
        result = await async_converse(hass, plain, None, Context(), language=language)
        speech = result.response.speech["plain"]["speech"]
        assert name in speech and order in speech
        assert (pair in speech) == (count == 2)
        assert "".join(ch for ch in speech if ch.isdigit()) == ("" if count == 2 else "3")
        assert resolve.await_args.args[1] == name and not resolve.await_args.kwargs
        assert not records

    resolve.return_value = assist_intents.ContactResolution(
        canonical=name, error="ambiguous_number", number_type="work", mobile_count=2)
    generic = await async_converse(hass, plain, None, Context(), language=language)
    assert pair not in generic.response.speech["plain"]["speech"] and not records

    resolve.return_value = assist_intents.ContactResolution(canonical=name)
    three = {"it": "tre", "en": "three", "de": "drei", "fr": "trois", "cs": "tři", "ar": "ثلاثة"}[language]
    for position, words in ((1, first), (2, second), (3, number.format(3)),
                            (3, number.format(three)), (50, number.format(50))):
        result = await async_converse(hass, command.format(words), None, Context(), language=language)
        assert result.response.error_code is None
        assert resolve.await_args.args[1] == name
        assert resolve.await_args.kwargs == {"number_type": "mobile", "mobile_position": position}
        assert type(resolve.await_args.kwargs["mobile_position"]) is int
    assert len(records) == 5


@pytest.mark.parametrize("language,text,fragment", [
    ("cs", "zavolej nikam", "nikam"),
    ("en", "call nowhere", "nowhere"),
    ("it", "chiama nessuno", "nessuno"),
    ("de", "rufe niemand an", "niemand"),
    ("fr", "appelle nulle part", "nulle part"),
])
async def test_localized_error_keeps_target_and_error_type(hass, monkeypatch, language, text, fragment):
    resolve, records = await prepare(hass, monkeypatch, language)
    resolve.return_value = assist_intents.ContactResolution(error="not_found")
    result = await async_converse(hass, text, None, Context(), language=language)
    assert fragment in result.response.speech["plain"]["speech"]
    assert result.response.as_dict()["response_type"] == "error"
    assert result.response.as_dict()["data"]["code"] == "failed_to_handle"
    assert records == []


async def test_reload_activates_updated_sentences_and_responses_without_restart(hass, monkeypatch):
    """Use HA's conversation service after replacing a legacy file in the test directory."""
    _resolve, records = await prepare(hass, monkeypatch, "it", legacy=True)
    before = await async_converse(hass, "telephone cucina now", None, Context(), language="it")
    assert before.response.speech["plain"]["speech"] == "Calling Kitchen phone."
    path = Path(hass.config.path("custom_sentences", "it", "voip_stack.yaml"))
    path.write_bytes((EXAMPLES / "it" / "voip_stack.yaml").read_bytes())
    await hass.services.async_call("conversation", "reload", {"language": "it"}, blocking=True)
    after = await async_converse(hass, "chiama cucina", None, Context(), language="it")
    assert after.response.speech["plain"]["speech"] == "Chiamo Kitchen phone."
    assert [call.service for call in records] == ["call", "call"]


async def test_old_custom_sentences_keep_existing_fallback(hass, monkeypatch):
    await prepare(hass, monkeypatch, "en", legacy=True)
    result = await async_converse(hass, "telephone kitchen now", None, Context(), language="en")
    assert result.response.speech["plain"]["speech"] == "Calling Kitchen phone."


async def test_explicit_empty_template_is_silent_without_cancelling_action(hass, monkeypatch):
    _resolve, records = await prepare(hass, monkeypatch, "en", silent=True)
    result = await async_converse(hass, "call kitchen", None, Context(), language="en")
    assert result.response.speech["plain"]["speech"] == ""
    assert len(records) == 1


@pytest.mark.parametrize("language,sentences,expected", [
    ("cs", ("típni to", "přijmi hovor", "odmítni hovor"), ("Zavěšuji.", "Přijímám hovor.", "Odmítám hovor.")),
    ("en", ("hang up", "answer", "decline"), ("OK.", "Answering.", "Declining.")),
    ("it", ("riaggancia", "rispondi", "rifiuta"), ("Va bene.", "Rispondo.", "Rifiuto la chiamata.")),
    ("de", ("auflegen", "annehmen", "ablehnen"), ("OK.", "Ich nehme den Anruf an.", "Ich lehne den Anruf ab.")),
    ("fr", ("raccroche", "décroche", "refuse"), ("D'accord.", "Je réponds.", "Je refuse.")),
])
async def test_localized_call_controls(hass, monkeypatch, language, sentences, expected):
    _resolve, records = await prepare(hass, monkeypatch, language)
    for text, speech in zip(sentences, expected, strict=True):
        result = await async_converse(hass, text, None, Context(), language=language)
        assert result.response.speech["plain"]["speech"] == speech
    assert [call.service for call in records] == ["hangup", "answer", "decline"]


@pytest.mark.parametrize("error", ["missing", "ambiguous", "ambiguous_area", "area_empty", "ambiguous_area_device"])
async def test_resolution_failures_render_without_ha_generic_error(hass, monkeypatch, error):
    resolve, records = await prepare(hass, monkeypatch, "en")
    resolve.return_value = assist_intents.ContactResolution(error=error)
    result = await async_converse(hass, "call kitchen", None, Context(), language="en")
    speech = result.response.speech["plain"]["speech"]
    assert speech
    assert "couldn't understand" not in speech
    assert result.response.as_dict()["response_type"] == "error"
    assert records == []


async def test_unknown_origin_is_localized_error(hass, monkeypatch):
    _resolve, records = await prepare(hass, monkeypatch, "it")
    monkeypatch.setattr(assist_intents, "_origin_device", AsyncMock(return_value=None))
    result = await async_converse(hass, "chiama cucina", None, Context(), language="it")
    assert result.response.speech["plain"]["speech"] == "Non so quale dispositivo VoIP ha ricevuto il comando."
    assert result.response.as_dict()["response_type"] == "error"
    assert records == []


@pytest.mark.parametrize("text,service,expected", [
    ("call kitchen", "call", "I could not call Kitchen phone."),
    ("hang up", "hangup", "I could not hang up the VoIP call."),
    ("answer", "answer", "I could not answer the VoIP call."),
    ("decline", "decline", "I could not decline the VoIP call."),
])
async def test_service_errors_render_action_specific_response(hass, monkeypatch, text, service, expected):
    await prepare(hass, monkeypatch, "en")

    async def failed(_call):
        raise RuntimeError("Details belong in the diagnostic log")

    hass.services.async_register("voip_stack", service, failed)
    result = await async_converse(hass, text, None, Context(), language="en")
    assert result.response.speech["plain"]["speech"] == expected
    assert result.response.as_dict()["response_type"] == "error"


@pytest.mark.parametrize("language,on,off,query,word", [
    ("it", "attiva non disturbare", "disattiva non disturbare", "Marco è presente", "occupato"),
    ("en", "turn on do not disturb", "turn off do not disturb", "is Marco available", "busy"),
    ("de", "aktiviere nicht stören", "deaktiviere nicht stören", "ist Marco erreichbar", "besetzt"),
    ("cs", "zapni režim nerušit", "vypni režim nerušit", "je Marco k dispozici", "obsazený"),
    ("fr", "active ne pas déranger", "désactive ne pas déranger", "est-ce que Marco est disponible", "occupé"),
    ("ar", "فعل عدم الإزعاج", "أوقف عدم الإزعاج", "هل Marco متاح", "مشغول"),
])
async def test_localized_self_dnd_and_availability(
    hass, monkeypatch, contact_directory, language, on, off, query, word
):
    from custom_components.voip_stack.ha.runtime.entry import runtime_data
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    contact_directory([RosterEntry("desk-user", name="Marco", extension="205",
                                   metadata={"endpoint_id": "account", "endpoint_kind": "sip_account"})])
    runtime_data(hass).endpoints.register(PhoneEndpoint(
        "account", "Marco", EndpointKind.SIP_ACCOUNT, username="desk-user", active_call_id="busy"))
    _, records = await prepare(hass, monkeypatch, language)

    async def record(call):
        records.append(call)

    hass.services.async_register("voip_stack", "set_dnd", record)
    context = Context()
    for sentence, enabled in ((on, True), (off, False)):
        result = await async_converse(hass, sentence, None, context, language=language, device_id="desk")
        assert result.response.speech["plain"]["speech"]
        assert records[-1].data == {"device_id": "desk", "dnd": enabled}
        assert records[-1].context is context
    result = await async_converse(hass, query, None, context, language=language, device_id="desk")
    assert word in result.response.speech["plain"]["speech"]
    assert "Marco" in result.response.speech["plain"]["speech"]
    assert len(records) == 2


async def test_dnd_rejects_an_area_neighbor(hass, monkeypatch):
    _, records = await prepare(hass, monkeypatch, "it")
    result = await async_converse(hass, "attiva non disturbare", None, Context(), language="it", device_id="neighbor")
    assert result.response.as_dict()["response_type"] == "error"
    assert not records


async def test_extension_is_dialed_and_device_aliases_survive(hass, contact_directory):
    devices = contact_directory([
        RosterEntry("kitchen", name="Spotpear", extension="011",
                    metadata={"endpoint_id": "kitchen", "endpoint_kind": "sip_account"}),
        RosterEntry("Alfonsa", extension="1000"),
    ])
    devices[0].update(endpoint_id="kitchen", route_id="worktop")
    for target, expected in (("0 1 1", "011"), ("worktop", "011"), ("Spotpear", "011"),
                             ("1000", "1000"), ("Alfonsa", "1000")):
        result = await assist_intents._resolve_contact_or_area(hass, target)
        assert not result.error
        assert result.destination == expected


@pytest.mark.parametrize("phrase", ["l'ufficio", "l\u2019ufficio", "il telefono dell'ufficio", "telefono ufficio"])
async def test_italian_phone_phrase_after_literal_miss(hass, contact_directory, phrase):
    contact_directory([RosterEntry("Ufficio")])
    result = await assist_intents._resolve_contact_or_area(hass, phrase)
    assert result.canonical == "Ufficio"


@pytest.mark.parametrize(("phrase", "names", "expected"), [
    ("the kitchen", ("Kitchen",), "Kitchen"),
    ("the raven", ("Raven", "The Raven"), "The Raven"),
])
async def test_english_article_after_literal_miss(hass, contact_directory, phrase, names, expected):
    contact_directory([RosterEntry(name) for name in names])
    result = await assist_intents._resolve_contact_or_area(hass, phrase)
    assert result.canonical == expected


async def test_article_in_real_contact_wins_over_short_form(hass, contact_directory):
    contact_directory([RosterEntry("Ufficio"), RosterEntry("L'Ufficio")])
    result = await assist_intents._resolve_contact_or_area(hass, "l'ufficio")
    assert result.canonical == "L'Ufficio"


@pytest.mark.parametrize(("language", "utterance", "person", "kind", "word"), [
    ("it", "chiama Alex al cellulare", "Alex", "mobile", "cellulare"),
    ("it", "mi passi Alex in ufficio", "Alex", "work", "ufficio"),
    ("it", "chiama Alex a casa", "Alex", "home", "casa"),
    ("it", "chiama Alex all'interno", "Alex", "extension", "interno"),
    ("cs", "zavolej Alex na mobil", "Alex", "mobile", "mobil"),
    ("de", "ruf Alex mobil an", "Alex", "mobile", "Handy"),
    ("en", "call Alex on mobile", "Alex", "mobile", "mobile"),
    ("fr", "appelle Alex sur son portable", "Alex", "mobile", "portable"),
    ("ar", "اتصل بأحمد على الجوال", "أحمد", "mobile", "الجوال"),
])
async def test_assist_splits_number_type_from_name_before_dialing(
    hass, monkeypatch, language, utterance, person, kind, word,
):
    resolve, calls = await prepare(hass, monkeypatch, language)
    resolve.return_value = assist_intents.ContactResolution(
        canonical=person, error="contact_number", choices=(kind, "work" if kind != "work" else "mobile"))
    response = await async_converse(hass, utterance, None, Context(), language=language)
    assert resolve.await_count == 1
    assert resolve.await_args.args[1].casefold() == person.casefold()
    assert resolve.await_args.kwargs["number_type"] == kind
    assert not calls
    speech = response.response.speech["plain"]["speech"]
    assert word in speech and person in speech
    assert not any(ch.isdigit() for ch in speech)
