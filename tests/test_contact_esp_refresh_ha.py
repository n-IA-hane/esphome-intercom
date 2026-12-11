"""A managed ESP refreshes its LDAP directory exactly when the contact set it can see changes."""

import pytest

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
    lab = sensor_lab
    owner = await start(lab)
    try:
        shared = lab.sources["shared"]
        await settle(lab)
        baseline = len(refreshes(lab))
        assert baseline >= 1
        def configs():
            return [data for name, data in lab.sent if name == "configure_directory"]
        assert ",ou=accounts," in configs()[-1]["bind_dn"]

        lab.store.replace_partition(shared, [contact(shared, "dad", "Dad", "+961 3 999999")])
        await settle(lab)
        assert len(refreshes(lab)) == baseline + 1

        assert ",ou=espbooks," in configs()[-1]["bind_dn"]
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
