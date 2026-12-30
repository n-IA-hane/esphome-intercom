"""Native action groups keep user options separate from explicit call selection."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import voluptuous as vol
import yaml

from tests.support.service_schemas import load_service_schemas, schema_fields


COMPONENT = Path(__file__).parents[1] / "custom_components/voip_stack"
HIDDEN_CALL_FIELDS = {"expected_generation", "call_generation", "dial_id", "attempt_id"}
MANUAL_PHONE_ACTIONS = {
    "answer", "decline", "hangup", "forward", "transfer", "play_media", "tts_say",
    "wait_unanswered", "send_dtmf", "wait_for_dtmf", "ask_question", "send_to_voicemail", "park",
    "start_recording", "stop_recording",
}


def action_metadata():
    return yaml.safe_load((COMPONENT / "services.yaml").read_text())


def flat_fields(fields):
    result = {}
    for key, row in fields.items():
        if "fields" in row:
            result.update(flat_fields(row["fields"]))
        else:
            assert key not in result
            result[key] = row
    return result


def test_all_registered_actions_keep_supported_metadata_fields():
    actions = action_metadata()
    schemas = load_service_schemas()
    assert len(actions) == 63 and {"hold", "resume", "send_message", "ask_question"} <= set(actions)
    assert set(schemas) <= set(actions)
    assert schema_fields(schemas["export_phonebook"]) == {"include_contacts"}
    assert schemas["export_phonebook"]({}) == {}
    # These actions register without a service schema or through the physical
    # phone owner. Icons are optional and are not the registration contract.
    assert set(actions) - set(schemas) == {
        "capture_sip", "clear_contacts", "get_phone_provisioning_state",
        "list_accounts", "provision_phone", "push_phonebook", "refresh_phone_profiles",
        "rotate_phone_provisioning_token",
    }
    for name, row in actions.items():
        fields = flat_fields(row.get("fields", {}))
        assert not HIDDEN_CALL_FIELDS.intersection(fields), name
        if name in schemas:
            assert set(fields) <= schema_fields(schemas[name]), name


def test_call_selection_is_one_collapsed_footer_and_real_options_stay_separate():
    for name, row in action_metadata().items():
        fields = row.get("fields", {})
        if "call_id" not in flat_fields(fields):
            continue
        assert list(fields)[-1] == "specific_call", name
        specific = fields["specific_call"]
        assert specific["collapsed"] is True
        assert specific["name"] == "Specific call"
        assert "call_id" in specific["fields"]
        if name in MANUAL_PHONE_ACTIONS:
            assert "device_id" in specific["fields"], name
            assert "device_id" not in fields, name
        assert not {"max_digits", "inter_digit_timeout", "terminator", "duration_ms", "gap_ms"}.intersection(
            specific["fields"]), name


@pytest.mark.parametrize("name", [
    "call", "set_external_call_access", "set_dnd", "set_auto_answer", "set_send_video",
    "set_phone_settings", "set_account_settings", "set_voicemail_settings", "get_recording",
    "delete_recording", "get_phone_state", "pickup", "provision_phone",
])
def test_phone_with_user_meaning_stays_visible(name):
    assert "device_id" in action_metadata()[name]["fields"]


def test_telephone_question_accepts_multiple_spoken_choices_and_optional_keys():
    fields = action_metadata()["ask_question"]["fields"]
    assert fields["answers"]["required"] and fields["message"]["required"]
    answers = fields["answers"]["selector"]["object"]
    assert answers["multiple"] and answers["translation_key"] == "question_answers"
    assert answers["fields"]["sentences"]["selector"]["text"]["multiple"]
    assert not answers["fields"]["digit"].get("required")
    data = load_service_schemas()["ask_question"]({
        "message": "Are you ready?",
        "answers": [{"id": "ready", "sentences": ["yes", "yes please"], "digit": "1"},
                    {"id": "later", "sentences": ["not now"]}],
    })
    for key in ("timeout", "retries"):
        assert data[key] == fields["options"]["fields"][key]["default"]
    assert action_metadata()["call"]["fields"]["options"]["fields"]["return_result"]["default"] is False


def test_keypad_pause_and_optional_end_key_are_distinct_options():
    row = action_metadata()["wait_for_dtmf"]
    assert list(row["fields"]) == ["timeout", "prompt", "options", "specific_call"]
    prompt = row["fields"]["prompt"]
    assert prompt["collapsed"] is True
    assert set(prompt["fields"]) == {"tts_entity_id", "message", "language", "options", "media"}
    assert prompt["fields"]["media"]["selector"]["media"]["accept"] == ["audio/*"]
    assert prompt["fields"]["tts_entity_id"]["selector"]["entity"]["domain"] == "tts"
    assert not any(field.get("required") for field in prompt["fields"].values())
    options = row["fields"]["options"]
    assert options["collapsed"] is True
    assert set(options["fields"]) == {"max_digits", "inter_digit_timeout", "terminator"}
    assert options["fields"]["max_digits"]["default"] == 32
    assert options["fields"]["inter_digit_timeout"]["default"] == 3
    assert options["fields"]["terminator"]["default"] == ""
    assert "Pause between digits" == options["fields"]["inter_digit_timeout"]["name"]
    assert "Optional end key" == options["fields"]["terminator"]["name"]
    assert "completed" in row["description"]


def test_keypad_prompt_accepts_speech_or_audio_without_changing_plain_waits():
    schema = load_service_schemas()["wait_for_dtmf"]
    speech = {"tts_entity_id": "tts.test", "message": "Press one", "language": "en", "options": {"voice": "Sam"}}
    audio = {"media": {"media_content_type": "audio/wav", "media_content_id": "media-source://media_source/local/menu.wav"}}
    defaults = schema({})
    assert not (set(audio) | set(speech)).intersection(defaults)
    for data in (speech, audio):
        assert schema(data) == {**defaults, **data}
    for invalid in ({"message": "Press one"}, {"tts_entity_id": "tts.test"}, {"language": "en"},
                    {"options": {}}, {**speech, "message": "  "}, {**audio, **speech}, {**audio, "language": "it"}):
        with pytest.raises(vol.Invalid):
            schema(invalid)


@pytest.mark.parametrize("name,sections", [
    ("add_contact", {"automation", "connection", "compatibility", "membership", "media"}),
    ("configure_queue", {"settings", "ringing", "capacity", "fallbacks", "hold_audio"}),
    ("set_voicemail_settings", {"greeting_and_access", "transcription", "compatibility"}),
])
def test_large_actions_use_the_same_categories_as_their_editors(name, sections):
    fields = action_metadata()[name]["fields"]
    assert {key for key, row in fields.items() if "fields" in row} == sections
    assert all(fields[key]["collapsed"] is True for key in sections)


def test_voicemail_options_keep_flat_actions_and_never_fill_in_a_choice():
    fields = action_metadata()["set_voicemail_settings"]["fields"]
    assert [key for key, field in fields.items() if "fields" not in field] == ["device_id", "enabled", "max_seconds"]
    assert set(fields["greeting_and_access"]["fields"]) == {"greeting_text", "greeting_media", "clear_greeting", "pin"}
    assert set(fields["transcription"]["fields"]) == {"transcription_enabled", "stt_entity_id", "stt_language"}
    assert set(fields["compatibility"]["fields"]) == {"audio_format"}
    assert not any("default" in field for field in flat_fields(fields).values())
    schema = load_service_schemas()["set_voicemail_settings"]
    for data in ({"device_id": "mailbox"}, {"device_id": "mailbox", "clear_greeting": True},
                 {"device_id": "mailbox", "greeting_text": "Please leave a message.", "max_seconds": 0}):
        assert schema(data) == data


@pytest.mark.parametrize("locale", ["strings", "en", "it", "de", "cs", "pt-BR", "fr", "ar"])
def test_action_translation_fields_and_sections_match_native_metadata(locale):
    actions = action_metadata()
    path = COMPONENT / "strings.json" if locale == "strings" else COMPONENT / "translations" / f"{locale}.json"
    translations = json.loads(path.read_text())["services"]
    assert set(translations) == set(actions)
    for name, action in actions.items():
        translated = translations[name]
        fields = action.get("fields", {})
        assert set(translated.get("fields", {})) == set(flat_fields(fields)), (locale, name)
        sections = {key for key, value in fields.items() if "fields" in value}
        assert set(translated.get("sections", {})) == sections, (locale, name)
        assert all(translated["sections"][key].get("name") and
                   translated["sections"][key].get("description") for key in sections)


@pytest.mark.parametrize("service,payload", [
    ("answer", {"call_id": "existing-call", "expected_generation": 7, "dial_id": 3}),
    ("decline", {"call_id": "existing-call", "expected_generation": 7, "dial_id": 3}),
    ("hangup", {"call_id": "existing-call", "expected_generation": 7}),
    ("transfer", {"destination": "101", "call_id": "existing-call", "expected_generation": 7, "dial_id": 3}),
    ("wait_for_dtmf", {"call_id": "existing-call", "expected_generation": 7,
                        "max_digits": 1, "inter_digit_timeout": 1, "terminator": "#"}),
])
def test_existing_flat_yaml_keeps_technical_guards_and_explicit_keypad_choices(service, payload):
    compiled = yaml.safe_load(yaml.safe_dump({"action": f"voip_stack.{service}", "data": payload}))
    validated = load_service_schemas()[service](compiled["data"])
    for key, value in payload.items():
        assert validated[key] == value


def test_automation_editor_promotes_account_filters_and_completed_keypad_input():
    triggers = yaml.safe_load((COMPONENT / "triggers.yaml").read_text())
    received = triggers["call_received"]["fields"]
    assert list(received)[:2] == ["destination_device", "destination_entity"]
    route = triggers["route_requested"]["fields"]
    assert list(route)[:2] == ["caller_account", "destination_account"]
    assert "default" not in route["priority"]
    conditions = yaml.safe_load((COMPONENT / "conditions.yaml").read_text())
    assert conditions["is_dtmf_result"]["fields"]["status"]["default"] == "completed"
    failure = action_metadata()["forward"]["fields"]["on_failure"]["selector"]["select"]
    translated = json.loads((COMPONENT / "translations/it.json").read_text())
    labels = translated["selector"][failure["translation_key"]]["options"]
    assert set(labels) == set(failure["options"])
    assert all(value != labels[value] for value in labels)
