"""Parking reads follow current route ownership, including before HA reconciliation."""

from unittest.mock import AsyncMock, Mock

from homeassistant.config_entries import ConfigSubentry
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.composition import config_entry_runtime
from custom_components.voip_stack.ha.configuration import parking_config
from custom_components.voip_stack.ha.configuration.change_signature import entry_configuration_signature
from custom_components.voip_stack.ha.configuration.parking_config import parking_address, parking_settings
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.contacts.model import Contact, MANUAL_SOURCE
from custom_components.voip_stack.pbx.plan.parking_address import parse_parking_address
from .test_camera_preference_directory_ha import setup_camera as setup_camera

pytestmark = pytest.mark.ha


@pytest.fixture
async def parking_entry(hass, monkeypatch):
    rows = [
        dict(subentry_type="phone", subentry_id=f"phone-{i}", title=f"Desk {i}", unique_id=f"phone:desk-{i}",
             data=dict(kind="sip_account", username=f"desk-{i}", name=f"Desk {i}", extension=str(1000 + i)))
        for i in range(50)
    ]
    parking = {"access": "700", "slots": [str(i) for i in range(701, 801)], "timeout": 180}
    entry = MockConfigEntry(domain="voip_stack", data={"parking": parking}, subentries_data=rows)
    entry.add_to_hass(hass)
    registry = EndpointRegistry()
    for row in rows:
        registry.register(PhoneEndpoint(endpoint_id=row["data"]["username"], **row["data"]))
    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    runtime = entry.runtime_data = VoipStackRuntime({}, {}, {}, registry, None, contacts=store)
    runtime.entry_configuration_signature = entry_configuration_signature(entry)
    # Keep HA's native writes and the synchronous revision owner. Hold the
    # asynchronous reconciliation so each read sees the exact edit in flight.
    monkeypatch.setattr(config_entry_runtime, "_async_config_entry_updated", AsyncMock())
    unsubscribe = entry.add_update_listener(config_entry_runtime.async_config_entry_updated)
    try:
        yield entry
    finally:
        unsubscribe()
        await store.async_flush()


async def test_one_validation_for_repeated_state_reads_and_call_claims(hass, parking_entry, monkeypatch):
    check = Mock(wraps=parking_config.parking_namespace_conflicts)
    monkeypatch.setattr(parking_config, "parking_namespace_conflicts", check)
    registry = parking_entry.runtime_data.endpoints
    signature = registry.route_signature
    for index in range(33):
        account = f"desk-{index}"
        registry.claim_call(account, "call")
        result = parking_settings(hass)
        assert result["enabled"] and result["slots"] == [str(i) for i in range(701, 801)]
        result["enabled"] = False
        result["slots"].clear()
        assert parking_address(hass, "pickup.800") == ("pickup", "800")
        registry.release_call(account, "call")
        assert registry.route_signature is signature
    registry.update("desk-1", availability="available")
    assert parking_settings(hass)["enabled"]
    assert check.call_count == 1


async def test_account_and_return_destination_edits_before_listener_runs(hass, parking_entry):
    entry = parking_entry
    assert parking_settings(hass)["enabled"]
    for index in range(50):
        row = entry.subentries[f"phone-{index}"]
        previous = row.data
        slot = str(701 + index * 2)
        hass.config_entries.async_update_subentry(entry, row, data={**previous, "extension": slot})
        assert parking_settings(hass)["unavailable_reason"] == "route_conflict"
        assert parking_address(hass, slot) is None
        hass.config_entries.async_update_subentry(entry, row, data=previous)
        assert parking_address(hass, slot) == ("pickup", slot)
        destination = f"desk-{(index + 1) % 50}"
        updated = {**entry.data["parking"], "return_destination": destination}
        hass.config_entries.async_update_entry(entry, data={"parking": updated})
        assert parking_settings(hass)["return_destination"] == destination
    assert entry.runtime_data.entry_update_revision == 150


