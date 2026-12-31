"""The admin-only websocket commands behind the Contacts panel."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry

from .test_automation_originate_ha import lab as lab
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_contact_book_directory_ha import manual, remote

pytestmark = pytest.mark.ha

PREFIX = "voip_stack/contacts/"
SECRET = "hunter2-secret"
USER = "alice-login"
URL = "https://dav.example.org/dav/secret-path/"


def row(contact_id, name, **fields):
    return {"id": contact_id, "name": name, "extension": "", "address": "", "sip_uri": "",
            "number": "", "port": 0, "enabled": True, "ha_bridge": False, "metadata": {}, **fields}


class FakeSync:
    """The sync manager's public surface, without a network."""

    def __init__(self, store):
        from custom_components.voip_stack.ha.contacts.sync import SourceStatus

        self.store = store
        self.status_type = SourceStatus
        self.calls = []
        self.reconciles = 0
        self.known = set()

    def status(self):
        return {sid: self.status_type(sid, "idle", None, "", len(self.store.contacts(sid)), None)
                for sid in self.known}

    async def async_sync_now(self, source_id):
        self.calls.append(source_id)
        if source_id not in self.known:
            raise KeyError(source_id)
        return self.status_type(source_id, "error", None, "auth HTTP 401", 0, None)

    async def async_reconcile_entry(self, **_kwargs):
        self.reconciles += 1
        return False


def add_source(ws, title, **fields):
    data = {"provider": "carddav", "url": URL, "username": USER, "password": SECRET,
            "collections": [URL + "family/"], "verify_tls": True, "allow_http": False,
            "interval_minutes": 30, "enabled": True, "share_mode": "caller_id_only",
            "share_categories": [], "precedence": 0, **fields}
    sub = ConfigSubentry(subentry_type="address_book", title=title,
                         unique_id=f"address_book:{title}", data=data)
    ws.hass.config_entries.async_add_subentry(ws.entry, sub)
    ws.runtime.contact_sync.known.add(sub.subentry_id)
    return sub.subentry_id


@pytest.fixture
async def ws(hass, book_lab, hass_ws_client):
    """The book lab behind a live websocket: an admin client and a fake sync manager."""
    from custom_components.voip_stack.ha.composition.contact_commands import async_register_contact_websocket

    book_lab.entry.mock_state(hass, ConfigEntryState.LOADED)
    book_lab.runtime.contact_sync = FakeSync(book_lab.store)
    book_lab.runtime.contact_sync.known.add(book_lab.source_id)
    book_lab.writes = []
    book_lab.store.subscribe(lambda: book_lab.writes.append(1))
    client = await hass_ws_client(hass)
    async_register_contact_websocket(hass)
    book_lab.client = client

    async def call(command, **payload):
        await client.send_json_auto_id({"type": PREFIX + command, **payload})
        return await client.receive_json()

    book_lab.call = call
    return book_lab


def ok(response):
    assert response["success"], response
    return response["result"]


def failed(response, code):
    assert not response["success"], response
    assert response["error"]["code"] == code, response
    return response["error"]


async def test_non_admin_rejected(hass, ws, hass_ws_client, hass_read_only_access_token):
    ws.store.upsert_manual([manual("keep", "Keep", "+9613000001")])
    client = await hass_ws_client(hass, hass_read_only_access_token)
    requests = {
        "list": {}, "save": {"contact": {"name": "X", "numbers": ["1"]}}, "delete": {"ids": ["keep"]},
        "set_share": {"contact_id": "keep", "value": "hide"}, "import_preview": {"format": "vcf", "content": ""},
        "import_commit": {"contacts": [], "mode": "replace"}, "sources": {}, "sync_now": {"source_id": ws.source_id},
        "reorder_sources": {"source_ids": [ws.source_id]}, "settings": {"esp_reserve": 0},
        "set_photo": {"contact_id": "keep", "data": None},
    }
    for kind, payload in requests.items():
        await client.send_json_auto_id({"type": PREFIX + kind, **payload})
        failed(await client.receive_json(), "unauthorized")
    assert [c.id for c in ws.store.contacts()] == ["keep"]
    assert ws.store.settings().esp_reserve == 8
    assert ws.runtime.contact_sync.calls == []


async def test_unknown_or_unloaded_entry(hass, ws):
    failed(await ws.call("list", entry_id="nope"), "not_loaded")
    ws.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    failed(await ws.call("list"), "not_loaded")
    failed(await ws.call("list", entry_id=ws.entry.entry_id), "not_loaded")


async def test_list_unifies_directory_and_native_contacts(hass, ws):
    """Two native contacts appear once among all twelve PBX destinations."""
    from collections import Counter

    from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
    from custom_components.voip_stack.ha.configuration.const import CONF_ASSIST_ENDPOINT_ENABLED, CONF_ASSIST_EXTENSION
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory

    for index in range(5):
        name = f"Office {index}"
        hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
            subentry_type="phone", title=name, unique_id=f"phone:office-{index}",
            data={"name": name, "kind": "sip_account", "username": f"desk{index}", "password": SECRET,
                  "username_source": "user", "extension": str(480 + index)}))
    for kind, name, extension in (("ring", "Reception", "700"), ("queue", "Support", "710")):
        data = normalize_group_data({"kind": kind, "name": name, "extension": extension, "members": ["bedroom0"]})
        hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
            subentry_type="group", title=name, unique_id="group:" + data["group_id"], data=data))
    for data in (
        row("welcome", "IVR", ha_bridge=True, metadata={"virtual_endpoint": "automation", "automation_timeout": 30}),
        row("speaker", "Speaker", extension="104", ha_bridge=True,
            metadata={"virtual_endpoint": "media", "media_target": "media.kitchen"}),
    ):
        hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
            subentry_type="contact", title=data["name"], unique_id="contact:" + data["id"], data=data))
    sync_registry_from_entry(hass, ws.entry)
    ws.runtime.queues = QueueManager(hass, ws.entry)
    ws.runtime.assist_config.update({CONF_ASSIST_ENDPOINT_ENABLED: True, CONF_ASSIST_EXTENSION: "666"})
    snapshot = await async_refresh_directory(hass, peers=[])
    assert len(snapshot) == 12

    listing = ok(await ws.call("list"))
    assert listing["total"] == len(listing["items"]) == 12
    panel = ok(await ws.call("list", include_quick=True, limit=1))
    assert panel["categories"] == {"all": 12, "extensions": 7, "groups": 2, "automations": 1, "services": 2}
    groups = ok(await ws.call("list", include_quick=True, category="groups"))
    assert groups["categories"] == panel["categories"]
    services = ok(await ws.call("list", include_quick=True, category="all_services"))
    assert services["total"] == 5
    assert set(services["kinds"]) == {item["kind"] for item in services["items"]}
    assert {item["kind"] for item in groups["items"]} == {"ring_group", "queue"}
    assert ok(await ws.call("export", format="json", category="groups"))["count"] == 2
    assert ok(await ws.call("list", include_quick=True, kind="queue"))["total"] == 1
    assert ok(await ws.call("list", include_quick=True, query="Speaker"))["categories"] == {"all": 1, "services": 1}
    items = {item["display_name"]: item for item in listing["items"]}
    assert Counter(item["kind"] for item in items.values()) == {
        "sip_account": 7, "queue": 1, "ring_group": 1, "assist": 1, "media": 1, "automation": 1}
    owners = {s.title: s.subentry_id for s in ws.entry.subentries.values()}
    for name, item in items.items():
        assert item["source_id"] == ("subentry" if name in {"IVR", "Speaker"} else "directory")
        assert item.get("subentry_id") == owners.get(name)
        assert item.get("editor_title") == (name if name in owners else None)
        assert item["shared"] and item["enabled"] and not item["duplicate_of"]
    assert items["Assist"]["extension"] == "666"
    assert items["Office 0"]["extension"] == "480"
    assert items["Speaker"]["extension"] == "104"
    for name, user in (("Office 0", "desk0"), ("bedroom0", "bedroom0"), ("IVR", "IVR"),
                       ("Speaker", "104"), ("Reception", "700"), ("Support", "710"), ("Assist", "666")):
        assert items[name]["sip_uris"] == [f"sip:{user}@127.0.0.1:{ws.runtime.transport_config['sip_port']}"]
    for private in (SECRET, "sip_contacts", "media.kitchen", "metadata", "device_id"):
        assert private not in json.dumps(listing)
    assert ok(await ws.call("list", query="104")) == {"total": 1, "items": [items["Speaker"]]}
    assert ok(await ws.call("list", query="480", kind="sip_account", shared=True))["items"] == [items["Office 0"]]
    assert ok(await ws.call("list", source_id="directory"))["total"] == 10
    assert ok(await ws.call("list", source_id="internal"))["items"] == listing["items"]
    assert ok(await ws.call("export", format="json", source_id="internal"))["count"] == 12
    assert ok(await ws.call("list", source_id="subentry", kind="automation"))["items"] == [items["IVR"]]
    assert ok(await ws.call("list", kind="queue", query="104"))["total"] == 0
    assert ok(await ws.call("list", kind="sip_account", offset=6, limit=1)) == {
        "total": 7, "items": [items["Office 4"]]}
    assert ok(await ws.call("sources"))["esp"] == {
        "internal": 12, "reserve": 8, "budget": 44, "shared": 0, "left_out": []}
    failed(await ws.call("save", contact=items["Office 0"]), "not_address_book")
    assert ok(await ws.call("delete", ids=[items["Office 0"]["id"]])) == {"removed": 0}
    failed(await ws.call("set_share", contact_id=items["Office 0"]["id"], value="hide"), "not_found")
    assert ws.store.contacts() == () and ws.runtime.directory.snapshot() == snapshot


