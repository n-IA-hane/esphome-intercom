"""One physical phone changes lines while other clients keep their own bindings."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree

import pytest
from homeassistant.components import dhcp, network
from homeassistant.components.http import KEY_HASS

from custom_components.voip_stack.core import sip, sip_auth
from custom_components.voip_stack.ha.device.physical_phone_http import PhysicalPhoneView
from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.ha.runtime.phone_profiles import async_register_phone_profiles
from .test_phone_profile_cache import supplemental_bundle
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
MAC = "00abcdef0011"
HOST = "192.168.10.34"
NEXT = "192.168.10.35"
UA = f"Demo D1 {MAC.upper()}"
LINE = [{"endpoint_id": "sip:first", "slot": "1"}]


def bundle():
    return supplemental_bundle(capabilities={
        "functions": ["provision", "sip_account"], "disable_lines": True,
        "max_provisioning_url_bytes": 127, "accept_uppercase_mac": True,
        "resync": {"method": "sip_check_sync", "user_agent": "Demo",
                   "models": ["D1"], "standby_registration": True}},
        template=('<phone name="{{ physical.name }}">'
                  '{% set account = lines[0] if lines else provisioning.standby %}'
                  '<account>{{ account.username }}</account><secret>{{ account.password }}</secret>'
                  '<url>{{ provisioning.url }}</url></phone>'))


@pytest.fixture
async def desk(phone_lab, monkeypatch):
    lab = phone_lab
    lab.registrar.enabled = True
    register_cached_account(lab)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://phones.example.org"}})
    lab.hass.config.components.add("dhcp")
    lab.leases = [SimpleNamespace(ip=HOST, macaddress=MAC, hostname=MAC)]
    monkeypatch.setattr(dhcp, "async_discovered_service_info", lambda hass: lab.leases)
    monkeypatch.setattr(network, "async_get_adapters", AsyncMock(return_value=[{"enabled": True,
        "ipv4": [{"address": "192.168.10.1", "network_prefix": 24}]}]))
    lab.notify = []

    async def send(uri, addr, transport, *, active, on_sent):
        assert active()
        on_sent()
        lab.notify.append((uri, addr, transport))
        return SimpleNamespace(status_code=200)

    integration_services(lab.hass).attach("udp_listener", SimpleNamespace(async_check_sync=send))
    # Keep the same pinned bundle, including the ZIP metadata, across a reload.
    lab.profile_bundle = bundle()
    remove = async_register_phone_profiles(lab.hass, "test_phones", lambda: lab.profile_bundle,
        presentation={"demo/desk": frozenset({"explicit_idle"})})
    lab.remove_profile = remove
    manager = lab.manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    manager.catalog._fetch = AsyncMock(side_effect=OSError("offline"))
    try:
        index = await manager.catalog.async_manifest()
        row, = index["profiles"]
        data = phone(mac=MAC, lines=[], profile_id=row["id"], catalog_origin=row["catalog_origin"],
                     catalog_revision=row["catalog_revision"])
        lab.data, lab.record = data, add(lab, data)
        lab.identity = data["phone_id"]
        await manager.async_start()
        await lab.hass.async_block_till_done()
        lab.state = manager.states[lab.identity]
        assert lab.state.get("state") == "unassigned", lab.state.get("error")
        yield lab
    finally:
        await manager.async_close()
        lab.runtime.physical_phones = None
        remove()


async def edit(lab, **changes):
    lab.data = {**lab.data, **changes}
    lab.hass.config_entries.async_update_subentry(lab.entry, lab.record, data=lab.data)
    await lab.manager.async_reconcile()
    await lab.hass.async_block_till_done()


async def fetch(lab, address=HOST, *, headers=None, filename=None, status=200, token=None):
    request = SimpleNamespace(app={KEY_HASS: lab.hass}, headers=headers or {},
        transport=SimpleNamespace(get_extra_info=lambda key: (address, 8000)))
    response = await PhysicalPhoneView().get(request, lab.identity,
        token or lab.data["provisioning_token"], filename or MAC.upper() + ".cfg")
    await lab.hass.async_block_till_done()
    assert response.status == status
    if status == 200:
        body = ElementTree.fromstring(response.body)
        assert body.findtext("url") == await lab.manager.async_provisioning_url(lab.data)
        return body.findtext("account"), body.findtext("secret")


async def register(lab, credentials, *, host=HOST, ua=UA, port=5062, seq=1, expected=200, call_id=''):
    username, password = credentials
    uri = "sip:192.168.10.1"
    addr = (host, port)
    headers = (("Via", f"SIP/2.0/UDP {host}:{port};branch=z9hG4bK{seq};rport"),
        ("From", f"<sip:{username}@192.168.10.1>;tag=demo"),
        ("To", f"<sip:{username}@192.168.10.1>"), ("User-Agent", ua),
        ("Call-ID", call_id or f"{username}-{host}-{port}"), ("CSeq", f"{seq} REGISTER"),
        ("Contact", f"<sip:{username}@{host}:{port}>"), ("Expires", "300"))
    request = sip.SipMessage(method="REGISTER", uri=uri, headers=headers)
    first = await lab.registrar.handle_register(request, addr, "UDP")
    assert first.status == 401
    auth = sip_auth.build_digest_authorization(challenge_header=dict(first.headers)["WWW-Authenticate"],
        username=username, password=password, method="REGISTER", uri=uri)
    request = sip.SipMessage(method="REGISTER", uri=uri, headers=(*headers, ("Authorization", auth)))
    result = await lab.registrar.handle_register(request, addr, "UDP")
    await lab.hass.async_block_till_done()
    assert result.status == expected


async def test_standby_account_standby_retires_only_the_previous_flow(desk):
    lab = desk
    idle = await fetch(lab)
    assert idle[0] not in lab.registrar.accounts
    assert lab.state["apply_status"] == "waiting_registration"
    await register(lab, idle)
    assert lab.state["apply_status"] == "registered"
    assert not lab.registrar.registered_contacts(idle[0])
    assert not lab.notify
    await edit(lab, lines=LINE)
    assert len(lab.notify) == 1 and lab.notify[0][1] == (HOST, 5062)
    assert lab.notify[0][0].startswith(f"sip:{idle[0]}@")
    user = await fetch(lab)
    assert user[0] == "first"
    await register(lab, user, host=NEXT, ua="Other")
    assert lab.state["apply_status"] == "waiting_registration"
    assert not lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
    assert lab.manager.paging_lease(lab.identity, "sip:first") is None
    await register(lab, user)
    assert not lab.registrar.desk_contacts(idle[0])
    assert lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
    assert lab.manager.dialog_presentation("first", (HOST, 5062), "UDP") == {"explicit_idle"}
    actual, = [item for item in lab.registrar.registered_contacts("first") if item.source_host == HOST]
    lease = lab.manager.paging_lease(lab.identity, "sip:first")
    assert lease.uri == actual.contact_uri and lease.generation == actual.capability_generation
    await register(lab, idle, seq=4, expected=401)
    await edit(lab, lines=[])
    assert len(lab.notify) == 2 and lab.notify[1][0].startswith("sip:first@")
    assert lab.manager.paging_lease(lab.identity, "sip:first") is None
    assert await fetch(lab) == idle
    assert len(lab.registrar.registered_contacts("first")) == 2
    await register(lab, idle, seq=6)
    assert [c.source_host for c in lab.registrar.registered_contacts("first")] == [NEXT]
    assert "sync_binding" not in lab.manager.public_state(lab.identity)
    await edit(lab, enabled=False)
    assert not lab.registrar.desk_contacts(idle[0])


async def test_dhcp_requires_direct_download_and_rechecks_after_address_change(desk):
    lab = desk
    for name in ("Forwarded", "X-Forwarded-For", "X-Real-IP"):
        await fetch(lab, headers={name: HOST}, status=404)
    await fetch(lab, NEXT, status=404)
    await fetch(lab, token="wrong", status=404)
    await fetch(lab, filename=MAC.upper() + ".CFG", status=404)
    lab.leases.append(SimpleNamespace(macaddress="000000000001", ip=HOST))
    await fetch(lab, status=404)
    assert "sync_binding" not in lab.state and "downloaded_revision" not in lab.state
    lab.leases.pop()
    idle = await fetch(lab)
    lab.leases[0].ip = NEXT
    await register(lab, idle)
    assert not lab.manager.sync.sender_target(lab.data, {"models": ["D1"], "user_agent": "Demo"})
    assert not lab.registrar.desk_contacts(idle[0])
    await fetch(lab, status=404)
    assert await fetch(lab, NEXT) == idle
    await register(lab, idle, host=NEXT, ua="Demo D1 000000000002")
    assert lab.state["apply_status"] == "waiting_registration"
    await register(lab, idle, host=NEXT, ua=f"Demo Other {MAC}", seq=3)
    assert lab.state["apply_status"] == "waiting_registration"
    await register(lab, idle, host=NEXT, seq=5)
    assert lab.state["apply_status"] == "registered"
    await edit(lab, lines=LINE)
    assert lab.notify[0][1] == (NEXT, 5062)


async def test_configured_host_wins_but_still_requires_direct_lan_and_register_after_get(desk):
    lab = desk
    await edit(lab, lines=LINE, host=NEXT)
    credentials = ("first", "fixture-only-password")
    await register(lab, credentials, host=NEXT)
    await fetch(lab, HOST, status=404)
    await fetch(lab, NEXT)
    assert lab.state["apply_status"] == "waiting_registration"
    await register(lab, credentials, host=NEXT, seq=3)
    assert lab.state["apply_status"] == "registered"
    await edit(lab, name="New name")
    assert len(lab.notify) == 1
    await register(lab, credentials, host=NEXT, seq=5)
    assert lab.state["apply_status"] == "requested"
    assert lab.state["desired_revision"] != lab.state["downloaded_revision"]
    await fetch(lab, NEXT)
    await register(lab, credentials, host=NEXT, seq=7)
    assert lab.state["apply_status"] == "registered"
    assert len(lab.notify) == 1


async def test_two_phones_can_exchange_dhcp_leases_without_reusing_old_binding(desk):
    lab = desk
    other_mac = "00abcdef0022"
    other = phone(mac=other_mac, lines=[], profile_id="demo/desk", catalog_origin=lab.data["catalog_origin"],
                  catalog_revision=lab.data["catalog_revision"])
    add(lab, other)
    lab.leases.append(SimpleNamespace(macaddress=other_mac, ip=NEXT))
    await lab.manager.async_reconcile()
    await lab.hass.async_block_till_done()
    idle = await fetch(lab)
    await register(lab, idle)
    assert await lab.manager.async_file(other["phone_id"], other["provisioning_token"],
        other_mac + ".cfg", peer_host=NEXT)
    lab.leases[0].ip, lab.leases[1].ip = NEXT, HOST
    await fetch(lab, HOST, status=404)
    await fetch(lab, NEXT)
    await register(lab, idle, host=NEXT, seq=3)
    assert lab.state["apply_status"] == "registered"
    assert await lab.manager.async_file(other["phone_id"], other["provisioning_token"],
        other_mac + ".cfg", peer_host=HOST)


async def test_retire_only_the_current_confirmed_flow_after_phone_reconnects(desk):
    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    await register(lab, user, host=NEXT, ua="Other")
    old, = [c for c in lab.registrar.registered_contacts("first") if c.source_host == HOST]
    lab.registrar.remove_contact(old.flow_key)
    await register(lab, user, port=5063)
    await edit(lab, lines=[])
    assert lab.notify[-1][1] == (HOST, 5063)
    idle = await fetch(lab)
    await register(lab, idle, port=5063)
    assert [c.source_host for c in lab.registrar.registered_contacts("first")] == [NEXT]


async def test_no_candidate_survives_dhcp_change_during_download(desk, monkeypatch):
    lab = desk

    async def adapters(hass):
        lab.leases[0].ip = NEXT
        return [{"enabled": True, "ipv4": [{"address": "192.168.10.1", "network_prefix": 24}]}]

    monkeypatch.setattr(network, "async_get_adapters", adapters)
    await fetch(lab, status=404)
    assert "sync_binding" not in lab.state and "downloaded_revision" not in lab.state


async def test_no_repeated_apply_when_waiting_for_new_dhcp_confirmation(desk, monkeypatch):
    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    await fetch(lab)
    lab.leases.clear()
    await lab.manager._async_apply_if_needed(lab.data)
    lab.leases.append(SimpleNamespace(ip=HOST, macaddress=MAC))
    scheduled = []
    monkeypatch.setattr(lab.manager, "schedule", scheduled.append)
    await lab.manager._async_apply_if_needed(lab.data)
    assert not scheduled and not lab.notify


async def test_failed_reservation_defers_check_sync_until_writable_reload(desk, monkeypatch):
    from copy import deepcopy
    from homeassistant.util.file import WriteError

    lab = desk
    await edit(lab, lines=LINE)
    await register(lab, await fetch(lab))
    assert lab.state["apply_status"] == "registered"
    store = lab.manager.store
    await store.async_save(deepcopy(lab.manager.states))

    def failed_write(*_args):
        raise WriteError("simulated write error")

    with monkeypatch.context() as scoped:
        scoped.setattr(store._io, "_write", failed_write)
        await edit(lab, name="Updated desk")
        assert not lab.notify
        public = lab.manager.public_state(lab.identity)
        assert public["apply_status"] == "pending"
        assert public["apply_error"] == "phone_apply_not_persisted"
        assert "apply_attempted_revision" not in public
        await lab.manager.async_close()
    # Keep the authenticated registrar alive as the provisioning owner reloads.
    replacement = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    lab.runtime.physical_phones = replacement
    try:
        await replacement.async_start()
        await lab.hass.async_block_till_done()
        assert replacement.states[lab.identity]["desired_revision"] == lab.state["desired_revision"]
        assert len(lab.notify) == 1
        await replacement._async_apply_if_needed(lab.data)
        assert len(lab.notify) == 1
    finally:
        await replacement.async_close()


@pytest.mark.parametrize("change", ["revision", "registration"])
async def test_check_sync_rechecks_ownership_after_durable_reservation(desk, monkeypatch, change):
    lab = desk
    await edit(lab, lines=LINE)
    await register(lab, await fetch(lab))
    save = lab.manager.store.async_save
    reservations = []

    async def concurrent_update(snapshot):
        await save(snapshot)
        if snapshot[lab.identity].get("apply_status") != "requesting":
            return
        reservations.append(snapshot[lab.identity]["apply_attempted_revision"])
        if len(reservations) == 1:
            if change == "revision":
                lab.data = {**lab.data, "name": "Latest revision"}
                lab.hass.config_entries.async_update_subentry(lab.entry, lab.record, data=lab.data)
            else:
                contact, = lab.registrar.registered_contacts("first")
                lab.registrar.remove_contact(contact.flow_key)

    monkeypatch.setattr(lab.manager.store, "async_save", concurrent_update)
    await edit(lab, name="Superseded revision")
    if change == "revision":
        assert len(reservations) == 2 and reservations[0] != reservations[1]
        assert lab.state["apply_attempted_revision"] == reservations[1]
        assert len(lab.notify) == 1
    else:
        assert len(reservations) == 1
        assert "apply_attempted_revision" not in lab.state
        assert lab.state["apply_status"] == "pending" and not lab.notify


async def test_rotation_revokes_standby_before_the_next_render(desk):
    from custom_components.voip_stack.ha.services.physical_phone_services import async_rotate_provisioning_token
    from custom_components.voip_stack.ha.configuration.physical_phone import physical_phone_records

    lab = desk
    previous = await fetch(lab)
    await register(lab, previous)
    assert lab.registrar.desk_contacts(previous[0])
    call = SimpleNamespace(hass=lab.hass, data={"phone_id": lab.identity}, context=None)
    await async_rotate_provisioning_token(call)
    assert not lab.registrar.desk_contacts(previous[0])
    assert not lab.manager.sync.effective(lab.data)
    await lab.hass.async_block_till_done()
    await fetch(lab, status=404)
    lab.data = physical_phone_records(lab.entry)[lab.identity]
    current = await fetch(lab)
    assert current != previous
    await register(lab, previous, seq=4, expected=401)
    await register(lab, current, seq=5)
    assert lab.state["apply_status"] == "registered"


async def test_invalid_managed_profile_cannot_fall_back_to_unrestricted_delivery(desk):
    lab = desk
    profile = lab.manager.files[lab.identity].profile
    profile["capabilities"]["resync"]["models"] = []
    with pytest.raises(ValueError, match="phone_profile_not_ready"):
        await lab.manager.async_context(lab.data, profile)


async def test_user_can_request_a_new_lease_without_retiring_their_other_phone(desk):
    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    await register(lab, user, host="192.168.10.50", ua="Other")
    lab.leases[0].ip = NEXT
    await fetch(lab, HOST, status=404)
    await fetch(lab, NEXT)
    assert not lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
    assert not lab.manager.dialog_presentation("first", (HOST, 5062), "UDP")
    await register(lab, user, host=NEXT)
    assert {c.source_host for c in lab.registrar.registered_contacts("first")} == {"192.168.10.50", NEXT}
    assert lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
    assert lab.manager.dialog_presentation("first", (NEXT, 5062), "UDP") == {"explicit_idle"}


async def test_mac_download_current_lan_phone_only(desk):
    from custom_components.voip_stack.ha.device.physical_phone_http import PhoneFileView
    lab = desk
    view = PhoneFileView()
    def request(host, **headers):
        return SimpleNamespace(app={KEY_HASS: lab.hass}, headers=headers,
            transport=SimpleNamespace(get_extra_info=lambda key: (host, 8000)))
    urls = await lab.manager.async_setup_urls(lab.data)
    assert urls["provisioning_url"] == "https://phones.example.org/api/voip/" + MAC + ".cfg"
    for host, name in ((NEXT, MAC + ".cfg"), (HOST, "000000000000.cfg"), (HOST, "other.cfg")):
        assert (await view.get(request(host), name)).status == 404
    assert (await view.get(request(HOST, Forwarded="for=example"), MAC + ".cfg")).status == 404
    result = await view.get(request(HOST), MAC.upper() + ".cfg")
    assert result.status == 200 and result.headers["Cache-Control"] == "no-store"
    assert lab.state["downloaded_revision"] == lab.state["desired_revision"]
    lab.leases.clear()
    assert (await view.get(request(HOST), MAC + ".cfg")).status == 404


async def test_internet_profile_moves_between_networks_without_lan_bypass(desk):
    from custom_components.voip_stack.ha.device.physical_phone_http import PhoneFileView

    lab = desk
    lab.hass.config.external_url = "https://phones.example.org"
    lab.hass.config.internal_url = "https://inside.example.org"
    assert "provisioning_address" not in lab.data
    token = lab.data["provisioning_token"]
    path = token + "/" + MAC + ".cfg"
    view = PhoneFileView()

    def request(host, secure=True, **headers):
        return SimpleNamespace(app={KEY_HASS: lab.hass}, headers=headers, secure=secure,
            transport=SimpleNamespace(get_extra_info=lambda key: (host, 8000)))

    urls = await lab.manager.async_setup_urls(lab.data)
    url = urls["internet_provisioning_url"]
    local = urls["local_provisioning_url"]
    assert local == urls["provisioning_url"] and token not in local
    assert url == "https://phones.example.org/api/voip/" + path
    assert len(url.encode()) < 127 and len(token) == 43
    for host in (HOST, "203.0.113.11"):
        if host != HOST:
            assert (await view.get(request(host), MAC + ".cfg")).status == 404
        assert (await view.get(request(host, False), path)).status == 404
        assert (await view.get(request(host), "x" + path[1:] if token[0] != "x" else "y" + path[1:])).status == 404
        assert (await view.get(request(host), token + "/000000000000.cfg")).status == 404
    lab.leases.clear()
    response = await view.get(request("203.0.113.11", **{"X-Forwarded-For": "203.0.113.20"}), path)
    assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    assert not lab.state.get("device_download_host") and not lab.state.get("sync_binding")
    assert (await view.get(request(HOST), path)).body == response.body
    assert url.encode() in response.body
    lab.leases.append(SimpleNamespace(ip=HOST, macaddress=MAC, hostname=MAC))
    direct = await view.get(request(HOST), MAC + ".cfg")
    assert direct.status == 200 and local.encode() in direct.body and token.encode() not in direct.body
    assert (await view.get(request(HOST), path)).body == response.body
    lab.leases.clear()
    lab.hass.config.external_url = None
    assert "internet_provisioning_url" not in await lab.manager.async_setup_urls(lab.data)
    assert (await view.get(request(HOST), path)).status == 404
    assert (await view.get(request(HOST), MAC + ".cfg")).status == 404
    lab.leases.append(SimpleNamespace(ip=HOST, macaddress=MAC, hostname=MAC))
    assert (await view.get(request(HOST), MAC + ".cfg")).status == 200


async def test_existing_remote_phone_keeps_both_routes_and_automatic_setup_local(desk):
    lab = desk
    lab.hass.config.external_url = "https://remote.example.org"
    await edit(lab, provisioning_address="internet")
    urls = await lab.manager.async_setup_urls(lab.data)
    assert urls["provisioning_url"] == urls["internet_provisioning_url"]
    assert urls["local_provisioning_url"] == "https://phones.example.org/api/voip/" + MAC + ".cfg"
    for method in ("dhcp", "pnp"):
        assert lab.data["provisioning_token"] not in await lab.manager.async_provisioning_url(lab.data, method=method)
    lab.hass.config.external_url = "https://updated.example.org"
    changed = await lab.manager.async_setup_urls(lab.data)
    assert changed["internet_provisioning_url"] == urls["internet_provisioning_url"].replace("remote.", "updated.")
    for invalid in ("http://remote.example.org", "https://" + "a" * 60 + ".example.org"):
        lab.hass.config.external_url = invalid
        result = await lab.manager.async_setup_urls(lab.data)
        assert "internet_provisioning_url" not in result
        assert result["provisioning_url"] == urls["local_provisioning_url"]


async def test_https_proxy_only_proposes_verified_lan_handset_after_registration(desk):
    from custom_components.voip_stack.ha.device.physical_phone_http import PhoneFileView

    lab = desk
    lab.hass.config.external_url = "https://phones.example.org"
    path = lab.data["provisioning_token"] + "/" + MAC + ".cfg"
    view = PhoneFileView()
    proxy = "192.168.10.2"
    request = SimpleNamespace(app={KEY_HASS:lab.hass}, secure=True, remote=proxy,
        headers={"X-Forwarded-For": HOST},
        transport=SimpleNamespace(get_extra_info=lambda key: (proxy, 443)))
    assert (await view.get(request, path)).status == 200
    assert not lab.state.get("sync_binding")
    request.remote = "203.0.113.1"
    assert (await view.get(request, path)).status == 200
    assert not lab.state.get("sync_binding")
    request.remote = HOST
    assert (await view.get(request, MAC + ".cfg")).status == 404
    response = await view.get(request, path)
    assert response.status == 200
    body = ElementTree.fromstring(response.body)
    credentials = (body.findtext("account"), body.findtext("secret"))
    assert lab.state["sync_binding"]["pending_host"] == HOST
    assert not lab.state.get("device_download_host")
    assert not lab.notify
    await register(lab, credentials)
    assert lab.state["apply_status"] == "registered"
    assert lab.state["device_download_host"] == HOST
    await edit(lab, lines=LINE)
    assert len(lab.notify) == 1 and lab.notify[0][1] == (HOST, 5062)


async def test_recent_direct_download_rebuilds_missing_binding_on_fresh_register(desk):
    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    stamp = lab.state["last_download"]
    lab.state.pop("sync_binding")
    assert lab.manager.sync.changed(lab.data, {"first"})
    assert not lab.manager.sync.changed(lab.data, {"another"})
    await register(lab, user, host=NEXT, ua="Other")
    assert "sync_binding" not in lab.state
    await register(lab, user)
    binding = lab.state["sync_binding"]
    assert binding["current"] == "first" and binding["downloaded_at"] == stamp
    assert binding["registered_revision"] == lab.state["desired_revision"]
    assert lab.state["apply_status"] == "registered" and not lab.notify
    await edit(lab, name="Next revision")
    assert len(lab.notify) == 1 and lab.notify[0][1] == (HOST, 5062)


@pytest.mark.parametrize("reason", [
    "expired", "stale_registration", "wrong_agent", "wrong_mac", "wrong_ip", "ambiguous_dhcp",
    "wrong_identity", "stale_revision", "proxy", "not_on_link", "duplicate", "missing_evidence",
])
async def test_registration_alone_never_rebuilds_a_managed_binding(desk, reason, monkeypatch):
    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user, host=NEXT if reason == "wrong_ip" else HOST,
                   ua={"wrong_agent": f"Other D1 {MAC}", "wrong_mac": "Demo D1 000000000022"}.get(reason, UA))
    if reason == "duplicate":
        await register(lab, user, port=5063)
    lab.state.pop("sync_binding")
    if reason == "expired":
        lab.state["last_download"] -= 3601
    elif reason == "stale_registration":
        lab.state["last_download"] = lab.registrar.registered_contacts("first")[0].registered_at
    elif reason == "ambiguous_dhcp":
        lab.leases.append(SimpleNamespace(macaddress="000000000001", ip=HOST))
    elif reason == "wrong_identity":
        lab.state["device_download_identity"] = "previous"
    elif reason == "stale_revision":
        lab.state["downloaded_revision"] = "previous"
    elif reason == "proxy":
        lab.state.pop("device_download_revision", None)
    elif reason == "not_on_link":
        monkeypatch.setattr(network, "async_get_adapters", AsyncMock(return_value=[]))
    elif reason == "missing_evidence":
        lab.state.pop("device_download_identity", None)
    await lab.manager._async_apply_if_needed(lab.data)
    assert "sync_binding" not in lab.state and not lab.notify


async def test_explicit_disable_invalidates_download_recovery(desk):
    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    assert lab.state["apply_status"] == "registered"
    await edit(lab, enabled=False)
    await edit(lab, enabled=True)
    await register(lab, user, seq=2)
    assert "sync_binding" not in lab.state and not lab.notify


async def test_recent_internet_download_and_fresh_register_keep_earlier_lan_receipt(desk):
    lab = desk
    lab.hass.config.external_url = "https://remote.example.org"
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    direct = lab.state["device_download_revision"]
    lab.state.pop("sync_binding")
    await edit(lab, name="New display name")
    assert await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
                                        internet_file=True, secure=True)
    assert lab.state["downloaded_revision"] == lab.state["desired_revision"] != direct
    assert "sync_binding" not in lab.state
    await register(lab, user)
    assert lab.state["apply_status"] == "registered"
    assert lab.state["sync_binding"]["registered_revision"] == lab.state["desired_revision"]
    assert lab.state["device_download_revision"] == direct
    assert not lab.notify


async def test_second_internet_revision_refreshes_a_verified_line_after_new_register(desk):
    lab = desk
    lab.hass.config.external_url = "https://remote.example.org"
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    direct = lab.state["device_download_revision"]
    for seq in (2, 3):
        previous = lab.state["sync_binding"]["registered_revision"]
        await edit(lab, name=f"New display name {seq}")
        assert len(lab.notify) == seq - 1
        await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
                                     internet_file=True, secure=True)
        desired = lab.state["desired_revision"]
        assert lab.state["downloaded_revision"] == desired != previous
        await lab.manager._async_apply_if_needed(lab.data)
        assert lab.state["sync_binding"]["registered_revision"] == previous
        await register(lab, user, seq=seq)
        assert lab.state["sync_binding"]["registered_revision"] == desired
        assert lab.state["apply_status"] == "registered"
        assert lab.state["device_download_revision"] == direct
        assert len(lab.notify) == seq - 1


async def test_new_pending_download_wins_over_a_late_internet_recovery(desk, monkeypatch):
    from custom_components.voip_stack.ha.device import phone_sync

    lab = desk
    lab.hass.config.external_url = "https://remote.example.org"
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    await edit(lab, name="Overlapping downloads")
    await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
                                 internet_file=True, secure=True)
    binding = lab.state["sync_binding"]
    previous = binding["registered_revision"]

    async def concurrent_download(*_args):
        binding["pending"] = "first"
        binding["downloaded_at"] = lab.registrar.registered_contacts("first")[0].registered_at
        return True

    monkeypatch.setattr(phone_sync, "async_same_phone_lan", concurrent_download)
    await register(lab, user, seq=2)
    assert lab.state["sync_binding"] is binding
    assert binding["pending"] == "first"
    assert binding["registered_revision"] == previous


async def test_internet_line_change_can_deliver_queued_keys_without_claiming_them_early(desk):
    lab = desk
    lab.hass.config.external_url = "https://remote.example.org"
    await register(lab, await fetch(lab))
    direct = lab.state["device_download_revision"]
    await edit(lab, lines=LINE)
    bundle = await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
                                          internet_file=True, secure=True)
    parsed = ElementTree.fromstring(bundle)
    user = parsed.findtext("account"), parsed.findtext("secret")
    delivered = lab.state["downloaded_revision"]
    assert lab.state["apply_attempted_revision"] == delivered
    # The handset has left its old line before the next layout is edited.
    old, = lab.registrar.desk_contacts(lab.state["sync_binding"]["current"])
    lab.registrar.remove_contact(old.flow_key)
    await edit(lab, name="Next key layout")
    latest = lab.state["desired_revision"]
    assert latest != delivered and lab.state["sync_binding"]["registered_revision"] == direct
    await register(lab, user)
    assert lab.state["sync_binding"]["registered_revision"] == delivered
    assert lab.state["device_download_revision"] == direct
    assert lab.state["apply_attempted_revision"] == latest
    assert lab.notify[-1][0].startswith("sip:first@")
    await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
                                 internet_file=True, secure=True)
    await register(lab, user, seq=2)
    assert lab.state["apply_status"] == "registered"
    assert lab.state["sync_binding"]["registered_revision"] == latest


async def test_reselecting_layout_after_undo_before_download_sends_a_new_check_sync(desk):
    lab = desk
    lab.hass.config.external_url = "https://remote.example.org"
    await edit(lab, lines=LINE, name="Original")
    user = await fetch(lab)
    await register(lab, user)
    original = lab.state["desired_revision"]
    await edit(lab, name="Reordered")
    requested = lab.state["desired_revision"]
    assert requested != original and len(lab.notify) == 1

    # The user restores the active layout before the phone follows the NOTIFY.
    await edit(lab, name="Original")
    await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
                                 internet_file=True, secure=True)
    await register(lab, user, seq=2)
    assert lab.state["apply_status"] == "registered"
    assert lab.state["sync_binding"]["registered_revision"] == original
    assert len(lab.notify) == 1

    await edit(lab, name="Reordered")
    assert lab.state["desired_revision"] == requested
    assert len(lab.notify) == 2 and lab.notify[0] == lab.notify[1]
    await lab.manager._async_apply_if_needed(lab.data)
    assert lab.state["apply_status"] == "requested" and len(lab.notify) == 2


async def _saved_phones(lab):
    from homeassistant.helpers.storage import Store

    return await Store(lab.hass, 1, lab.manager.store.key).async_load()


@pytest.mark.parametrize("restart", [False, True])
async def test_last_phone_removal_durably_forgets_download_and_standby(desk, restart):
    from copy import deepcopy

    lab = desk
    credentials = await fetch(lab)
    await register(lab, credentials)
    await lab.manager.store.async_save(deepcopy(lab.manager.states))
    assert (await _saved_phones(lab))[lab.identity]["sync_binding"]
    if restart:
        await lab.manager.async_close()
    lab.hass.config_entries.async_remove_subentry(lab.entry, lab.record.subentry_id)
    if restart:
        lab.manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
        await lab.manager.async_start()
    else:
        await lab.manager.async_reconcile()
    try:
        assert not lab.manager.states and not lab.manager.files
        assert not lab.manager.sync.desks and not lab.registrar.desk_contacts(credentials[0])
        assert not await _saved_phones(lab)
        await lab.hass.async_block_till_done()
        assert not lab.manager.states and not await _saved_phones(lab)
    finally:
        await lab.manager.async_close()


async def test_deleted_account_loses_download_and_binding_but_preserves_owned_slot(desk):
    from copy import deepcopy
    from custom_components.voip_stack.ha.configuration.account_removal import retire_account_references

    lab = desk
    await edit(lab, lines=LINE)
    await register(lab, await fetch(lab))
    await lab.manager.store.async_save(deepcopy(lab.manager.states))
    assert (await _saved_phones(lab))[lab.identity]["sync_binding"]["endpoint"] == "sip:first"
    retire_account_references(lab.hass, lab.entry, {"sip:first": {"username": "first"}})
    lab.runtime.endpoints.remove("sip:first")
    lab.registrar.update_accounts([])
    await lab.manager.async_reconcile()
    await lab.hass.async_block_till_done()
    for state in (lab.manager.states[lab.identity], (await _saved_phones(lab))[lab.identity]):
        assert "sync_binding" not in state and "downloaded_revision" not in state
        assert state["managed_slots"]["lines"] == {"1": []}
    assert lab.record.subentry_id in lab.entry.subentries and not lab.record.data["lines"]
    assert lab.manager.states[lab.identity]["state"] == "unassigned"
    assert b"fixture-only-password" not in lab.manager.files[lab.identity].files[MAC + ".cfg"]


@pytest.mark.parametrize("fail", [False, True])
async def test_retired_phone_worker_cannot_recreate_state_after_await(desk, monkeypatch, fail):
    import asyncio

    lab = desk
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delayed(_phone):
        entered.set()
        await resume.wait()
        if fail:
            raise ValueError("phone_profile_not_ready")

    monkeypatch.setattr(lab.manager, "async_prepare", delayed)
    lab.manager.schedule({lab.identity})
    await entered.wait()
    try:
        lab.hass.config_entries.async_remove_subentry(lab.entry, lab.record.subentry_id)
        await lab.manager.async_reconcile()
    finally:
        resume.set()
    await lab.hass.async_block_till_done()
    await lab.manager.async_close()
    assert not lab.manager.states and not await _saved_phones(lab)


@pytest.mark.parametrize("http_host", ["203.0.113.8", "10.70.0.2"])
async def test_https_delivery_requires_fresh_registration_at_configured_private_host(desk, http_host):
    lab = desk
    host = "10.70.0.2"
    lab.leases.clear()
    lab.hass.config.external_url = "https://remote.example.org"
    await edit(lab, lines=LINE, host=host)
    user = ("first", "fixture-only-password")
    await register(lab, user, host=host)
    await fetch(lab, host, status=404)
    path = (lab.identity, lab.data["provisioning_token"], MAC + ".cfg")
    assert await lab.manager.async_file(*path, peer_host=http_host, internet_file=True) is None
    assert await lab.manager.async_file(*path, peer_host=http_host, internet_file=True, secure=True)
    await lab.hass.async_block_till_done()
    address = (host, 5062)
    assert not lab.manager.dialog_presentation("first", address, "UDP")
    assert not lab.manager.paging_lease(lab.identity, "sip:first")
    assert not lab.notify
    await register(lab, user, host=host, seq=2)
    assert lab.state["apply_status"] == "registered"
    assert lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
    assert not lab.state.get("device_download_host") and not lab.state.get("device_download_identity")
    for lookup in (lab.manager.dialog_presentation, lab.manager.dialog_presentation_batch()):
        assert lookup("first", address, "UDP") == {"explicit_idle"}
        assert not lookup("first", address, "TCP")
        assert not lookup("first", (host, 5063), "UDP")
        assert not lookup("first", ("203.0.113.8", 5062), "UDP")
    await fetch(lab, host, status=404)
    await edit(lab, name="New keys")
    assert len(lab.notify) == 1 and lab.notify[0][1] == address


@pytest.mark.parametrize("reason", [
    "no_host", "public_host", "other_ip", "wrong_vendor", "wrong_model", "other_mac", "wrong_transport",
    "ambiguous", "expired", "changed_revision", "changed_host", "disabled",
])
async def test_https_download_alone_never_proves_the_configured_sip_handset(desk, reason):
    lab = desk
    lab.leases.clear()
    lab.hass.config.external_url = "https://remote.example.org"
    host = "8.8.8.8" if reason == "public_host" else "10.70.0.2"
    await edit(lab, lines=LINE, host="" if reason == "no_host" else host)
    user = ("first", "fixture-only-password")
    if reason == "ambiguous":
        await register(lab, user, host=host, ua="Other", port=5070)
    assert await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
        peer_host="203.0.113.8", internet_file=True, secure=True)
    await lab.hass.async_block_till_done()
    if reason == "expired":
        lab.state["last_download"] -= 3601
        lab.state["sync_binding"]["downloaded_at"] -= 3601
    elif reason == "changed_revision":
        await edit(lab, name="Other revision")
    elif reason == "changed_host":
        await edit(lab, host="172.31.254.2")
    elif reason == "disabled":
        await edit(lab, enabled=False)
        await edit(lab, enabled=True)
    ua = {"wrong_vendor": f"Other D1 {MAC}", "wrong_model": f"Demo D2 {MAC}",
          "other_mac": "Demo D1 000000000022"}.get(reason, UA)
    if reason == "wrong_transport":
        await edit(lab, lines=[{**LINE[0], "transport": "tcp"}])
    await register(lab, user, host=NEXT if reason == "other_ip" else host, ua=ua)
    assert not lab.manager.dialog_presentation("first", (host, 5062), "UDP")
    assert not lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
    assert not lab.notify


@pytest.mark.parametrize("download", ["handset", "missing", "internet"])
async def test_check_sync_retry_stops_only_after_the_handset_fetches_the_sent_revision(desk, monkeypatch, download):
    """A missing NOTIFY response must not restart a line change already underway."""
    from custom_components.voip_stack.drivers.sip.sip_endpoint import SipEndpointManager
    from custom_components.voip_stack.drivers.sip.sip_listener import SipUdpEndpoint
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    lab = desk
    lab.hass.config.external_url = "https://remote.example.org"
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="second", name="Second", username="second",
        kind=EndpointKind.SIP_ACCOUNT))
    lab.registrar.update_accounts([*lab.registrar.accounts.values(), SipAccount("second", "Second", "fixture-only")])
    await edit(lab, lines=LINE, host=HOST)
    await register(lab, await fetch(lab))
    packets = []
    sent = asyncio.Event()

    def transmit(raw, addr):
        packets.append((raw, addr))
        sent.set()
        # Drop only the first response. A legitimate UDP retry completes normally.
        if len(packets) == 2:
            response = sip.build_uas_response(sip.parse_message(raw), 200, "OK", to_tag="desk")
            lab.hass.async_create_task(endpoint._handle_datagram(response, addr))
        return True

    options = dict(local_ip="192.168.10.1", local_rtp_port=41000, supported_formats=[], on_invite=None)
    endpoint = SipUdpEndpoint(**options, send_override=transmit)
    manager = SipEndpointManager(**options, host="192.168.10.1", port=5060)
    manager.udp_server = SimpleNamespace(endpoint=endpoint)
    monkeypatch.setattr(lab.runtime.services.get("udp_listener"), "async_check_sync", manager.async_check_sync)
    changing = asyncio.create_task(edit(lab, lines=[{"endpoint_id": "second", "slot": "1"}]))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        first = sip.parse_message(packets[0][0])
        assert first.header("Event") == "check-sync;reboot=false" and sip.parse_sip_uri(first.uri).user == "first"
        revision = lab.state["desired_revision"]
        if download != "missing":
            source = {"peer_host": HOST} if download == "handset" else {"internet_file": True, "secure": True}
            assert await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg", **source)
            assert lab.state["downloaded_revision"] == revision
        assert (lab.state["device_download_revision"] == revision) == (download == "handset")
        # The new line has not registered. The old flow is still a usable recipient.
        assert lab.registrar.registration_matches_source("first", HOST, 5062, "UDP")
        await asyncio.wait_for(changing, 4)
        assert lab.state["sync_binding"]["current"] == "first"
        assert len(packets) == (1 if download == "handset" else 2)
        if download != "handset":
            assert packets[0] == packets[1]
    finally:
        if not changing.done():
            changing.cancel()
            await asyncio.gather(changing, return_exceptions=True)


async def test_display_survives_a_key_refresh_only_on_the_same_verified_flow(desk):
    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    address = (HOST, 5062)
    assert not lab.manager.dialog_presentation("first", address, "UDP")
    await register(lab, user)
    await edit(lab, name="New layout")
    await fetch(lab)
    assert lab.state["apply_status"] == "waiting_registration"
    assert lab.manager.paging_lease(lab.identity, "sip:first") is None
    for lookup in (lab.manager.dialog_presentation, lab.manager.dialog_presentation_batch()):
        assert lookup("first", address, "UDP") == {"explicit_idle"}
        assert not lookup("first", address, "TCP")
        assert not lookup("first", (HOST, 5063), "UDP")
    saved = lab.state["sync_binding"]
    for field in ("host", "flow", "pending_endpoint", "pending", "pending_host"):
        original = saved[field]
        saved[field] = "changed"
        assert not lab.manager.dialog_presentation("first", address, "UDP")
        saved[field] = original
    await register(lab, user, seq=2)
    assert lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]


async def test_verify_refreshes_existing_blf_without_waiting_for_a_call_or_resubscribe(desk):
    """A phone may subscribe after Digest succeeds but before the binding is verified."""
    from custom_components.voip_stack.ha.composition.sip_events import compose_sip_application
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    lab = desk
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="target", username="target",
        extension="418", name="Target", kind=EndpointKind.SIP_ACCOUNT))
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    methods = compose_sip_application(lab.hass, lab.registrar)
    lab.runtime.services.attach("sip_application", methods, closer=methods.stop)
    address = (HOST, 5062)
    notifications = []
    initial = asyncio.Event()

    async def send(_request, addr, result):
        body = ElementTree.fromstring(result.follow_up.body)
        assert dict(result.follow_up.headers)["Subscription-State"].startswith("active")
        notifications.append((addr, body.attrib["version"], body.findtext(".//{*}state")))
        initial.set()
        return sip.SipMessage(status_code=200, reason="OK")

    request = sip.parse_message(sip.build_request("SUBSCRIBE", "sip:418@192.168.10.1", [
        ("Via", f"SIP/2.0/UDP {HOST}:5062;branch=z9hG4bK-early;rport"),
        ("From", "<sip:first@192.168.10.1>;tag=desk"), ("To", "<sip:418@192.168.10.1>"),
        ("Contact", f"<sip:first@{HOST}:5062>"), ("Call-ID", "watch-418"), ("CSeq", "1 SUBSCRIBE"),
        ("Event", "dialog"), ("Expires", "300"), ("Accept", "application/dialog-info+xml"),
    ]))
    registration = None
    try:
        # Hold the real preparation owner while the registrar admits the UDP flow.
        async with lab.manager._prepare_lock:
            registration = asyncio.create_task(register(lab, user))
            async with asyncio.timeout(2):
                while not lab.registrar.registration_matches_source("first", *address, "UDP"):
                    await asyncio.sleep(.005)
            assert not lab.manager.dialog_presentation("first", address, "UDP")
            subscribed = await methods.handle(request, address, "UDP", send)
            assert subscribed.status == 200
            subscribed.follow_up_scheduler()
            await asyncio.wait_for(initial.wait(), 2)
            assert notifications == [(address, "0", None)]

        await registration
        assert lab.manager.dialog_presentation("first", address, "UDP") == {"explicit_idle"}
        await lab.hass.async_block_till_done()
        assert notifications == [(address, "0", None), (address, "1", "terminated")]
        assert len(methods.subscriptions) == 1
        await register(lab, user, seq=3)
        assert len(notifications) == 2 and not lab.notify
    finally:
        if registration is not None and not registration.done():
            registration.cancel()
            await asyncio.gather(registration, return_exceptions=True)
        lab.runtime.services.release("sip_application", methods)
        await methods.stop()


@pytest.mark.parametrize("relocation", [False, True])
async def test_registered_handset_download_after_dhcp_move_needs_no_second_renewal(desk, relocation):
    """The handset can register before it gets its own file through HA's HTTPS proxy."""
    lab = desk
    lab.hass.config.external_url = "https://phones.example.org"
    await edit(lab, lines=LINE)
    user = ("first", "fixture-only-password")
    if relocation:
        await fetch(lab)
        await register(lab, user)
    lab.leases[0].ip = NEXT
    await register(lab, user, host=NEXT)
    assert not lab.manager.dialog_presentation("first", (NEXT, 5062), "UDP")
    assert await lab.manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg",
        peer_host="", proxy_candidate=NEXT, internet_file=True, secure=True)
    await lab.hass.async_block_till_done()
    assert lab.state["apply_status"] == "registered"
    assert lab.state["device_download_host"] == NEXT
    assert lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
    assert lab.manager.dialog_presentation("first", (NEXT, 5062), "UDP") == {"explicit_idle"}
    assert not lab.manager.dialog_presentation("first", (HOST, 5062), "UDP")
    assert not lab.notify


