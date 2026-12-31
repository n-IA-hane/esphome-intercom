"""One office directory shared by account editors, desk keys and two ESP lines."""

from dataclasses import replace
from unittest.mock import Mock

import ldap3
import pytest
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import ha_router_decision
from custom_components.voip_stack.ha.configuration.destination_visibility import prune_directory_accounts
from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
from custom_components.voip_stack.ha.configuration.physical_phone_quick import (
    account_layout, key_positions,
)
from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view
from custom_components.voip_stack.ha.configuration.store import sip_accounts
from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner
from custom_components.voip_stack.ha.device.phone_services import PhoneServices
from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from custom_components.voip_stack.ha.web.phonebook_search import (
    websocket_for_account, websocket_search, websocket_set_quick,
)
from custom_components.voip_stack.pbx.contacts.model import ContactNumber

from .test_contacts_websocket_ha import book_lab as book_lab, failed, lab as lab, ok, remote, row
from .test_group_configuration_native_ha import add_account
from .test_physical_phone_flow_ha import PROFILE, AssetCatalog
from .test_physical_phone_runtime_ha import add, phone

pytestmark = pytest.mark.ha

CELL, WORK, PRIVATE = "+14155550111", "+14155550122", "+14155550133"


@pytest.fixture
async def ws(book_lab):
    book_lab.runtime.queues = QueueManager(book_lab.hass, book_lab.entry)
    try:
        yield book_lab
    finally:
        await book_lab.runtime.queues.close()
        await book_lab.store.async_flush()


def office(ws, size):
    panel = {"device_id": "panel", "origin_entry_id": "native", "mac": "02:00:00:00:00:01"}
    primary, _ = add_account(ws, "massimo", extension="403", managed_esphome=True, **panel)
    secondary, _ = add_account(ws, "chiara", extension="400", esphome_line={**panel, "id": "ha:2"})
    peer, _ = add_account(ws, "daniele", extension="418", name="Daniele Rossi")
    for i in range(17):
        add_account(ws, f"agent{i}", extension=str(600 + i),
                    voicemail={"enabled": i < 2, "max_seconds": 180})
    for identity in ("massimo", "chiara"):
        ws.runtime.endpoints.update(identity, entity_ids=(f"event.test_{identity}",))
    for i, kind in enumerate(("ring", "ring", "queue", "queue", "automation", "automation")):
        name, extension = f"Office {i}", str(7900 + i)
        if kind == "automation":
            data = row(f"menu{i}", name, extension=extension, ha_bridge=True,
                       metadata={"virtual_endpoint": kind, "automation_timeout": 30})
            sub = ConfigSubentry(subentry_type="contact", title=name, unique_id=f"contact:menu{i}", data=data)
        else:
            data = normalize_group_data({"kind": kind, "name": name, "extension": extension,
                                         "members": ["agent0", "agent1"]})
            sub = ConfigSubentry(subentry_type="group", title=name, unique_id="group:" + data["group_id"], data=data)
        ws.hass.config_entries.async_add_subentry(ws.entry, sub)
    sip_registrar(ws.hass).update_accounts(sip_accounts(ws.hass))
    ws.store.update_settings(esp_reserve=56)
    source = ws.entry.subentries[ws.source_id]
    ws.hass.config_entries.async_update_subentry(ws.entry, source, data={**source.data, "share_mode": "all"})
    person = replace(remote(ws.source_id, "rossi", "Daniele Rossi", CELL), numbers=(
        ContactNumber(CELL, label="cell", preferred=True), ContactNumber(WORK, label="work"),
        ContactNumber(PRIVATE, private=True)))
    suppliers = [remote(ws.source_id, str(i), f"Supplier {i:04}", f"+1202555{i:04}") for i in range(size - 1)]
    ws.store.replace_partition(ws.source_id, [person, *suppliers])
    return primary.subentry_id, secondary.subentry_id, peer.subentry_id, person


def desks(ws, first, second):
    lines = [{"slot": "1", "endpoint_id": "massimo"}, {"slot": "2", "endpoint_id": "chiara"}]
    manual = {"slot": "2", "line": "2", "function": "park", "target": "701", "label": "Park"}
    for index, owner in enumerate((first, second), 1):
        desk = phone(mac=f"00112233445{index}", lines=lines, keys=[manual])
        desk["quick_keys"] = {"mode": "follow", "line": str(index), "account": owner, "slots": ["1", "3"]}
        add(ws, desk)
        yield desk


def check_routes(hass, directory):
    entries = directory.snapshot()
    targets = [str(7900 + i) for i in range(6)] + ["*60600", "*60601"]
    assert [ha_router_decision(hass, number, entries, source_endpoint_id="massimo").action
            for number in targets] == ["group", "group", "queue", "queue", "automation", "automation",
                                      "voicemail", "voicemail"]


