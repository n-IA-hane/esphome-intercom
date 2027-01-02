"""Automatic phone negotiation and the stable trunk codec allowlist editor."""

from unittest.mock import Mock

import pytest
from homeassistant.helpers.selector import SelectSelector
from homeassistant.data_entry_flow import section
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.ha.configuration.phone_flow import PhoneSubentryFlowHandler
from custom_components.voip_stack.ha.configuration.trunk_form import TrunkFormMixin, _disabled_trunk_data
from custom_components.voip_stack.config_flow import VoipStackConfigFlow
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind
from .test_managed_phones_ha import custom_integration_path as custom_integration_path

pytestmark = pytest.mark.ha


class TrunkEditor(TrunkFormMixin, VoipStackConfigFlow):
    """Use the production form with storage isolated from SIP registration."""


def form_fields(form):
    fields = dict(form["data_schema"].schema)
    for value in list(fields.values()):
        if isinstance(value, section):
            fields.update(value.schema.schema)
    return {key.schema: value for key, value in fields.items()}


def selector(form, name):
    return form_fields(form)[name]


async def test_global_setup_has_no_codec_preferences_even_with_saved_dev_rows(hass):
    flow = VoipStackConfigFlow()
    flow.hass = hass
    flow._current_entry_data = lambda: (None, {"audio_codecs": ["PCMU"], "video_codecs": []})
    form = await flow.async_step_user()
    fields = {key.schema for key in form["data_schema"].schema}
    assert not fields.intersection({"audio_codecs", "video_codecs", "audio_codecs_inherit", "video_codecs_inherit"})
    assert not {"audio_codecs", "video_codecs"}.intersection(form["data_schema"]({}))


async def test_trunk_codec_controls_are_native_allowed_lists_without_inheritance(hass):
    flow = TrunkEditor()
    flow.hass = hass
    flow._current_entry_data = lambda: (None, {})
    form = await flow.async_step_trunk()
    fields = {key.schema for key in form["data_schema"].schema}
    assert not any(name.endswith("_codecs_inherit") for name in fields)
    for name in ("trunk_audio_codecs", "trunk_video_codecs"):
        field = selector(form, name)
        assert isinstance(field, SelectSelector)
        assert field.config["multiple"]


@pytest.mark.parametrize("audio", [["PCMU"], ["PCMA", "PCMU"]])
async def test_trunk_form_saves_only_selected_codecs_and_can_disable_video(hass, audio):
    flow = TrunkEditor()
    flow.hass = hass
    entry = MockConfigEntry(domain="voip_stack", data={"audio_codecs": ["L24"], "video_codecs": ["JPEG"]})
    entry.add_to_hass(hass)
    flow._current_entry_data = lambda: (entry, {"trunk_register": False})
    flow._store_entry = Mock(side_effect=lambda data: data)
    form = await flow.async_step_trunk()
    values = form["data_schema"]({"trunk_server": "192.0.2.1", "trunk_allowed_ips": ["192.0.2.2"],
        "trunk_inbound_default_target": "Desk", "trunk_audio_codecs": audio, "trunk_video_codecs": []})
    stored = await flow.async_step_trunk(values)
    assert stored["trunk_audio_codecs"] == audio and stored["trunk_video_codecs"] == []
    assert not any(key.endswith("_codecs_inherit") for key in stored)


async def test_trunk_form_rejects_empty_audio_allowlist(hass):
    flow = TrunkEditor()
    flow.hass = hass
    flow._current_entry_data = lambda: (None, {"trunk_register": False})
    form = await flow.async_step_trunk()
    values = form["data_schema"]({"trunk_server": "192.0.2.1", "trunk_allowed_ips": ["192.0.2.2"],
        "trunk_inbound_default_target": "Desk", "trunk_audio_codecs": [], "trunk_video_codecs": []})
    result = await flow.async_step_trunk(values)
    assert result["type"] == "form"
    assert result["errors"] == {"trunk_audio_codecs": "trunk_codecs_invalid", "media": "trunk_codecs_invalid"}


