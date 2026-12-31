"""Favorites recorded with the previous rules survive the single star per account."""

import json
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory

from .test_contacts_websocket_ha import book_lab as book_lab, lab as lab, ws as ws
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha
# The lists were read with commit 1693521a8, before and after everything hidden became
# visible and a new account arrived. They are recorded results, never regenerate them here.
RECORDED = (Path(__file__).parent / "fixtures/contacts/favorites_before_2027_1.json").read_text()


def shown(hass, viewers):
    from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view

    return {viewer: [row["key"] for row in quick_view(hass, viewer)["items"]] for viewer in viewers}


async def open_recorded(hass, ws, case):
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.contacts.runtime import async_attach_contacts
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    for identity in list(ws.entry.subentries):
        hass.config_entries.async_remove_subentry(ws.entry, identity)
    for row in case["subentries"]:
        hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(**row))
    sync_registry_from_entry(hass, ws.entry)
    await ws.store._store.async_save(case["stored"])
    store = ws.runtime.contacts = ContactStore(hass, ws.entry.entry_id)
    await store.async_load()
    async_attach_contacts(hass, ws.entry, ws.runtime)
    await async_refresh_directory(hass, peers=[])
    return store


@pytest.mark.parametrize("index", range(len(json.loads(RECORDED))))
async def test_every_account_keeps_its_recorded_favorites(hass, ws, index):
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    case = json.loads(RECORDED)[index]
    case = json.loads(json.dumps(case).replace(case["entry_id"], ws.entry.entry_id))
    store = await open_recorded(hass, ws, case)
    before = case["favorites"]
    assert shown(hass, before) == before
    # The conversion runs once. A restart reads the same lists.
    await store.async_flush()
    restarted = ContactStore(hass, ws.entry.entry_id)
    await restarted.async_load()
    assert restarted.favorites_before is None and restarted.quick.snapshot() == store.quick.snapshot()

    for contact in list(store.contacts()):
        if not contact.account_links:
            store.set_contact_visibility(contact.source_id, contact.id, value="share", visible_to=())
    for identity in case["hidden"]:
        store.set_destination_visibility(identity, "visible")
    hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_id="01FABIO0000000000000000000", subentry_type="phone", title="Fabio", unique_id="phone:fabio",
        data={"kind": "sip_account", "name": "Fabio", "username": "fabio", "password": "fixture-only-password",
              "extension": "399"}))
    sync_registry_from_entry(hass, ws.entry)
    await async_refresh_directory(hass, peers=[])
    saved = case["stored"]["quick"]
    for viewer, later in case["favorites_later"].items():
        now = shown(hass, [viewer])[viewer]
        assert sorted(now) == sorted(later)
        layout = saved.get(viewer) or {}
        arranged = [k for k in layout.get("order", ()) if layout["ordered"] and (k in layout["added"] or k[0] == "d")]
        placed = {*before[viewer], *arranged}
        assert [k for k in now if k in placed] == [k for k in later if k in placed]
        # New entries never land in the middle of an arranged list.
        assert not arranged or set(now[:len(placed.intersection(now))]) <= placed
