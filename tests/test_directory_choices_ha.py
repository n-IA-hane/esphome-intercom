"""Exercise file import, native account choices and the shared phone directory together."""

from dataclasses import replace
import json

import pytest
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.ha.configuration.group_flow import destination_options
from custom_components.voip_stack.ha.configuration.ringtones import ringtone_profile
from custom_components.voip_stack.ha.directory.directory_runtime import (
    async_refresh_directory,
)
from custom_components.voip_stack.ha.web.phonebook_search import websocket_search

from .test_contacts_websocket_ha import (
    SECRET,
    book_lab as book_lab,
    failed,
    lab as lab,
    ok,
    remote,
    ws as ws,
)
from .favorite_lists import arrange
from .test_group_configuration_native_ha import add_account, prepare_flows
from .test_linked_contacts_ha import account
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
)
from .test_trunk_form_sections_ha import credentials, editor

pytestmark = pytest.mark.ha


def starred(ws, viewer):
    layout = ws.store.quick.layout(viewer)
    return layout and layout.order


def using(row):
    """The accounts that have the star and may use it now. A star outside the audience waits."""
    return sorted(set(row["selected"]) & set(row["eligible"]))


async def search(client, **values):
    await client.send_json_auto_id({"type": "voip_stack/phonebook/search", **values})
    return await client.receive_json()


@pytest.mark.parametrize(("size", "publish"), [(10, False), (900, True), (5000, True)])
async def test_import_lookup_without_routes(
    hass, ws, hass_ws_client, hass_read_only_access_token, size, publish
):
    from custom_components.voip_stack.ha.composition.phonebook import (
        PhonebookCoordinator,
    )
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

    websocket_api.async_register_command(hass, websocket_search)
    client = await hass_ws_client(hass, hass_read_only_access_token)
    body = "Name,Phone,Company,Categories\n" + "".join(
        f"Shop {i:04},+1202555{i:04},Vendor {i:04},Supplies\n" for i in range(size)
    )
    preview = ok(await ws.call("import_preview", format="csv", content=body))
    assert preview["visibility_options"] and len(preview["contacts"]) == size
    assert not preview["conflicts"] and not preview["errors"]
    entities = set(ws.entry.subentries)
    result = ok(
        await ws.call(
            "import_commit",
            mode="merge",
            contacts=preview["contacts"],
            revision=preview["revision"],
            publish=publish,
        )
    )
    assert result["added"] == size and set(ws.entry.subentries) == entities
    snapshot = await async_refresh_directory(hass, peers=[])
    directory = ws.runtime.directory
    assert directory.caller_display_name("+12025550007") == "Shop 0007"
    assert directory.resolve("Shop 0007") is None
    assert not any(
        row["label"].startswith("Shop ") for row in destination_options(hass, ws.entry)
    )
    assert ok(await ws.call("list", kind="address_book"))["total"] == size
    page = ok(await search(client, query="Vendor"))
    assert page["total"] == (size if publish else 0)
    assert len(page["items"]) == (50 if publish else 0)
    public = PhonebookCoordinator._published_rows(ws.runtime.phonebook, snapshot)
    shops = [row for row in public if row.display_name.startswith("Shop ")]
    assert len(shops) == (size if publish else 0)
    assert all(not row.metadata["quick_dial"] for row in shops)
    if publish:
        assert page["items"][0]["id"] == shops[0].id
        assert (
            ok(await search(client, query="Supplies", offset=size - 1))["items"][0][
                "name"
            ]
            == f"Shop {size - 1:04}"
        )
        assert ok(await search(client, query="2025550007"))["total"] == 1
        assert "+12025550007" in dump_roster_json(shops)
        rows = [r for r in ws.store.contacts()][:2]
        selected = [{"source_id": c.source_id, "id": c.id} for c in rows]
        phone, _ = add_account(ws, "kitchen", extension="403")
        listing = ok(await ws.call("list", include_quick=True, query="Shop 000", kind="address_book"))
        stars = {row["name"]: row["assignments"][0]["key"] for row in listing["items"]}
        assert not any(row["assignments"][0]["selected"] for row in listing["items"])
        await async_refresh_directory(hass, peers=[])
        arrange(hass, phone.subentry_id, [stars["Shop 0000"], stars["Shop 0001"]])
        # Starred file contacts become choices in groups, trunks and automations.
        shortcuts = [r for r in destination_options(hass, ws.entry) if r["label"].startswith("Shop ")]
        assert [r["value"] for r in shortcuts] == ["+12025550000", "+12025550001"]
        assert directory.resolve("Shop 0000") is None
        failed(
            await ws.call(
                "set_presentation",
                targets=[*selected, {"source_id": "manual", "id": "gone"}],
                ringtone_id="",
            ),
            "invalid_contact",
        )
        server = LdapDirectoryServer(
            directory, lambda *_: None, contact_book=lambda: directory.contact_book
        )
        assert any(
            row.get("cn") == (b"Shop 0007",) for _, row in server.visible_records()
        )
    else:
        assert not ok(await search(client))["items"]
        assert "+12025550007" not in dump_roster_json(public)


async def test_only_shared_numbers_can_match_and_leave_the_picker(
    hass, ws, hass_ws_client, hass_read_only_access_token
):
    websocket_api.async_register_command(hass, websocket_search)
    client = await hass_ws_client(hass, hass_read_only_access_token)
    item = ok(
        await ws.call(
            "save",
            contact={
                "name": "Test",
                "numbers": [
                    {"raw": "+12025550001", "private": True},
                    {"raw": "+12025550002"},
                    {"raw": "+12025550003"},
                ],
            },
        )
    )["contact"]
    assert not ok(await search(client, query="2025550001"))["items"]
    response = ok(await search(client, query="2025550003"))
    assert "2025550001" not in str(response) and "number_id" not in str(response)
    (row,) = response["items"]
    assert row["metadata"]["contact_numbers"] == ["+12025550002", "+12025550003"]
    assert not row["metadata"]["quick_dial"]
    await client.send_json_auto_id(
        {
            "type": "voip_stack/contacts/set_presentation",
            "targets": [{"source_id": "manual", "id": item["id"]}],
            "ringtone_id": "",
        }
    )
    failed(await client.receive_json(), "unauthorized")
    ok(await ws.call("set_contact_visibility", contact_id=item["id"], source_id="manual", value="hide",
                         visible_to=[], previous_visible_to=[]))
    assert not ok(await search(client))["items"]
    assert ws.runtime.directory.caller_display_name("+12025550001") == "Test"


async def test_local_choices_survive_dav_sync_but_not_removal(hass, ws):
    tone = ConfigSubentry(
        subentry_type="ringtone",
        title="Team",
        unique_id=None,
        data={"name": "Team", "alert_info": "sales"},
    )
    hass.config_entries.async_add_subentry(ws.entry, tone)
    c = remote(ws.source_id, "aa", "Alex", "+12025550121")
    ws.store.replace_partition(ws.source_id, [c])
    target = {"source_id": ws.source_id, "id": c.id}
    ok(
        await ws.call(
            "set_presentation",
            targets=[target],
            ringtone_id=tone.subentry_id,
        )
    )
    ws.store.apply_delta(ws.source_id, [replace(c, name="New name")], [])
    current = ws.runtime.directory.contact_book.caller_contact("+12025550121")
    assert current.ringtone_id == tone.subentry_id
    assert not ws.runtime.directory.contact_book.shared()
    ws.store.replace_partition(ws.source_id, [])
    ws.store.replace_partition(ws.source_id, [c])
    current = ws.runtime.directory.contact_book.caller_contact("+12025550121")
    assert current.ringtone_id == ""


async def test_migration_suggests_only_scoped_public_extensions_and_never_adopts_an_account(
    hass, ws
):
    from custom_components.voip_stack.ha.configuration.phone_config import (
        sync_registry_from_entry,
    )

    link = account(ws, "reception", "418")
    sync_registry_from_entry(hass, ws.entry)
    saved = ok(
        await ws.call(
            "save",
            contact={
                "name": "Alex",
                "account_links": [link],
                "numbers": [
                    {"raw": "+12025550001", "private": True},
                    {"raw": "+12025550002", "label": "work"},
                ],
            },
        )
    )["contact"]
    await async_refresh_directory(hass, peers=[])
    csv = ok(await ws.call("export", format="csv", scope="accounts"))["content"]
    assert "418" in csv and "+12025550002" not in csv
    normal = ok(await ws.call("export", format="json"))["content"]
    assert json.loads(normal)["version"] == 1 and "suggestions" not in normal
    raw = ok(await ws.call("export", format="json", migration=True))["content"]
    assert all(
        x not in raw
        for x in (SECRET, link["subentry_id"], "account_links", "2025550001")
    )
    doc = json.loads(raw)
    assert doc["version"] == 2 and doc["suggestions"] == [
        {"contact": saved["id"], "name": "Alex", "extension": "418"}
    ]
    ok(await ws.call("delete", ids=[saved["id"]]))
    hass.config_entries.async_remove_subentry(ws.entry, link["subentry_id"])
    sync_registry_from_entry(hass, ws.entry)
    await async_refresh_directory(hass, peers=[])
    existing = set(ws.entry.subentries)
    preview = ok(await ws.call("import_preview", content=raw, format="json"))
    assert preview["suggestions"] == doc["suggestions"]
    ok(
        await ws.call(
            "import_commit",
            contacts=preview["contacts"],
            revision=preview["revision"],
            mode="merge",
        )
    )
    assert set(ws.entry.subentries) == existing
    assert not ws.store.manual_contact(saved["id"]).account_links
    doc["suggestions"][0]["extension"] = "7999"
    failed(
        await ws.call("import_preview", content=json.dumps(doc), format="json"),
        "invalid_format",
    )