async def check_ldap(ws, save, current, ordered):
    ws.hass.config_entries.async_update_entry(ws.entry, data={**ws.entry.data,
        "phone_services": {"listen_host": "127.0.0.1", "ldap_port": 0}})
    await ws.runtime.phone_services.async_reconcile()
    server = ws.runtime.ldap_server
    assert server is not None

    def connection(username, scope):
        return ldap3.Connection(ldap3.Server("127.0.0.1", port=server.port, get_info=ldap3.NONE),
            user=f"uid={username},ou={scope},{server.base_dn}", password="fixture-only-password", receive_timeout=5)

    def read(username, positions=True):
        client = connection(username, "espbooks")
        try:
            assert client.bind()
            attrs = ["uid", "telephoneNumber"] + (["voipQuickDialPosition"] if positions else [])
            assert client.search(server.base_dn, "(uid=*)", attributes=attrs)
            return [r["raw_attributes"] for r in client.response]
        finally:
            client.unbind()

    full = connection("massimo", "accounts")

    def page(cookie=None):
        assert full.search(server.base_dn, "(&(ou=contact)(uid=*))", attributes=["uid"],
                           paged_size=32, paged_cookie=cookie)
        assert full.result["result"] == 0
        return ({record["dn"] for record in full.response},
                full.result["controls"]["1.2.840.113556.1.4.319"]["value"]["cookie"])

    try:
        first = await ws.hass.async_add_executor_job(read, "massimo")
        second = await ws.hass.async_add_executor_job(read, "chiara")
        legacy = await ws.hass.async_add_executor_job(read, "massimo", False)
        positions = [[str(i).encode()] for i in range(1, 9)]
        assert [r["voipquickdialposition"] for r in first] == positions
        assert [r["telephonenumber"] for r in first[:3]] == [[WORK.encode()], [b"418"], [CELL.encode()]]
        assert [r["telephonenumber"] for r in first[3:]] == [[item["number"].encode()] for item in current["items"][3:8]]
        assert first[1]["uid"] == [b"daniele"]
        assert first[0]["uid"] != first[2]["uid"]
        assert [r["telephonenumber"] for r in second] == [[CELL.encode()], [b"418"]]
        assert [r["uid"] for r in legacy] == [r["uid"] for r in first]
        assert all("voipquickdialposition" not in r for r in legacy)
        # A reordered ESP list must not invalidate an ordinary phone's paging cookie.
        assert await ws.hass.async_add_executor_job(full.bind)
        one, cookie = await ws.hass.async_add_executor_job(page)
        assert cookie and len(one) == 32
        changed = await save(current, [*reversed(ordered[:3]), *ordered[3:]])
        two, _ = await ws.hass.async_add_executor_job(page, cookie)
        assert len(two) == 32 and one.isdisjoint(two)
        changed_rows = await ws.hass.async_add_executor_job(read, "massimo")
        assert [r["uid"] for r in changed_rows] == [r["uid"] for r in (*reversed(first[:3]), *first[3:])]
        assert [r["voipquickdialposition"] for r in changed_rows] == positions
        await save(changed, ordered)
    finally:
        await ws.hass.async_add_executor_job(full.unbind)