async def test_list_paging_and_filters(hass, ws):
    ws.store.upsert_manual([manual(f"m{i:03d}", "Zebra" if i == 0 else f"Person {i:03d}", f"+96131{i:05d}") for i in range(250)])
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, f"r{i}", f"Remote {i}", f"+96171{i:05d}")
                                              for i in range(3)])
    ws.hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Doorbell", unique_id="contact:Doorbell",
        data=row("Doorbell", "Doorbell", sip_uri="sip:8001@192.0.2.20", metadata={"sip_profile": "dahua"})))
    ws.hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Auto", unique_id="contact:Auto",
        data=row("Auto", "Auto", ha_bridge=True,
                 metadata={"virtual_endpoint": "automation", "automation_timeout": 30})))

    everything = ok(await ws.call("list", offset=0, limit=500))
    assert everything["total"] == len(everything["items"]) == 258
    assert [(item["kind"], item["id"]) for item in everything["items"] if item["source_id"] == "directory"] == [
        ("sip_account", "bedroom0"), ("sip_account", "bedroom1"), ("automation", "Wakeup-Caller")]
    page = ok(await ws.call("list", offset=100, limit=50))
    # "Zebra" (m000) sorts last, so the page starts one contact later.
    assert page["total"] == 258 and [i["id"] for i in page["items"]] == [f"m{i:03d}" for i in range(101, 151)]
    first = page["items"][0]
    assert first["display_name"] == "Person 101" and first["shared"] is True
    assert first["kind"] == "address_book" and first["source_id"] == "manual"
    assert first["duplicate_of"] == "" and first["numbers"][0]["raw"] == "+9613100101"

    remote_only = ok(await ws.call("list", source_id=ws.source_id))
    assert remote_only["total"] == 3 and all(not i["shared"] for i in remote_only["items"])
    assert ok(await ws.call("list", shared=False))["total"] == 3  # the remote contacts only
    shared = ok(await ws.call("list", shared=True, limit=500))
    assert shared["total"] == 255
    assert {i["kind"] for i in shared["items"]} == {"address_book", "sip_device", "automation", "sip_account"}
    devices = {i["id"]: i for i in ok(await ws.call("list", source_id="subentry"))["items"]}
    assert devices["Doorbell"]["kind"] == "sip_device" and devices["Auto"]["kind"] == "automation"
    assert devices["Doorbell"]["subentry_id"] in ws.entry.subentries
    assert [i["id"] for i in ok(await ws.call("list", query="zebra"))["items"]] == ["m000"]
    assert ok(await ws.call("list", query="96171"))["total"] == 3
    failed(await ws.call("list", limit=501), "invalid_format")
    failed(await ws.call("list", offset=-1), "invalid_format")


async def test_list_shows_disabled_manual_contacts_and_duplicates(hass, ws):
    from dataclasses import replace

    ws.store.upsert_manual([
        replace(manual("a", "Alice", "+9613123456"), enabled=False),
        manual("b", "alice", "+9613999999"),
        manual("c", "Carol", "03123456"),
    ])
    items = {i["id"]: i for i in ok(await ws.call("list"))["items"]}
    assert set(items) == {"a", "b", "c", "bedroom0", "bedroom1", "Wakeup-Caller"}
    assert items["a"]["enabled"] is False and items["a"]["shared"] is False
    assert items["a"]["duplicate_of"] in {"b", "c"}  # same name as b, same number as c
    assert items["b"]["duplicate_of"] == "a"
    assert items["c"]["duplicate_of"] == "a"