@pytest.mark.parametrize("kind", ["ring", "queue"])
async def test_native_ringtone_editor_and_group_settings(phone_lab, kind):
    lab = phone_lab
    prepare_flows(lab)
    _, device = add_account(lab, "Agent")
    flows = lab.hass.config_entries.subentries
    form = await flows.async_init(
        (lab.entry.entry_id, "ringtone"), context={"source": "user"}
    )
    for key in ["intercom", "auto-answer", "test\\n", "bad;extra"]:
        form = await flows.async_configure(
            form["flow_id"], {"name": "Sales", "alert_info": key}
        )
        assert form["errors"]["base"] == "invalid_alert_info"
    audio = "media-source://media_source/local/desk.wav"
    created = await flows.async_configure(
        form["flow_id"],
        {
            "name": "Sales",
            "alert_info": "sales",
            "media": {"media_content_id": audio, "media_content_type": "audio/wav"},
        },
    )
    assert created["type"] == "create_entry"
    profile = next(
        r for r in lab.entry.subentries.values() if r.subentry_type == "ringtone"
    )
    assert ringtone_profile(lab.entry, profile.subentry_id)["media"] == audio
    form = await flows.async_init(
        (lab.entry.entry_id, "group"), context={"source": "user"}
    )
    form = await flows.async_configure(form["flow_id"], {"kind": kind})
    group = await flows.async_configure(
        form["flow_id"],
        {
            "name": "Front",
            "members": [{"device": device.id}],
            "presentation": {
                "caller_label": "Front desk",
                "caller_label_position": "after",
                "ringtone_id": profile.subentry_id,
            },
        },
    )
    assert group["type"] == "create_entry"
    saved = next(
        r.data for r in lab.entry.subentries.values() if r.subentry_type == "group"
    )
    assert (
        saved["caller_label"],
        saved["caller_label_position"],
        saved["ringtone_id"],
    ) == ("Front desk", "after", profile.subentry_id)
    lab.hass.config_entries.async_remove_subentry(lab.entry, profile.subentry_id)
    assert ringtone_profile(lab.entry, profile.subentry_id) is None


async def test_trunk_profile_uses_stable_ringtone_id(hass):
    from custom_components.voip_stack.ha.configuration.config import (
        normalized_trunk_config,
    )

    flow = editor(hass)
    entry, _ = flow._current_entry_data()
    profile = ConfigSubentry(
        subentry_type="ringtone",
        title="Trunk",
        unique_id=None,
        data={"name": "Trunk", "alert_info": "line1"},
    )
    hass.config_entries.async_add_subentry(entry, profile)
    form = await flow.async_step_trunk()
    stored = await flow.async_step_trunk(
        form["data_schema"](credentials(incoming={"ringtone_id": profile.subentry_id}))
    )
    assert normalized_trunk_config(stored)["ringtone_id"] == profile.subentry_id


def test_import_updates_an_explicit_extension():
    from custom_components.voip_stack.pbx.contacts.import_plan import plan_import
    from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

    old = Contact(
        id="desk",
        source_id="manual",
        name="Office",
        numbers=(ContactNumber("12345"),),
        directory_only=True,
    )
    incoming = replace(
        old, extension="412", sip_uris=("sip:office@example.org",)
    )
    plan = plan_import(
        [incoming], {"desk": old}, {"desk"}, merge=True, check_routes=lambda *_: []
    )
    updated = plan.changes["desk"]
    assert updated.has_route() and updated.extension == "412"


def test_directory_search_only_offers_current_dial_targets():
    from custom_components.voip_stack.ha.web.phonebook_search import directory_page
    from custom_components.voip_stack.pbx.contacts.book import ContactBook, SourcePolicy
    from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

    external = Contact(
        id="a",
        source_id="manual",
        name="A",
        extension="412",
        numbers=(ContactNumber("+12025550001"),),
    )
    station = replace(
        external, id="b", name="B", extension="413", sip_uris=("sip:door@example.org",)
    )
    large = replace(external, id="c", name="م" * 600, source_id="remote")
    book = ContactBook(
        [external, station, large], {"remote": SourcePolicy("remote", 0, "all")}, "US"
    )
    page = directory_page(book, "", 0, 50)
    assert page["total"] == 2
    first, second = page["items"]
    assert (first["extension"], first["number"]) == ("", "+12025550001")
    assert directory_page(book, "412", 0, 50)["items"] == [first]
    assert (second["extension"], second["sip_uri"]) == ("413", "sip:door@example.org")


@pytest.mark.parametrize("kind", ["contact", "media", "automation", "ring", "queue", "paging"])
async def test_hide_a_destination_without_disabling_direct_calls(
    hass, ws, hass_ws_client, hass_read_only_access_token, kind,
):
    from custom_components.voip_stack.ha.composition.phonebook import PhonebookCoordinator
    from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from .test_contacts_websocket_ha import row

    websocket_api.async_register_command(hass, websocket_search)
    client = await hass_ws_client(hass, hass_read_only_access_token)
    name = "Office announcements"
    target = "7998"
    if kind in {"ring", "queue"}:
        data = normalize_group_data({"kind": kind, "name": name, "extension": target,
                                     "members": ["bedroom0"]})
        sub = ConfigSubentry(subentry_type="group", title=name, unique_id="group:" + data["group_id"], data=data)
    elif kind == "paging":
        sub = ConfigSubentry(subentry_type="paging", title=name, unique_id="paging:page7998",
                             data={"paging_group_id": "page7998", "name": name, "extension": target,
                                   "members": ["bedroom0"], "two_way": False})
    else:
        data = row("office", name, number=target)
        if kind != "contact":
            data = row("office", name, extension=target, ha_bridge=True, metadata={
                "virtual_endpoint": kind, **({"automation_timeout": 30} if kind == "automation"
                                             else {"media_target": "media.kitchen"})})
        sub = ConfigSubentry(subentry_type="contact", title=name, unique_id="contact:office", data=data)
    hass.config_entries.async_add_subentry(ws.entry, sub)
    if kind == "queue":
        ws.runtime.queues = QueueManager(hass, ws.entry)
    directory = ws.runtime.directory
    server = LdapDirectoryServer(directory, lambda *_: None, contact_book=lambda: directory.contact_book)
    original = await async_refresh_directory(hass, peers=[])
    (item,) = ok(await ws.call("list", query=name))["items"]
    assert item["subentry_id"] == sub.subentry_id and item["directory_visibility"] == "visible"
    route = directory.resolve(target)
    assert route is not None and route.enabled
    assert any(r.id == route.id for r in original)
    command = {"subentry_id": sub.subentry_id, "visibility": "hidden", "previous": "visible"}
    await client.send_json_auto_id({"type": "voip_stack/contacts/set_destination_visibility", **command})
    failed(await client.receive_json(), "unauthorized")
    previous = "visible"
    for mode in ("hidden", "visible"):
        ok(await ws.call("set_destination_visibility", subentry_id=sub.subentry_id,
                         visibility=mode, previous=previous))
        if mode == "hidden":
            # A delayed coordinator must never return the previously published
            # target between revocation and the next directory replacement.
            assert not ok(await search(client, query=target))["items"]
            assert not any(a.get("cn") == (name.encode(),) for _, a in server.visible_records())
        rows = await async_refresh_directory(hass, peers=[])
        current = directory.resolve(target)
        assert current and current.id == route.id and current.enabled
        assert current.metadata.get("directory_shared", True) == (mode != "hidden")
        (item,) = ok(await ws.call("list", query=name))["items"]
        assert item["directory_visibility"] == mode and item["shared"] == (mode != "hidden")
        public = PhonebookCoordinator._published_rows(ws.runtime.phonebook, rows)
        assert any(r.id == route.id for r in public) == (mode != "hidden")
        assert any(a.get("cn") == (name.encode(),) for _, a in server.visible_records()) == (mode != "hidden")
        assert ok(await ws.call("export", format="csv", query=name))["count"] == int(mode != "hidden")
        result = ok(await search(client, query=target))
        assert result["total"] == int(mode != "hidden")
        if mode == "visible":
            assert result["items"][0]["id"] == current.id and sub.subentry_id not in str(result)
            failed(await ws.call("set_destination_visibility", **{**command, "previous": "hidden"}), "contact_changed")
        previous = mode
    failed(await ws.call("set_destination_visibility", **{**command, "subentry_id": ws.source_id}), "not_found")


