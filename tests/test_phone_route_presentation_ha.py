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


def opened(schema):
    """Return each rule as Home Assistant shows and submits it when nothing is touched.

    Its form always gives the default to the first choice of a choose selector.
    """
    shown = {}
    fields = probatio.to_field_list(schema, custom_serializer=cv.custom_serializer)
    for row in next(row for row in fields if row["name"] == "routing")["schema"]:
        if row["name"].endswith("_route"):
            first, choice = next(iter(row["selector"]["choose"]["choices"].items()))
            label = next((option["label"] for option in choice["selector"]["select"]["options"]
                          if option["value"] == row["default"]), None)
            shown[row["name"]] = label, {"active_choice": first, first: row["default"]}
    return shown


@pytest.mark.parametrize("language,label", [
    ("en", "No rule"), ("it", "Nessuna regola"), ("de", "Keine Regel"),
    ("cs", "Žádné pravidlo"), ("pt-BR", "Nenhuma regra"),
])
async def test_native_serialized_defaults_are_readable_and_double_validation_is_idempotent(hass, language, label):
    flow = editor(hass, language=language)
    schema = await flow._common_schema()
    shown = opened(schema)
    assert len(shown) == 4 and {text for text, _ in shown.values()} == {label}
    once = schema({key: value for key, (_, value) in shown.items()})
    assert once == schema({})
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
    shown = opened(schema)
    assert [text for text, _ in shown.values()] == [
        "voicemail", "End the call", "Voicemail", "voip_stack:route:none"]
    values = schema(schema({key: value for key, (_, value) in shown.items()}))
    stored, errors = flow._normalized_common(values, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    assert stored["call_policy"] == policy
    assert stored["password"] == " fixture-only "


@pytest.mark.parametrize("target", ["voicemail", "none", "hangup", "055111", "sip:desk@example.org"])
async def test_custom_text_is_always_a_literal_contact_after_native_form_validation(hass, target):
    flow = editor(hass)
    schema = await flow._common_schema()
    values = schema(schema({"forward_route": {"active_choice": "manual", "manual": target}}))
    stored, errors = flow._normalized_common(values, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    assert stored["call_policy"]["always"] == {"kind": "contact", "target": target}


@pytest.mark.parametrize("empty", [
    {"active_choice": "manual", "manual": "  "},
    {"active_choice": "manual", "action": "voip_stack:route:none"},
    {"active_choice": "action", "action": None},
])
async def test_a_category_without_a_destination_is_a_field_error(hass, empty):
    flow = editor(hass, {"busy": {"kind": "hangup", "target": ""}})
    schema = await flow._common_schema()
    flow._submitted = schema({"busy_route": empty})
    stored, errors = flow._normalized_common(flow._submitted, kind=EndpointKind.SIP_ACCOUNT)
    assert errors["busy_route"] == "phone_forward_target_required"
    assert opened(await flow._common_schema(errors))["busy_route"][0].strip()


async def test_labels_that_look_alike_keep_separate_destinations(hass, monkeypatch):
    """A row is saved by identity, so its text may repeat an action or another row."""
    from custom_components.voip_stack.ha.configuration import route_choices

    rows = [dict(id=f'voip_stack:route:["contact","{target}"]', section="accounts", kind="sip_account", name=name,
                 detail="", action="forward", target=target)
            for target, name in (("sip:literal", "Voicemail"), ("sip:a", "Reception"), ("sip:b", "Reception"))]
    monkeypatch.setattr(route_choices, "route_choices", lambda *args, **kwargs: rows)
    flow = editor(hass)
    schema = await flow._common_schema()
    for section, value, expected in [
        ("action", "voip_stack:route:voicemail", {"kind": "voicemail", "target": "sip:desk"}),
        ("accounts", rows[0]["id"], {"kind": "contact", "target": "sip:literal"}),
        ("accounts", rows[2]["id"], {"kind": "contact", "target": "sip:b"}),
    ]:
        values = schema(schema({"forward_route": {"active_choice": section, section: value}}))
        stored, errors = flow._normalized_common(values, kind=EndpointKind.SIP_ACCOUNT)
        assert not errors
        assert stored["call_policy"]["always"] == expected


async def test_a_rejected_form_reopens_with_the_submitted_destinations(hass):
    flow = editor(hass)
    schema = await flow._common_schema()
    flow._submitted = schema({"forward_route": {"active_choice": "manual", "manual": "055111"},
                              "busy_route": {"active_choice": "action", "action": "voip_stack:route:hangup"}})
    again = await flow._common_schema({"base": "phone_policy_invalid"})
    shown = opened(again)
    assert [shown[key][0] for key in ("forward_route", "busy_route")] == ["055111", "End the call"]
    values = again({key: value for key, (_, value) in shown.items()})
    assert (values["forward_route"], values["busy_route"]) == ("055111", "voip_stack:route:hangup")
