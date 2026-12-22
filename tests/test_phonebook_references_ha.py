"""Public and account phonebooks never reveal private destinations through another row."""

import json

import pytest
from homeassistant.components import websocket_api

from custom_components.voip_stack.ha.composition.phonebook import PhonebookCoordinator
from custom_components.voip_stack.ha.web.phonebook_search import websocket_for_account
from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber
from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json

from .test_contacts_websocket_ha import book_lab as book_lab, lab as lab, ok, ws as ws
from .test_group_configuration_native_ha import add_account


pytestmark = pytest.mark.ha


async def test_visible_group_does_not_expose_another_accounts_destinations(hass, ws, hass_ws_client):
    websocket_api.async_register_command(hass, websocket_for_account)
    client = await hass_ws_client(hass)
    first, _ = add_account(ws, "kitchen", extension="403")
    second, _ = add_account(ws, "desk", extension="400")
    for identity in ("kitchen", "desk"):
        ws.runtime.endpoints.update(identity, entity_ids=(f"event.test_{identity}",))
    accounts = (first.subentry_id, second.subentry_id)
    private = "+12025550144"
    restricted = "+12025550123"
    ws.store.upsert_manual([Contact("client", MANUAL_SOURCE, "Client",
        numbers=(ContactNumber("+12025550111"), ContactNumber(private, private=True)))])
    directory = ws.runtime.directory
    group_data = {"group_type": "ring", "members": ["desk", restricted, private],
                  "ring_members": ["desk", "Private operator"], "fallback_destination": "7998",
                  "ring_policy": {"member_tiers": {restricted: 1, "desk": 2}}}
    directory.replace([
        RosterEntry("private-operator", name="Private operator", extension="7998", number=restricted,
            metadata={"directory_shared": False, "directory_destination": True}, visible_to=accounts[:1]),
        RosterEntry("shared", metadata=group_data),
        RosterEntry("scoped", metadata={**group_data, "directory_shared": False}, visible_to=accounts),
        RosterEntry("phone", metadata={"ring_group": "shared, scoped", "call_policy": {
            "always": {"kind": "contact", "target": "private-operator"},
            "busy": {"kind": "voicemail", "target": "desk"}, "ringing_timeout": 22}}),
    ])
    original = directory.snapshot()
    published = PhonebookCoordinator._published_rows(ws.runtime.phonebook, original)
    public = dump_roster_json(published)
    for value in (private, restricted, "7998", "Private operator", "private-operator", "scoped", *accounts):
        assert value not in public
    rows = {r["id"]: r["metadata"] for r in json.loads(public)["contacts"]}
    assert rows["shared"]["members"] == rows["shared"]["ring_members"] == ["desk"]
    assert rows["shared"]["ring_policy"]["member_tiers"] == {"desk": 2}
    assert rows["phone"]["ring_group"] == "shared"
    assert rows["phone"]["call_policy"] == {
        "busy": {"kind": "voicemail", "target": "desk"}, "ringing_timeout": 22}

    for endpoint in ("kitchen", "desk"):
        await client.send_json_auto_id({"type": "voip_stack/phonebook/for_account", "endpoint_id": endpoint})
        payload = ok(await client.receive_json())
        data = json.dumps(payload)
        assert private not in data and all(owner not in data for owner in accounts)
        scoped = next(item for item in payload["contacts"] if item["id"] == "scoped")
        if endpoint == "desk":
            assert restricted not in data and "7998" not in data and "Private operator" not in data
            assert scoped["metadata"]["members"] == ["desk"]
        else:
            assert scoped["metadata"]["members"] == ["desk", restricted]
            assert scoped["metadata"]["fallback_destination"] == "7998"
    assert directory.snapshot() == original
    assert directory.resolve("shared").group.members == ("desk", restricted, private)