async def test_list_preserves_contact_owners_alongside_paging_and_conference(hass, photo_ws):
    from dataclasses import replace

    from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group
    from custom_components.voip_stack.ha.contacts.projection import remote_roster_entry
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.roster import parse_roster_json

    ws = photo_ws
    ws.store.upsert_manual([
        replace(manual("off", "Disabled", "+9613123456"), enabled=False),
        replace(manual("hidden", "Private", "+9613999999"), share_override="hide"),
        replace(manual("visible", "External"), sip_uris=("sip:office@example.org",)),
    ])
    synced = remote(ws.source_id, "remote", "bedroom0", "+9613666666")
    ws.store.replace_partition(ws.source_id, [synced])
    ws.store.set_share_override(synced.id, "share")
    pid = await ws.runtime.contact_photos.async_store(__import__("base64").b64decode(png_b64("green")))
    ws.store.set_fallback_photos({("sip_account", "bedroom1"): pid})
    for data in (
        row("gate", "Gate", extension="215", sip_uri="sip:outside@192.0.2.27", metadata={"sip_profile": "dahua"}),
        row("guest", "Guest", extension="216", number="+9613888888"),
    ):
        hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
            subentry_type="contact", title=data["name"] + " editor", unique_id="contact:" + data["id"], data=data))
    add_conference(ws, "bedroom0", "bedroom1")
    paging = normalize_paging_group({"name": "All floors", "members": ["bedroom0"], "timeout": 30,
                                     "extension": "228", "enabled": False})
    hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="paging", title="Floors editor", unique_id="paging:" + paging["paging_group_id"], data=paging))
    await async_refresh_directory(hass, peers=[])
    # A synced presentation record has a different LDAP uid from the stored contact.
    ws.runtime.directory.upsert(parse_roster_json([remote_roster_entry(synced)])[0])

    result = ok(await ws.call("list"))
    items = {item["id"]: item for item in result["items"]}
    assert result["total"] == len(items) == 10
    assert {item["id"] for item in result["items"] if item["source_id"] == "manual"} == {"off", "hidden", "visible"}
    assert items["visible"]["sip_uris"] == ["sip:office@example.org"]
    assert items[synced.id]["source_id"] == ws.source_id and items[synced.id]["shared"]
    assert items["gate"]["kind"] == "sip_device" and items["gate"]["editor_title"] == "Gate editor"
    assert items["gate"]["sip_uris"] == [f"sip:215@127.0.0.1:{ws.runtime.transport_config['sip_port']}"]
    assert items["guest"]["kind"] == "native" and items["guest"]["numbers"][0]["raw"] == "+9613888888"
    assert items["bedroom1"]["photo_url"] == photo_url(ws, pid)
    assert items["bedroom0"]["duplicate_of"] == synced.id
    assert ok(await ws.call("list", source_id=ws.source_id))["items"][0]["duplicate_of"] == "bedroom0"
    conference, = ok(await ws.call("list", kind="conference"))["items"]
    assert conference["editor_title"] == "Staff" and conference["shared"]
    group, = ok(await ws.call("list", kind="paging", shared=False))["items"]
    assert group["editor_title"] == "Floors editor" and not group["enabled"]
    assert {i["id"] for i in ok(await ws.call("list", shared=False))["items"]} == {"off", "hidden", group["id"]}
    assert "192.0.2.27" not in json.dumps(result)


async def test_list_keeps_destinations_when_editor_or_pbx_address_is_unavailable(hass, ws):
    account = next(s for s in ws.entry.subentries.values() if s.title == "bedroom0")
    hass.config_entries.async_update_subentry(ws.entry, account, data={**account.data, "endpoint_id": "mismatch"})
    ws.runtime.transport_config["advertise_host"] = "invalid host"
    items = {item["id"]: item for item in ok(await ws.call("list"))["items"]}
    assert set(items) == {"bedroom0", "bedroom1", "Wakeup-Caller"}
    assert "subentry_id" not in items["bedroom0"] and "editor_title" not in items["bedroom0"]
    assert items["bedroom1"]["editor_title"] == "bedroom1"
    assert all(not item["sip_uris"] for item in items.values())


async def test_list_uses_public_directory_categories_even_for_older_rows(ws):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    ws.runtime.directory.replace([
        RosterEntry("Office", metadata={"endpoint_kind": "group"}),
        RosterEntry("Manager", metadata={"endpoint_kind": "service"}),
        RosterEntry("Menu", metadata={"endpoint_kind": "service", "virtual_endpoint": "automation"}),
        RosterEntry("Staff", metadata={"endpoint_kind": "group", "group_type": "ring", "members": ["Office"]}),
    ])
    rows = ok(await ws.call("list", source_id="internal"))["items"]
    assert {row["name"]: row["kind"] for row in rows} == {
        "Office": "group", "Manager": "service", "Menu": "automation", "Staff": "ring_group",
    }


async def test_save_creates_and_updates(hass, ws):
    saved = ok(await ws.call("save", contact={
        "name": "Pizza Place", "numbers": [{"raw": "03 555 111", "label": "work"}, "+9613555222"],
        "categories": ["food"], "organization": "Pizza Inc"}))["contact"]
    assert saved["id"] == "pizza_place" and saved["source_id"] == "manual"
    assert [n["preferred"] for n in saved["numbers"]] == [False, False]  # Nobody chose a default.
    assert saved["numbers"][0]["e164"] == "+9613555111" and saved["categories"] == ["food"]
    assert saved["organization"] == "Pizza Inc"
    assert ws.store.contacts("manual")[0] == __import__(
        "custom_components.voip_stack.pbx.contacts.model", fromlist=["Contact"]).Contact.from_dict(saved)
    # A second contact with the same name would shadow the first one's route.
    failed(await ws.call("save", contact={"name": "Pizza-Place", "numbers": ["+9613555333"]}), "namespace_conflict")
    updated = ok(await ws.call("save", contact={"id": "pizza_place", "name": "Pizza Palace",
                                                "numbers": ["+9613555111"], "enabled": False}))["contact"]
    assert updated["id"] == "pizza_place" and updated["name"] == "Pizza Palace" and updated["enabled"] is False
    ok(await ws.call("save", contact={"name": "Burger Barn", "numbers": ["+9613555333"]}))
    assert [c.name for c in ws.store.contacts("manual")] == ["Pizza Palace", "Burger Barn"]
    assert len(ws.writes) == 3


async def test_save_rejects_namespace_conflict(hass, ws, monkeypatch):
    from custom_components.voip_stack.ha.services import phonebook_services

    monkeypatch.setattr(phonebook_services, "_runtime_route_mappings",
                        lambda _hass: [{"id": "alice", "name": "Alice", "extension": "101", "username": "alice"}])
    error = failed(await ws.call("save", contact={"name": "Bob", "extension": "101", "numbers": ["+9613000002"]}),
                   "namespace_conflict")
    assert "conflicts" in error["message"]
    assert error["translation_placeholders"] == {"field": "Extension", "value": "101", "kind": "SIP account", "owner": "Alice"}
    assert ws.store.contacts() == ()
    ok(await ws.call("save", contact={"name": "Bob", "extension": "102", "numbers": ["+9613000002"]}))


async def test_save_rejects_non_address_book_and_read_only_ids(hass, ws):
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, "r1", "Remote", "+9613000009")])
    ws.hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Doorbell", unique_id="contact:Doorbell",
        data=row("Doorbell", "Doorbell", sip_uri="sip:8001@192.0.2.20")))
    for contact in (
        {"name": "Phone", "numbers": ["+9613000001"], "address": "192.0.2.5", "port": 5060},
        {"name": "Bridge", "numbers": ["+9613000001"], "ha_bridge": True},
        {"name": "Auto", "numbers": ["+9613000001"], "metadata": {"virtual_endpoint": "automation"}},
        {"name": "Remote copy", "numbers": ["+9613000001"], "source_id": ws.source_id},
        {"id": f"{ws.source_id}:r1", "name": "Hijack", "numbers": ["+9613000001"]},
        {"id": "Doorbell", "name": "Hijack", "numbers": ["+9613000001"]},
    ):
        failed(await ws.call("save", contact=contact), "not_address_book")
    failed(await ws.call("save", contact={"name": "", "numbers": ["+9613000001"]}), "invalid_contact")
    failed(await ws.call("save", contact={"name": "Empty"}), "invalid_contact")
    failed(await ws.call("save", contact={"name": "Bad", "numbers": ["+96", 5]}), "invalid_contact")
    failed(await ws.call("save", contact={"name": "Bad", "numbers": ["1"], "share_override": "maybe"}), "invalid_contact")
    assert ws.store.contacts("manual") == ()