async def test_personal_directory_follows_account_and_forgets_deleted_viewers(
    hass, ws, hass_ws_client, hass_read_only_access_token, socket_enabled,
):
    from custom_components.voip_stack.ha.composition.phonebook import PhonebookCoordinator
    from custom_components.voip_stack.ha.configuration.destination_visibility import (
        prune_directory_accounts, viewer_id,
    )
    from custom_components.voip_stack.ha.configuration.quick_contacts import esp_quick_items
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from custom_components.voip_stack.ha.web.phonebook_search import websocket_for_account
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from .test_contact_sharing_ldap_ha import query
    from .test_contacts_websocket_ha import row

    for handler in (websocket_search, websocket_for_account):
        websocket_api.async_register_command(hass, handler)
    admin = await hass_ws_client(hass)
    visitor = await hass_ws_client(hass, hass_read_only_access_token)
    first, _ = add_account(ws, "kitchen", extension="403")
    second, _ = add_account(ws, "desk", extension="400")
    for identity in ("kitchen", "desk"):
        ws.runtime.endpoints.update(identity, entity_ids=(f"event.test_{identity}",))
    directory = ws.runtime.directory
    ids = [first.subentry_id, second.subentry_id]
    sub = ConfigSubentry(subentry_type="contact", title="Announcements", unique_id="contact:announce",
                         data=row("announce", "Announcements", number="7998"))
    hass.config_entries.async_add_subentry(ws.entry, sub)
    await async_refresh_directory(hass, peers=[])
    ok(await ws.call("set_destination_visibility", subentry_id=sub.subentry_id,
                     visibility="visible", previous="visible", visible_to=ids[:1]))
    failed(await ws.call("set_destination_visibility", subentry_id=sub.subentry_id,
                         visibility="hidden", previous="visible"), "contact_changed")

    async def create(name, phone, viewers, star):
        contact = ok(await ws.call("save", contact={"name": name, "numbers": [{"raw": phone}],
            "visible_to": viewers, "share_override": "share"}))["contact"]
        if not star:
            listing = ok(await ws.call("list", include_quick=True, query=name))
            choice = listing["items"][0]["assignments"][0]
            await async_refresh_directory(hass, peers=[])
            ok(await ws.call("assign_quick", revision=listing["quick_revision"], favorites=[
                {"key": choice["key"], "add": [], "remove": using(choice)}]))
        return contact

    await create("Common", "+12025550101", [], True)
    await create("Book", "+12025550102", [], False)
    await create("Both", "+12025550103", ids, True)
    await create("Finance", "+12025550104", ids[1:], True)
    await create("Personal", "+12025550105", ids[:1], False)
    synced = remote(ws.source_id, "service", "Synced", "+12025550106")
    ws.store.replace_partition(ws.source_id, [synced])
    ok(await ws.call("set_contact_visibility", source_id=ws.source_id, contact_id=synced.id,
                     value="share", visible_to=ids[1:]))
    ws.store.replace_partition(ws.source_id, [synced])
    snapshot = await async_refresh_directory(hass, peers=[])
    shared = dump_roster_json(PhonebookCoordinator._published_rows(ws.runtime.phonebook, snapshot))
    assert all(v not in shared for v in [*ids, "Finance", "Personal", "Announcements", "Synced", "Both"])
    assert "Common" in shared and "Book" in shared
    assert {item["name"] for item in ok(await search(visitor))["items"]} == {"Common", "Book"}
    for endpoint, expected in (("desk", {"Both", "Finance", "Synced"}),
                               ("kitchen", {"Announcements", "Both", "Personal"})):
        commands = {"type": "voip_stack/phonebook/for_account", "endpoint_id": endpoint}
        await admin.send_json_auto_id(commands)
        extra = ok(await admin.receive_json())
        assert {item["name"] for item in extra["contacts"]} == expected
        result = ok(await search(admin, endpoint_id=endpoint))
        assert not any(v in str((extra, result)) for v in ids)
        assert {item["name"] for item in result["items"]} == expected | {"Common", "Book"}
        await visitor.send_json_auto_id(commands)
        failed(await visitor.receive_json(), "unauthorized")
        failed(await search(visitor, endpoint_id=endpoint), "unauthorized")

    async def authenticate(username, password):
        return username if username in {"kitchen", "desk"} and password == b"fixture-only-password" else None

    server = LdapDirectoryServer(directory, authenticate,
        viewer_for=lambda endpoint_id: viewer_id(ws.entry, endpoint_id),
        quick_for=lambda owner: esp_quick_items(hass, owner), quick_revision=ws.store.quick.revision,
        number_uri=lambda n: f"sip:{n}@example.org",
        esp_reserve_for=lambda principal: 8, contact_book=lambda: directory.contact_book)
    await server.async_start("127.0.0.1", 0)
    try:
        labels = {"Common", "Book", "Personal", "Both", "Synced", "Finance", "Announcements"}
        for username, managed, expected in (
            ("kitchen", True, {"Common", "Both", "Announcements"}),
            ("kitchen", False, {"Common", "Book", "Both", "Personal", "Announcements"}),
            ("desk", False, {"Common", "Book", "Both", "Synced", "Finance"}),
        ):
            rows = await query(server, username, managed=managed)
            assert {attrs["cn"][0] for _, attrs in rows if "cn" in attrs} & labels == expected
    finally:
        await server.async_close()

    link = {"entry_id": ws.entry.entry_id, "subentry_id": second.subentry_id}
    empty = ok(await ws.call("save", contact={"name": "Office", "account_links": [link]}))["contact"]
    hass.config_entries.async_remove_subentry(ws.entry, second.subentry_id)
    prune_directory_accounts(ws.entry)
    assert ws.store.manual_contact(empty["id"]) is None
    await ws.store.async_flush()
    keep = ContactStore(hass, ws.entry.entry_id)
    await keep.async_load()
    assert ids[1] not in json.dumps(keep._snapshot())
    assert keep.manual_contact("both").visible_to == (ids[0],)
    assert keep.manual_contact("finance").share_override == "hide"
    assert keep.contacts(ws.source_id)[0].share_override == "hide"
    hass.config_entries.async_remove_subentry(ws.entry, first.subentry_id)
    prune_directory_accounts(ws.entry)
    assert ws.store.destination_visibility(sub.subentry_id) == "hidden"
    assert ws.store.manual_contact("both").share_override == "hide"
    assert not any(v in json.dumps(ws.store._snapshot()) for v in ids)


@pytest.mark.parametrize("synced", [False, True])
async def test_an_editor_left_open_never_republishes_a_hidden_contact(ws, synced):
    if synced:
        entry = remote(ws.source_id, "stale", "Example", "+12025550155")
        ws.store.replace_partition(ws.source_id, [entry])
        ws.store.set_contact_visibility(ws.source_id, entry.id, value="share", visible_to=())
    else:
        ok(await ws.call("save", contact={"name": "Example", "share_override": "share",
            "numbers": [{"raw": "+12025550155"}]}))
    item, = ok(await ws.call("list", query="Example"))["items"]
    edit = dict(contact_id=item["id"], source_id=item["source_id"], previous_visible_to=[],
                previous_override=item["share_override"])
    ok(await ws.call("set_contact_visibility", **edit, value="hide"))
    failed(await ws.call("set_contact_visibility", **edit, value="share"), "contact_changed")
    failed(await ws.call("set_contact_visibility", contact_id=item["id"], source_id=item["source_id"],
                         value="share"), "contact_changed")
    item, = ok(await ws.call("list", query="Example"))["items"]
    assert item["share_override"] == "hide" and not item["shared"]


def test_directory_builds_number_lists_only_for_displayed_page(monkeypatch):
    from custom_components.voip_stack.ha.web import phonebook_search as search_view
    from custom_components.voip_stack.pbx.contacts.book import ContactBook
    from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    book = ContactBook([Contact(str(i), "manual", f"Name {i:03d}",
        numbers=(ContactNumber(f"061{i:06d}"),), directory_only=True) for i in range(903)], {}, "IT")
    services = [RosterEntry("desk", name="Desk", extension="420", metadata={"directory_destination": True})]
    calls = []
    original = search_view.remote_numbers

    def numbers(row):
        calls.append(row.id)
        return original(row)

    monkeypatch.setattr(search_view, "remote_numbers", numbers)
    page = search_view.directory_page(book, "", 900, 50, "viewer", services)
    assert page["total"] == 904
    assert [row["name"] for row in page["items"]] == [f"Name {i}" for i in range(899, 903)]
    assert len(calls) == 4


async def test_quick_order_is_per_account_and_per_number(hass, ws, hass_ws_client, hass_read_only_access_token):
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.ha.web.phonebook_search import websocket_for_account, websocket_set_quick

    for handler in (websocket_search, websocket_for_account, websocket_set_quick):
        websocket_api.async_register_command(hass, handler)
    client = await hass_ws_client(hass)
    visitor = await hass_ws_client(hass, hass_read_only_access_token)
    first, _ = add_account(ws, "sales", extension="403")
    second, _ = add_account(ws, "desk", extension="400")
    for identity in ("sales", "desk"):
        ws.runtime.endpoints.update(identity, entity_ids=(f"event.test_{identity}",))
    row = ok(await ws.call("save", contact={"name": "Supplier", "share_override": "share",
        "numbers": [{"raw": "+12025550122"}, {"raw": "+12025550123"}]}))["contact"]
    await async_refresh_directory(hass, peers=[])

    async def command(operation="for_account", endpoint="sales", user=client, **payload):
        await user.send_json_auto_id({"type": "voip_stack/phonebook/" + operation, "endpoint_id": endpoint,
                                     **({"include_quick": True} if operation == "for_account" else payload)})
        return await user.receive_json()

    page = ok(await search(client, endpoint_id="sales", include_quick=True))
    contacts = {item["name"]: item["quick_choices"] for item in page["items"]}
    a, b = [v["key"] for v in contacts["Supplier"]]
    other = contacts["desk"][0]["key"]
    assert a != b and "number_id" not in str(page)
    initial = ok(await command())["quick"]
    # A contact typed by hand starts with one star, on its first number.
    assert [item["key"] for item in initial["items"]][-1] == a and other in {item["key"] for item in initial["items"]}
    added = ok(await command("set_quick", revision=initial["revision"], action="add", keys=[b]))["quick"]
    assert [item["key"] for item in added["items"]][-2:] == [a, b]
    initial = ok(await command("set_quick", revision=added["revision"], action="undo"))["quick"]
    assert starred(ws, first.subentry_id) == (a,)
    failed(await command("set_quick", revision=added["revision"], action="undo"), "phonebook_changed")
    edit = dict(revision=initial["revision"], action="replace", keys=[b, other, a])
    failed(await command("set_quick", user=visitor, **edit), "unauthorized")
    saved = ok(await command("set_quick", **edit))["quick"]
    assert [r["key"] for r in saved["items"]] == [b, other, a] and saved["custom"]
    failed(await command("set_quick", **edit), "phonebook_changed")
    assert starred(ws, second.subentry_id) == (a,)
    ok(await ws.call("set_contact_visibility", contact_id=row["id"], source_id=row["source_id"], value="hide",
                         visible_to=[], previous_visible_to=[]))
    await async_refresh_directory(hass, peers=[])
    hidden = ok(await command())["quick"]
    assert [r["key"] for r in hidden["items"]] == [other]
    assert "Supplier" not in str(hidden)
    removed = ok(await command("set_quick", revision=hidden["revision"], action="remove", keys=[other]))["quick"]
    restored = ok(await command("set_quick", revision=removed["revision"], action="undo"))["quick"]
    assert restored["items"] == hidden["items"] and starred(ws, first.subentry_id) == (b, other, a)
    ok(await ws.call("set_contact_visibility", contact_id=row["id"], source_id=row["source_id"], value="share",
                         previous_override="hide", visible_to=[], previous_visible_to=[]))
    await async_refresh_directory(hass, peers=[])
    again = ok(await command())["quick"]
    assert [r["key"] for r in again["items"]] == [b, other, a]
    await ws.store.async_flush()
    keep = ContactStore(hass, ws.entry.entry_id)
    await keep.async_load()
    assert keep.quick.snapshot() == ws.store.quick.snapshot()
    empty = ok(await command("set_quick", revision=again["revision"], action="replace", keys=[]))["quick"]
    assert empty["custom"] and empty["items"] == []
    auto = ok(await command("set_quick", revision=empty["revision"], action="reset"))["quick"]
    # Restoring the initial list keeps every destination and no personal star.
    assert not auto["custom"] and [r["key"] for r in auto["items"]] == [r["key"] for r in initial["items"]][:-1]
    assert ws.store.quick.layout(first.subentry_id) is None