@pytest.mark.parametrize("size", [903, 5000])
async def test_office_account_order_and_visibility(hass, ws, hass_ws_client, monkeypatch, size):
    first, second, peer, person = office(ws, size)
    desk, other = desks(ws, first, second)
    await async_refresh_directory(hass, peers=[])
    directory = ws.runtime.directory
    check_routes(hass, directory)
    for handler in (websocket_for_account, websocket_search, websocket_set_quick):
        websocket_api.async_register_command(hass, handler)
    client = await hass_ws_client(hass)

    async def command(operation, endpoint="massimo", **payload):
        await client.send_json_auto_id({"type": "voip_stack/phonebook/" + operation,
                                        "endpoint_id": endpoint, **payload})
        return await client.receive_json()

    async def view(endpoint="massimo"):
        return ok(await command("for_account", endpoint, include_quick=True))["quick"]

    async def save(previous, keys, endpoint="massimo", action="replace"):
        return ok(await command("set_quick", endpoint, action=action, revision=previous["revision"], keys=keys))["quick"]

    page = ok(await command("search", query="Supplier", offset=size - 7, include_quick=True))
    assert page["total"] == size - 1 and len(page["items"]) == 6
    suppliers = [item["quick_choices"][0]["key"] for item in page["items"]]
    page = ok(await command("search", query="Daniele Rossi", include_quick=True))
    assert PRIVATE not in str(page)
    numbers = {choice["number"]: choice["key"] for item in page["items"]
               for choice in item["quick_choices"] if choice["number"]}
    cell, work = numbers[CELL], numbers[WORK]
    initial, chiara = await view(), await view("chiara")
    internal = next(r["key"] for r in initial["items"] if r.get("endpoint_id") == "daniele")
    ordered = [work, internal, cell, *suppliers]
    assert len(set(ordered)) == 9
    quick = ws.store.quick
    esp = EspHomeProvisioner(hass, ws.entry)
    physical = PhysicalPhoneProvisioner(hass, ws.entry)
    assert esp._directory_accounts("massimo") == (first, second)
    with monkeypatch.context() as patch:
        patch.setattr(ws.runtime, "phone_provisioning", esp)
        patch.setattr(ws.runtime, "physical_phones", physical)
        patch.setattr(esp, "schedule", Mock())
        patch.setattr(physical, "schedule", Mock())
        current = await save(initial, ordered)
        assert [r["key"] for r in current["items"]] == ordered
        assert await view("chiara") == chiara
        assert quick.layout(second) is None
        generation = quick.generation
        assert await save(current, ordered) == current
        failed(await command("set_quick", action="replace", revision=initial["revision"], keys=[]), "phonebook_changed")
        assert quick.generation == generation
        esp.schedule.assert_called_once_with(directory_device="panel")
        physical.schedule.assert_called_once_with({desk["phone_id"]}, eager_start=False)
        physical.schedule.reset_mock()
        esp.schedule.reset_mock()
        before = esp._contact_signature(directory, "massimo")
        await save(chiara, [cell, internal], "chiara")
        after = esp._contact_signature(directory, "massimo")
        assert after[0] == before[0] and after[1] != before[1]
        assert await view() == current
        esp.schedule.assert_called_once_with(directory_device="panel")
        physical.schedule.assert_called_once_with({other["phone_id"]}, eager_start=False)
        patch.setattr(esp, "start", Mock())
        patch.setattr(ws.runtime, "phone_services", PhoneServices(hass, ws.entry))
        try:
            await check_ldap(ws, save, current, ordered)
        finally:
            await ws.runtime.phone_services.async_close()
        # A shared record selected on just one line must not dirty its sibling.
        before = esp._contact_signature(directory, "massimo")
        supplier = next(c for c in ws.store.contacts(ws.source_id) if c.remote_uid == str(size - 7))
        ws.store.apply_delta(ws.source_id, [replace(supplier, name="New supplier name")], [])
        await async_refresh_directory(hass, peers=[])
        after = esp._contact_signature(directory, "massimo")
        assert after[0] != before[0] and after[1] == before[1]

    profile, _ = AssetCatalog().profiles[PROFILE]
    profile["capabilities"].update(clear_keys=True, sparse_keys=True)
    layout = account_layout(hass, ws.entry, desk, profile, desk["quick_keys"])
    assert [(k["slot"], k["function"], k["dial_target"]) for k in layout.resolved] == [
        ("1", "speed_dial", WORK), ("3", "blf", "418")]
    assert [r["key"] for r in layout.overflow] == [cell, *suppliers]
    assert desk["keys"] == [{"slot": "2", "line": "2", "function": "park", "target": "701", "label": "Park"}]
    profile["capabilities"]["sparse_keys"] = False
    assert not key_positions(desk, profile, automatic=True)

    before = quick.snapshot(), quick.generation
    garage, _ = add_account(ws, "garage", extension="489")
    await async_refresh_directory(hass, peers=[])
    assert (quick.snapshot(), quick.generation) == before and quick.layout(garage.subentry_id) is None
    assert not quick_view(hass, garage.subentry_id)["custom"]
    updated = replace(person, name="Daniele Updated", numbers=tuple(reversed(person.numbers)))
    ws.store.apply_delta(ws.source_id, [updated], [])
    await async_refresh_directory(hass, peers=[])
    renamed = await view()
    garage_key = next(r["key"] for r in renamed["items"] if r.get("endpoint_id") == "garage")
    assert [r["key"] for r in renamed["items"]] == [*ordered, garage_key]
    assert renamed["items"][0]["name"] == "Daniele Updated"
    for mode in ("hide", "share"):
        ws.store.set_contact_visibility(ws.source_id, person.id, value=mode, visible_to=())
        await async_refresh_directory(hass, peers=[])
        assert directory.caller_display_name(CELL) == "Daniele Updated"
        current = await view()
        assert [r["key"] for r in current["items"]] == [*([internal, *suppliers] if mode == "hide" else ordered), garage_key]
        assert quick.layout(first).order == tuple(ordered)
        check_routes(hass, directory)
    ws.store.drop_partition(ws.source_id)
    assert quick.layout(first).order == quick.layout(second).order == (internal,)
    hass.config_entries.async_remove_subentry(ws.entry, peer)
    prune_directory_accounts(ws.entry)
    assert quick.layout(first).order == quick.layout(second).order == ()
    await async_refresh_directory(hass, peers=[])
    remaining = await view()
    assert [r["key"] for r in remaining["items"]] == [garage_key]
    auto = await save(remaining, [], action="reset")
    assert not auto["custom"] and quick.layout(first) is None
    assert any(r.get("endpoint_id") == "garage" for r in auto["items"])
    assert quick.layout(second).order == ()