@pytest.mark.parametrize("reason", ["other_mac", "sibling", "other_model", "other_transport", "no_timestamp", "reassigned"])
async def test_registration_before_download_is_not_a_blanket_device_grant(desk, reason):
    lab = desk
    if reason == "reassigned":
        await register(lab, await fetch(lab))
    await edit(lab, lines=[{**LINE[0], "transport": "tcp"}] if reason == "other_transport" else LINE)
    ua = {"other_mac": "Demo D1 000000000022", "other_model": f"Demo D2 {MAC}"}.get(reason, UA)
    user = ("first", "fixture-only-password")
    await register(lab, user, ua=ua)
    if reason == "sibling":
        await register(lab, user, port=5063, ua="Other")
    if reason == "no_timestamp":
        lab.registrar.registered_contacts("first")[0].registered_at = 0
    await fetch(lab)
    assert lab.state["apply_status"] == "waiting_registration"
    assert not lab.manager.public_state(lab.identity)["lines"][0]["device_registration_verified"]
    assert not lab.manager.dialog_presentation("first", (HOST, 5062), "UDP")


async def test_late_dhcp_after_start_restores_only_verified_handset_features(desk, monkeypatch):
    """The native lease may arrive after both the plugin and the SIP registration."""
    from homeassistant.components.dhcp import helpers as dhcp_helpers
    from custom_components.voip_stack.ha.configuration.physical_phone import sync_physical_phone_devices
    from .support.ha_frontend import prepare_frontend_dependency
    from .test_physical_phone_dhcp_ha import native_cache

    lab = desk
    hass = lab.hass
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    if not hass.is_running:
        await hass.async_start()
    await edit(lab, lines=LINE)
    await register(lab, await fetch(lab))
    sync_physical_phone_devices(hass, lab.entry)
    contact, = lab.registrar.registered_contacts("first")
    application = SimpleNamespace(refresh_handset_dialogs=Mock())
    lab.runtime.services.attach("sip_application", application)
    try:
        # Simulate the order of events at restart: SIP restored, DHCP cache still empty.
        watcher = native_cache(lab, matched=True)
        monkeypatch.setattr(dhcp, "async_discovered_service_info", dhcp_helpers.async_discovered_service_info)
        await lab.manager._async_apply_if_needed(lab.data)
        assert lab.state["apply_status"] == "offline"
        assert lab.manager.dialog_presentation("first", (HOST, 5062), "UDP") == {"explicit_idle"}
        assert not lab.manager.paging_lease(lab.identity, "sip:first")
        # A lease for the same MAC at a different address cannot identify this flow.
        watcher.async_process_client(NEXT, "managed-desk", MAC)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert lab.state["apply_status"] == "offline"
        assert not lab.manager.dialog_presentation("first", (HOST, 5062), "UDP")
        application.refresh_handset_dialogs.assert_not_called()
        watcher.async_process_client(HOST, "managed-desk", MAC)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert lab.state["apply_status"] == "registered"
        assert lab.manager.dialog_presentation("first", (HOST, 5062), "UDP") == {"explicit_idle"}
        application.refresh_handset_dialogs.assert_called_once_with(contact)
        assert not lab.notify
        assert not hass.config_entries.flow.async_progress_by_handler("voip_stack")
    finally:
        lab.runtime.services.release("sip_application", application)