async def test_quick_esp_custom_budget_keeps_sip_uid_and_order(hass, ws, socket_enabled):
    from custom_components.voip_stack.ha.configuration.quick_contacts import choices, esp_quick_items
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from .test_contact_sharing_ldap_ha import query

    first, _ = add_account(ws, "kitchen", extension="403")
    add_account(ws, "desk", extension="400")
    viewer = first.subentry_id
    ok(await ws.call("save", contact={"name": "Supplier", "share_override": "share",
        "numbers": [{"raw": "+12025550122"}, {"raw": "+12025550123"}]}))
    await async_refresh_directory(hass, peers=[])
    catalog = list(choices(ws.entry, viewer, include_all=True))
    a, b = [v["key"] for v in catalog if v["name"] == "Supplier"]
    other = next(v["key"] for v in catalog if v["id"] == "desk")
    directory = ws.runtime.directory

    async def authenticate(username, password):
        return username if password == b"fixture-only-password" else None

    server = LdapDirectoryServer(directory, authenticate,
        viewer_for=lambda endpoint_id: viewer, quick_for=lambda owner: esp_quick_items(hass, owner), quick_revision=ws.store.quick.revision,
        number_uri=lambda n: f"sip:{n}@example.org", esp_reserve_for=lambda principal: 61,
        contact_book=lambda: directory.contact_book)
    await server.async_start("127.0.0.1", 0)
    try:
        attrs = ("cn", "uid", "telephoneNumber", "labeledURI", "voipQuickDialPosition")

        async def read(managed=True):
            return [r for _, r in await query(server, managed=managed, attributes=attrs) if "uid" in r]

        # Without an arrangement the destinations come first, and only three rows fit.
        before = await read()
        assert [r["voipquickdialposition"] for r in before] == [("1",), ("2",), ("3",)]
        assert all(r["cn"] != ("Supplier",) for r in before)
        tail = [v["key"] for v in catalog if v["key"] not in (a, b, other)]
        assert tail
        arrange(hass, viewer, (b, other, a, *tail))
        rows = await read()
        assert [r["voipquickdialposition"] for r in rows] == [("1",), ("2",), ("3",)]
        assert rows[1]["uid"] == ("desk",)
        assert rows[0]["uid"] != rows[2]["uid"]
        assert rows[0]["telephonenumber"] == ("+12025550123",)
        assert rows[2]["labeleduri"] == ("sip:+12025550122@example.org",)
        assert all("voipquickdialposition" not in r for r in await read(False))
        arrange(hass, viewer, ())
        assert not await read()
        ws.store.save_quick(viewer, None)
        assert await read() == before
    finally:
        await server.async_close()


async def test_unstarring_a_number_for_everyone_preserves_the_book_and_its_other_numbers(hass, ws):
    first, _ = add_account(ws, "sales", extension="403")
    second, _ = add_account(ws, "desk", extension="400")
    ok(await ws.call("save", contact={"name": "Two numbers", "share_override": "share",
        "numbers": [{"raw": "+12025550122"}, {"raw": "+12025550123"}]}))
    await async_refresh_directory(hass, peers=[])
    async def listing():
        reply = ok(await ws.call("list", include_quick=True, query="Two numbers"))
        return reply["items"][0], reply["quick_revision"]
    row, revision = await listing()
    a, b = row["assignments"]
    assert a["selected"] == a["eligible"] and not b["selected"]
    ok(await ws.call("assign_quick", revision=revision, favorites=[
        {"key": b["key"], "add": [first.subentry_id], "remove": []}]))
    row, revision = await listing()
    ok(await ws.call("assign_quick", revision=revision, favorites=[
        {"key": a["key"], "add": [], "remove": a["eligible"]}]))
    row, _ = await listing()
    assert row["shared"]
    assert not row["assignments"][0]["selected"]
    assert row["assignments"][1]["selected"] == [first.subentry_id]
    assert ws.store.quick.layout(second.subentry_id) is None


async def test_quick_assignments_change_only_the_chosen_account(hass, ws, monkeypatch):
    first, _ = add_account(ws, "sales", extension="403")
    second, _ = add_account(ws, "desk", extension="400")
    item = remote(ws.source_id, "supplier", "Supplier", "+12025550122")
    ws.store.replace_partition(ws.source_id, [item])
    ws.store.set_contact_visibility(ws.source_id, item.id, value="share", visible_to=())
    await async_refresh_directory(hass, peers=[])

    async def listing():
        response = ok(await ws.call("list", include_quick=True, query="Supplier"))
        return response["items"][0]["assignments"][0], response["quick_revision"]

    row, revision = await listing()
    assert not row["selected"]
    args = {"revision": revision, "favorites": [{"key": row["key"], "add": [first.subentry_id], "remove": []}]}
    ok(await ws.call("assign_quick", **args))
    failed(await ws.call("assign_quick", **args), "contact_changed")
    assert starred(ws, first.subentry_id) == (row["key"],)
    assert ws.store.quick.layout(second.subentry_id) is None
    row, revision = await listing()
    assert row["selected"] == [first.subentry_id]
    ok(await ws.call("assign_quick", revision=revision, favorites=[
        {"key": row["key"], "add": [], "remove": [first.subentry_id]}]))
    assert ws.store.quick.layout(first.subentry_id) is None
    row, revision = await listing()
    ok(await ws.call("assign_quick", **{**args, "revision": revision}))
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.quick_contacts.quick_view",
                        lambda *a, **k: pytest.fail("Panel pages must use the reverse index"))
    assert (await listing())[0]["selected"] == [first.subentry_id]
    ws.store.replace_partition(ws.source_id, [replace(item, name="Supplier Ltd")])
    assert (await listing())[0]["selected"] == [first.subentry_id]
    ws.store.drop_partition(ws.source_id)
    assert ws.store.quick.layout(first.subentry_id) is None


async def test_native_quick_order_preserves_stars_without_reset(hass, ws):
    from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

    prepare_flows(ws)
    first, _ = add_account(ws, "sales", extension="403")
    second, _ = add_account(ws, "desk", extension="400")
    ws.store.upsert_manual(Contact(f"office{i}", "manual", f"Office {i:04d}", directory_only=True,
                                 numbers=(ContactNumber(f"+1202555{i:04d}"),))
                           for i in range(903))
    await async_refresh_directory(hass, peers=[])
    flows = hass.config_entries.subentries

    async def open_editor():
        return await flows.async_init((ws.entry.entry_id, "phone"),
            context={"source": "reconfigure", "subentry_id": first.subentry_id})

    form = await open_editor()
    fields = next(value.schema.schema for name, value in form["data_schema"].schema.items()
                  if name.schema == "quick_contacts")
    selector = next(value for name, value in fields.items() if name.schema == "quick_order")
    options = selector.config["fields"]["target"]["selector"].config["options"]
    from custom_components.voip_stack.ha.configuration.quick_contacts import choices
    # HA displays the raw ObjectSelector field, even when a select has labels.
    assert sum("Office " in label for label in options) == 903
    names = ("Office 0902", "desk")
    labels = [next(label for label in options if label.endswith(name)) for name in names]
    catalog = {row["name"]: row["key"] for row in choices(ws.entry, first.subentry_id, include_all=True)}
    keys = [catalog[name] for name in names]
    # The searchable native picker can submit free text. Reject unknown or duplicate targets.
    for bad in (["Unlisted number"], [labels[0], labels[0]]):
        form = await flows.async_configure(form["flow_id"], {"quick_contacts": {
            "quick_order": [{"target": label} for label in bad]}})
        assert form["type"] == "form" and form["errors"]["quick_order"] == "quick_invalid"
        assert ws.store.quick.layout(first.subentry_id) is None
    result = await flows.async_configure(form["flow_id"], {"quick_contacts": {
        "quick_order": [{"target": label} for label in labels]}})
    assert result.get("reason") == "reconfigure_successful", result.get("errors")
    assert starred(ws, first.subentry_id) == tuple(keys)
    assert ws.store.quick.layout(second.subentry_id) is None
    assert "quick_order" not in first.data and "quick_contacts" not in first.data
    form = await open_editor()
    assert form["data_schema"]({})["quick_order"] == [{"target": label} for label in labels]
    assert form["data_schema"]({})["quick_reset"] is False
    result = await flows.async_configure(form["flow_id"], {"quick_contacts": {}})
    assert result.get("reason") == "reconfigure_successful"
    assert starred(ws, first.subentry_id) == tuple(keys)
    # An arranged list can go back to the one a new account starts with.
    form = await open_editor()
    result = await flows.async_configure(form["flow_id"], {"quick_contacts": {"quick_reset": True}})
    assert result.get("reason") == "reconfigure_successful"
    assert ws.store.quick.layout(first.subentry_id) is None
    form = await open_editor()
    assert [row["target"] for row in form["data_schema"]({})["quick_order"]] == [labels[1], "bedroom0", "bedroom1"]
    assert "quick_reset" not in form["data_schema"]({})


async def test_a_new_account_chooses_its_favorites_while_it_is_created(hass, ws):
    from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view
    from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

    prepare_flows(ws)
    add_account(ws, "kitchen", extension="404")
    add_account(ws, "sales", extension="403")
    ws.store.upsert_manual([Contact("plumber", "manual", "Plumber", numbers=(ContactNumber("+12025550140"),)),
                            Contact("lawyer", "manual", "Lawyer", numbers=(ContactNumber("+12025550141"),),
                                    visible_to=("nobody",))])
    await async_refresh_directory(hass, peers=[])
    flows = hass.config_entries.subentries

    async def create(name, edit):
        form = await flows.async_init((ws.entry.entry_id, "phone"), context={"source": "user"})
        section = next(value for marker, value in form["data_schema"].schema.items() if marker.schema == "quick_contacts")
        # The list is already there and in view. Nothing has to be chosen to get it.
        assert section.options == {"collapsed": False}
        selector = next(value for marker, value in section.schema.schema.items() if marker.schema == "quick_order")
        options = selector.config["fields"]["target"]["selector"].config["options"]
        assert not any("Lawyer" in label for label in options)
        shown = [row["target"] for row in form["data_schema"]({"name": name})["quick_order"]]
        values = {"name": name, **({"quick_contacts": {"quick_order": [
            {"target": label} for label in edit(shown, options)]}} if edit else {})}
        # A destination created while the form is open is listed for this account too.
        if edit:
            add_account(ws, "garage", extension="405")
            await async_refresh_directory(hass, peers=[])
        result = await flows.async_configure(form["flow_id"], values)
        assert result["type"] == "create_entry", result.get("errors")
        await async_refresh_directory(hass, peers=[])
        account = next(row for row in ws.entry.subentries.values() if row.title == name)
        assert not {"quick_order", "quick_contacts"} & account.data.keys()
        return account.subentry_id, shown

    plain, shown = await create("Studio", None)
    assert shown == ["403 · sales", "404 · kitchen", "bedroom0", "bedroom1"]
    assert ws.store.quick.layout(plain) is None
    chosen, shown = await create("Reception", lambda shown, options: [
        next(label for label in options if label.endswith("Plumber")), "404 · kitchen"])
    assert "403 · sales" in shown
    names = [row["name"] for row in quick_view(hass, chosen)["items"]]
    assert names[:2] == ["Plumber", "kitchen"] and not {"sales", "bedroom0"} & {*names}
    assert set(names[2:]) == {"Studio", "garage"}