async def test_delete_and_set_share(hass, ws):
    ws.store.upsert_manual([manual(f"m{i}", f"M{i}", f"+961300000{i}") for i in range(4)])
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, "r1", "Remote", "+9613000009")])
    ws.writes.clear()
    assert ok(await ws.call("delete", ids=["m0", "m1", "missing", f"{ws.source_id}:r1"])) == {"removed": 2}
    assert len(ws.writes) == 1
    assert {c.id for c in ws.store.contacts()} == {"m2", "m3", f"{ws.source_id}:r1"}

    assert ok(await ws.call("set_share", contact_id="m2", value="hide")) == {}
    assert ok(await ws.call("set_share", contact_id=f"{ws.source_id}:r1", value="share")) == {}
    shared = {c.id for c in ws.runtime.directory.contact_book.shared()}
    assert shared == {"m3", f"{ws.source_id}:r1"}
    failed(await ws.call("set_share", contact_id="ghost", value="share"), "not_found")
    failed(await ws.call("set_share", contact_id="m2", value="maybe"), "invalid_format")


VCF = """BEGIN:VCARD
VERSION:3.0
UID:u-new
FN:New Person
TEL;TYPE=CELL:+9613111111
END:VCARD
BEGIN:VCARD
VERSION:3.0
UID:u-old
FN:Old Name Renamed
TEL:+9613222222
CATEGORIES:friends
END:VCARD
BEGIN:VCARD
VERSION:3.0
FN
END:VCARD
BEGIN:VCARD
UID:broken
"""


async def test_import_preview_and_merge(hass, ws):
    from dataclasses import replace

    ws.store.upsert_manual([
        replace(manual("old1", "Old Name", "+9613222222"), remote_uid="u-old", share_override="hide"),
        manual("other", "Other", "+9613444444"),
    ])
    ws.writes.clear()
    preview = ok(await ws.call("import_preview", format="vcf", content=VCF))
    assert [c["name"] for c in preview["contacts"]] == ["New Person", "Old Name Renamed"]
    assert [(d["incoming"]["name"], d["existing_id"]) for d in preview["duplicates"]] == [("Old Name Renamed", "old1")]
    assert preview["errors"] and all(isinstance(e, str) for e in preview["errors"])
    assert all(c["source_id"] == "manual" for c in preview["contacts"])
    assert len(ws.writes) == 0  # a preview never writes

    result = ok(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"))
    assert result == {"added": 1, "updated": 1, "removed": 0, "skipped": []}
    assert preview["conflicts"] == []
    assert len(ws.writes) == 1
    stored = {c.id: c for c in ws.store.contacts("manual")}
    assert set(stored) == {"old1", "other", "u-new"}
    assert stored["old1"].name == "Old Name Renamed" and stored["old1"].categories == {"friends"}
    assert stored["old1"].share_override == "hide"  # an import never undoes the admin's override
    assert stored["u-new"].numbers[0].e164 == "+9613111111"


async def test_import_merge_matches_name_plus_number(hass, ws):
    ws.store.upsert_manual([manual("casey", "Casey Name", "+9613333333"), manual("x", "Other Person", "+9613777777")])
    csv_text = "Name,Mobile Phone\nCASEY name,03 333 333\nCasey Other,03 444 444\n"
    preview = ok(await ws.call("import_preview", format="csv", content=csv_text))
    assert [d["existing_id"] for d in preview["duplicates"]] == ["casey"]
    assert preview["conflicts"] == []  # merging into a stored contact is not a conflict with it
    result = ok(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"))
    assert result == {"added": 1, "updated": 1, "removed": 0, "skipped": []}
    assert {c.name for c in ws.store.contacts("manual")} == {"CASEY name", "Other Person", "Casey Other"}


async def test_import_replace_keeps_subentry_contacts(hass, ws):
    ws.store.upsert_manual([manual("gone1", "Gone One", "+9613000001"), manual("gone2", "Gone Two", "+9613000002")])
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, "r1", "Remote", "+9613000009")])
    ws.hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Doorbell", unique_id="contact:Doorbell",
        data=row("Doorbell", "Doorbell", sip_uri="sip:8001@192.0.2.20")))
    preview = ok(await ws.call("import_preview", format="vcf", content=VCF))
    ws.writes.clear()
    result = ok(await ws.call("import_commit", contacts=preview["contacts"], mode="replace"))
    assert result == {"added": 2, "updated": 0, "removed": 2, "skipped": []}
    assert len(ws.writes) == 1
    assert {c.id for c in ws.store.contacts("manual")} == {"u-new", "u-old"}
    assert [c.id for c in ws.store.contacts(ws.source_id)] == [f"{ws.source_id}:r1"]
    assert "Doorbell" in {s.title for s in ws.entry.subentries.values()}
    listing = ok(await ws.call("list", source_id="subentry"))
    assert [i["id"] for i in listing["items"]] == ["Doorbell"]


async def test_import_commit_makes_ids_unique_and_rejects_bad_rows(hass, ws):
    ws.hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Doorbell", unique_id="contact:Doorbell",
        data=row("Doorbell", "Doorbell", sip_uri="sip:8001@192.0.2.20")))
    incoming = [manual("Doorbell", "Imported Bell", "+9613000005").to_dict(),
                manual("dup", "Dup A", "+9613000006").to_dict(), manual("dup", "Dup B", "+9613000007").to_dict()]
    ok(await ws.call("import_commit", contacts=incoming, mode="merge"))
    assert sorted(c.id for c in ws.store.contacts("manual")) == ["Doorbell~2", "dup", "dup~2"]
    failed(await ws.call("import_commit", contacts=[{"id": "x"}], mode="merge"), "invalid_contact")
    failed(await ws.call("import_commit", contacts=[], mode="wipe"), "invalid_format")


async def test_import_too_large(hass, ws, monkeypatch):
    from custom_components.voip_stack.ha.contacts import websocket

    assert websocket.MAX_IMPORT_BYTES == 3 * 1024 * 1024
    monkeypatch.setattr(websocket, "MAX_IMPORT_BYTES", 40)
    failed(await ws.call("import_preview", format="vcf", content=VCF), "content_too_large")
    failed(await ws.call("import_preview", format="vcf", content="é" * 21), "content_too_large")
    ok(await ws.call("import_preview", format="vcf", content="é" * 20))


async def test_sources_never_return_password(hass, ws):
    ws.hass.config_entries.async_update_subentry(
        ws.entry, ws.entry.subentries[ws.source_id], title="Family",
        data={"provider": "carddav", "url": URL, "username": USER, "password": SECRET,
              "collections": [URL + "family/"], "share_mode": "categories", "share_categories": ["vip"],
              "interval_minutes": 30, "enabled": True, "precedence": 4})
    other = add_source(ws, "Work", precedence=1, enabled=False)
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, "r1", "Remote", "+9613000009")])
    response = await ws.call("sources")
    text = json.dumps(response)
    for secret in (SECRET, USER, "secret-path"):
        assert secret not in text
    result = ok(response)
    by_id = {s["id"]: s for s in result["sources"]}
    assert [s["id"] for s in result["sources"]] == [other, ws.source_id]  # precedence order
    family = by_id[ws.source_id]
    assert family["title"] == "Family" and family["host"] == "dav.example.org"
    assert family["collections"] == ["family"] and family["share_mode"] == "categories"
    assert family["share_categories"] == ["vip"] and family["interval_minutes"] == 30
    assert family["enabled"] is True and family["precedence"] == 4
    assert family["status"]["state"] == "idle" and family["status"]["count"] == 1
    assert family["status"]["last_success"] is None and family["status"]["last_error"] == ""
    assert by_id[other]["enabled"] is False
    assert result["settings"] == {"home_region": "LB", "esp_reserve": 8}


