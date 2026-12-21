"""Import one missing native destination through the existing contact owner."""

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.voip_stack.ha.configuration.contact_destination_import import (
    check_destination,
    prepare_destination,
)
from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber
from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_ha_integration_runtime import (
    _assert_native_contact_owner,
    _enable_custom_integrations as _enable_custom_integrations,
    _entry_with_contact_store,
    _native_contact_events,
)

pytestmark = pytest.mark.ha


def automation(fallback=""):
    return {
        "kind": "automation", "source": "subentry", "id": "welcome-id", "name": "Welcome",
        "extension": "0042", "enabled": True,
        "settings": {"timeout": 27.5, "fallback_destination": fallback},
    }


def media():
    return {
        "kind": "media", "source": "subentry", "id": "room-id", "name": "Soggiorno",
        "extension": "", "enabled": False, "settings": {"media_player": "media_player.room"},
    }


async def test_selected_contact_uses_native_editor_device_and_event_lifecycle(hass):
    entry, store = await _entry_with_contact_store(hass)
    async with _native_contact_events(hass, entry) as runtime:
        runtime.contacts = store
        runtime.directory = PhoneDirectory()
        record = automation()
        devices = dr.async_get(hass)
        before = tuple(dr.async_entries_for_config_entry(devices, entry.entry_id))
        commit = prepare_destination(hass, entry, record)
        assert not entry.subentries
        assert tuple(dr.async_entries_for_config_entry(devices, entry.entry_id)) == before
        record["settings"]["timeout"] = 1
        commit()
        await hass.async_block_till_done()
        row, = entry.subentries.values()
        assert row.unique_id == "contact:welcome-id" and row.title == "Welcome"
        assert row.data["id"] == "welcome-id" and row.data["extension"] == "0042"
        assert row.data["enabled"] and row.data["ha_bridge"]
        assert row.data["metadata"] == {
            "virtual_endpoint": "automation", "automation_timeout": 27.5, "fallback_destination": "",
        }
        assert not store.contacts() and not hass.states.async_entity_ids("automation")
        device, event = _assert_native_contact_owner(hass, entry, "welcome-id")
        form = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "contact"),
            context={"source": "reconfigure", "subentry_id": row.subentry_id},
        )
        values = form["data_schema"]({})
        assert values["timeout"] == 27.5
        result = await hass.config_entries.subentries.async_configure(
            form["flow_id"], {**values, "name": "New welcome"}
        )
        assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        assert devices.async_get(device.id).name == "New welcome"
        assert er.async_get(hass).async_get(event.entity_id).device_id == device.id
        hass.config_entries.async_remove_subentry(entry, row.subentry_id)
        await hass.async_block_till_done()
        assert devices.async_get(device.id) is None
        assert er.async_get(hass).async_get(event.entity_id) is None


async def test_media_requires_an_actual_player_can_be_disabled_and_never_rewrites(hass):
    entry, store = await _entry_with_contact_store(hass)
    entry.runtime_data.directory = PhoneDirectory()
    existing = ConfigSubentry(subentry_type="contact", title="Bell", unique_id="contact:door",
                              data={"id": "door", "name": "Bell", "sip_uri": "sip:bell@example.org"})
    hass.config_entries.async_add_subentry(entry, existing)
    with pytest.raises(ValueError, match="Media player"):
        check_destination(hass, entry, media())
    hass.states.async_set("media_player.room", "unavailable", {"restored": True})
    with pytest.raises(ValueError, match="Media player"):
        prepare_destination(hass, entry, media())
    hass.states.async_set("media_player.room", "idle")
    commit = prepare_destination(hass, entry, media())
    hass.states.async_remove("media_player.room")
    with pytest.raises(ValueError, match="Media player"):
        commit()
    assert tuple(entry.subentries.values()) == (existing,)
    hass.states.async_set("media_player.room", "idle")
    commit = prepare_destination(hass, entry, media())
    commit()
    with pytest.raises(ValueError):
        commit()
    assert len(entry.subentries) == 2 and entry.subentries[existing.subentry_id] is existing
    row = next(s for s in entry.subentries.values() if s is not existing)
    assert row.unique_id == "contact:room-id" and row.subentry_type == "contact"
    assert not row.data["enabled"] and not row.data["extension"] and row.data["ha_bridge"]
    assert row.data["metadata"] == {"virtual_endpoint": "media", "media_target": "media.room"}
    assert not store.contacts() and not dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    form = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "contact"), context={"source": "reconfigure", "subentry_id": row.subentry_id}
    )
    assert form["data_schema"]({})["media_player"] == "media_player.room"
    hass.config_entries.subentries.async_abort(form["flow_id"])