async def test_favorites_changed_elsewhere_are_shown_again_with_the_other_edits(hass, ws):
    prepare_flows(ws)
    first, _ = add_account(ws, "sales", extension="403")
    second, _ = add_account(ws, "desk", extension="400")
    third, _ = add_account(ws, "attic", extension="401")
    await async_refresh_directory(hass, peers=[])
    flows = hass.config_entries.subentries
    form = await flows.async_init((ws.entry.entry_id, "phone"),
        context={"source": "reconfigure", "subentry_id": first.subentry_id})
    assert [row["target"] for row in form["data_schema"]({})["quick_order"]] == [
        "400 · desk", "401 · attic", "bedroom0", "bedroom1"]
    # Another account's list is not a reason to ask again.
    arrange(hass, second.subentry_id, ())
    from custom_components.voip_stack.ha.contacts.quick import destination_key

    arrange(hass, first.subentry_id, (destination_key(third.subentry_id),))
    form = await flows.async_configure(form["flow_id"], {"name": "Sales desk", "quick_contacts": {
        "quick_order": [{"target": "401 · attic"}, {"target": "400 · desk"}]}})
    assert form["type"] == "form" and form["errors"]["quick_order"] == "quick_changed"
    values = form["data_schema"]({})
    assert values["quick_order"] == [{"target": "401 · attic"}]
    suggested = {marker.schema: (marker.description or {}).get("suggested_value")
                 for marker in form["data_schema"].flat_schema.schema}
    assert suggested["name"] == "Sales desk" and first.title != "Sales desk"
    result = await flows.async_configure(form["flow_id"], {"name": "Sales desk", "quick_contacts": {
        "quick_order": [{"target": "401 · attic"}, {"target": "400 · desk"}]}})
    assert result.get("reason") == "reconfigure_successful", result.get("errors")
    assert starred(ws, first.subentry_id) == tuple(destination_key(row.subentry_id) for row in (third, second))


async def test_quick_references_follow_edits_but_never_a_replacement(hass, ws):
    from custom_components.voip_stack.ha.configuration.quick_contacts import choices, quick_view
    from custom_components.voip_stack.ha.configuration.destination_visibility import prune_directory_accounts
    from custom_components.voip_stack.pbx.contacts.model import ContactNumber

    viewer, _ = add_account(ws, "sales", extension="403")
    desk, _ = add_account(ws, "desk", extension="400")
    data = {"name": "Partner", "share_override": "share",
            "numbers": [{"raw": "+12025550122"}, {"raw": "+12025550123"}]}
    row = ok(await ws.call("save", contact=data))["contact"]
    current = ws.store.manual_contact(row["id"])
    revision = ws.store.revision
    ws.store.upsert_manual([current])
    assert revision == ws.store.revision
    await async_refresh_directory(hass, peers=[])
    owner = viewer.subentry_id
    catalog = list(choices(ws.entry, owner, include_all=True))
    a, b = [v["key"] for v in catalog if v["name"] == "Partner"]
    peer = next(v for v in catalog if v["id"] == "desk")
    assert not peer["sip_uri"]
    arrange(hass, owner, (a, peer["key"], b))
    arrange(hass, desk.subentry_id, (b,))
    ws.store.upsert_manual([replace(current, name="New name", numbers=(
        ContactNumber("+12025550122"), replace(current.numbers[1], raw="+12025550127")))])
    assert starred(ws, owner) == (peer["key"], b)
    await async_refresh_directory(hass, peers=[])
    assert [r["name"] for r in quick_view(hass, owner)["items"]] == ["desk", "New name"]
    assert quick_view(hass, owner)["items"][-1]["number"] == "+12025550127"
    hass.config_entries.async_remove_subentry(ws.entry, desk.subentry_id)
    prune_directory_accounts(ws.entry)
    assert ws.store.quick.layout(desk.subentry_id) is None
    assert starred(ws, owner) == (b,)
    ws.store.remove_manual([current.id])
    assert starred(ws, owner) == ()


@pytest.mark.parametrize("upgrade", [False, True])
async def test_home_defaults_follow_new_entries_after_personal_edits(hass, ws, upgrade):
    from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view, save_quick
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from .test_contacts_websocket_ha import row

    first, _ = add_account(ws, "kitchen", name="Kitchen", extension="101")
    second, _ = add_account(ws, "bedroom", name="Bedroom", extension="102")
    add_account(ws, "living", name="Living room", extension="103")
    for identity, title in (("door", "Doorbell"), ("gate", "Gate")):
        data = row(identity, title, ha_bridge=True, metadata={"virtual_endpoint": "automation", "automation_timeout": 30})
        hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
            subentry_type="contact", title=title, unique_id=f"contact:{identity}", data=data))
    if upgrade:
        # A previous installation has no quick list storage fields.
        legacy = ws.store._snapshot()
        for field in ("quick", "quick_version"):
            legacy.pop(field, None)
        await ws.store._store.async_save(legacy)
        previous = ContactStore(hass, ws.entry.entry_id)
        await previous.async_load()
        assert previous.quick.snapshot() == {} and previous.favorites_before
        ws.runtime.contacts = previous
        from custom_components.voip_stack.ha.contacts.runtime import async_attach_contacts
        async_attach_contacts(hass, ws.entry, ws.runtime)
    await async_refresh_directory(hass, peers=[])
    initial = quick_view(hass, first.subentry_id)
    assert not initial["custom"]
    assert {"Bedroom", "Living room", "Doorbell", "Gate"} <= {r["name"] for r in initial["items"]}
    gate = next(r["key"] for r in initial["items"] if r["name"] == "Gate")
    arrange(hass, first.subentry_id, (gate,))
    current = ws.runtime.contacts
    generation = current.quick.generation
    add_account(ws, "garage", name="Garage", extension="104")
    await async_refresh_directory(hass, peers=[])
    assert current.quick.generation == generation
    assert [r["name"] for r in quick_view(hass, first.subentry_id)["items"]] == ["Gate", "Garage"]
    assert "Garage" in {r["name"] for r in quick_view(hass, second.subentry_id)["items"]}
    save_quick(hass, first.subentry_id, None)
    assert "Garage" in {r["name"] for r in quick_view(hass, first.subentry_id)["items"]}
    await current.async_flush()


async def test_quick_groups_without_extensions_show_only_names_in_the_native_picker(hass, ws):
    from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view

    prepare_flows(ws)
    owner, _ = add_account(ws, "Test")
    add_account(ws, "desk", extension="101")
    for kind, name in (("queue", "Coda casa"), ("ring", "RG Casa")):
        data = normalize_group_data({"kind": kind, "name": name, "extension": "", "members": ["desk"]})
        hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
            subentry_type="group", title=name, unique_id="group:" + data["group_id"], data=data))
    ws.runtime.queues = QueueManager(hass, ws.entry)
    await async_refresh_directory(hass, peers=[])
    rows = {r["name"]: r for r in quick_view(hass, owner.subentry_id)["items"]}
    assert rows["Coda casa"]["id"].startswith("queue:")
    assert rows["RG Casa"]["id"] == "RG Casa"
    assert rows["desk"]["label"] == "101"
    names = ("Coda casa", "RG Casa")
    arrange(hass, owner.subentry_id, [rows[name]["key"] for name in names])
    personal = quick_view(hass, owner.subentry_id)
    assert personal["custom"]
    assert [r["id"] for r in personal["items"]] == [rows[name]["id"] for name in names]
    assert [r["label"] for r in personal["items"]] == ["", ""]
    form = await hass.config_entries.subentries.async_init((ws.entry.entry_id, "phone"),
        context={"source": "reconfigure", "subentry_id": owner.subentry_id})
    assert form["data_schema"]({})["quick_order"] == [{"target": name} for name in names]
    hass.config_entries.subentries.async_abort(form["flow_id"])


async def test_imported_person_shows_both_accounts_and_public_numbers_in_one_row(hass, ws, hass_ws_client):
    from custom_components.voip_stack.pbx.contacts.model import AccountLink, Contact, ContactNumber

    websocket_api.async_register_command(hass, websocket_search)
    client = await hass_ws_client(hass)
    viewer, _ = add_account(ws, "reception", extension="420")
    first, _ = add_account(ws, "studio", extension="205")
    second, _ = add_account(ws, "portable", extension="206")
    ws.runtime.endpoints.update("reception", entity_ids=("event.test_reception",))
    person = Contact("local-card", "manual", "Alex Example", directory_only=True,
        account_links=tuple(AccountLink(ws.entry.entry_id, account.subentry_id) for account in (first, second)),
        numbers=(ContactNumber("+12025550101", label="cell"), ContactNumber("+12025550102", label="home"),
                 ContactNumber("+12025550103", label="work", private=True)))
    ws.store.upsert_manual([person])
    snapshot = await async_refresh_directory(hass, peers=[])
    for term in ("Alex", "studio", "portable", "205", "206", "5550101", "5550102"):
        page = ok(await search(client, endpoint_id="reception", include_quick=True, query=term, limit=1))
        assert page["total"] == 1
        item, = page["items"]
        assert item["name"] == person.name
        assert item["id"] != person.id
        assert "+12025550103" not in str(page)
        assert set(item["metadata"]["contact_numbers"]) == {"+12025550101", "+12025550102"}
        lines = item["metadata"]["linked_accounts"]
        assert {(row["id"], row["extension"]) for row in lines} == {("studio", "205"), ("portable", "206")}
        assert len({q["key"] for row in [item, *lines] for q in row["quick_choices"]}) == 4
    public = ws.runtime.phonebook._published_rows(snapshot)
    for row in public:
        if row.id in {"studio", "portable"}:
            assert row.metadata.get("linked_contact_id") == item["id"]
    ws.store.upsert_manual([replace(person, share_override="share", visible_to=(viewer.subentry_id,))])
    snapshot = await async_refresh_directory(hass, peers=[])
    assert not any(row.metadata.get("linked_contact_id") for row in ws.runtime.phonebook._published_rows(snapshot))
    page = ok(await search(client, endpoint_id="reception", include_quick=True, query="portable"))
    assert page["items"][0]["name"] == person.name