async def test_sync_now(hass, ws):
    result = ok(await ws.call("sync_now", source_id=ws.source_id))
    assert result["status"]["state"] == "error" and result["status"]["last_error"] == "auth HTTP 401"
    assert result["status"]["source_id"] == ws.source_id
    assert ws.runtime.contact_sync.calls == [ws.source_id]
    failed(await ws.call("sync_now", source_id="ghost"), "unknown_source")
    ws.runtime.contact_sync = None
    failed(await ws.call("sync_now", source_id=ws.source_id), "not_loaded")


async def test_reorder_sources_rewrites_precedence_and_rebuilds_once(hass, ws, monkeypatch):
    from custom_components.voip_stack.ha.contacts import runtime as contacts_runtime
    from custom_components.voip_stack.ha.contacts.sync import address_book_signature, async_apply_address_book_update

    first = ws.source_id
    second = add_source(ws, "Second", precedence=1)
    third = add_source(ws, "Third", precedence=2)
    ws.runtime.entry_address_book_signature = address_book_signature(ws.entry)
    rebuilds = []
    original = contacts_runtime.async_rebuild_contacts
    monkeypatch.setattr(contacts_runtime, "async_rebuild_contacts",
                        lambda *args: (rebuilds.append(1), original(*args))[1])
    ws.entry.add_update_listener(lambda hass_, entry_: async_apply_address_book_update(hass_, entry_, ws.runtime))

    assert ok(await ws.call("reorder_sources", source_ids=[third, first, second])) == {}
    await hass.async_block_till_done()
    precedence = {s.subentry_id: s.data["precedence"] for s in ws.entry.subentries.values()
                  if s.subentry_type == "address_book"}
    assert precedence == {third: 0, first: 1, second: 2}
    assert ws.entry.subentries[second].data["password"] == SECRET  # only precedence changes
    assert len(rebuilds) == 1 and ws.runtime.contact_sync.reconciles == 1
    assert [s["id"] for s in ok(await ws.call("sources"))["sources"]] == [third, first, second]

    # A partial list keeps the unlisted sources after the listed ones, in their old order.
    ok(await ws.call("reorder_sources", source_ids=[second]))
    await hass.async_block_till_done()
    assert [s["id"] for s in ok(await ws.call("sources"))["sources"]] == [second, third, first]
    before = len(rebuilds)
    ok(await ws.call("reorder_sources", source_ids=[second, third, first]))  # no change, no update
    await hass.async_block_till_done()
    assert len(rebuilds) == before
    failed(await ws.call("reorder_sources", source_ids=[second, "ghost"]), "unknown_source")
    failed(await ws.call("reorder_sources", source_ids=[ws.entry.entry_id]), "unknown_source")


async def test_settings(hass, ws):
    assert ok(await ws.call("settings")) == {"settings": {"home_region": "LB", "esp_reserve": 8}}
    assert ok(await ws.call("settings", home_region="fr", esp_reserve=0)) == {
        "settings": {"home_region": "FR", "esp_reserve": 0}}
    assert ws.store.settings().esp_reserve == 0
    failed(await ws.call("settings", esp_reserve=57), "invalid_settings")
    failed(await ws.call("settings", home_region="ZZ"), "invalid_settings")
    failed(await ws.call("settings", esp_reserve=True), "invalid_settings")
    assert ws.store.settings().home_region == "FR"


def internal(count):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    return [RosterEntry(f"u{i}", name=f"User {i}", extension=f"2{i:02d}") for i in range(count)]


async def test_esp_stats_and_warnings(hass, ws):
    from custom_components.voip_stack.ha.contacts.runtime import ldap_internal_count

    directory = ws.runtime.directory
    directory.replace(internal(50))
    ws.store.upsert_manual([manual(f"c{i:02d}", f"Contact {i:02d}", f"+961300{i:04d}") for i in range(10)])
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, "r1", "Zed Remote", "+9617000001")])
    ws.store.set_share_override(f"{ws.source_id}:r1", "share")
    assert ldap_internal_count(ws.runtime) == 50
    # The ESP scroll list contains quick dial entries. A new synced contact is
    # searchable on the desk phone before it takes a slot in that list.
    before = ok(await ws.call("sources"))
    assert before["shared_count"] == 11 and before["esp"]["shared"] == 10
    ws.store.set_presentation([(ws.source_id, f"{ws.source_id}:r1")], quick_dial=True, ringtone_id=None)

    result = ok(await ws.call("sources"))
    assert result["shared_count"] == 11 and "warnings" in result and result["warnings"] == []
    assert result["esp"] == {"internal": 50, "reserve": 8, "budget": 6, "shared": 11,
                             "left_out": ["c06", "c07", "c08", "c09", f"{ws.source_id}:r1"]}

    ok(await ws.call("settings", esp_reserve=0))
    assert ok(await ws.call("sources"))["esp"]["budget"] == 14
    assert ok(await ws.call("sources"))["esp"]["left_out"] == []

    directory.replace(internal(60))
    result = ok(await ws.call("sources"))
    assert result["esp"]["budget"] == 4 and result["esp"]["left_out"][0] == "c04"
    ok(await ws.call("settings", esp_reserve=8))
    result = ok(await ws.call("sources"))
    assert result["esp"]["budget"] == 0 and len(result["esp"]["left_out"]) == 11
    assert result["warnings"] == ["esp_budget_exhausted"]

    ws.store.upsert_manual([manual(f"d{i:03d}", f"Bulk {i:03d}", f"+961310{i:04d}") for i in range(250)])
    result = ok(await ws.call("sources"))
    assert result["shared_count"] == 261
    assert result["warnings"] == ["desk_phone_result_limit", "esp_budget_exhausted"]


async def test_esp_left_out_matches_ldap_selection(hass, ws):
    """The panel's budget and left-out ids are the LDAP server's own selection."""
    from dataclasses import replace

    from custom_components.voip_stack.ha.contacts.projection import is_publishable
    from custom_components.voip_stack.pbx.contacts.book import esp_contact_budget

    ws.runtime.directory.replace(internal(40))
    contacts = [manual(f"c{i:02d}", f"Contact {i:02d}", f"+961300{i:04d}") for i in range(30)]
    contacts.append(manual("nonumber", "Aaa Nothing"))
    contacts.append(replace(manual("hidden", "Hidden One", "+9613999000"), share_override="hide"))
    ws.store.upsert_manual(contacts)
    book = ws.runtime.directory.contact_book
    ranked = [c.id for c in book.shared() if c.source_id == "manual" or is_publishable(c)]
    result = ok(await ws.call("sources"))["esp"]
    assert result["budget"] == esp_contact_budget(40, 8) == 16
    assert "hidden" not in ranked and result["internal"] == 40
    assert result["left_out"] == ranked[16:] and "hidden" not in result["left_out"]
    assert result["shared"] == len(ranked) == 31  # 30 numbered + "nonumber"; the hidden one is not offered