@pytest.mark.parametrize("renewed", [False, True])
async def test_restored_phone_first_invite_before_dhcp_only_uses_verified_presentation(desk, monkeypatch, renewed):
    from homeassistant.core import CoreState
    from custom_components.voip_stack.core.sip_contacts import ContactLease
    from custom_components.voip_stack.drivers.sip.sip_invite_exchange import InviteExchange
    from custom_components.voip_stack.ha.composition.routing.endpoint_dialing import _incoming_icon
    from custom_components.voip_stack.ha.contacts import photo_http
    from custom_components.voip_stack.ha.sip.registrar_storage import RegistrarLeaseStore
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    leases = RegistrarLeaseStore(lab.hass, lab.registrar, lab.entry.entry_id)
    await leases.store.async_save(leases.snapshot())
    await lab.manager.async_close()
    lab.runtime.physical_phones = None
    lab.remove_profile()
    lab.registrar.registrations.clear()
    lab.leases.clear()
    await leases.async_restore()
    if renewed:
        prior, = lab.registrar.registered_contacts("first")
        await register(lab, user, call_id="new-device-transaction")
        current, = lab.registrar.registered_contacts("first")
        assert current.call_id != prior.call_id and current.capability_generation != prior.capability_generation
    binding, = lab.registrar.registered_contacts("first")
    lease = ContactLease("first", binding.contact_uri, binding.capability_generation)
    application = SimpleNamespace(refresh_handset_dialogs=Mock())
    lab.runtime.services.attach("sip_application", application)
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    remove = None
    before = lab.hass.state
    lab.hass.set_state(CoreState.starting)
    try:
        await manager.async_start()
        await lab.hass.async_block_till_done()
        assert not manager.contact_presentation(lease)
        startup_error = manager.states[lab.identity].get("error")
        options = frozenset({"explicit_idle", "login_available", "picture_header:X-Picture", "connected_pai"})
        remove = async_register_phone_profiles(lab.hass, "test_phones", lambda: lab.profile_bundle,
                                               presentation={"demo/desk": options})
        await lab.hass.async_block_till_done()
        assert manager.states[lab.identity]["state"] == "downloaded", manager.states[lab.identity].get("error")
        row = RosterEntry("first", sip_uri=lease.uri, account_username="first", contact_leases=(lease,),
                          metadata={"registered": True, "user_agent": UA})
        lab.runtime.services.get("udp_listener").invite_for_call = lambda _: None
        lab.runtime.sip.upsert("boot", caller="Caller", callee="first", state="ringing", source_endpoint_id="caller")
        monkeypatch.setattr(photo_http, "person_photo_url", lambda *_, png=False: (
            "https://pbx.example/caller.png" if png else "https://pbx.example/caller.jpg"))
        url, image = _incoming_icon(lab.hass, row, sip.parse_sip_uri(lease.uri), None, "boot", None, None)
        packet = InviteExchange.compose_request(request_uri=lease.uri, remote_uri=lease.uri, route_set=(),
            local_uri="sip:caller@192.168.10.1", contact_uri="sip:caller@192.168.10.1",
            local_name="Caller", target_display_name="Desk",
            dialog=sip.SipDialogIds(call_id="boot", local_tag="a", branch="z9hG4bK-boot", cseq=1),
            body=b"", transport="UDP", via_sent_by=("192.168.10.1", 5060), caller_icon=url, caller_image_header=image)
        invite = sip.parse_message(packet)
        assert invite.header("X-Picture") == "https://pbx.example/caller.png", invite.header("Call-Info")
        assert not startup_error and manager.contact_presentation(lease) == options
        application.refresh_handset_dialogs.assert_called_once_with(binding)
        for lookup in (manager.dialog_presentation, manager.dialog_presentation_batch()):
            assert lookup("first", (HOST, 5062), "UDP") == options
        assert not manager.contact_presentation(ContactLease("first", lease.uri, "stale"))
        assert not manager.paging_lease(lab.identity, "sip:first")
        assert not manager.sync.authorized_host(lab.data, HOST)
        assert not await manager.async_file(lab.identity, lab.data["provisioning_token"], MAC + ".cfg", peer_host=HOST)
        assert not lab.notify
    finally:
        lab.hass.set_state(before)
        await manager.async_close()
        lab.runtime.physical_phones = None
        lab.runtime.services.release("sip_application", application)
        if remove:
            remove()