async def test_linked_directory_routes_before_paging_and_after_authorization(hass, ws, hass_ws_client):
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

    websocket_api.async_register_command(hass, websocket_search)
    client = await hass_ws_client(hass)
    viewer, _ = add_account(ws, "reception", extension="420")
    phone, _ = add_account(ws, "studio", extension="418")
    other, _ = add_account(ws, "desk")
    ws.runtime.endpoints.update("reception", entity_ids=("event.test_reception",))
    contact = ok(await ws.call("save", contact={"name": "Elena", "share_override": "share",
        "account_links": [{"entry_id": ws.entry.entry_id, "subentry_id": p.subentry_id} for p in (phone, other)],
        "numbers": [{"raw": "+12025550101", "label": "cell", "private": False, "preferred": True},
                    {"raw": "+12025550102", "label": "work", "private": True}]}))["contact"]
    snapshot = await async_refresh_directory(hass, peers=[])
    published = ws.runtime.phonebook._published_rows(snapshot)
    before = json.loads(dump_roster_json(snapshot))["contacts"]
    after = json.loads(dump_roster_json(published))["contacts"]
    assert "+12025550102" not in str(after)
    for row in after:
        if row["id"] in {"studio", "desk"}:
            assert row["metadata"].pop("linked_contact_id") == contact["id"]
    assert after == before

    for term in ("Elena", "studio", "418", "desk", "5550101"):
        page = ok(await search(client, endpoint_id="reception", include_quick=True, query=term, limit=1))
        assert page["total"] == 1
        person, = page["items"]
        assert person["name"] == "Elena"
        assert person["metadata"]["number_labels"] == {"+12025550101": "cell"}
        accounts = person["metadata"]["linked_accounts"]
        assert {a["id"] for a in accounts} == {"studio", "desk"}
        assert len({a["quick_choices"][0]["key"] for a in [person, *accounts]}) == 3
        assert "+12025550102" not in str(page) and phone.subentry_id not in str(page)
    directory = ws.runtime.directory
    from .test_contact_sharing_ldap_ha import query

    async def authenticate(username, password):
        return username if username == "reception" and password == b"fixture-only-password" else None

    server = LdapDirectoryServer(directory, authenticate, contact_book=lambda: directory.contact_book)
    await server.async_start("127.0.0.1", 0)
    try:
        async def read(*extra):
            rows = await query(server, "reception", managed=False, attributes=("cn", "telephoneNumber", *extra))
            return {row["cn"][0]: row for _, row in rows}

        wire = await read("voipSipAccount", "voipNumberLabel")
        assert "voippreferrednumber" not in wire["Elena"]
        preferred = await read("voipSipAccount", "voipNumberLabel", "voipPreferredNumber")
        assert preferred["Elena"]["voippreferrednumber"] == ("+12025550101",)
        assert set(wire["Elena"]["voipsipaccount"]) == {"studio 418", "desk"}
        assert wire["Elena"]["voipnumberlabel"] == ("cell +12025550101",)
        assert not {"studio", "desk"}.intersection(wire)
        for desk in (await read("mobile"), await read()):
            assert desk["Elena"]["telephonenumber"] == ("+12025550101",)
            assert desk["studio"]["telephonenumber"] == ("418",)
            assert "desk" in desk
            assert "voippreferrednumber" not in str(desk) and "+12025550102" not in str(desk)
        quick = await read("voipQuickDialPosition")
        assert {"Elena", "studio", "desk"}.issubset(quick)
        assert "voipsipaccount" not in str(quick)
    finally:
        await server.async_close()

    def browse(**kwargs):
        return {attrs["cn"][0]: attrs for _, attrs in server.browse_records("", **kwargs) if "cn" in attrs}
    esp = browse(labels=True)
    assert set(esp[b"Elena"]["voipsipaccount"]) == {b"studio 418", b"desk"}
    assert esp[b"Elena"]["voipnumberlabel"] == (b"cell +12025550101",)
    assert browse(own="studio")[b"Elena"]["voipsipaccount"] == (b"desk",)
    contact["visible_to"] = [viewer.subentry_id]
    contact = ok(await ws.call("save", contact=contact))["contact"]
    snapshot = await async_refresh_directory(hass, peers=[])
    public = dump_roster_json(ws.runtime.phonebook._published_rows(snapshot))
    from custom_components.voip_stack.ha.web.phonebook_search import websocket_for_account
    websocket_api.async_register_command(hass, websocket_for_account)
    command = {"type": "voip_stack/phonebook/for_account", "endpoint_id": "reception", "include_quick": True}
    await client.send_json_auto_id(command)
    assert ok(await client.receive_json())["links"] == {"studio": contact["id"], "desk": contact["id"]}
    assert "linked_contact_id" not in public and "+12025550101" not in public
    assert b"Elena" not in browse() and b"studio" in browse()
    assert any("voipsipaccount" in attrs for _, attrs in server.browse_records(viewer.subentry_id))
    contact["numbers"][0]["private"] = True
    ok(await ws.call("save", contact=contact))
    await async_refresh_directory(hass, peers=[])
    await client.send_json_auto_id(command)
    assert "links" not in ok(await client.receive_json())
    page = ok(await search(client, endpoint_id="reception", include_quick=True, query="418"))
    row, = page["items"]
    # The viewer can still see both SIP lines. Their grouping must not
    # reveal the contact label or either of its now-private numbers.
    assert {row["id"], *(a["id"] for a in row["metadata"]["linked_accounts"])} == {"studio", "desk"}
    assert "Elena" not in str(page) and "1202555010" not in str(page)
    assert "linked_account_id" not in dump_roster_json(ws.runtime.phonebook._published_rows(directory.snapshot()))
    assert not any("voipsipaccount" in attrs for _, attrs in server.browse_records(""))


async def test_an_account_without_one_star_still_receives_new_contacts(hass, ws, hass_ws_client, hass_read_only_access_token):
    from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.ha.web.phonebook_search import websocket_watch_quick

    accounts = [add_account(ws, f"line{i}", extension=str(501 + i))[0].subentry_id for i in range(6)]
    viewer = accounts[0]
    ok(await ws.call("save", contact={"name": "Reception", "share_override": "share", "visible_to": accounts,
                                     "numbers": [{"raw": "+12025550122"}]}))
    await async_refresh_directory(hass, peers=[])

    async def listing():
        reply = ok(await ws.call("list", include_quick=True, query="Reception"))
        return reply["items"][0]["assignments"][0], reply["quick_revision"]

    row, revision = await listing()
    assert row["eligible"] == using(row) == sorted(accounts)
    websocket_api.async_register_command(hass, websocket_watch_quick)
    admin = await hass_ws_client(hass)
    visitor = await hass_ws_client(hass, hass_read_only_access_token)
    for client in (visitor, admin):
        await client.send_json_auto_id({"type": "voip_stack/phonebook/watch_quick"})
    failed(await visitor.receive_json(), "unauthorized")
    ok(await admin.receive_json())
    assert (await admin.receive_json())["event"] == {"revision": revision}
    ok(await ws.call("assign_quick", revision=revision, favorites=[
        {"key": row["key"], "add": [], "remove": [viewer]}]))
    row, revision = await listing()
    assert (await admin.receive_json())["event"] == {"revision": revision}
    assert using(row) == sorted(accounts[1:]) and len(row["eligible"]) == 6
    assert row["key"] not in {r["key"] for r in quick_view(hass, viewer)["items"]}
    assert ws.store.quick.layout(viewer) is None
    await ws.store.async_flush()
    restored = ContactStore(hass, ws.entry.entry_id)
    await restored.async_load()
    assert restored.quick.viewers(row["key"], set(accounts)) == sorted(accounts[1:])
    ok(await ws.call("save", contact={"name": "Supplier", "share_override": "share",
                                     "numbers": [{"raw": "+12025550123"}]}))
    await async_refresh_directory(hass, peers=[])
    names = {r["name"] for r in quick_view(hass, viewer)["items"]}
    assert "Supplier" in names and "Reception" not in names
    row, revision = await listing()
    ok(await ws.call("assign_quick", revision=revision, favorites=[
        {"key": row["key"], "add": [viewer], "remove": []}]))
    assert starred(ws, viewer)[-1] == row["key"]
    assert using((await listing())[0]) == sorted(accounts)


async def test_unmanaged_directory_service_cannot_create_phantom_stars(ws):
    from custom_components.voip_stack.ha.contacts.panel_directory import DIRECTORY_SOURCE, PanelRow
    from custom_components.voip_stack.ha.contacts.websocket import _assignments
    from custom_components.voip_stack.pbx.contacts.model import Contact

    service = Contact(id="reception", source_id=DIRECTORY_SOURCE, name="Reception",
                      sip_uris=("sip:reception@example.org",))
    assert _assignments(ws.store, PanelRow(service, "assist", True), {"desk"}) == []


@pytest.mark.parametrize(("private", "preferred"), [(False, True), (False, False), (True, False)])
async def test_esp_linked_sip_name_only_offers_public_preferred_mobile(hass, ws, private, preferred):
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from .test_contact_sharing_ldap_ha import query

    phone, _ = add_account(ws, "casa")
    add_account(ws, "reception", extension="420")
    ok(await ws.call("save", contact={"name": "Casa", "share_override": "share",
        "account_links": [{"entry_id": ws.entry.entry_id, "subentry_id": phone.subentry_id}],
        "numbers": [{"raw": "+12025550129", "label": "cell", "private": private, "preferred": preferred}]}))
    await async_refresh_directory(hass, peers=[])
    directory = ws.runtime.directory

    async def authenticate(username, password):
        return username if username == "reception" and password == b"fixture-only-password" else None

    server = LdapDirectoryServer(directory, authenticate, contact_book=lambda: directory.contact_book)
    await server.async_start("127.0.0.1", 0)
    try:
        attrs = ("cn", "uid", "telephoneNumber", "voipSipAccount", "voipNumberLabel", "voipPreferredNumber")
        rows = await query(server, "reception", managed=False, attributes=attrs)
        if private:
            assert "+12025550129" not in repr(rows)
            assert any(row["uid"] == ("casa",) for _, row in rows)
        else:
            row, = [r for _, r in rows if r.get("cn") == ("Casa",)]
            assert row.get("voippreferrednumber") == (("+12025550129",) if preferred else None)
            assert row["voipsipaccount"] == ("casa",)
            assert row["voipnumberlabel"] == ("cell +12025550129",)
    finally:
        await server.async_close()