async def test_shared_setup_installs_the_contact_commands(hass, monkeypatch):
    from unittest.mock import Mock

    from custom_components.voip_stack.ha.composition import integration
    from custom_components.voip_stack.ha.composition import sip_capture as sip_capture_service
    from custom_components.voip_stack.ha.web import audio_ws_view, mailbox_api

    from .support.ha_frontend import prepare_frontend_dependency

    prepare_frontend_dependency(hass)
    hass.http = Mock(async_register_static_paths=AsyncMock())
    hass.data["lovelace"] = SimpleNamespace(resource_mode="yaml", resources=None)
    installed = Mock()
    monkeypatch.setattr(integration, "async_register_contact_websocket", installed)
    monkeypatch.setattr(integration, "_async_register_services", AsyncMock())
    monkeypatch.setattr(integration, "async_register_websocket_api", Mock())
    monkeypatch.setattr(integration, "_register_esp_state_event_bridge", Mock())
    monkeypatch.setattr(integration, "_get_transport_config", lambda _: {})
    monkeypatch.setattr(audio_ws_view, "async_register_audio_ws_view", Mock())
    monkeypatch.setattr(mailbox_api, "async_register_mailbox_api", Mock())
    monkeypatch.setattr(sip_capture_service, "async_register_sip_capture", AsyncMock())
    await integration._async_setup_shared(hass)
    installed.assert_called_once_with(hass)


def vcf(*cards):
    """cards: (uid, name, number)."""
    return "".join(f"BEGIN:VCARD\nVERSION:3.0\nUID:{uid}\nFN:{name}\nTEL:{number}\nEND:VCARD\n"
                   for uid, name, number in cards)


