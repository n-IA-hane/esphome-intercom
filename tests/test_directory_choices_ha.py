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
from .test_group_configuration_native_ha import add_account, prepare_flows
from .test_linked_contacts_ha import account
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
)
from .test_trunk_form_sections_ha import credentials, editor

pytestmark = pytest.mark.ha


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
            quick_dial=False,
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
        ok(await ws.call("set_presentation", targets=selected, quick_dial=True))
        assert sum(c.quick_dial for c in directory.contact_book.shared()) == 2
        shortcuts = [r for r in destination_options(hass, ws.entry) if r["label"].startswith("Shop ")]
        assert [r["value"] for r in shortcuts] == ["+12025550000", "+12025550001"]
        assert directory.resolve("Shop 0000") is None
        failed(
            await ws.call(
                "set_presentation",
                targets=[*selected, {"source_id": "manual", "id": "gone"}],
                quick_dial=False,
            ),
            "invalid_contact",
        )
        assert sum(c.quick_dial for c in directory.contact_book.shared()) == 2
        server = LdapDirectoryServer(
            directory, lambda *_: None, contact_book=lambda: directory.contact_book
        )
        assert any(
            row.get("cn") == (b"Shop 0007",) for _, row, _ in server.ranked_records()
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
                "quick_dial": False,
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
            "quick_dial": True,
        }
    )
    failed(await client.receive_json(), "unauthorized")
    ok(await ws.call("set_share", contact_id=item["id"], value="hide"))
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
            quick_dial=True,
            ringtone_id=tone.subentry_id,
        )
    )
    ws.store.apply_delta(ws.source_id, [replace(c, name="New name")], [])
    current = ws.runtime.directory.contact_book.caller_contact("+12025550121")
    assert current.ringtone_id == tone.subentry_id and current.quick_dial
    assert not ws.runtime.directory.contact_book.shared()
    ws.store.replace_partition(ws.source_id, [])
    ws.store.replace_partition(ws.source_id, [c])
    current = ws.runtime.directory.contact_book.caller_contact("+12025550121")
    assert current.ringtone_id == "" and not current.quick_dial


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


def test_import_updates_an_explicit_extension_without_losing_the_existing_quick_choice():
    from custom_components.voip_stack.pbx.contacts.import_plan import plan_import
    from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

    old = Contact(
        id="desk",
        source_id="manual",
        name="Office",
        numbers=(ContactNumber("12345"),),
        quick_dial=False,
        directory_only=True,
    )
    incoming = replace(
        old, extension="412", sip_uris=("sip:office@example.org",), quick_dial=True
    )
    plan = plan_import(
        [incoming], {"desk": old}, {"desk"}, merge=True, check_routes=lambda *_: []
    )
    updated = plan.changes["desk"]
    assert updated.has_route() and updated.extension == "412" and not updated.quick_dial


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