async def test_grouped_private_mobile_keeps_the_sip_star_and_its_audience(hass, ws):
    from custom_components.voip_stack.ha.contacts.quick import destination_key

    phone, _ = add_account(ws, "casa")
    viewer, _ = add_account(ws, "test")
    await async_refresh_directory(hass, peers=[])
    ok(await ws.call("save", contact={"name": "Casa", "account_links": [
        {"entry_id": ws.entry.entry_id, "subentry_id": phone.subentry_id}],
        "numbers": [{"raw": "+12025550129", "label": "cell", "private": True}]}))
    await async_refresh_directory(hass, peers=[])
    listing = ok(await ws.call("list", query="Casa", include_quick=True))
    item, = listing["items"]
    choice, = item["assignments"]
    assert choice["key"] == destination_key(phone.subentry_id)
    assert viewer.subentry_id in choice["selected"] and phone.subentry_id not in choice["eligible"]
    assert "+12025550129" not in repr(choice)
    ok(await ws.call("assign_quick", revision=listing["quick_revision"], favorites=[
        {"key": choice["key"], "add": [], "remove": [viewer.subentry_id]}]))
    updated, = ok(await ws.call("list", query="Casa", include_quick=True))["items"]
    assert viewer.subentry_id not in updated["assignments"][0]["selected"]