async def test_import_name_colliding_with_an_account(hass, ws):
    ws.store.upsert_manual([manual("keep", "Keep", "+9613000001")])
    ws.writes.clear()
    content = vcf(("u1", "Fine Person", "+9613111111"), ("u2", "bedroom0", "+9613222222"))
    preview = ok(await ws.call("import_preview", format="vcf", content=content))
    assert preview["conflicts"] == [{"incoming": "u2", "name": "bedroom0", "field": "name", "with": "bedroom0"}]
    assert len(preview["contacts"]) == 2  # the panel still shows the conflicting one

    error = failed(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"), "namespace_conflict")
    assert "bedroom0" in error["message"] and "name" in error["message"]
    assert [c.id for c in ws.store.contacts("manual")] == ["keep"] and ws.writes == []

    result = ok(await ws.call("import_commit", contacts=preview["contacts"], mode="merge", skip_conflicts=True))
    assert result == {"added": 1, "updated": 0, "removed": 0, "skipped": ["bedroom0"]}
    assert len(ws.writes) == 1  # skipping the bad one still commits the rest in ONE write
    assert {c.id for c in ws.store.contacts("manual")} == {"keep", "u1"}
    replaced = ok(await ws.call("import_commit", contacts=preview["contacts"], mode="replace", skip_conflicts=True))
    assert replaced == {"added": 1, "updated": 0, "removed": 2, "skipped": ["bedroom0"]}
    assert [c.id for c in ws.store.contacts("manual")] == ["u1"]


async def test_import_numbers_shared_in_file_and_with_existing(hass, ws):
    ws.store.upsert_manual([manual("existing", "Existing", "+9613555555")])
    content = vcf(("a", "Alpha", "+9613666666"), ("b", "Bravo", "+9613666666"), ("c", "Charlie", "+9613555555"),
                  ("d", "Delta", "+9613777777"))
    preview = ok(await ws.call("import_preview", format="vcf", content=content))
    assert preview["conflicts"] == [
        {"incoming": "b", "name": "Bravo", "field": "number", "with": "Alpha"},
        {"incoming": "c", "name": "Charlie", "field": "number", "with": "Existing"},
    ]
    # The conflicting contact claims nothing: it never blocks a later one.
    assert [c["incoming"] for c in preview["conflicts"]] == ["b", "c"]
    failed(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"), "namespace_conflict")
    result = ok(await ws.call("import_commit", contacts=preview["contacts"], mode="merge", skip_conflicts=True))
    assert result == {"added": 2, "updated": 0, "removed": 0, "skipped": ["Bravo", "Charlie"]}
    assert {c.id for c in ws.store.contacts("manual")} == {"existing", "a", "d"}
    # Replacing frees the stored contact's number: only the in-file clash remains.
    replace_preview = ok(await ws.call("import_preview", format="vcf", content=content, mode="replace"))
    assert [c["incoming"] for c in replace_preview["conflicts"]] == ["b"]


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
async def test_merge_requires_one_owner_for_a_shared_name_and_number(ws, order):
    from dataclasses import replace

    stored = [replace(manual(key, "Alex", "+9613123456"), directory_only=True, organization=key.upper())
              for key in order]
    ws.store.upsert_manual(stored)
    original = ws.store.contacts("manual")
    card = "BEGIN:VCARD\nVERSION:3.0\nUID:z\nFN:Alex\nORG:Updated\nTEL:03123456\nEND:VCARD\n"
    preview = ok(await ws.call("import_preview", format="vcf", content=card))
    assert [row["incoming"] for row in preview["conflicts"]] == ["z"]
    assert not preview["duplicates"]
    failed(await ws.call("import_commit", mode="merge", contacts=preview["contacts"],
                         revision=preview["revision"]), "namespace_conflict")
    assert ws.store.contacts("manual") == original
    # An explicit identifier still resolves a single record.
    direct = ok(await ws.call("import_preview", format="vcf", content=card.replace("UID:z", "UID:b")))
    assert not direct["conflicts"]
    assert [row["existing_id"] for row in direct["duplicates"]] == ["b"]


async def test_import_same_name_twice_in_one_batch(hass, ws):
    content = vcf(("t1", "Twin", "+9613111111"), ("t2", "twin", "+9613222222"), ("t3", "Solo", "+9613333333"))
    preview = ok(await ws.call("import_preview", format="vcf", content=content))
    assert preview["conflicts"] == [{"incoming": "t2", "name": "twin", "field": "name", "with": "Twin"}]
    failed(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"), "namespace_conflict")
    assert ws.store.contacts("manual") == ()
    result = ok(await ws.call("import_commit", contacts=preview["contacts"], mode="replace", skip_conflicts=True))
    assert result["skipped"] == ["twin"] and {c.id for c in ws.store.contacts("manual")} == {"t1", "t3"}


async def test_import_conflict_message_names_five_offenders(hass, ws):
    content = vcf(*((f"u{i}", "bedroom0" if i else "Fine", f"+961360000{i}") for i in range(9)))
    preview = ok(await ws.call("import_preview", format="vcf", content=content))
    assert len(preview["conflicts"]) == 8
    error = failed(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"), "namespace_conflict")
    assert error["message"].startswith("8 contact(s)") and "and 3 more" in error["message"]
    assert error["message"].count("bedroom0 (") == 5


async def test_import_skipping_an_update_restores_its_stored_routes(hass, ws):
    """A skipped update leaves the stored contact in place, so its routes stay taken."""
    ws.store.upsert_manual([manual("old", "Old Name", "+9613222222")])
    mover = manual("old", "bedroom0", "+9613222222").to_dict()  # renames onto an account: skipped
    taker = manual("t", "Taker", "+9613222222").to_dict()  # fits only while "old" is freed
    result = ok(await ws.call("import_commit", contacts=[mover, taker], mode="merge", skip_conflicts=True))
    assert result["skipped"] == ["bedroom0", "Taker"] and result["added"] == 0
    assert [c.name for c in ws.store.contacts("manual")] == ["Old Name"]


async def test_import_five_thousand_contacts_without_conflicts_is_fast(hass, ws):
    import time

    ws.store.upsert_manual([manual(f"s{i}", f"Stored {i:04d}", f"+96171{i:06d}") for i in range(1000)])
    contacts = [manual(f"n{i}", f"Imported {i:04d}", f"+96178{i:06d}").to_dict() for i in range(5000)]
    started = time.perf_counter()
    result = ok(await ws.call("import_commit", contacts=contacts, mode="merge"))
    elapsed = time.perf_counter() - started
    assert result == {"added": 5000, "updated": 0, "removed": 0, "skipped": []}
    assert elapsed < 3, elapsed
    assert len(ws.store.contacts("manual")) == 6000


async def test_import_checks_every_field_of_the_commit_path(hass, ws):
    base = manual("c1", "Checked", "+9613000001")
    for bad in (
        {**base.to_dict(), "categories": ["x" * 300]},
        {**base.to_dict(), "sip_uris": ["sip:a\nb@example.org"]},
        {**base.to_dict(), "sip_uris": ["sip:" + "a" * 300 + "@example.org"]},
    ):
        failed(await ws.call("import_commit", contacts=[bad], mode="merge"), "invalid_contact")
    assert ws.store.contacts("manual") == ()


async def test_import_commit_matches_in_the_home_region(hass, ws):
    """A stored e164 from another region is re-derived, like the preview does."""
    from dataclasses import replace
    from custom_components.voip_stack.pbx.contacts.model import ContactNumber

    stale = replace(manual("casey", "Casey Name", "03333333"), numbers=(ContactNumber("03333333", "+4412345", "other", True),))
    ws.store.upsert_manual([stale])
    incoming = manual("zzz", "casey name", "+9613333333").to_dict()
    preview = ok(await ws.call("import_preview", format="csv", content="Name,Mobile Phone\nCasey Name,03 333 333\n"))
    assert [d["existing_id"] for d in preview["duplicates"]] == ["casey"]
    result = ok(await ws.call("import_commit", contacts=[incoming], mode="merge"))
    assert result["updated"] == 1 and result["added"] == 0


def test_bulk_namespace_check_agrees_with_the_single_check():
    """The linear checker and ``validate_contact_namespace`` accept and reject the same contacts."""
    from custom_components.voip_stack.ha.configuration.contact_rules import (
        bulk_namespace_conflicts,
        validate_contact_namespace,
    )
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    existing = [
        {"id": "kitchen", "name": "Kitchen", "extension": "100", "username": "kitchen"},
        {"parking_feature_routes": {"enabled": True, "access": "700", "slots": ["1", "2"]}},
        {"mailbox_feature_routes": True},
        {"group_id": "g1", "kind": "ring", "name": "Reception", "members": []},
    ]
    stored = [RosterEntry("pizza", name="Pizza", number="+9613555555")]
    candidates = [
        RosterEntry("a", name="Fresh", number="+9613111111"),
        RosterEntry("b", name="kitchen", number="+9613222222"),
        RosterEntry("c", name="Third", extension="100"),
        RosterEntry("d", name="Fourth", number="+9613555555"),
        RosterEntry("e", name="Reception", number="+9613333333"),
        RosterEntry("f", name="Sixth", number="*60100"),
        RosterEntry("g", name="Fresh", number="+9613444444"),
        RosterEntry("h", name="Eighth", number="700"),
    ]
    bulk = {index for index, _field, _owner in bulk_namespace_conflicts(
        candidates, existing=existing, existing_manual=stored)}
    single = set()
    taken = list(stored)
    for index, candidate in enumerate(candidates):
        try:
            validate_contact_namespace([candidate], existing=existing, existing_manual=taken)
        except ValueError:
            continue
        single.add(index)
        taken.append(candidate)
    assert bulk == set(range(len(candidates))) - single
    assert {1, 2, 3, 6, 7} <= bulk


def add_conference(ws, *members):
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data

    data = normalize_group_data({"kind": "conference", "name": "Staff", "origin": "manual", "members": list(members)})
    ws.hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="group", title="Staff", unique_id="group:" + data["group_id"], data=data))
    return data["group_id"]


def conference_members(ws, group_id):
    from custom_components.voip_stack.ha.configuration.group_records import group_records

    return list(group_records(ws.entry)[group_id]["members"])


async def test_delete_removes_the_contact_from_conference_groups(hass, ws):
    ws.store.upsert_manual([manual("dad", "Dad", "+9613000001"), manual("mom", "Mom", "+9613000002")])
    group = add_conference(ws, "dad", "mom")
    assert ok(await ws.call("delete", ids=["dad"])) == {"removed": 1}
    assert conference_members(ws, group) == ["mom"]


async def test_import_replace_removes_dropped_contacts_from_conference_groups(hass, ws):
    ws.store.upsert_manual([manual("u-old", "Old Name", "+9613222222"), manual("gone", "Gone", "+9613000003")])
    group = add_conference(ws, "u-old", "gone")
    preview = ok(await ws.call("import_preview", format="vcf", content=VCF))
    ok(await ws.call("import_commit", contacts=preview["contacts"], mode="replace"))
    assert {c.id for c in ws.store.contacts("manual")} == {"u-new", "u-old"}
    # "u-old" is in the new set and stays a member; "gone" is dropped.
    assert conference_members(ws, group) == ["u-old"]


# -- photos -------------------------------------------------------------------------------------


def png_b64(color="red", size=(64, 64)):
    import base64
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


@pytest.fixture
def photo_ws(hass, ws, tmp_path):
    from custom_components.voip_stack.ha.contacts.photos import PhotoStore

    hass.config.config_dir = str(tmp_path)
    ws.runtime.contact_photos = PhotoStore(hass, ws.entry.entry_id)
    return ws


def photo_url(ws, pid):
    return f"/api/voip_stack/contact_photo/{ws.store.photo_token(pid)}/{pid}.jpg"


async def test_set_photo_and_remove(hass, photo_ws):
    from custom_components.voip_stack.pbx.contacts.model import valid_photo_id

    ws = photo_ws
    ws.store.upsert_manual([manual("alice", "Alice Example", "+9613000001")])
    ws.writes.clear()
    item = ok(await ws.call("set_photo", contact_id="alice", data=png_b64()))["contact"]
    pid = ws.store.contacts("manual")[0].photo
    assert valid_photo_id(pid) and item["photo"] == pid and item["photo_url"] == photo_url(ws, pid)
    assert ws.runtime.contact_photos.has(pid) and len(ws.writes) == 1
    listed = ok(await ws.call("list"))["items"]
    assert [(i["id"], i["photo_url"]) for i in listed] == [
        ("alice", photo_url(ws, pid)), ("bedroom0", ""), ("bedroom1", ""), ("Wakeup-Caller", "")]

    removed = ok(await ws.call("set_photo", contact_id="alice", data=None))["contact"]
    assert removed["photo"] == "" and removed["photo_url"] == ""
    assert ws.store.contacts("manual")[0].photo == ""


async def test_list_items_carry_photo_url_for_synced_contacts(hass, photo_ws):
    from dataclasses import replace

    ws = photo_ws
    pid = await ws.runtime.contact_photos.async_store(__import__("base64").b64decode(png_b64("blue")))
    ws.store.replace_partition(ws.source_id, [
        replace(remote(ws.source_id, "r1", "Remote Example", "+9613000009"), photo=pid)])
    ws.store.upsert_manual([manual("bob", "Bob Example", "+9613000002")])
    items = {i["name"]: i["photo_url"] for i in ok(await ws.call("list"))["items"]}
    assert items == {"Bob Example": "", "Remote Example": photo_url(ws, pid),
                     "bedroom0": "", "bedroom1": "", "Wakeup-Caller": ""}


async def test_set_photo_refuses_synced_and_subentry_contacts(hass, photo_ws):
    ws = photo_ws
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, "r1", "Remote", "+9613000009")])
    ws.hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Doorbell", unique_id="contact:Doorbell",
        data=row("Doorbell", "Doorbell", sip_uri="sip:8001@192.0.2.20")))
    failed(await ws.call("set_photo", contact_id=f"{ws.source_id}:r1", data=png_b64()), "not_address_book")
    failed(await ws.call("set_photo", contact_id="Doorbell", data=png_b64()), "not_address_book")
    failed(await ws.call("set_photo", contact_id="nobody", data=png_b64()), "not_found")
    assert ws.store.photo_ids() == set()


