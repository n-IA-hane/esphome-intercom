"""Provisioning entry URLs reach declared files through the real HA owner."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from xml.etree import ElementTree

import pytest
from homeassistant.components.http import KEY_HASS
from homeassistant.helpers.storage import Store

from .test_physical_phone_runtime_ha import (
    add,
    custom_integration_path as custom_integration_path,
    hass_config_dir as hass_config_dir,
    hass_storage as hass_storage,
    phone,
    phone_lab as phone_lab,
    register_cached_account,
)

pytestmark = pytest.mark.ha


def snom_profile(path="{mac}.xml"):
    return ({"id": "snom/360", "vendor": "snom", "model": "360",
             "capabilities": {"max_lines": 1, "key_slots": [],
                              "functions": ["sip_account", "provision"], "languages": {}},
             "outputs": [{"path": path, "template": "templates/config.jinja2", "format": "xml"}]},
            {"templates/config.jinja2":
             '<settings><phone-settings>{% for line in lines %}<user_name idx="{{ line.slot }}">'
             '{{ line.username }}</user_name>{% endfor %}'
             '<setting_server>{{ provisioning.url }}</setting_server></phone-settings></settings>'})


@pytest.mark.parametrize("filename", ["{mac}.xml", "settings/phone-{mac}.xml"])
async def test_manual_snom_url_fetches_declared_xml_and_embeds_same_next_boot_url(phone_lab, filename):
    from custom_components.voip_stack.ha.device.physical_phone_http import PhysicalPhoneView
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
    from custom_components.voip_stack.ha.services.physical_phone_services import (
        register_physical_phone_services, unregister_physical_phone_services,
    )

    lab = phone_lab
    data = phone(profile_id="snom/360", catalog_commit="b" * 40)
    add(lab, data)
    register_cached_account(lab)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://ha.example.test"}})
    manager = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    lab.runtime.physical_phones = manager
    manager.store = Store(lab.hass, 1, f"voip_stack.physical_phones.{lab.entry.entry_id}", atomic_writes=True)
    manager.catalog.async_profile = AsyncMock(return_value=snom_profile(filename))
    register_physical_phone_services(lab.hass)
    try:
        await manager.async_prepare(data)
        assert manager.public_state(data["phone_id"])["state"] == "ready"
        response = await lab.hass.services.async_call("voip_stack", "get_phone_provisioning_state",
            {"phone_id": data["phone_id"], "include_url": True}, blocking=True, return_response=True)
        url = response["provisioning_url"]
        prefix = "/api/voip/"
        assert urlsplit(url).path == prefix + filename.replace("{mac}", data["mac"])
        relative = urlsplit(url).path.removeprefix(prefix)
        request = SimpleNamespace(app={KEY_HASS: lab.hass})
        assert (await PhysicalPhoneView().get(request, data["phone_id"], "wrong-token", relative)).status == 404
        assert manager.public_state(data["phone_id"])["state"] == "ready"
        result = await PhysicalPhoneView().get(request, data["phone_id"], data["provisioning_token"], relative)
        assert result.status == 200 and result.content_type == "application/xml"
        xml = ElementTree.fromstring(result.body)
        assert xml.findtext("phone-settings/user_name") == "first"
        assert xml.findtext("phone-settings/setting_server") == url
        assert manager.public_state(data["phone_id"])["state"] == "downloaded"
        assert not (await PhysicalPhoneView().get(request, data["phone_id"], data["provisioning_token"], "")).status == 200
        assert all(call.kwargs == {"commit": "b" * 40} for call in manager.catalog.async_profile.call_args_list)
    finally:
        unregister_physical_phone_services(lab.hass)
        await manager.async_close()
        lab.runtime.physical_phones = None


async def test_fanvil_keeps_directory_url_without_fetching_catalog(phone_lab):
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner, phone_provisioning_url
    from custom_components.voip_stack.ha.services.physical_phone_services import async_provisioning_state

    lab = phone_lab
    data = phone()
    add(lab, data)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://ha.example.test"}})
    manager = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    lab.runtime.physical_phones = manager
    manager.catalog.async_profile = AsyncMock(side_effect=AssertionError("Fanvil URL must stay a directory"))
    try:
        call = SimpleNamespace(hass=lab.hass, data={"phone_id": data["phone_id"], "include_url": True}, context=None)
        response = await async_provisioning_state(call)
        assert response["provisioning_url"] == phone_provisioning_url(lab.hass, lab.entry, data)
        assert urlsplit(response["provisioning_url"]).path.endswith("/api/voip/")
        manager.catalog.async_profile.assert_not_awaited()
    finally:
        await manager.async_close()
        lab.runtime.physical_phones = None


async def test_snom_url_does_not_choose_an_arbitrary_xml_output(phone_lab):
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner

    lab = phone_lab
    data = phone(profile_id="snom/360")
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://ha.example.test"}})
    manager = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    lab.runtime.physical_phones = manager
    profile, templates = snom_profile()
    profile["outputs"].append({**deepcopy(profile["outputs"][0]), "path": "other.xml"})
    manager.catalog.async_profile = AsyncMock(return_value=(profile, templates))
    try:
        with pytest.raises(ValueError, match="phone_profile_not_ready"):
            await manager.async_provisioning_url(data)
    finally:
        await manager.async_close()
        lab.runtime.physical_phones = None


@pytest.mark.parametrize("legacy", [True, False])
async def test_grandstream_pnp_file_and_dhcp_directory_serve_same_xml(phone_lab, legacy):
    from custom_components.voip_stack.ha.device.physical_phone_http import PhysicalPhoneView
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner

    lab = phone_lab
    data = phone(profile_id="grandstream/grp2614", catalog_commit="b" * 40)
    add(lab, data)
    register_cached_account(lab)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://ha.example.test"}})
    profile = {"id": data["profile_id"], "vendor": "grandstream", "capabilities": {
        "max_lines": 1, "functions": ["sip_account"], "languages": {}, "key_slots": []},
        "outputs": [{"path": "{mac}.xml", "format": "xml", "template": "templates/grp.jinja2"}]}
    if not legacy:
        profile["outputs"].append({**profile["outputs"][0], "path": "cfg{mac}.xml"})
        profile["capabilities"]["delivery"] = {"pnp": "cfg{mac}.xml"}
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    manager.store = Store(lab.hass, 1, f"voip_stack.physical_phones.{lab.entry.entry_id}", atomic_writes=True)
    manager.catalog.async_profile = AsyncMock(return_value=(profile, {"templates/grp.jinja2":
        '<gs_provision><config><P35>{{ lines[0].username }}</P35></config></gs_provision>'}))
    try:
        url = await manager.async_provisioning_url(data, method="pnp")
        setup = await manager.async_setup_urls(data)
        assert setup["local_provisioning_url"] == setup["provisioning_url"]
        directory = setup["provisioning_url"]
        assert directory.endswith("/")
        direct = data["mac"] + ".xml"
        boot = "cfg" + direct
        assert url == directory + (direct if legacy else boot)
        request = SimpleNamespace(app={KEY_HASS: lab.hass})
        for filename in (direct, boot):
            result = await PhysicalPhoneView().get(request, data["phone_id"], data["provisioning_token"], filename)
            assert result.status == 200 and result.content_type == "application/xml"
            assert ElementTree.fromstring(result.body).findtext("./config/P35") == "first"
        for other in ("cfg.xml", "cfggrp2614.xml", "cfg001122334499.xml", ""):
            assert (await PhysicalPhoneView().get(request, data["phone_id"], data["provisioning_token"], other)).status == 404
    finally:
        await manager.async_close()
        lab.runtime.physical_phones = None


async def test_method_declares_output_when_other_xml_and_cfg_outputs_are_available(phone_lab):
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
    from custom_components.voip_stack.ha.services.physical_phone_services import async_provisioning_state

    lab = phone_lab
    data = phone(profile_id="example/multiple", catalog_commit="a" * 40)
    add(lab, data)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://ha.example.test"}})
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    profile, templates = snom_profile()
    profile.update(id=data["profile_id"], vendor="example")
    profile["outputs"].extend([{"path": "config/{mac}.cfg", "format": "xml", "template": "templates/config.jinja2"},
                               {"path": "other.xml", "format": "xml", "template": "templates/other.jinja2"}])
    profile["capabilities"]["delivery"] = {"manual": "config/{mac}.cfg"}
    manager.catalog.async_profile = AsyncMock(return_value=(profile, templates))
    try:
        args = SimpleNamespace(hass=lab.hass, data={"phone_id": data["phone_id"], "include_url": True}, context=None)
        state = await async_provisioning_state(args)
        assert state["dhcp_provisioning_url"].endswith("/")
        assert state["provisioning_url"] == state["dhcp_provisioning_url"] + "config/" + data["mac"] + ".cfg"
        manager.catalog.async_profile.assert_awaited_once_with(data["profile_id"], commit="a" * 40)
    finally:
        await manager.async_close()
        lab.runtime.physical_phones = None


@pytest.mark.parametrize("flags", [
    {"picture_header:"},
    {"picture_header:X Picture"},
    {"picture_header:X-Picture\r\nVia"},
    {"picture_header:X-Picture", "picture_header:X-Other"},
    {"unknown"},
])
async def test_a_profile_cannot_register_an_unusable_picture_header(phone_lab, flags):
    from custom_components.voip_stack.ha.runtime.phone_profiles import async_register_phone_profiles
    from .test_phone_profile_cache import supplemental_bundle

    with pytest.raises(ValueError, match="invalid_phone_presentation"):
        async_register_phone_profiles(phone_lab.hass, "desk_profiles", supplemental_bundle,
                                      presentation={"demo/desk": frozenset(flags)})
    # A refused registration leaves its name free for a corrected one.
    async_register_phone_profiles(phone_lab.hass, "desk_profiles", supplemental_bundle)()


async def test_local_provider_serves_only_its_pinned_phone_and_withdraws_on_unload(phone_lab, monkeypatch):
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipRegistration
    from custom_components.voip_stack.ha.device.physical_phone_http import PhysicalPhoneView
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
    from custom_components.voip_stack.ha.runtime.entry import registration_data
    from custom_components.voip_stack.ha.runtime.phone_profiles import async_register_phone_profiles
    from .test_phone_profile_cache import supplemental_bundle

    lab = phone_lab
    remove = async_register_phone_profiles(lab.hass, "desk_profiles", supplemental_bundle,
                                          presentation={"demo/desk": frozenset({"explicit_idle", "picture_header:X-Picture", "connected_pai"})})
    assert registration_data(lab.hass).phone_profiles is None
    with pytest.raises(ValueError):
        async_register_phone_profiles(lab.hass, "desk_profiles", supplemental_bundle)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://ha.example.test"}})
    manager = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    manager.store = Store(lab.hass, 1, f"voip_stack.physical_phones.{lab.entry.entry_id}", atomic_writes=True)
    lab.runtime.physical_phones = manager
    manager.catalog._fetch = AsyncMock(side_effect=OSError("offline"))
    try:
        index = await manager.catalog.async_manifest()
        row, = index["profiles"]
        data = phone(profile_id=row["id"], catalog_origin=row["catalog_origin"],
                     catalog_revision=row["catalog_revision"], host="192.0.2.90")
        assert data["catalog_commit"] == ""
        add(lab, data)
        register_cached_account(lab)
        await manager.async_prepare(data)
        request = SimpleNamespace(app={KEY_HASS: lab.hass})
        identity, token, filename = data["phone_id"], data["provisioning_token"], data["mac"] + ".cfg"
        assert await manager.async_file(identity, token, data["mac"] + ".xml") is None
        response = await PhysicalPhoneView().get(request, identity, token, filename)
        assert response.status == 200 and response.content_type == "application/xml"
        assert ElementTree.fromstring(response.body).text == "Desk"
        contacts = [SipRegistration("first", "sip:first@192.0.2.90", "192.0.2.90", 5060, "UDP", float("inf"))]
        monkeypatch.setattr(lab.registrar, "registered_contacts", lambda username: contacts)
        address = ("192.0.2.90", 5060)
        assert manager.dialog_presentation("first", address, "UDP") == {"explicit_idle", "picture_header:X-Picture", "connected_pai"}
        from unittest.mock import patch
        from custom_components.voip_stack.ha.device import physical_phone_provisioning as provisioning
        from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind

        second = phone(profile_id=row["id"], catalog_origin=row["catalog_origin"],
                       catalog_revision=row["catalog_revision"], host="192.0.2.91", mac="00:11:22:33:44:66",
                       lines=[{"slot": "1", "endpoint_id": "sip:second"}])
        add(lab, second)
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="sip:second", name="Second",
            kind=EndpointKind.SIP_ACCOUNT, username="second"))
        from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
        lab.registrar.update_accounts([*lab.registrar.accounts.values(), SipAccount("second", "Second", "fixture")])
        await manager.async_prepare(second)
        lab.registrar.registrations["one"] = contacts[0]
        lab.registrar.registrations["two"] = SipRegistration(
            "second", "sip:second@192.0.2.91", "192.0.2.91", 5061, "UDP", float("inf"))
        with patch.object(provisioning, "physical_phone_records", wraps=provisioning.physical_phone_records) as inventory, \
                patch.object(lab.registrar, "expire", wraps=lab.registrar.expire) as expire:
            resolve = manager.dialog_presentation_batch()
            assert "explicit_idle" in resolve("first", address, "UDP")
            assert "explicit_idle" in resolve("second", ("192.0.2.91", 5061), "UDP")
            assert not resolve("second", ("192.0.2.91", 5062), "UDP")
            assert not resolve("first", address, "TCP")
            assert inventory.call_count == expire.call_count == 1
        lab.registrar.registrations["two"].expires_at = 0
        lab.registrar.registrations.pop("one")
        resolve = manager.dialog_presentation_batch()
        assert not resolve("first", address, "UDP")
        assert not resolve("second", ("192.0.2.91", 5061), "UDP")
        from custom_components.voip_stack.core.sip_contacts import ContactLease
        from custom_components.voip_stack.ha.configuration.phone_enrollment import phone_enrollment_identity

        registered = contacts[0]
        lab.registrar.enabled = True
        lease = ContactLease("first", registered.contact_uri, registered.capability_generation)
        state = manager.states[identity]
        assert not manager.contact_presentation(lease)
        state.update(device_download_host=address[0], device_download_identity=phone_enrollment_identity(data))
        assert manager.contact_presentation(lease) == {"explicit_idle", "picture_header:X-Picture", "connected_pai"}
        assert not manager.contact_presentation(ContactLease("first", lease.uri, "stale"))
        assert not manager.contact_presentation(ContactLease("first", "sip:first@192.0.2.91", lease.generation))
        state.update(device_download_host="192.0.2.91")
        assert not manager.contact_presentation(lease)
        state.update(device_download_host=address[0])
        assert not manager.dialog_presentation("first", ("192.0.2.91", 5060), "UDP")
        assert not manager.dialog_presentation("first", ("192.0.2.90", 5061), "UDP")
        assert not manager.dialog_presentation("first", address, "TCP")
        assert not manager.dialog_presentation("other", address, "UDP")
        contacts.append(contacts[0])
        assert not manager.contact_presentation(lease)
        assert not manager.dialog_presentation("first", address, "UDP")
        remove()
        assert identity not in manager.files
        contacts.pop()
        assert not manager.contact_presentation(lease)
        assert await manager.async_file(identity, token, filename) is None
        assert not manager.dialog_presentation("first", address, "UDP")
        assert lab.registrar.accounts["first"].enabled
        await lab.hass.async_block_till_done()
        assert identity not in manager.files
        assert manager.catalog._fetch.await_count == 1
    finally:
        remove()
        await manager.async_close()
        lab.runtime.physical_phones = None


async def test_short_path_is_shared_and_checks_full_encoded_filename_at_byte_limit(phone_lab):
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import _delivery_url

    lab = phone_lab
    base = "https://phones.example.org"
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": base}})
    data = phone()
    root = base + "/api/voip/"
    assert data["provisioning_token"] not in root
    path = "cfg-{mac}.xml"
    profile, _ = snom_profile(path)
    caps = profile["capabilities"]
    limit_bytes = len(root.encode()) + 20
    caps["max_provisioning_url_bytes"] = limit_bytes
    caps["delivery"] = {"manual": path, "pnp": path}
    for method in ("manual", "pnp"):
        url = _delivery_url(lab.hass, lab.entry, data, profile, method)
        assert url == root + "cfg-" + data["mac"] + ".xml"
        assert len(url.encode()) == limit_bytes
    assert _delivery_url(lab.hass, lab.entry, data, profile, "dhcp") == root
    for limit in (limit_bytes - 1, len(root.encode()) - 1):
        caps["max_provisioning_url_bytes"] = limit
        with pytest.raises(ValueError, match="phone_provisioning_url_too_long"):
            _delivery_url(lab.hass, lab.entry, data, profile, "manual")
    caps["max_provisioning_url_bytes"] = True
    with pytest.raises(ValueError, match="phone_profile_not_ready"):
        _delivery_url(lab.hass, lab.entry, data, profile, "dhcp")


async def test_internet_profile_measures_the_encoded_mac_url_and_keeps_the_full_token(phone_lab):
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import _delivery_url

    lab = phone_lab
    lab.hass.config.external_url = "https://phones.example.org"
    data = phone(provisioning_address="internet")
    profile, _ = snom_profile("config/{mac}.xml")
    profile["capabilities"]["max_provisioning_url_bytes"] = 127
    url = _delivery_url(lab.hass, lab.entry, data, profile, "manual")
    assert url == f"https://phones.example.org/api/voip/{data['provisioning_token']}/config/{data['mac']}.xml"
    padding = "a" * (127 - len(url.encode()))
    lab.hass.config.external_url = "https://" + padding + "phones.example.org"
    assert len(_delivery_url(lab.hass, lab.entry, data, profile, "manual").encode()) == 127
    lab.hass.config.external_url = "https://x" + padding + "phones.example.org"
    with pytest.raises(ValueError, match="phone_provisioning_url_too_long"):
        _delivery_url(lab.hass, lab.entry, data, profile, "manual")
