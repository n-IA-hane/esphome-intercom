"""Group sections present the existing flat policy through native HA forms."""

import pytest
from homeassistant.helpers import config_validation as cv

from custom_components.voip_stack.ha.configuration.group_flow import GROUP_FORM_SECTIONS
from .test_group_configuration_native_ha import add_account, prepare_flows
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha


async def group_form(lab, kind):
    prepare_flows(lab)
    _account, device = add_account(lab, "Operator")
    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "group"), context={"source": "user"})
    form = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {"kind": kind})
    return form, device


@pytest.mark.parametrize("kind", ["ring", "queue"])
async def test_group_only_shows_name_and_members_outside_collapsed_sections(phone_lab, kind):
    form, _device = await group_form(phone_lab, kind)
    schema = form["data_schema"]
    visible = {key.schema for key in schema.schema} - set(GROUP_FORM_SECTIONS)
    assert visible == {"name", "members"}
    sections = {key.schema: value for key, value in schema.schema.items() if key.schema in GROUP_FORM_SECTIONS}
    assert "enabled" not in schema({})
    assert sections and all(cv.custom_serializer(value)["expanded"] is False for value in sections.values())
    assert "capacity" in sections if kind == "queue" else "capacity" not in sections
    assert "hold_audio" in sections if kind == "queue" else "hold_audio" not in sections


@pytest.mark.parametrize("kind", ["ring", "queue"])
@pytest.mark.parametrize("nested", [False, True], ids=["legacy-flat", "native-sections"])
async def test_group_native_and_flat_values_keep_saved_policy_flat(phone_lab, kind, nested):
    lab = phone_lab
    form, device = await group_form(lab, kind)
    values = {"name": "Support", "members": [{"device": device.id}], "extension": "055111",
              "keep_empty": True, "inherit_ringing_timeout": False, "fallback": "sip:fallback@example.net"}
    if kind == "queue":
        values.update(max_waiting=5, max_wait=42, ring_timeout=9, retry_delay=0.5,
            hold_media={"media_content_id": "media-source://media_source/local/wait.wav", "media_content_type": "music"})
    else:
        values.update(strategy="sequential", overall_timeout=42, step_timeout=9)
    submitted = {key: value for key, value in values.items() if not any(key in fields for fields in GROUP_FORM_SECTIONS.values())}
    if nested:
        for section, fields in GROUP_FORM_SECTIONS.items():
            contained = {key: value for key, value in values.items() if key in fields}
            if contained:
                submitted[section] = contained
    else:
        submitted = values
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], submitted)
    assert result["type"] == "create_entry"
    saved = next(row.data for row in lab.entry.subentries.values() if row.subentry_type == "group")
    assert saved["members"] == ["Operator"] and saved["extension"] == "055111" and saved["enabled"] is True
    assert not set(GROUP_FORM_SECTIONS) & set(saved)
    assert not set(GROUP_FORM_SECTIONS) & set(saved["policy"])
    if kind == "queue":
        assert saved["policy"]["max_waiting"] == 5 and saved["policy"]["max_wait"] == 42
        assert saved["policy"]["ring_timeout"] == 9 and saved["policy"]["retry_delay"] == 0.5
        assert saved["policy"]["hold_media"] == "media-source://media_source/local/wait.wav"
    else:
        assert saved["policy"]["overall_timeout"] == 42 and saved["policy"]["step_timeout"] == 9
        assert saved["policy"]["strategy"] == "sequential" and saved["fallback"] == "sip:fallback@example.net"


async def test_invalid_group_keeps_native_error_and_opens_policy_sections(phone_lab):
    lab = phone_lab
    form, device = await group_form(lab, "queue")
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"],
        {"name": "", "members": [{"device": device.id}]})
    assert result["type"] == "form" and result["errors"] == {"base": "invalid_group"}
    sections = [value for key, value in result["data_schema"].schema.items() if key.schema in GROUP_FORM_SECTIONS]
    assert all(cv.custom_serializer(value)["expanded"] is True for value in sections)
    assert not any(row.subentry_type == "group" for row in lab.entry.subentries.values())


@pytest.mark.parametrize("strategy", ["parallel", "sequential"])
async def test_short_group_timeout_only_limits_unused_parallel_step(phone_lab, strategy):
    form, device = await group_form(phone_lab, "ring")
    result = await phone_lab.hass.config_entries.subentries.async_configure(form["flow_id"], {
        "name": "Support", "members": [{"device": device.id}],
        "ringing": {"strategy": strategy, "inherit_ringing_timeout": False,
                    "overall_timeout": 10, "step_timeout": 15},
    })
    if strategy == "sequential":
        assert result["errors"] == {"base": "invalid_group"}
        return
    assert result["type"] == "create_entry"
    policy = next(row.data["policy"] for row in phone_lab.entry.subentries.values() if row.subentry_type == "group")
    assert policy["strategy"] == "parallel"
    assert policy["overall_timeout"] == policy["step_timeout"] == 10
