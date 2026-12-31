"""Behavioral contracts for configuration and service input hardening."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import string

import pytest
import voluptuous as vol
import yaml

from tests.support.service_schemas import load_service_schemas


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "voip_stack"
CONFIG_FLOW = ROOT / "custom_components" / "voip_stack" / "config_flow.py"
TRUNK_FORM = CONFIG_FLOW.parent / "ha/configuration/trunk_form.py"
PHONE_FORM = CONFIG_FLOW.parent / "ha/configuration/phone_flow.py"
CONST = ROOT / "custom_components" / "voip_stack" / "ha/configuration/const.py"
SERVICES = ROOT / "custom_components" / "voip_stack" / "ha/services/services.py"
SERVICES_YAML = ROOT / "custom_components" / "voip_stack" / "services.yaml"
STRINGS = ROOT / "custom_components" / "voip_stack" / "strings.json"
TRANSLATIONS = ROOT / "custom_components" / "voip_stack" / "translations"
CONFIG = ROOT / "custom_components" / "voip_stack" / "ha/configuration/config.py"
INIT = ROOT / "custom_components" / "voip_stack" / "__init__.py"


def _leaf_paths(value: dict, prefix: str = "") -> set[str]:
    paths: set[str] = set()
    for key, item in value.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(item, dict):
            paths.update(_leaf_paths(item, path))
        else:
            paths.add(path)
    return paths


def _leaf_values(value: dict, prefix: str = "") -> dict[str, object]:
    values: dict[str, object] = {}
    for key, item in value.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(item, dict):
            values.update(_leaf_values(item, path))
        else:
            values[path] = item
    return values


def _format_fields(value: object) -> set[str]:
    if not isinstance(value, str):
        return set()
    return {
        field_name.split(".", 1)[0].split("[", 1)[0]
        for _literal, field_name, _format_spec, _conversion in string.Formatter().parse(
            value
        )
        if field_name
    }


@pytest.mark.parametrize("language", ["ar", "cs", "de", "fr", "it", "pt-BR"])
def test_translation_files_cover_every_english_key(language: str) -> None:
    english = json.loads((TRANSLATIONS / "en.json").read_text())
    translated = json.loads((TRANSLATIONS / f"{language}.json").read_text())

    assert _leaf_paths(translated) == _leaf_paths(english)


@pytest.mark.parametrize("language", ["ar", "cs", "de", "en", "fr", "it", "pt-BR"])
def test_translation_placeholders_match_source_strings(language: str) -> None:
    source = _leaf_values(json.loads(STRINGS.read_text()))
    translated = _leaf_values(
        json.loads((TRANSLATIONS / f"{language}.json").read_text())
    )

    assert {
        path: _format_fields(value) for path, value in translated.items()
    } == {path: _format_fields(value) for path, value in source.items()}


@pytest.mark.parametrize("path", [STRINGS, *sorted(TRANSLATIONS.glob("*.json"))])
def test_registered_service_ui_text_has_native_translations(path: Path) -> None:
    """Cover each action and its flattened fields, including collapsed sections."""
    descriptions = yaml.safe_load(SERVICES_YAML.read_text())
    translated = json.loads(path.read_text())["services"]

    assert set(translated) == set(descriptions)
    for name, description in descriptions.items():
        service = translated[name]
        assert service["name"].strip(), name
        assert service["description"].strip(), name
        fields = {}
        sections = set()
        for key, value in (description.get("fields") or {}).items():
            if "fields" in value:
                sections.add(key)
                assert service["sections"][key]["name"].strip(), f"{name}.{key}"
                fields.update(value["fields"])
            else:
                fields[key] = value
        assert set(service.get("fields", {})) == set(fields), name
        assert set(service.get("sections", {})) == sections, name
        for key, value in fields.items():
            field = service["fields"][key]
            assert field["name"].strip(), f"{name}.{key}"
            if value.get("description"):
                assert field["description"].strip(), f"{name}.{key}"


def test_saved_settings_answer_with_the_translated_sentence_of_this_integration() -> None:
    """Without a reason HA shows its own sentence, which many languages have only in English."""
    calls = [(path.name, node.lineno, {keyword.arg for keyword in node.keywords})
             for path in COMPONENT.rglob("*.py")
             for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
             if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "async_update_and_abort"]
    assert calls and [call for call in calls if "reason" not in call[2]] == []
    strings = json.loads(STRINGS.read_text(encoding="utf-8"))
    for flow in (strings["config"], *strings["config_subentries"].values()):
        assert flow["abort"]["reconfigure_successful"]


@pytest.mark.parametrize("choice", [False, True])
def test_legacy_account_camera_field_is_yaml_compatible_and_hidden_from_editor(choice):
    schemas = load_service_schemas()
    payload = {"device_id": "device-desk", "send_video": choice,
               "call_id": "active-call", "media_client_id": "owning-card"}
    assert schemas["set_account_settings"](payload) == payload
    descriptions = yaml.safe_load(SERVICES_YAML.read_text())
    assert "send_video" not in descriptions["set_account_settings"]["fields"]
    assert "send_video" in descriptions["set_send_video"]["fields"]


def _load_disabled_trunk_data():
    """Load the pure config helper without importing Home Assistant."""

    from .voip_phase1_support import PKG_NAME, _load_intercom_module

    config_tree = ast.parse(TRUNK_FORM.read_text())
    helpers = [node for node in config_tree.body if isinstance(node, ast.FunctionDef)
               and node.name in {"_trunk_codec_values", "_disabled_trunk_data"}]
    assert len(helpers) == 2
    const_namespace = vars(_load_intercom_module("ha.configuration.const"))
    namespace = {
        "__name__": f"{PKG_NAME}.config_flow",
        "__package__": f"{PKG_NAME}.ha.configuration",
        "Mapping": dict,
        "Any": object,
        "AUDIO_CODECS": _load_intercom_module("core.codec_policy").AUDIO_CODECS,
        "normalize_codecs": _load_intercom_module("core.codec_policy").normalize_codecs,
        "DEFAULT_AUDIO_CODECS": _load_intercom_module("core.codec_policy").DEFAULT_AUDIO_CODECS,
        "VIDEO_CODECS": _load_intercom_module("core.codec_policy").VIDEO_CODECS,
        "normalized_invite_size_config": _load_intercom_module("core.sip_invite_size").normalized_invite_size_config,
        **const_namespace,
    }
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=helpers, type_ignores=[])),
            str(TRUNK_FORM),
            "exec",
        ),
        namespace,
    )
    return namespace["_disabled_trunk_data"], namespace


@pytest.mark.parametrize("legacy_value", [None, ""])
def test_disabled_trunk_uses_safe_defaults_for_empty_legacy_values(
    legacy_value: object,
) -> None:
    helper, constants = _load_disabled_trunk_data()
    existing = {
        constants["CONF_TRUNK_TRANSPORT"]: legacy_value,
        constants["CONF_TRUNK_PORT"]: legacy_value,
        constants["CONF_TRUNK_EXPIRES"]: legacy_value,
        constants["CONF_TRUNK_DTMF_TIMEOUT_MS"]: legacy_value,
        "sip_accounts": legacy_value,
        constants["CONF_PHONEBOOK_CONTACTS"]: legacy_value,
    }

    result = helper({}, existing)

    assert result[constants["CONF_TRUNK_TRANSPORT"]] == "udp"
    assert result[constants["CONF_TRUNK_PORT"]] == constants["VOIP_STACK_SIP_PORT"]
    assert result[constants["CONF_TRUNK_EXPIRES"]] == 300
    assert constants["CONF_TRUNK_DTMF_TIMEOUT_MS"] not in result
    assert constants["CONF_TRUNK_DTMF_ENABLED"] not in result
    assert result["sip_accounts"] == []
    assert result[constants["CONF_PHONEBOOK_CONTACTS"]] == []


def test_trunk_password_config_field_is_masked() -> None:
    source = TRUNK_FORM.read_text()
    trunk_step = source[source.index("async def async_step_trunk") :]

    assert "TextSelectorConfig" in source
    assert "CONF_TRUNK_PASSWORD, default=defaults[CONF_TRUNK_PASSWORD]" in trunk_step
    assert (
        "TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))" in trunk_step
    )
    assert (
        source.count("TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))")
        == 1
    )


def test_create_account_password_service_field_is_masked() -> None:
    document = yaml.safe_load(SERVICES_YAML.read_text())

    assert document["create_account"]["fields"]["password"]["selector"] == {
        "text": {"type": "password"}
    }


def _service_description_field(document: dict, service: str, field: str) -> dict:
    fields = document[service]["fields"]
    if field in fields:
        return fields[field]
    for value in fields.values():
        if isinstance(value, dict) and field in (value.get("fields") or {}):
            return value["fields"][field]
    raise KeyError(f"{service}.{field}")


@pytest.mark.parametrize(
    ("service", "expected_integrations"),
    [
        ("answer", {"voip_stack"}),
        ("decline", {"voip_stack"}),
        ("call", {"voip_stack"}),
        ("hangup", {"voip_stack"}),
        ("forward", {"voip_stack"}),
        ("set_dnd", {"voip_stack"}),
        ("set_account_settings", {"voip_stack"}),
    ],
)
def test_phone_service_pickers_expose_only_compatible_integrations(
    service: str,
    expected_integrations: set[str],
) -> None:
    document = yaml.safe_load(SERVICES_YAML.read_text())

    selector = _service_description_field(document, service, "device_id")["selector"]
    assert "device" in selector
    filters = (selector.get("device") or {}).get("filter") or []
    assert {item["integration"] for item in filters} == expected_integrations
    assert {item["model"] for item in filters} == {"SIP account"}
    fields = document[service]["fields"]
    assert "endpoint_id" not in fields
    assert "entity_id" not in fields
    advanced = fields.get("advanced", {}).get("fields", {})
    assert "endpoint_id" not in advanced
    assert "entity_id" not in advanced


def test_purge_picker_is_limited_to_esphome_devices() -> None:
    document = yaml.safe_load(SERVICES_YAML.read_text())
    assert 'purge_devices' not in document


def test_everyday_call_actions_hide_technical_fields_in_collapsed_sections() -> None:
    document = yaml.safe_load(SERVICES_YAML.read_text())

    expected_primary = {
        "call": {"device_id", "destination", "send_video", "receive_video", "source_automation", "answer_timeout", "trunk_id"},
        "answer": {"send_video"},
        "decline": set(),
        "hangup": set(),
        "forward": {"destination", "use_collected_digits", "allow_external_numbers", "on_failure", "trunk_id"},
        "select_inbound_destination": {"destination"},
    }
    expected_sections = {
        "call": {"options": {"ha_bridge", "return_result"}},
        "answer": {"options": {"accept_video"}, "specific_call": {"device_id", "call_id"}},
        "decline": {"options": {"status", "reason", "decline_reason"},
                    "specific_call": {"device_id", "line_id", "call_id", "media_client_id"}},
        "hangup": {"specific_call": {"device_id", "line_id", "call_id"}},
        "forward": {"options": {"ringing_timeout", "follow_account_forwarding"},
                    "specific_call": {"device_id", "call_id", "expected_state", "expected_sequence"}},
        "select_inbound_destination": {"options": {"ringing_timeout", "trunk_id", "fallback_to_original", "fallback_destination"},
                    "specific_call": {"call_id", "expected_state", "expected_sequence"}},
    }
    for service, primary in expected_primary.items():
        fields = document[service]["fields"]
        sections = expected_sections[service]
        assert set(fields) == primary | sections.keys()
        for section, nested in sections.items():
            assert fields[section]["collapsed"] is True
            assert set(fields[section]["fields"]) == nested
        visible = primary | {key for nested in sections.values() for key in nested}
        assert not {"expected_generation", "call_generation", "dial_id", "attempt_id"} & visible
        if "specific_call" in sections:
            assert list(fields)[-1] == "specific_call"

    # Native sections organize the editor only. Existing flat YAML still
    # carries its captured call identity and generation guards to the backend.
    schemas = load_service_schemas()
    guarded = {"call_id": "existing-call", "expected_generation": 7, "dial_id": 3}
    compiled = yaml.safe_load(yaml.safe_dump({"action": "voip_stack.answer", "data": guarded}))
    validated = schemas["answer"](compiled["data"])
    assert all(validated[key] == value for key, value in guarded.items())
    for service in ("call", "answer", "decline", "hangup", "forward", "select_inbound_destination"):
        payload = {"destination": "Kitchen"} if service in {"call", "forward", "select_inbound_destination"} else {}
        if service == "select_inbound_destination":
            payload["call_id"] = "existing-call"
        with pytest.raises(vol.Invalid):
            schemas[service]({**payload, "specific_call": {"call_id": "existing-call"}})

    select = schemas["select_inbound_destination"]
    with pytest.raises(vol.Invalid):
        select({"destination": "Office", "fallback_to_original": True, "fallback_destination": "Lobby"})
    assert select({"destination": "Office", "fallback_to_original": False,
                   "fallback_destination": "Lobby"})["fallback_destination"] == "Lobby"
    with pytest.raises(vol.Invalid):
        schemas["forward"]({"destination": "Office", "fallback_to_original": True})

    external = document["forward"]["fields"]["allow_external_numbers"]
    assert external["default"] is False
    assert external["selector"] == {"boolean": {}}
    follow = _service_description_field(document, "forward", "follow_account_forwarding")
    assert follow["default"] is True
    assert follow["selector"] == {"boolean": {}}
    forward = schemas["forward"]
    assert forward({"destination": "Office"})["follow_account_forwarding"] is True
    assert forward({"destination": "Office", "follow_account_forwarding": False})["follow_account_forwarding"] is False
    with pytest.raises(vol.Invalid):
        forward({"destination": "Office", "follow_account_forwarding": "sometimes"})


def test_home_assistant_call_actions_have_one_destination_vocabulary() -> None:
    schemas = load_service_schemas()

    for service in ("call", "forward"):
        assert schemas[service]({"destination": "Kitchen"})["destination"] == "Kitchen"
        for removed_alias in ("target", "call"):
            with pytest.raises(vol.Invalid):
                schemas[service]({"destination": "Kitchen", removed_alias: "Desk"})

    route = schemas["route"]
    for removed_alias in ("target", "call"):
        with pytest.raises(vol.Invalid):
            route({"call_id": "call-1", removed_alias: "Desk"})

    document = yaml.safe_load(SERVICES_YAML.read_text())
    assert "export_accounts" not in document


def test_phone_actions_have_one_device_selector() -> None:
    schemas = load_service_schemas()

    for service in (
        "call",
        "answer",
        "decline",
        "hangup",
        "forward",
        "set_dnd",
        "set_account_settings",
    ):
        required = (
            {"destination": "Kitchen"}
            if service in {"call", "forward"}
            else {"dnd": True}
            if service == "set_dnd"
            else {}
        )
        assert schemas[service]({**required, "device_id": "device-kitchen"})[
            "device_id"
        ] == "device-kitchen"
        for removed_selector in ("endpoint_id", "entity_id"):
            with pytest.raises(vol.Invalid):
                schemas[service]({**required, removed_selector: "kitchen"})


@pytest.mark.parametrize(
    "path",
    [STRINGS, TRANSLATIONS / "en.json", TRANSLATIONS / "it.json"],
)
def test_debug_and_media_capture_options_disclose_separate_behaviors(path: Path) -> None:
    document = json.loads(path.read_text())
    user_step = document["config"]["step"]["user"]["sections"]["diagnostics"]
    debug_title = user_step["data"]["debug_mode"].lower()
    debug_description = user_step["data_description"]["debug_mode"].lower()
    capture_title = user_step["data"]["media_capture"].lower()
    capture_description = user_step["data_description"]["media_capture"].lower()

    assert "diagnostic" in debug_title and "sip" in debug_title and "media" in debug_title
    assert "debug" in debug_description
    assert "does not record" in debug_description or "non registra" in debug_description
    assert "audio" in capture_title
    assert "priv" in capture_title
    assert "15" in capture_description
    assert "8" in capture_description
    assert "voip_stack" in capture_description and "debug" in capture_description
    assert "media" in capture_description
    assert "~/.cache" not in capture_description
    assert "0700" in capture_description
    assert "24" in capture_description
    assert "64 mib" in capture_description


def test_italian_setup_and_address_book_help_is_translated() -> None:
    english, italian = [json.loads((TRANSLATIONS / f"{language}.json").read_text()) for language in ("en", "it")]
    for path in (
        ("config", "step", "esphome_enrollment"),
        ("config", "step", "parking", "data_description"),
        ("config", "step", "user", "data_description"),
        ("config", "step", "user", "sections", "network", "data_description"),
        ("config_subentries", "address_book"),
        ("selector", "address_book_share_mode"),
        ("entity", "sensor", "pbx_active_calls"),
        ("entity", "sensor", "pbx_registered_contacts"),
    ):
        source, translated = english, italian
        for key in path:
            source, translated = source[key], translated[key]
        reference = _leaf_values(source)
        for key, text in _leaf_values(translated).items():
            assert text.strip() and (text == "Password" or text != reference[key]), (path, key)


@pytest.mark.parametrize("status", [300, 486, 603, 699])
def test_decline_schema_accepts_only_negative_final_sip_statuses(status: int) -> None:
    schema = load_service_schemas()["decline"]

    assert schema({"status": status})["status"] == status


@pytest.mark.parametrize("status", [-1, 0, 99, 100, 200, 299, 700, 999])
def test_decline_schema_rejects_non_failure_sip_statuses(status: int) -> None:
    schema = load_service_schemas()["decline"]

    with pytest.raises(vol.Invalid):
        schema({"status": status})


@pytest.mark.parametrize("status", [0, 300, 486, 603, 699])
def test_route_schema_accepts_default_or_negative_final_sip_status(status: int) -> None:
    schema = load_service_schemas()["route"]

    assert schema({"call_id": "call-1", "status": status})["status"] == status


@pytest.mark.parametrize("status", [-1, 1, 100, 200, 299, 700, 999])
def test_route_schema_rejects_invalid_override_status(status: int) -> None:
    schema = load_service_schemas()["route"]

    with pytest.raises(vol.Invalid):
        schema({"call_id": "call-1", "status": status})


@pytest.mark.parametrize(
    ("service", "payload"),
    [
        ("call", {"destination": "x" * 2049}),
        ("set_contacts", {"roster_json": "[" + " " * (256 * 1024) + "]"}),
        ("add_contact", {"name": "desk", "port": 0}),
        ("add_contact", {"name": "desk", "rtp_port": 70000}),
        ("add_contact", {"name": "desk", "tx_formats": ["L16"] * 33}),
        ("create_account", {"username": "u" * 65}),
        ("create_account", {"username": "desk", "password": "p" * 257}),
    ],
)
def test_service_schemas_reject_oversized_or_invalid_resource_inputs(
    service: str,
    payload: dict[str, object],
) -> None:
    schema = load_service_schemas()[service]

    with pytest.raises(vol.Invalid):
        schema(payload)


def test_phonebook_schema_accepts_bounded_standard_media_fields() -> None:
    schema = load_service_schemas()["add_contact"]

    validated = schema(
        {
            "name": "Desk phone",
            "sip_uri": "sip:desk@192.0.2.10:5060;transport=tcp",
            "port": 5060,
            "rtp_port": 40000,
            "tx_rate": 48000,
            "rx_rate": "auto",
            "tx_formats": ["OPUS/48000/2/20", "PCMA/8000/1/20"],
            "max_payload_bytes": 1400,
        }
    )

    assert validated["port"] == 5060
    assert validated["tx_formats"] == ["OPUS/48000/2/20", "PCMA/8000/1/20"]


def test_advanced_assist_context_is_opt_in_and_persisted_by_config_flow() -> None:
    config_source = CONFIG.read_text()
    flow_source = CONFIG_FLOW.read_text()

    assert (
        'CONF_ASSIST_ADVANCED_CALL_CONTEXT = "assist_advanced_call_context"'
        in CONST.read_text()
    )
    assert "data.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)" in config_source
    assert "CONF_ASSIST_ADVANCED_CALL_CONTEXT" in flow_source
    assert "BooleanSelector()" in flow_source
    assert "user_input.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)" in flow_source
    assert "data = dict(self._base_input)" in flow_source


def test_phone_and_assist_flows_share_one_complete_route_namespace() -> None:
    flow_source = CONFIG_FLOW.read_text()
    shared_source = (COMPONENT / "ha/configuration/config_validation.py").read_text()
    mappings = shared_source[shared_source.index("def entry_route_mappings(") :]
    assert "entry_route_mappings as _entry_route_mappings" in flow_source
    assist_node = next(node for node in ast.walk(ast.parse(flow_source))
                       if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_step_assist")
    assist = ast.get_source_segment(flow_source, assist_node)
    phone_source = PHONE_FORM.read_text()
    phone_aliases = phone_source[
        phone_source.index("    def _validate_aliases(") :
        phone_source.index("    def _normalized_common(")
    ]

    assert "include_assist: bool = True" in mappings
    assert "phone_subentries(entry)" in mappings
    assert "CONF_PHONEBOOK_CONTACTS" in mappings
    assert 'data.get("sip_accounts"' in mappings
    assert "include_assist=False" in assist
    assert "_entry_route_mappings(" in phone_aliases
    assert "include_assist=False" not in phone_aliases


@pytest.mark.parametrize(
    "path",
    [STRINGS, TRANSLATIONS / "en.json", TRANSLATIONS / "it.json"],
)
def test_assist_config_explains_agent_instructions_and_untrusted_context(
    path: Path,
) -> None:
    assist = json.loads(path.read_text())["config"]["step"]["assist"]
    description = assist["description"]
    advanced = assist["data_description"]["assist_advanced_call_context"].lower()

    assert 'Incoming SIP call from "Daniele".' in description
    assert "Instructions" in description
    assert "do not repeat their name" in description
    assert "s**t" in description
    assert "f**k" in description
    assert "untrusted" in advanced or "non attendibili" in advanced
    assert (
        "not authentication" in advanced or "non costituisce autenticazione" in advanced
    )
