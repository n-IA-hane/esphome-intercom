"""Private receptionist results are scoped to one resolved SIP account."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.assist import account_commands as commands
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointAvailability

from .test_automation_originate_ha import lab as lab
from .test_group_configuration_native_ha import add_account
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha


async def test_receptionist_only_reads_phone_status_for_the_approved_endpoint(lab, monkeypatch):
    hass, registry = lab.hass, lab.runtime.endpoints
    general = AsyncMock(side_effect=AssertionError("not a service call"))
    monkeypatch.setattr(commands, "async_require_service_read", general)
    monkeypatch.setattr(commands, "async_require_service_endpoint_read", general)
    account = registry.require("bedroom1")
    assert commands.receptionist_availability(hass, account) == {"phone_status": "registered"}
    busy = registry.claim_call("bedroom1", "private-call-id")
    try:
        assert commands.receptionist_availability(hass, busy) == {"phone_status": "busy"}
        busy_away = registry.update("bedroom1", presence_away=True)
        assert commands.receptionist_availability(hass, busy_away) == {"phone_status": "busy"}
        dnd = registry.update("bedroom1", dnd=True)
        assert commands.receptionist_availability(hass, dnd) == {"phone_status": "dnd"}
        unavailable = registry.update("bedroom1", availability=EndpointAvailability.UNAVAILABLE)
        assert commands.receptionist_availability(hass, unavailable) == {"phone_status": "offline"}
    finally:
        registry.release_call("bedroom1", "private-call-id")
    away = registry.update("bedroom1", dnd=False, availability=account.availability, presence_away=True)
    assert commands._phone_status(hass, away) == ("offline", True)
    assert commands.receptionist_availability(hass, away) == {"phone_status": "offline"}
    returned = registry.update("bedroom1", presence_away=False)
    assert commands.receptionist_availability(hass, returned) == {"phone_status": "registered"}
    general.assert_not_awaited()


async def test_saved_ha_receiver_and_offline_account_are_distinct(phone_lab):
    lab = phone_lab
    add_account(lab, "office", extension="403")
    endpoint = lab.runtime.endpoints.require("office")
    assert commands.receptionist_availability(lab.hass, endpoint) == {"phone_status": "offline"}
    lab.runtime.ha_bindings = SimpleNamespace(has_popup_binding=lambda key: key == endpoint.endpoint_id)
    assert commands.receptionist_availability(lab.hass, endpoint) == {"phone_status": "receiver"}


@pytest.mark.parametrize(("state", "presence"), [
    ("home", "present"), ("not_home", "away"), ("Private Office", "away"),
    ("unknown", "unknown"), ("unavailable", "unknown"), (None, "unknown"),
])
async def test_presence_returns_one_coarse_value_for_the_assigned_person(phone_lab, state, presence):
    lab = phone_lab
    lab.hass.states.async_set("person.office", "home")
    if state is not None:
        lab.hass.states.async_set("person.assigned", state, {
            "latitude": 51.2, "longitude": 3.4, "user_id": "private-user", "friendly_name": "Private Name"})
    row, _ = add_account(lab, "office", extension="403", person="person.assigned")
    endpoint = lab.runtime.endpoints.require("office")
    assert commands.receptionist_presence(lab.hass, endpoint) == {"presence": presence}
    assert commands.receptionist_availability(lab.hass, endpoint) == {"phone_status": "offline"}
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data={**row.data, "person": ""})
    assert commands.receptionist_presence(lab.hass, endpoint) == {"presence": "unknown"}


async def test_no_lookup_by_name_number_or_stale_endpoint(phone_lab):
    lab = phone_lab
    lab.hass.states.async_set("person.office", "home")
    lab.hass.states.async_set("sensor.private", "home")
    row, _ = add_account(lab, "office", extension="403", person="person.office")
    endpoint = lab.runtime.endpoints.require("office")
    assert commands.receptionist_presence(lab.hass, endpoint) == {"presence": "present"}
    for invalid in ("office", "403", "person.office", None, replace(endpoint)):
        assert commands.receptionist_presence(lab.hass, invalid) == {"presence": "unknown"}
        assert commands.receptionist_availability(lab.hass, invalid) == {"error": "not_found"}
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data={**row.data, "person": "sensor.private"})
    assert commands.receptionist_presence(lab.hass, endpoint) == {"presence": "unknown"}
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data={
        **row.data, "person": "person.office", "enabled": False})
    assert commands.receptionist_presence(lab.hass, endpoint) == {"presence": "unknown"}
    assert commands.receptionist_availability(lab.hass, endpoint) == {"error": "not_found"}