async def test_fallback_is_a_local_route_at_preview_and_commit(hass):
    entry, _ = await _entry_with_contact_store(hass)
    desk = RosterEntry("desk", name="Front desk", extension="204",
                       metadata={"endpoint_kind": "sip_account", "endpoint_id": "front"})
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", unique_id="phone:front", title=desk.name,
        data={"kind": "sip_account", "username": "desk", "name": desk.name, "extension": "204"},
    ))
    directory = entry.runtime_data.directory = PhoneDirectory([
        desk,
        RosterEntry("trunk-contact", number="+12025550123"),
        RosterEntry("outside", sip_uri="sip:offsite@example.org"),
        RosterEntry("disabled", enabled=False, metadata={"endpoint_kind": "sip_account"}),
        RosterEntry("speaker", metadata={"virtual_endpoint": "media", "media_target": "media.missing"}),
    ])
    for fallback in ("missing", "welcome-id", "trunk-contact", "outside", "sip:user@example.org",
                     "disabled", "+12025550123", "speaker", "media_player.missing", "media.missing"):
        with pytest.raises(ValueError):
            check_destination(hass, entry, automation(fallback))
    for target in ("desk", "204"):
        assert check_destination(hass, entry, automation(target)).fallback == target
    commit = prepare_destination(hass, entry, automation("204"))
    directory.replace([])
    with pytest.raises(ValueError, match="internal fallback"):
        commit()
    assert len(entry.subentries) == 1
    directory.replace([desk])
    prepare_destination(hass, entry, automation("204"))()
    contact = next(s for s in entry.subentries.values() if s.subentry_type == "contact")
    assert contact.data["metadata"]["fallback_destination"] == "204"


async def test_namespace_rechecked_for_configured_runtime_and_manual_owners(hass):
    entry, store = await _entry_with_contact_store(hass)
    directory = entry.runtime_data.directory = PhoneDirectory()
    commit = prepare_destination(hass, entry, automation())
    directory.replace([RosterEntry("known", extension="0042")])
    with pytest.raises(ValueError):
        commit()
    directory.replace([])
    for fields in ({"extension": "701"}, {"name": "Mailbox"}):
        with pytest.raises(ValueError):
            prepare_destination(hass, entry, {**automation(), **fields})
    store.upsert_manual([Contact("existing", MANUAL_SOURCE, "Saved", numbers=(ContactNumber("0042"),))])
    with pytest.raises(ValueError):
        commit()
    before = store.contacts()
    for fields in ({"id": "EXISTING"}, {"name": "saved"}, {"extension": "0042"}):
        with pytest.raises(ValueError):
            prepare_destination(hass, entry, {**automation(), "extension": "", **fields})
    assert not entry.subentries and store.contacts() == before


async def test_preview_uses_index_without_scanning_all_contacts(hass, monkeypatch):
    entry, store = await _entry_with_contact_store(hass)
    directory = entry.runtime_data.directory = PhoneDirectory()

    def unexpected_scan(*args):
        pytest.fail("A preview row must not copy the whole directory or rescan the contact store")

    monkeypatch.setattr(store, "contacts", unexpected_scan)
    monkeypatch.setattr(directory, "snapshot", unexpected_scan)
    for index in range(50):
        record = {**automation(), "name": f"Menu {index}"}
        assert check_destination(hass, entry, record).name == record["name"]
    assert not entry.subentries


async def test_only_exact_typed_fields_are_accepted_and_errors_do_not_echo_data(hass):
    entry, _ = await _entry_with_contact_store(hass)
    entry.runtime_data.directory = PhoneDirectory()
    hass.states.async_set("media_player.room", "idle")
    fields = automation()
    invalid = [None, [], {}, *(fields | {key: None} for key in fields)]
    invalid.extend({k: v for k, v in fields.items() if k != key} for key in fields)
    invalid.extend(fields | patch for patch in (
        {"source": "directory"}, {"kind": "sip_account"}, {"kind": ["automation"]},
        {"id": ""}, {"name": " "}, {"id": "a" * 257}, {"name": "a" * 201},
        {"extension": "8" * 65}, {"extension": "12a"}, {"extension": 32},
        {"enabled": 1}, {"id": "bad\nprivate-text"}, {"metadata": {"secret": "private-text"}},
        {"settings": {"timeout": 3}}, {"settings": {"fallback_destination": ""}},
        {"settings": {**fields["settings"], "address": "private-text"}},
        {"settings": {"timeout": 30, "fallback_destination": "x" * 257}},
    ))
    invalid.extend(automation() | {"settings": {"timeout": t, "fallback_destination": ""}}
                   for t in (True, "30", 0, 301, None, float("nan"), float("inf")))
    invalid.extend(media() | {"settings": s} for s in (
        {}, {"media_player": "sensor.room"}, {"media_player": "media.room"},
        {"media_player": ["media_player.room"]}, {"media_player": "media_player.room", "timeout": 30},
    ))
    for record in invalid:
        with pytest.raises(ValueError) as error:
            prepare_destination(hass, entry, record)
        assert "private-text" not in str(error.value)
    assert not entry.subentries
