"""Readable native route values preserve the existing canonical policy boundary."""

import json

from homeassistant.helpers import config_validation as cv
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.configuration.phone_flow import PhoneSubentryFlowHandler
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind
from .test_managed_phones_ha import custom_integration_path as custom_integration_path

pytestmark = pytest.mark.ha


def editor(hass, policy=None, language="en"):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = PhoneSubentryFlowHandler()
    flow.hass = hass
    flow.context = {"language": language}
    flow._get_entry = lambda: entry
    flow._validate_aliases = lambda **kwargs: True
    flow._reconfigure = True
    current = {"endpoint_id": "sip:desk", "name": "Desk", "username": "desk",
               "password": " fixture-only ", "voicemail": {"enabled": True}}
    if policy is not None:
        current["call_policy"] = policy
    flow._current_data = lambda: current
    return flow


@pytest.mark.parametrize("language,label", [
    ("en", "No rule"), ("it", "Nessuna regola"), ("de", "Keine Regel"),
    ("cs", "Žádné pravidlo"), ("pt-BR", "Nenhuma regra"),
])
async def test_native_serialized_defaults_are_readable_and_double_validation_is_idempotent(hass, language, label):
    flow = editor(hass, language=language)
    schema = await flow._common_schema()
    serialized = probatio.to_field_list(schema, custom_serializer=cv.custom_serializer)
    routing = next(row for row in serialized if row["name"] == "routing")["schema"]
    fields = [row for row in routing if row["name"].endswith("_route")]
    assert len(fields) == 4
    for row in fields:
        assert row["default"] == label
        options = row["selector"]["select"]["options"]
        assert all(option["value"] == option["label"] for option in options)
    once = schema({})
    twice = schema(json.loads(json.dumps(once)))
    assert once == twice
    _, errors = flow._normalized_common(twice, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors


async def test_reopening_mixed_policy_and_saving_twice_keeps_the_exact_saved_shape(hass):
    policy = {"always": {"kind": "contact", "target": "voicemail"},
              "busy": {"kind": "hangup", "target": ""},
              "unavailable": {"kind": "voicemail", "target": "sip:desk"},
              "no_answer": {"kind": "contact", "target": "voip_stack:route:none"},
              "ringing_timeout": 0}
    flow = editor(hass, policy)
    schema = await flow._common_schema()
    values = schema(schema({}))
    stored, errors = flow._normalized_common(values, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    assert stored["call_policy"] == policy
    assert stored["password"] == " fixture-only "


@pytest.mark.parametrize("target", ["voicemail", "none", "hangup", "voip_stack:route:none",
                                    'voip_stack:route:["hangup",""]', "055111", "sip:desk@example.org"])
async def test_custom_text_is_always_a_literal_contact_after_native_form_validation(hass, target):
    flow = editor(hass)
    schema = await flow._common_schema()
    values = schema(schema({"forward_route": target}))
    stored, errors = flow._normalized_common(values, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    assert stored["call_policy"]["always"] == {"kind": "contact", "target": target}


async def test_action_and_contact_label_collisions_keep_separate_choices(hass, monkeypatch):
    from custom_components.voip_stack.ha.configuration import group_flow

    monkeypatch.setattr(group_flow, "destination_options", lambda *args: [
        {"value": "sip:literal-voicemail", "label": "Voicemail"},
        {"value": "sip:a", "label": "Reception"},
        {"value": "sip:b", "label": "Reception"},
        {"value": "voip_stack:route:none", "label": "Literal reserved name"},
    ])
    flow = editor(hass)
    schema = await flow._common_schema()
    choices = flow._route_choices["forward_route"]
    assert "Voicemail" in choices and "Voicemail (sip:literal-voicemail)" in choices
    assert "Reception (sip:a)" in choices and "Reception (sip:b)" in choices
    for selected, expected in [
        ("Voicemail", {"kind": "voicemail", "target": "sip:desk"}),
        ("Voicemail (sip:literal-voicemail)", {"kind": "contact", "target": "sip:literal-voicemail"}),
        ("Reception (sip:b)", {"kind": "contact", "target": "sip:b"}),
        ("Literal reserved name", {"kind": "contact", "target": "voip_stack:route:none"}),
    ]:
        values = schema(schema({"forward_route": selected}))
        stored, errors = flow._normalized_common(values, kind=EndpointKind.SIP_ACCOUNT)
        assert not errors
        assert stored["call_policy"]["always"] == expected