@pytest.mark.parametrize("reason", [
    "address_reused", "mac_moved", "model", "mac", "flow", "sibling", "expired",
    "pending", "receipt", "revision", "rotation", "unloaded",
])
async def test_restored_phone_presentation_rejects_conflicts_before_dhcp(desk, reason):
    from custom_components.voip_stack.core.sip_contacts import ContactLease

    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    lab.leases.clear()
    contact, = lab.registrar.registered_contacts("first")
    lease = ContactLease("first", contact.contact_uri, contact.capability_generation)
    assert lab.manager.contact_presentation(lease) == {"explicit_idle"}
    if reason == "address_reused":
        lab.leases.append(SimpleNamespace(ip=HOST, macaddress="00:11:22:33:44:55"))
    elif reason == "mac_moved":
        lab.leases.append(SimpleNamespace(ip=NEXT, macaddress=MAC))
    elif reason == "model":
        contact.user_agent = f"Demo D2 {MAC}"
    elif reason == "mac":
        contact.user_agent = "Demo D1 001122334455"
    elif reason == "flow":
        contact.call_id = "another-flow"
    elif reason == "sibling":
        await register(lab, user, port=5063, ua="Other")
    elif reason == "expired":
        contact.expires_at = 0
    elif reason == "pending":
        lab.state["sync_binding"]["pending"] = "first"
    elif reason == "receipt":
        lab.state.pop("device_download_identity")
    elif reason == "revision":
        lab.state["device_download_revision"] = "older"
    elif reason == "rotation":
        await edit(lab, provisioning_token="rotated")
    else:
        lab.remove_profile()
    assert not lab.manager.contact_presentation(lease)
    for lookup in (lab.manager.dialog_presentation, lab.manager.dialog_presentation_batch()):
        assert not lookup("first", (HOST, 5062), "UDP")
    assert not lab.manager.paging_lease(lab.identity, "sip:first")