async def test_visible_sip_siblings_group_without_exposing_private_details(hass, ws, hass_ws_client):
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from .test_contact_sharing_ldap_ha import query

    websocket_api.async_register_command(hass, websocket_search)
    client = await hass_ws_client(hass)
    viewer, _ = add_account(ws, "reception", extension="420")
    ws.runtime.endpoints.update("reception", entity_ids=("event.test_reception",))
    lines = [add_account(ws, key, extension=ext)[0] for key, ext in
             (("studio", "418"), ("desk", ""), ("hiddenline", "439"))]
    ws.store.set_destination_visibility(lines[-1].subentry_id, "hidden", ())
    saved = ok(await ws.call("save", contact={"name": "Confidential", "email": "private@example.org",
        "account_links": [{"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id} for row in lines],
        "numbers": [{"raw": "+12025550129", "label": "cell", "private": True}]}))["contact"]
    snapshot = await async_refresh_directory(hass, peers=[])
    serialized = dump_roster_json(ws.runtime.phonebook._published_rows(snapshot))
    rows = json.loads(serialized)["contacts"]
    visible = [r for r in rows if r["id"] in {"studio", "desk"}]
    assert len(visible) == 2
    assert visible[1]["metadata"]["linked_account_id"] == visible[0]["id"]
    for term in ("418", "desk"):
        result = ok(await search(client, endpoint_id="reception", include_quick=True, query=term, limit=1))
        assert result["total"] == 1
        main, = result["items"]
        linked, = main["metadata"]["linked_accounts"]
        assert {main["id"], linked["id"]} == {"studio", "desk"}
        assert main["quick_choices"][0]["key"] != linked["quick_choices"][0]["key"]

    async def authenticate(username, password):
        return username if username == "reception" and password == b"fixture-only-password" else None

    directory = ws.runtime.directory
    server = LdapDirectoryServer(directory, authenticate, contact_book=lambda: directory.contact_book)
    await server.async_start("127.0.0.1", 0)
    try:
        async def read(*attributes):
            return [r for _, r in await query(server, "reception", managed=False,
                                              attributes=("uid", "cn", "telephoneNumber", *attributes))
                    if "uid" in r]

        plain = await read()
        assert {r["uid"][0] for r in plain} >= {"studio", "desk"}
        grouped = await read("voipSipAccount", "voipNumberLabel")
        primary, = [r for r in grouped if r["uid"][0] in {"studio", "desk"}]
        extra, = primary["voipsipaccount"]
        assert {primary["uid"][0], extra.split()[0]} == {"studio", "desk"}
        assert "voipnumberlabel" not in primary
        for secret in ("confidential", saved["id"], "12025550129", "hiddenline", "private@example.org",
                       viewer.subentry_id, *(r.subentry_id for r in lines)):
            assert secret.casefold() not in str((serialized, result, plain, grouped)).casefold()
        for own in ("desk", "studio"):
            assert not any("voipsipaccount" in attrs for _, attrs in server.browse_records("", own=own))
        ok(await ws.call("save", contact={**saved, "share_override": "hide"}))
        snapshot = await async_refresh_directory(hass, peers=[])
        assert "linked_account_id" not in dump_roster_json(ws.runtime.phonebook._published_rows(snapshot))
        assert not any("voipsipaccount" in r for r in await read("voipSipAccount"))
        page = ok(await search(client, endpoint_id="reception", include_quick=True, query="418"))
        row, = page["items"]
        assert row["id"] == "studio" and "linked_accounts" not in row["metadata"]
    finally:
        await server.async_close()


async def test_choosing_the_default_number_of_a_person_moves_no_star(hass, ws):
    from custom_components.voip_stack.ha.configuration.quick_contacts import esp_quick_items, quick_view
    from custom_components.voip_stack.ha.contacts.quick import destination_key
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner

    home, _ = add_account(ws, "casa", extension="420")
    desk, _ = add_account(ws, "desk", extension="421")
    other, _ = add_account(ws, "other", extension="422")
    first, second = "+12025550129", "+12025550130"
    ok(await ws.call("save", contact={"name": "Casa", "share_override": "share",
        "account_links": [{"entry_id": ws.entry.entry_id, "subentry_id": home.subentry_id}],
        "numbers": [{"raw": first, "label": "cell", "private": False, "preferred": True},
                    {"raw": second, "label": "cell", "private": False, "preferred": False}]}))
    await async_refresh_directory(hass, peers=[])

    async def listed():
        row, = ok(await ws.call("list", query="Casa", include_quick=True))["items"]
        return row

    row = await listed()
    a, b, sip = row["assignments"]
    # The person is already on every list with the SIP account.
    assert sip["key"] == destination_key(home.subentry_id) and sip["selected"] == sip["eligible"]
    assert home.subentry_id not in sip["eligible"]
    assert not a["selected"] and not b["selected"]

    def shown(account):
        view = quick_view(hass, account.subentry_id)
        assert esp_quick_items(hass, account.subentry_id) == view["items"]
        return [r["key"] for r in view["items"]]

    arrange(hass, desk.subentry_id, (a["key"], destination_key(other.subentry_id), b["key"]))
    assert sip["key"] in shown(other) and sip["key"] not in shown(home)
    before = {account.subentry_id: shown(account) for account in (home, desk, other)}
    esp = EspHomeProvisioner(hass, ws.entry)
    signature = esp._contact_signature(ws.runtime.directory, "other")
    row["numbers"][0]["preferred"] = False
    ok(await ws.call("save", contact=row))
    await async_refresh_directory(hass, peers=[])
    assert before == {account.subentry_id: shown(account) for account in (home, desk, other)}
    assert before[desk.subentry_id][:3] == [a["key"], destination_key(other.subentry_id), b["key"]]
    # The ESP offers the numbers behind the SIP star, so it refreshes.
    assert signature != esp._contact_signature(ws.runtime.directory, "other")


async def test_linked_quick_dial_honors_both_audiences_on_esp_and_physical_keys(hass, ws, socket_enabled):
    from custom_components.voip_stack.ha.configuration.quick_contacts import esp_quick_items, quick_view
    from custom_components.voip_stack.ha.configuration.physical_phone_quick import account_layout
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from .test_contact_sharing_ldap_ha import query
    from .test_physical_phone_flow_ha import AssetCatalog, PROFILE
    from .test_physical_phone_runtime_ha import phone

    home, _ = add_account(ws, "casa", extension="420")
    desk, _ = add_account(ws, "kitchen", extension="421")
    guest, _ = add_account(ws, "guest", extension="422")
    other, _ = add_account(ws, "other", extension="423")
    ws.store.set_destination_visibility(home.subentry_id, "visible", (home.subentry_id, desk.subentry_id, guest.subentry_id))
    public = ["+12025550129", "+12025550130"]
    secret = "+12025550131"
    ok(await ws.call("save", contact={"name": "Casa", "share_override": "share",
        "visible_to": [home.subentry_id, desk.subentry_id, other.subentry_id],
        "account_links": [{"entry_id": ws.entry.entry_id, "subentry_id": home.subentry_id}],
        "numbers": [{"raw": n, "label": "cell", "private": n == secret, "preferred": False}
                    for n in [*public, secret]]}))
    await async_refresh_directory(hass, peers=[])
    # The guest may call the extension, but never learns the person's numbers.
    for viewer_account, sees in ((home, False), (guest, True), (other, False)):
        view = quick_view(hass, viewer_account.subentry_id)
        assert any(r.get("endpoint_id") == "casa" for r in view["items"]) == sees
        assert not any(number in repr(view) for number in [*public, secret])
    item, = ok(await ws.call("list", query="Casa", include_quick=True))["items"]
    sip = item["assignments"][-1]
    assert sip["linked"] and using(sip) == sip["eligible"] == sorted((desk.subentry_id, guest.subentry_id))
    assert secret not in repr(item["assignments"])
    directory = ws.runtime.directory
    viewer = desk.subentry_id

    async def authenticate(username, password):
        return username if password == b"fixture-only-password" else None

    server = LdapDirectoryServer(directory, authenticate, viewer_for=lambda _: viewer,
        quick_for=lambda owner: esp_quick_items(hass, owner), quick_revision=ws.store.quick.revision,
        number_uri=lambda n: f"sip:{n}@example.org", esp_reserve_for=lambda principal: 0,
        contact_book=lambda: directory.contact_book)
    await server.async_start("127.0.0.1", 0)
    try:
        rows = await query(server)
        assert sum(r.get("uid") == ("casa",) for _, r in rows) == 1
        assert not any(number in repr(rows) for number in [*public, secret])
        attrs = ("uid", "cn", "telephoneNumber", "voipSipAccount", "voipNumberLabel")
        enriched = await query(server, attributes=(*attrs, "voipPreferredNumber", "voipQuickDialPosition"))
        favorite, = [r for _, r in enriched if r.get("uid") == ("casa",)]
        assert favorite["telephonenumber"] == ("420",)
        assert favorite["voipsipaccount"] == ("casa 420",)
        assert favorite["voipnumberlabel"] == tuple(f"cell {n}" for n in public)
        assert "voippreferrednumber" not in favorite and secret not in repr(enriched)
        assert "voipquickdialposition" in favorite
        book = await query(server, managed=False, attributes=attrs)
        assert all(number in repr(book) for number in public) and secret not in repr(book)
        viewer = home.subentry_id
        own = await query(server)
        assert not any(r.get("uid") == ("casa",) for _, r in own)
        assert not any(number in repr(own) for number in [*public, secret])
    finally:
        await server.async_close()
    profile, _ = AssetCatalog().profiles[PROFILE]
    profile["capabilities"].update(clear_keys=True, sparse_keys=True)
    physical = phone(lines=[{"endpoint_id": "kitchen", "slot": "1"}])
    selection = {"mode": "follow", "line": "1", "account": desk.subentry_id, "slots": ["1", "2", "3"]}
    layout = account_layout(hass, ws.entry, physical, profile, selection)
    assert any(k["function"] == "blf" and k["target"] == "casa" for k in layout.keys)
    assert not any(number in repr(layout) for number in [*public, secret])


@pytest.mark.parametrize("favorite", ["default_sip", "arranged_sip", "arranged_number"])
async def test_esp_signature_tracks_public_long_press_choices_only(hass, ws, favorite):
    from custom_components.voip_stack.ha.configuration.quick_contacts import esp_quick_items
    from custom_components.voip_stack.ha.contacts.quick import destination_key, number_key
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner

    home, _ = add_account(ws, "casa", extension="420")
    desk, _ = add_account(ws, "desk", extension="421")
    row = ok(await ws.call("save", contact={"name": "Casa", "share_override": "share",
        "account_links": [{"entry_id": ws.entry.entry_id, "subentry_id": home.subentry_id}],
        "numbers": [{"raw": "+12025550129", "label": "cell", "private": False, "preferred": False},
                    {"raw": "+12025550130", "label": "work", "private": False, "preferred": False}]}))["contact"]
    await async_refresh_directory(hass, peers=[])
    card = ws.store.manual_contact(row["id"])
    key = number_key(card, card.numbers[0]) if favorite == "arranged_number" else destination_key(home.subentry_id)
    if favorite != "default_sip":
        arrange(hass, desk.subentry_id, (key,))
    esp = EspHomeProvisioner(hass, ws.entry)
    directory = ws.runtime.directory
    def signature():
        assert key in {item["key"] for item in esp_quick_items(hass, desk.subentry_id)}
        return esp._contact_signature(directory, "desk")

    async def update(**fields):
        current = ws.store.manual_contact(row["id"])
        first, alternative = current.numbers
        ws.store.upsert_manual([replace(current, numbers=(first, replace(alternative, **fields)))])
        await async_refresh_directory(hass, peers=[])
        return signature()

    original = signature()
    renamed = await update(label="home")
    changed = await update(raw="+12025550131")
    hidden = await update(private=True)
    assert len({original, renamed, changed, hidden}) == 4
    assert await update(raw="+12025550132", label="cell") == hidden
    assert await update(private=False) != hidden


@pytest.mark.parametrize("profile", [False, True])
async def test_assist_shortcut_is_selectable_per_account_and_shared(hass, ws, profile):
    from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view
    from custom_components.voip_stack.ha.configuration.const import CONF_ASSIST_ENDPOINT_ENABLED, CONF_ASSIST_EXTENSION
    from custom_components.voip_stack.ha.configuration.physical_phone_quick import _destination

    desk, _ = add_account(ws, "desk", extension="420")
    kitchen, _ = add_account(ws, "kitchen", extension="421")
    if profile:
        record = ConfigSubentry(subentry_type="assist_phone", title="Helper", unique_id="helper",
                                data={"extension":"666", "name":"Helper"})
        hass.config_entries.async_add_subentry(ws.entry, record)
    else:
        ws.runtime.assist_config.update({CONF_ASSIST_ENDPOINT_ENABLED:True, CONF_ASSIST_EXTENSION:"666", "name":"Helper"})
    await async_refresh_directory(hass, peers=[])
    async def listing():
        result = ok(await ws.call("list", kind="assist", include_quick=True))
        item, = result["items"]
        return item, result["quick_revision"]

    def shortcuts(viewer):
        return [r for r in quick_view(hass, viewer.subentry_id)["items"] if r["kind"] == "assist"]

    row, revision = await listing()
    option, = row["assignments"]
    assert row["directory_visibility"] == "visible" and option["selected"] == option["eligible"]
    # One save hides nothing here: it removes the star from every account.
    ok(await ws.call("set_destination_visibility", subentry_id=row["id"], previous="visible", visibility="visible",
                     favorites=[{"key": option["key"], "add": [], "remove": option["eligible"]}]))
    row, revision = await listing()
    option, = row["assignments"]
    assert option["eligible"] and not option["selected"]
    assert {desk.subentry_id, kitchen.subentry_id} <= set(option["eligible"])
    ok(await ws.call("assign_quick", revision=revision, favorites=[
        {"key": option["key"], "add": [desk.subentry_id], "remove": []}]))
    route, = shortcuts(desk)
    assert not shortcuts(kitchen)
    assert route["extension"] == "666" and not route["endpoint_id"]
    assert _destination(ws.runtime, route) == (row["id"], False)
    row, revision = await listing()
    ok(await ws.call("assign_quick", revision=revision, favorites=[
        {"key": option["key"], "add": [kitchen.subentry_id], "remove": []}]))
    assert len(shortcuts(kitchen)) == len(shortcuts(desk)) == 1
    # Hiding it and showing it again keeps every choice.
    for previous, visibility, listed in (("visible", "hidden", 0), ("hidden", "visible", 1)):
        ok(await ws.call("set_destination_visibility", subentry_id=row["id"], previous=previous, visibility=visibility))
        await async_refresh_directory(hass, peers=[])
        assert len(shortcuts(kitchen)) == len(shortcuts(desk)) == listed
        saved, = (await listing())[0]["assignments"]
        assert {desk.subentry_id, kitchen.subentry_id} <= set(saved["selected"])
        assert bool(saved["eligible"]) == bool(listed)


async def test_quick_photos_are_scoped_to_authorized_card_numbers(hass, ws, hass_ws_client, hass_read_only_access_token,
                                                                  tmp_path):
    from custom_components.voip_stack.ha.configuration.quick_contacts import choices, esp_quick_items, quick_view
    from custom_components.voip_stack.ha.contacts.photo_http import photo_path
    from custom_components.voip_stack.ha.contacts.photos import PhotoStore
    from custom_components.voip_stack.ha.web.phonebook_search import websocket_for_account, websocket_set_quick
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from .test_contact_book_directory_ha import manual
    from .test_contact_photo_http_ha import get, png

    for handler in (websocket_for_account, websocket_set_quick):
        websocket_api.async_register_command(hass, handler)
    client = await hass_ws_client(hass)
    visitor = await hass_ws_client(hass, hass_read_only_access_token)
    sales, _ = add_account(ws, "sales", extension="403")
    desk, _ = add_account(ws, "desk", extension="400")
    for identity in ("sales", "desk"):
        ws.runtime.endpoints.update(identity, entity_ids=(f"event.test_{identity}",))
    hass.config.config_dir = str(tmp_path)
    photos = ws.runtime.contact_photos = PhotoStore(hass, ws.entry.entry_id)
    red = await photos.async_store(png("red"))
    blue = await photos.async_store(png("blue"))
    ws.store.upsert_manual([
        replace(manual("vendor", "Supplier", "+12025550122", "+12025550123"),
                photo=red, share_override="share"),
        replace(manual("no-photo", "No picture", "+12025550124"), share_override="share"),
    ])
    synced = remote(ws.source_id, "vendor", "Supplier", "+12025550125", photo=blue)
    ws.store.replace_partition(ws.source_id, [synced])
    ws.store.set_contact_visibility(ws.source_id, synced.id, value="share",
                                    visible_to=(sales.subentry_id,))
    snapshot = await async_refresh_directory(hass, peers=[])
    for viewer in (sales, desk):
        arrange(hass, viewer.subentry_id, [row["key"] for row in choices(ws.entry, viewer.subentry_id, include_all=True)
                                           if row["number"] in ("+12025550122", "+12025550125")])

    async def command(endpoint="sales", user=client, operation="for_account", **payload):
        await user.send_json_auto_id({"type": "voip_stack/phonebook/" + operation, "endpoint_id": endpoint, **payload})
        return await user.receive_json()

    failed(await command(user=visitor, include_quick=True), "unauthorized")
    assert "photo_url" not in str(ok(await command()))
    view = ok(await command(include_quick=True))["quick"]
    urls = {pid: photo_path(ws.store.photo_token(pid), pid) for pid in (red, blue)}
    expected = {"+12025550122": urls[red], "+12025550125": urls[blue]}

    def pictures(view):
        return {r["number"]: r["photo_url"] for r in view["items"] if "photo_url" in r}

    assert pictures(view) == expected
    assert pictures(ok(await command("desk", include_quick=True))["quick"]) == {"+12025550122": urls[red]}
    for pid in (red, blue):
        assert (await get(hass, ws.store.photo_token(pid), pid + ".jpg")).status == 200
    updated = ok(await command(operation="set_quick", revision=view["revision"], action="replace",
                               keys=[r["key"] for r in reversed(view["items"])]))["quick"]
    assert pictures(updated) == expected
    assert "photo_url" not in str(quick_view(hass, sales.subentry_id))
    assert "photo_url" not in str(esp_quick_items(hass, sales.subentry_id))
    assert "contact_photo/" not in dump_roster_json(ws.runtime.phonebook._published_rows(snapshot))
    ws.store.set_contact_visibility(ws.source_id, synced.id, value="hide", visible_to=())
    assert urls[blue] not in str(ok(await command(include_quick=True)))
    await ws.store.async_flush()
