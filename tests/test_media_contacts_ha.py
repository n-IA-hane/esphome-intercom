"""Both HA editors create the same local speaker address, independent of the SIP device fleet."""

from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
from custom_components.voip_stack.ha.configuration.contact_rules import contact_from_data
from custom_components.voip_stack.ha.directory.directory_runtime import directory_user
from custom_components.voip_stack.ha.services import phonebook_services, services
from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
from custom_components.voip_stack.pbx.plan.router import resolve_ha_router

from .test_contact_profile_ha import custom_integrations as custom_integrations, entry as entry

pytestmark = pytest.mark.ha


async def test_media_contact_form_uses_existing_player_and_keeps_selection_on_edit(hass, entry):
    flows = hass.config_entries.subentries
    form = await flows.async_init((entry.entry_id, "contact"), context={"source": "user"})
    form = await flows.async_configure(form["flow_id"], {"type": "media"})
    assert set(form["data_schema"].schema) == {"name", "extension", "media_player"}
    result = await flows.async_configure(form["flow_id"], {
        "name": "Dining room", "media_player": "media_player.sonos", "extension": "613"})
    assert result["type"] == "create_entry"
    (child,) = entry.subentries.values()
    assert child.subentry_type == "contact"
    assert child.data["metadata"]["media_target"] == "media.sonos"
    form = await flows.async_init((entry.entry_id, "contact"),
        context={"source": "reconfigure", "subentry_id": child.subentry_id})
    values = form["data_schema"]({})
    assert values["media_player"] == "media_player.sonos"
    result = await flows.async_configure(form["flow_id"], {**values, "media_player": "media_player.new_name"})
    assert result["type"] == "abort"
    row = contact_from_data(contact_dicts(entry)[0])
    assert resolve_ha_router("613", [row]).entry.service.identity == "media.new_name"


@pytest.mark.parametrize("data", [
    {"type": "media", "media_player": "media_player.nest_cucina"},
    {"number": "media.nest_cucina"}, {"sip_uri": "media.nest_cucina"},
])
async def test_media_service_survives_reload_and_provides_dialable_ldap_address(hass, entry, data):
    refresh = AsyncMock()
    await services.async_register_services(hass, phonebook_services.build_phonebook_service_handlers(refresh))
    await hass.services.async_call("voip_stack", "add_contact", {"name": "Nest cucina", **data}, blocking=True)
    (row,) = map(contact_from_data, contact_dicts(entry))
    assert resolve_ha_router("Nest cucina", [row]).entry.service.identity == "media.nest_cucina"
    assert directory_user(PhoneDirectory([row]), row) == "media.nest_cucina"
    await hass.services.async_call("voip_stack", "remove_contact", {"name": "Nest cucina"}, blocking=True)
    assert not contact_dicts(entry) and refresh.await_count == 2