async def test_missing_local_profile_reports_error_when_startup_finishes(desk):
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState

    lab = desk
    await lab.manager.async_close()
    lab.runtime.physical_phones = None
    lab.remove_profile()
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    before = lab.hass.state
    lab.hass.set_state(CoreState.starting)
    try:
        await manager.async_start()
        await lab.hass.async_block_till_done()
        assert not manager.states[lab.identity].get("error") and not manager.files
        lab.hass.set_state(CoreState.running)
        lab.hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await lab.hass.async_block_till_done()
        assert manager.states[lab.identity]["state"] == "error" and not manager.files
    finally:
        lab.hass.set_state(before)
        await manager.async_close()
        lab.runtime.physical_phones = None


@pytest.mark.parametrize("change", ["renew", "moved", "model", "withdrawn", "expired"])
async def test_display_re_registration_is_only_for_same_authenticated_contact(desk, change):
    from custom_components.voip_stack.core.sip_contacts import ContactLease
    from custom_components.voip_stack.ha.sip.registrar_storage import RegistrarLeaseStore

    lab = desk
    await edit(lab, lines=LINE)
    user = await fetch(lab)
    await register(lab, user)
    old, = lab.registrar.registered_contacts("first")
    old_flow = old.flow_key
    if change == "withdrawn":
        lab.registrar.remove_contact(old_flow)
    if change == "expired":
        old.expires_at = time.time() - 1
    lab.leases.clear()
    await register(lab, user, call_id="restart", ua="Other" if change == "model" else UA,
                   port=5063 if change == "moved" else 5062)
    if change == "renew":
        await register(lab, user, call_id="restart", seq=2)
    fresh = next(x for x in lab.registrar.registered_contacts("first") if x.call_id == "restart")
    assert fresh.capability_generation != old.capability_generation
    lease = ContactLease("first", fresh.contact_uri, fresh.capability_generation)
    assert bool(lab.manager.contact_presentation(lease)) is (change == "renew")
    assert not lab.manager.sync.confirmed_flow(lab.state["sync_binding"], fresh)
    assert not lab.manager.paging_lease(lab.identity, "sip:first")
    snapshot = RegistrarLeaseStore(lab.hass, lab.registrar, lab.entry.entry_id).snapshot()
    assert all("capability_previous_call_id" not in row["binding"] for row in snapshot["bindings"])
