"""The diagnostic download keeps routing identities out of support requests."""

import json

from homeassistant.config_entries import ConfigSubentry
import pytest

from custom_components.voip_stack.diagnostics import async_get_config_entry_diagnostics
from custom_components.voip_stack.ha.configuration.assist_profiles import AssistProfile
from custom_components.voip_stack.pbx.plan.inbound_numbers import number_plan

from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("loaded", [True, False])
async def test_download_redacts_the_number_plan_and_receptionist(phone_lab, loaded, monkeypatch):
    hass, entry = phone_lab.hass, phone_lab.entry
    plan = number_plan({
        "trunk_did_blocks": [{"prefix": "+120255501", "digits": 2, "extension_prefix": "7788"}],
        "trunk_did_exceptions": [{"number": "+12025550127", "destination": "private-desk"}],
        "trunk_did_unassigned": "private-fallback",
    })
    profile = AssistProfile.from_data("desk", {
        "name": "Reception", "extension": "202", "mode": "receptionist", "pipeline": "private-pipeline",
        "greeting": "Welcome to Private Studio", "tools": ["transfer"], "destinations": ["phone:private-desk"],
    })
    for kind, data in (
        ("trunk", {**plan, "trunk_did_fixed": "+12025550125", "trunk_inbound_account": "private-account",
                   "trunk_did_prefix_rules": [{"prefix": "+120255501", "replacement": "8899"}],
                   "trunk_caller_id": "+12025550128", "trunk_caller_name": "private-company", "trunk_transport": "tcp"}),
        ("phone", {"outbound_caller_id": "+12025550129", "outbound_caller_name": "private-caller",
                   "person": "person.private", "phone_policy": {"no_answer": {"target": "private-mailbox"}}}),
        ("physical_phone", {"keys": [{"label": "private-key", "target": "private-target"}]}),
        ("assist", profile.as_data()),
        ("group", {"fallback": "private-main", "caller_label": "private-label",
                   "queue_policy": {"agent_levels": [{"phone": "private-agent", "level": 1}], **dict.fromkeys(("fallback_full", "fallback_timeout", "fallback_no_agents",
                                       "fallback_disabled", "fallback_removed", "fallback_join_empty",
                                       "fallback_key"), "+12025550130"),
                                    "announcements": [{"event": "timeout", "text": "private-message"}]}}),
        ("contact", {"id": "private-person", "fallback_destination": "private-colleague"}),
        ("parking", {"return_destination": "private-return"}),
    ):
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type=kind, title="Example", unique_id=kind, data=data))
    with monkeypatch.context() as patch:
        if not loaded:
            patch.setattr(entry, "runtime_data", None)
        report = await async_get_config_entry_diagnostics(hass, entry)
    encoded = json.dumps(report).casefold()
    assert not [value for value in ("private", "+1202555", "7788", "8899") if value in encoded]
    trunk = report["config_entry"]["subentries"][0]["data"]
    assert trunk["trunk_transport"] == "tcp" and trunk["trunk_did_blocks"][0]["digits"] == 2
    assert bool(report["runtime"]) is loaded