async def test_transient_and_retiring_accounts_own_aliases_until_removed(hass, parking_entry):
    registry = parking_entry.runtime_data.endpoints
    assert parking_settings(hass)["enabled"]
    registry.register(PhoneEndpoint("visitor", "Visitor", "sip_account", extension="800", username="visitor"))
    assert not parking_settings(hass)["enabled"]
    registry.update("visitor", extension="900")
    assert parking_settings(hass)["enabled"]
    registry.update("visitor", name="park.799")
    assert not parking_settings(hass)["enabled"]
    registry.remove("visitor")
    assert parking_settings(hass)["enabled"]
    registry.update("desk-1", extension="701")
    assert parking_settings(hass)["enabled"]  # The configured subentry still owns this alias.
    registry.pending_removals.add("desk-1")
    assert not parking_settings(hass)["enabled"]
    registry.pending_removals.clear()
    assert parking_settings(hass)["enabled"]
    hass.config_entries.async_remove_subentry(parking_entry, "phone-1")
    assert not parking_settings(hass)["enabled"]
    registry.remove("desk-1")
    assert parking_settings(hass)["enabled"]


async def test_contact_and_mailbox_changes_revoke_and_restore_routes(hass, parking_entry):
    entry = parking_entry
    store = entry.runtime_data.contacts
    assert parking_settings(hass)["enabled"]
    store.upsert_manual([Contact("one", MANUAL_SOURCE, "Visitor", extension="701")])
    assert not parking_settings(hass)["enabled"]
    store.remove_manual(["one"])
    assert parking_settings(hass)["enabled"]
    group = ConfigSubentry(subentry_type="group", title="Group", unique_id="group:team",
                           data={"kind": "ring", "name": "Team", "extension": "799"})
    hass.config_entries.async_add_subentry(entry, group)
    assert not parking_settings(hass)["enabled"]
    hass.config_entries.async_remove_subentry(entry, group.subentry_id)
    assert parking_settings(hass)["enabled"]
    parking = {**entry.data["parking"], "slots": ["*71", "A1"]}
    hass.config_entries.async_update_entry(entry, data={"parking": parking})
    assert parking_address(hass, "pickup.a1") == ("pickup", "A1")
    hass.config_entries.async_update_entry(entry, data={"parking": parking, "voicemail_own_code": "*71"})
    assert parking_settings(hass)["unavailable_reason"] == "route_conflict"
    hass.config_entries.async_update_entry(entry, data={"parking": {**parking, "slots": []}})
    assert parking_settings(hass) == {"enabled": False, "unavailable_reason": "invalid_configuration"}
    hass.config_entries.async_update_entry(entry, data={"parking": parking})
    assert parking_settings(hass)["enabled"]


async def test_composed_runtime_invalidates_before_and_after_a_subentry_update(hass, setup_camera, monkeypatch):
    entry = setup_camera.entry
    check = Mock(wraps=parking_config.parking_namespace_conflicts)
    monkeypatch.setattr(parking_config, "parking_namespace_conflicts", check)
    assert parking_settings(hass)["enabled"]
    before = check.call_count
    assert parking_address(hass, "701") == ("pickup", "701")
    assert check.call_count == before
    row = next(r for r in entry.subentries.values() if r.unique_id == "phone:bedroom")
    original = row.data
    hass.config_entries.async_update_subentry(entry, row, data={**original, "extension": "701"})
    assert not parking_settings(hass)["enabled"]
    hass.config_entries.async_update_subentry(entry, row, data=original)
    assert parking_settings(hass)["enabled"]
    await hass.async_block_till_done(wait_background_tasks=True)
    assert parking_settings(hass)["enabled"]


def test_slot_lookup_keeps_case_and_follows_in_place_edits_and_iterables():
    settings = {"slots": ["BayA", "B2"]}
    assert parse_parking_address(settings, "park.baya") == ("deposit", "BayA")
    settings["slots"][0] = "New"
    assert parse_parking_address(settings, "pickup.baya") == ("directed_pickup", "baya")
    assert parse_parking_address(settings, "NEW") == ("pickup", "New")
    assert parse_parking_address({"slots": iter([701])}, "701") == ("pickup", "701")
    assert parse_parking_address(settings, "sip:New@example.org") is None