def test_saved_dev_trunk_rows_keep_only_enabled_codecs_when_disabled():
    rows = [{"codec": "PCMU", "enabled": True}, {"codec": "PCMA", "enabled": False}]
    stored = normalized_trunk_config({"trunk_audio_codecs": rows, "trunk_video_codecs": []})
    assert stored["trunk_audio_codecs"] == ["PCMU"] and stored["trunk_video_codecs"] == []
    disabled = _disabled_trunk_data({}, stored)
    assert disabled["trunk_audio_codecs"] == ["PCMU"] and disabled["trunk_video_codecs"] == []
    assert disabled["trunk_enabled"] is False


async def test_account_form_drops_dev_preferences_without_changing_identity(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = PhoneSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    flow._validate_aliases = lambda **kwargs: True
    flow._reconfigure = True
    current = {"endpoint_id": "sip:desk", "name": "Desk", "username": "desk", "password": "fixture-only",
               "audio_codecs": ["PCMA", "PCMU"], "video_codecs": ["JPEG"],
               "audio_codecs_inherit": False, "video_codecs_inherit": False}
    flow._current_data = lambda: current
    fields = set(form_fields({"data_schema": await flow._common_schema()}))
    assert not {"audio_codecs", "video_codecs", "audio_codecs_inherit", "video_codecs_inherit"}.intersection(fields)
    stored, errors = flow._normalized_common({}, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    assert not {"audio_codecs", "video_codecs", "audio_codecs_inherit", "video_codecs_inherit"}.intersection(stored)
    for key in ("endpoint_id", "username", "password", "name"):
        assert stored[key] == current[key]


async def test_single_route_selectors_reopen_and_save_existing_policy_unchanged(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = PhoneSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    flow._validate_aliases = lambda **kwargs: True
    flow._reconfigure = True
    policy = {
        "always": {"kind": "contact", "target": "voicemail"},
        "busy": {"kind": "hangup", "target": ""},
        "unavailable": {"kind": "voicemail", "target": "sip:desk"},
        "no_answer": {"kind": "contact", "target": "480"},
        "ringing_timeout": 0,
    }
    current = {"endpoint_id": "sip:desk", "name": "Desk", "username": "desk", "password": "fixture-only",
        "call_policy": policy, "voicemail": {"enabled": True}}
    flow._current_data = lambda: current
    form = await flow.async_step_sip_account()
    fields = set(form_fields(form))
    for key in ("forward", "busy", "unavailable", "no_answer"):
        assert key + "_route" in fields
        assert key + "_action" not in fields and key + "_to" not in fields
    values = form["data_schema"]({})
    stored, errors = flow._normalized_common(values, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    assert stored["call_policy"] == policy


def test_route_menu_tokens_do_not_collide_with_literal_contact_names():
    from custom_components.voip_stack.ha.configuration.form_fields import phone_route_destination, phone_route_value
    from custom_components.voip_stack.pbx.account.phone_policy import PhoneDestination

    for target in ("voicemail", "none", "hangup", "voip_stack:route:none", "055111", "sip:desk@example.org"):
        contact = PhoneDestination("contact", target)
        assert phone_route_destination(phone_route_value(contact), "sip:owner") == contact
    assert phone_route_destination("voicemail", "sip:owner") == PhoneDestination("contact", "voicemail")
    assert phone_route_destination("voip_stack:route:none", "sip:owner") is None
    assert phone_route_destination("voip_stack:route:voicemail", "sip:owner") == PhoneDestination("voicemail", "sip:owner")
    with pytest.raises(ValueError):
        phone_route_destination('voip_stack:route:["other","desk"]', "sip:owner")


@pytest.mark.parametrize("field", ["forward", "busy", "unavailable", "no_answer"])
def test_single_route_selection_uses_existing_policy_validation(hass, field):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = PhoneSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    flow._validate_aliases = lambda **kwargs: True
    flow._reconfigure = True
    current = {"endpoint_id": "sip:desk", "name": "Desk", "username": "desk", "password": "fixture-only"}
    flow._current_data = lambda: current
    slot = "always" if field == "forward" else field
    result, errors = flow._normalized_common({field + "_route": "111"}, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    assert result["call_policy"][slot] == {"kind": "contact", "target": "111"}
    result, errors = flow._normalized_common({field + "_route": "voip_stack:route:hangup"}, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    assert result["call_policy"][slot] == {"kind": "hangup"}
    _, errors = flow._normalized_common({field + "_route": "voip_stack:route:voicemail"}, kind=EndpointKind.SIP_ACCOUNT)
    assert errors == {field + "_route": "phone_mailbox_required", "routing": "phone_mailbox_required"}


@pytest.mark.parametrize("language,labels,mailbox", [
    ("en", ["No rule", "Voicemail", "End the call"], "Voicemail for other"),
    ("it", ["Nessuna regola", "Segreteria", "Termina la chiamata"], "Segreteria di other"),
    ("de", ["Keine Regel", "Anrufbeantworter", "Anruf beenden"], "Anrufbeantworter von other"),
    ("cs", ["Žádné pravidlo", "Hlasová schránka", "Ukončit hovor"], "Hlasová schránka: other"),
    ("pt-BR", ["Nenhuma regra", "Correio de voz", "Encerrar a chamada"], "Correio de voz de other"),
])
async def test_route_menu_uses_native_translations_and_preserves_a_remote_mailbox(hass, language, labels, mailbox):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = PhoneSubentryFlowHandler()
    flow.hass = hass
    flow.context = {"language": language}
    flow._get_entry = lambda: entry
    flow._current_data = lambda: {"endpoint_id": "sip:desk", "username": "desk",
        "call_policy": {"no_answer": {"kind": "voicemail", "target": "other"}}}
    form = {"data_schema": await flow._common_schema()}
    options = selector(form, "no_answer_route").config["choices"]["action"]["selector"]["select"]["options"]
    assert [row["label"] for row in options] == [mailbox, *labels]


async def test_account_sections_are_collapsed_and_open_on_specific_errors(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = PhoneSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    schema = await flow._common_schema()
    fields = {key.schema: value for key, value in schema.schema.items()}
    assert {"name", "extension", "username", "password", "physical_bindings"} <= fields.keys()
    assert {"routing", "membership", "identity", "settings"} <= fields.keys()
    assert all(fields[name].options["collapsed"] for name in ("routing", "membership", "identity", "settings"))
    schema = await flow._common_schema({"unavailable_route": "phone_mailbox_required"})
    fields = {key.schema: value for key, value in schema.schema.items()}
    assert fields["routing"].options["collapsed"] is False
    assert fields["settings"].options["collapsed"] is True


async def test_editing_account_with_blank_password_preserves_the_saved_opaque_secret(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = PhoneSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    flow._validate_aliases = lambda **kwargs: True
    flow._reconfigure = True
    current = {"endpoint_id": "sip:desk", "name": "Desk", "username": "desk", "password": " fixture-only "}
    flow._current_data = lambda: current
    schema = await flow._common_schema()
    password = next(key for key in schema.schema if key.schema == "password")
    assert password.default() == "" and not flow._suggested_password
    stored, errors = flow._normalized_common({"password": ""}, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors and stored["password"] == current["password"]
    stored, errors = flow._normalized_common({"password": " replacement "}, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors and stored["password"] == " replacement "
    flow._reconfigure = False
    flow._current_data = lambda: {}
    _, errors = flow._normalized_common({"name": "Desk", "username": "desk", "password": ""}, kind=EndpointKind.SIP_ACCOUNT)
    assert errors["password"] == "phone_password_required"
    for weak in ("1234", "longdesk1", "LongDesk1"):
        _, errors = flow._normalized_common({"name": "Kitchen", "username": "longdesk1", "password": weak},
                                            kind=EndpointKind.SIP_ACCOUNT)
        assert errors["password"] == "phone_password_weak"
    # A short password saved by an earlier version survives unrelated edits.
    flow._reconfigure = True
    flow._current_data = lambda: {**current, "password": "1234"}
    for unchanged in ("", "1234"):
        stored, errors = flow._normalized_common({"password": unchanged}, kind=EndpointKind.SIP_ACCOUNT)
        assert not errors and stored["password"] == "1234"