async def test_set_photo_rejects_garbage_and_oversized(hass, photo_ws, monkeypatch):
    import base64

    from custom_components.voip_stack.ha.contacts import websocket

    ws = photo_ws
    ws.store.upsert_manual([manual("alice", "Alice Example", "+9613000001")])
    ws.writes.clear()
    failed(await ws.call("set_photo", contact_id="alice", data="not*base64!"), "invalid_photo")
    failed(await ws.call("set_photo", contact_id="alice", data=base64.b64encode(b"garbage").decode()), "invalid_photo")
    monkeypatch.setattr(websocket, "MAX_PHOTO_UPLOAD", 16)
    failed(await ws.call("set_photo", contact_id="alice", data=png_b64()), "invalid_photo")
    assert ws.store.contacts("manual")[0].photo == "" and ws.writes == []


async def test_save_keeps_the_photo(hass, photo_ws):
    ws = photo_ws
    ws.store.upsert_manual([manual("alice", "Alice Example", "+9613000001")])
    pid = ok(await ws.call("set_photo", contact_id="alice", data=png_b64()))["contact"]["photo"]
    item = ok(await ws.call("list"))["items"][0]
    saved = ok(await ws.call("save", contact={**item, "name": "Alice Renamed"}))["contact"]
    assert saved["photo"] == pid and saved["photo_url"] == photo_url(ws, pid)
    ok(await ws.call("save", contact={"id": "alice", "name": "Alice Again", "numbers": ["+9613000001"]}))
    ok(await ws.call("save", contact={"id": "alice", "name": "Alice Forged", "numbers": ["+9613000001"],
                                      "photo": "b" * 40}))
    assert ws.store.contacts("manual")[0].photo == pid
    new = ok(await ws.call("save", contact={"name": "Carol Example", "numbers": ["+9613000003"], "photo": pid}))
    assert new["contact"]["photo"] == ""  # only set_photo attaches a photo


PHOTO_VCF = """BEGIN:VCARD\r
VERSION:3.0\r
UID:u-alice\r
FN:Alice Example\r
TEL:+9613000001\r
PHOTO;ENCODING=b;TYPE=PNG:{photo}\r
END:VCARD\r
BEGIN:VCARD\r
VERSION:3.0\r
UID:u-bob\r
FN:Bob Example\r
TEL:+9613000002\r
END:VCARD\r
"""


async def test_import_preview_stores_photos_and_commit_keeps_them(hass, photo_ws):
    ws = photo_ws
    ws.writes.clear()
    preview = ok(await ws.call("import_preview", format="vcf", content=PHOTO_VCF.format(photo=png_b64())))
    photos = {c["name"]: c["photo"] for c in preview["contacts"]}
    assert photos["Bob Example"] == "" and ws.runtime.contact_photos.has(photos["Alice Example"])
    assert ws.writes == []  # a preview stores the photo file, never a contact
    ok(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"))
    stored = {c.name: c.photo for c in ws.store.contacts("manual")}
    assert stored == photos


async def test_import_without_a_photo_store_still_imports(hass, ws):
    preview = ok(await ws.call("import_preview", format="vcf", content=PHOTO_VCF.format(photo=png_b64())))
    assert [c["photo"] for c in preview["contacts"]] == ["", ""]


async def test_import_with_a_broken_photo_keeps_the_contact(hass, photo_ws):
    preview = ok(await photo_ws.call("import_preview", format="vcf", content=PHOTO_VCF.format(photo="Z2FyYmFnZQ==")))
    assert [(c["name"], c["photo"]) for c in preview["contacts"]] == [("Alice Example", ""), ("Bob Example", "")]


async def test_import_commit_drops_unknown_photo_ids(hass, photo_ws):
    ws = photo_ws
    preview = ok(await ws.call("import_preview", format="vcf", content=VCF))
    forged = [{**c, "photo": "c" * 40} for c in preview["contacts"]]
    ok(await ws.call("import_commit", contacts=forged, mode="merge"))
    assert {c.photo for c in ws.store.contacts("manual")} == {""}


async def test_import_merge_keeps_existing_photo_without_new_one(hass, photo_ws):
    ws = photo_ws
    ws.store.upsert_manual([manual("alice", "Alice Example", "+9613000001")])
    pid = ok(await ws.call("set_photo", contact_id="alice", data=png_b64()))["contact"]["photo"]
    without = PHOTO_VCF.replace("PHOTO;ENCODING=b;TYPE=PNG:{photo}\r\n", "")
    preview = ok(await ws.call("import_preview", format="vcf", content=without))
    ok(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"))
    assert {c.id: c.photo for c in ws.store.contacts("manual")}["alice"] == pid

    preview = ok(await ws.call("import_preview", format="vcf", content=PHOTO_VCF.format(photo=png_b64("lime"))))
    ok(await ws.call("import_commit", contacts=preview["contacts"], mode="merge"))
    newer = {c.id: c.photo for c in ws.store.contacts("manual")}["alice"]
    assert newer and newer != pid


@pytest.mark.parametrize("remove", [False, True])
async def test_photo_edit_does_not_overwrite_a_concurrent_change(photo_ws, monkeypatch, remove):
    ws = photo_ws
    ws.store.upsert_manual([manual("alice", "First", "+9613000001")])
    replacement = manual("alice", "Replacement", "+9613000002")
    original = ws.runtime.contact_photos.async_store

    async def slow_store(data):
        if remove:
            ws.store.remove_manual(["alice"])
        else:
            ws.store.upsert_manual([replacement])
        return await original(data)

    monkeypatch.setattr(ws.runtime.contact_photos, "async_store", slow_store)
    response = await ws.call("set_photo", contact_id="alice", data=png_b64())
    assert ws.store.contacts("manual") == (() if remove else (replacement,))
    failed(response, "contact_changed")
