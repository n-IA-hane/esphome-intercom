"""A managed ESP refreshes its LDAP directory exactly when the contact set it can see changes."""

import pytest

from .favorite_lists import arrange
from .test_contact_sharing_ldap_ha import (
    contact,
    manual_contact,
    sensor_lab as sensor_lab,
)
from .test_phone_services_ha import (
    custom_integration_path as custom_integration_path,
    managed as managed,
    phone_lab as phone_lab,
)
from .test_phone_services_lifecycle_ha import start

pytestmark = [pytest.mark.ha, pytest.mark.usefixtures("socket_enabled")]


def refreshes(lab):
    return [name for name, _data in lab.sent if name == "refresh_ldap_directory"]


async def settle(lab):
    await lab.hass.async_block_till_done(wait_background_tasks=True)


async def test_remote_sync_changes_refresh_the_managed_esp_once(sensor_lab):
    from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
    from custom_components.voip_stack.ha.configuration.quick_contacts import choices
    from .test_managed_phones_ha import phone_record

    lab = sensor_lab
    owner = await start(lab)
    try:
        shared = lab.sources["shared"]
        await settle(lab)
        baseline = len(refreshes(lab))
        assert baseline >= 1
        def configs():
            return [data for name, data in lab.sent if name == "configure_directory"]
        assert ",ou=espbooks," in configs()[-1]["bind_dn"]

        # A synchronized contact is in the phonebook, not yet among the favorites of the ESP.
        lab.store.replace_partition(shared, [contact(shared, "dad", "Dad", "+961 3 999999")])
        await settle(lab)
        assert len(refreshes(lab)) == baseline
        account = viewer_id(lab.entry, phone_record(lab).endpoint_id)
        arrange(lab.hass, account, [row["key"] for row in choices(lab.entry, account, include_all=True)
                                    if row["name"] == "Dad"])
        await settle(lab)
        assert len(refreshes(lab)) == baseline + 1
        # An identical result is a no-op sync: nothing is delivered.
        lab.store.replace_partition(shared, [contact(shared, "dad", "Dad", "+961 3 999999")])
        lab.store.apply_delta(shared, [], [])
        await settle(lab)
        assert len(refreshes(lab)) == baseline + 1

        # A rename changes what the ESP shows.
        lab.store.apply_delta(shared, [contact(shared, "dad", "Daddy", "+961 3 999999")], [])
        await settle(lab)
        assert len(refreshes(lab)) == baseline + 2
    finally:
        await owner.async_close()


async def test_esp_reserve_change_refreshes_the_managed_esp(sensor_lab):
    lab = sensor_lab
    owner = await start(lab)
    try:
        lab.store.upsert_manual([manual_contact("pal", "Pal", "+9613000002")])
        await settle(lab)
        baseline = len(refreshes(lab))
        lab.store.update_settings(esp_reserve=4)
        await settle(lab)
        assert len(refreshes(lab)) == baseline + 1
        lab.store.update_settings(esp_reserve=4)
        await settle(lab)
        assert len(refreshes(lab)) == baseline + 1
    finally:
        await owner.async_close()


async def test_custom_esp_refresh_ignores_unselected_contacts_and_reuses_order_members(sensor_lab, monkeypatch):
    from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
    from custom_components.voip_stack.ha.configuration.quick_contacts import choices
    from custom_components.voip_stack.ha.contacts import projection
    from .test_managed_phones_ha import phone_record

    lab = sensor_lab
    service = await start(lab)
    try:
        account = viewer_id(lab.entry, phone_record(lab).endpoint_id)
        shared = lab.sources["shared"]
        first = contact(shared, "a", "Alice", "+9613000011")
        second = contact(shared, "b", "Bob", "+9613000012")
        other = contact(shared, "c", "Charlie", "+9613000013")
        lab.store.replace_partition(shared, [first, second, other])
        await settle(lab)
        keys = {row["name"]: row["key"] for row in choices(lab.entry, account, include_all=True)}
        order = (keys["Alice"], keys["Bob"])
        arrange(lab.hass, account, order)
        await settle(lab)
        before = len(refreshes(lab))
        lab.store.apply_delta(shared, [contact(shared, "c", "Charles", "+9613000013")], [])
        await settle(lab)
        assert len(refreshes(lab)) == before

        with monkeypatch.context() as patch:
            patch.setattr(projection, "shared_set_signature",
                          lambda *a, **k: pytest.fail("A reorder must not rescan the address book"))
            arrange(lab.hass, account, order[::-1])
            await settle(lab)
            assert len(refreshes(lab)) == before + 1
        lab.store.apply_delta(shared, [contact(shared, "a", "Alicia", "+9613000011")], [])
        await settle(lab)
        assert len(refreshes(lab)) == before + 2
        lab.store.set_contact_visibility(shared, second.id, value="hide", visible_to=())
        await settle(lab)
        assert len(refreshes(lab)) == before + 3
    finally:
        await service.async_close()
