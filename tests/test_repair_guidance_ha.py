"""Native Repairs explain recovery without exposing firmware action identifiers."""

from dataclasses import replace
import json
from pathlib import Path
from string import Formatter

import pytest
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.translation import async_get_translations

from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    native_services,
    phone_lab as phone_lab,
)
from .test_legacy_call_state_retirement_ha import blocked_repair, historical_pair

pytestmark = pytest.mark.ha

LANGUAGES = ("en", "it", "de", "pt-BR", "cs")


@pytest.mark.parametrize("language", LANGUAGES)
def test_all_repair_texts_keep_the_same_placeholder_contract(language):
    root = Path(__file__).parents[1] / "custom_components/voip_stack"
    base = json.loads((root / "strings.json").read_text())["issues"]
    translated = json.loads((root / "translations" / f"{language}.json").read_text())["issues"]

    def check(expected, actual):
        assert expected.keys() == actual.keys()
        for key, value in expected.items():
            if isinstance(value, dict):
                check(value, actual[key])
            else:
                def fields(text):
                    return {field for _, field, _, _ in Formatter().parse(text) if field}
                assert fields(value) == fields(actual[key])

    check(base, translated)


@pytest.mark.parametrize("language", LANGUAGES)
async def test_missing_call_controls_show_native_name_and_actionable_template(phone_lab, language):
    from custom_components.voip_stack.ha.diagnostics.provisioning_issues import async_sync_esphome_action_issue

    lab = phone_lab
    lab.native.runtime_data.device_info = replace(lab.native.runtime_data.device_info,
        model="freenove_esp32_s3_wroom")
    dr.async_get(lab.hass).async_update_device(lab.device.id, name_by_user="Kitchen camera")
    lab.native.runtime_data.services = {key: action for key, action in native_services().items()
        if action.name != "start_call_on_line"}
    async_sync_esphome_action_issue(lab.hass, {"device_id": lab.device.id, "name": "Technical node"})
    issue = ir.async_get(lab.hass).async_get_issue("voip_stack", "esphome_actions_" + lab.device.id)
    assert issue.severity is ir.IssueSeverity.WARNING and issue.is_fixable is False
    assert issue.translation_placeholders["actions"] == "start_call_on_line"
    translations = await async_get_translations(lab.hass, language, "issues", {"voip_stack"})
    rendered = translations["component.voip_stack.issues.esphome_actions_incomplete.description"].format(
        **issue.translation_placeholders)
    assert "Kitchen camera" in rendered and "Technical node" not in rendered
    assert "start_call_on_line" not in rendered
    assert issue.learn_more_url in rendered
    assert "ESPHome Builder" in rendered and "YAML" in rendered
    assert "firmware_features" not in rendered
    assert "SIP" in rendered
    model_path = issue.learn_more_url.partition("/blob/main/")[2]
    assert model_path == "yamls/full-experience/single-bus/generic-s3-full-aec-camera.yaml"
    assert (Path(__file__).parents[1] / model_path).is_file()
    # The warning clears only when the original native inventory is corrected.
    lab.native.runtime_data.services = native_services()
    async_sync_esphome_action_issue(lab.hass, {"device_id": lab.device.id})
    assert ir.async_get(lab.hass).async_get_issue("voip_stack", "esphome_actions_" + lab.device.id) is None


async def test_template_selection_does_not_guess_hardware_from_a_friendly_name(phone_lab):
    from custom_components.voip_stack.ha.diagnostics.provisioning_issues import async_sync_esphome_action_issue

    lab = phone_lab
    lab.native.runtime_data.device_info = replace(lab.native.runtime_data.device_info,
        model="esp32-s3-devkitc-1", friendly_name="Freenove camera")
    lab.native.runtime_data.services = {}
    async_sync_esphome_action_issue(lab.hass, {"device_id": lab.device.id})
    issue = ir.async_get(lab.hass).async_get_issue("voip_stack", "esphome_actions_" + lab.device.id)
    assert issue.learn_more_url.endswith("/yamls/README.md")


@pytest.mark.parametrize("language,account_word", [
    ("en", "account"), ("it", "account"), ("de", "Konto"), ("pt-BR", "conta"), ("cs", "účtu"),
])
async def test_legacy_sensor_guidance_identifies_the_retained_phone_and_account(
        hass, monkeypatch, language, account_word):
    lab = historical_pair(hass)
    manager, initial = await blocked_repair(hass, monkeypatch, lab)
    assert initial["step_id"] == "retire_legacy_sensor"
    translations = await async_get_translations(hass, language, "issues", {"voip_stack"})
    rendered = translations[
        "component.voip_stack.issues.phone_identity_conflict.fix_flow.step.retire_legacy_sensor.description"
    ].format(**initial["description_placeholders"])
    assert "My existing phone" in rendered
    assert lab.legacy.entity_id in rendered and lab.canonical.entity_id in rendered
    assert account_word in rendered and "SIP" in rendered
    assert lab.row.data["password"] not in rendered
    manager.async_abort(initial["flow_id"])
