"""A key update preserves only the exact previously verified SIP line."""

import pytest

from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from . import test_physical_phone_sync_ha as sync
from .test_phone_profile_cache import supplemental_bundle
from .test_physical_phone_sync_ha import (
    HOST, LINE, MAC, NEXT, custom_integration_path as custom_integration_path,
    desk as desk, edit, fetch, hass_config_dir as hass_config_dir, hass_storage as hass_storage,
    phone_lab as phone_lab, register,
)

pytestmark = pytest.mark.ha


@pytest.fixture(autouse=True)
def key_profile(monkeypatch):
    """Provide one programmable key in the local test profile."""
    def bundle():
        return supplemental_bundle(capabilities={
            "functions": ["provision", "sip_account", "speed_dial"], "clear_keys": True,
            "key_slots": [{"slot": "1", "functions": ["speed_dial"], "max_value_bytes": 31, "max_label_bytes": 31}],
            "max_provisioning_url_bytes": 127, "accept_uppercase_mac": True,
            "resync": {"method": "sip_check_sync", "user_agent": "Demo",
                       "models": ["D1"], "standby_registration": True}},
            template=('<phone name="{{ physical.name }}">'
                      '{% set account = lines[0] if lines else provisioning.standby %}'
                      '<account>{{ account.username }}</account><secret>{{ account.password }}</secret>'
                      '<url>{{ provisioning.url }}</url>'
                      '{% for key in keys %}<key>{{ key.dial_target }}</key>{% endfor %}</phone>'))

    monkeypatch.setattr(sync, "bundle", bundle)


KEY = {"slot": "1", "function": "speed_dial", "line": "1", "target": "123", "label": "Office"}


@pytest.mark.parametrize("configured", [True, False])
async def test_key_only_direct_fetch_keeps_the_same_authenticated_line(desk, configured):
    lab = desk
    await edit(lab, lines=LINE, host=HOST if configured else "")
    user = await fetch(lab)
    assert lab.state["apply_status"] == "waiting_registration"
    await register(lab, user)
    original, = lab.registrar.registered_contacts("first")
    await register(lab, user, seq=2)
    contact, = lab.registrar.registered_contacts("first")
    assert contact.capability_generation == original.capability_generation
    previous = lab.state["desired_revision"]
    for keys in ([KEY], [{**KEY, "target": "456"}], []):
        await edit(lab, keys=keys)
        assert lab.state["desired_revision"] != previous
        assert lab.state["apply_status"] == "requested"
        assert not lab.manager.paging_lease(lab.identity, "sip:first")
        # A handset can repeat the download before it renews the SIP line.
        for _ in range(2):
            assert await fetch(lab) == user
            assert lab.state["apply_status"] == "registered"
        previous = lab.state["desired_revision"]
        assert lab.state["sync_binding"]["registered_revision"] == previous
        assert lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
        assert lab.manager.paging_lease(lab.identity, "sip:first").generation == contact.capability_generation
        assert lab.registrar.registered_contacts("first")[0] is contact
    assert len(lab.notify) == 3


@pytest.mark.parametrize("change", ["password", "reconnect", "sibling", "ip", "proxy", "transport", "name"])
async def test_key_update_cannot_adopt_another_registration_or_a_proxy_receipt(desk, change):
    lab = desk
    lab.hass.config.external_url = "https://phones.example.org"
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    original, = lab.registrar.registered_contacts("first")
    await edit(lab, keys=[KEY])
    assert lab.state["apply_status"] == "requested"
    if change == "proxy":
        await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
                                     peer_host="", proxy_candidate=HOST, internet_file=True, secure=True)
        await lab.hass.async_block_till_done()
    else:
        host = HOST
        if change == "password":
            user = ("first", "new-test-password")
            lab.registrar.update_accounts([SipAccount(user[0], "First", user[1])])
        elif change in ("reconnect", "ip"):
            lab.registrar.remove_contact(original.flow_key)
            if change == "ip":
                lab.leases[0].ip = host = NEXT
        elif change == "transport":
            await edit(lab, lines=[{**LINE[0], "transport": "tcp"}])
        elif change == "name":
            await edit(lab, name="Another desk")
        await register(lab, user, host=host, port=5063 if change == "sibling" else 5062, seq=2)
        if change in ("password", "reconnect"):
            replacement, = lab.registrar.registered_contacts("first")
            assert replacement.flow_key == original.flow_key
            assert replacement.capability_generation != original.capability_generation
        await fetch(lab, host)
    assert lab.state["downloaded_revision"] == lab.state["desired_revision"]
    assert lab.state["apply_status"] == "waiting_registration"
    assert not lab.manager.paging_lease(lab.identity, "sip:first")
