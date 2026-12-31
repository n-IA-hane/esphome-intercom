"""A contact can name several SIP accounts without publishing its private numbers."""

import json

import pytest
from homeassistant.config_entries import ConfigSubentry

from .test_contacts_websocket_ha import (
    PREFIX, SECRET, book_lab as book_lab, failed, lab as lab, manual, ok, ws as ws,
)
from .test_trunk_access_ha import _custom_integrations as _custom_integrations

pytestmark = pytest.mark.ha


def account(ws, username, extension, name="Office"):
    row = ConfigSubentry(
        subentry_type="phone", title=name, unique_id=f"phone:{username}",
        data={"kind": "sip_account", "name": name, "username": username, "password": SECRET,
              "extension": extension, "username_source": "user", "enabled": True},
    )
    ws.hass.config_entries.async_add_subentry(ws.entry, row)
    return {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}


async def test_manual_number_identity_survives_reload_and_edits_but_not_deletion(ws):
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    ws.store.upsert_manual([manual("alex", "Alex", "03111111", "03222222")])
    first, second = ws.store.manual_contact("alex").numbers
    assert first.number_id and first.number_id != second.number_id
    await ws.store.async_flush()
    reloaded = ContactStore(ws.hass, ws.entry.entry_id)
    await reloaded.async_load()
    assert reloaded.manual_contact("alex").number_by_id(second.number_id).raw == "03222222"
    saved = ok(await ws.call("save", contact={"id": "alex", "name": "Alex",
        "numbers": [{"number_id": second.number_id, "raw": "03333333", "label": "cell"}]}))["contact"]
    assert saved["numbers"][0]["number_id"] == second.number_id
    assert ws.store.manual_contact("alex").numbers[0].raw == "03333333"
    failed(await ws.call("save", contact={"id": "alex", "name": "Alex",
        "numbers": [{"number_id": first.number_id, "raw": "03111111"}]}), "contact_changed")
    saved = ok(await ws.call("save", contact={"id": "alex", "name": "Alex",
        "numbers": ["03111111"]}))["contact"]
    assert saved["numbers"][0]["number_id"] not in {first.number_id, second.number_id}


async def test_explicit_links_survive_account_rename_and_never_follow_a_reused_login(ws):
    from custom_components.voip_stack.ha.configuration.store import manual_contact_dicts

    desk = account(ws, "desk-a", "101")
    lab_phone = account(ws, "desk-b", "102")
    contact = ok(await ws.call("save", contact={
        "name": "Office", "account_links": [desk, lab_phone],
        "numbers": [{"raw": "03123456", "label": "cell", "private": True}],
    }))["contact"]
    assert contact["account_links"] == [desk, lab_phone]
    assert not any(row["id"] == contact["id"] for row in manual_contact_dicts(ws.entry))
    for link in (desk, lab_phone):
        assert ws.store.contact_for_account(**link).id == contact["id"]
    row = ws.entry.subentries[desk["subentry_id"]]
    ws.hass.config_entries.async_update_subentry(ws.entry, row, unique_id="phone:desk-c",
        data={**row.data, "username": "desk-c", "extension": "103"})
    assert ws.store.contact_for_account(**desk).id == contact["id"]
    ws.hass.config_entries.async_remove_subentry(ws.entry, desk["subentry_id"])
    fresh = account(ws, "desk-c", "103")
    assert ws.store.contact_for_account(**fresh) is None
    assert ws.store.contact_for_account(**lab_phone).id == contact["id"]
    ok(await ws.call("delete", ids=[contact["id"]]))
    assert ws.store.contact_for_account(**lab_phone) is None
    assert lab_phone["subentry_id"] in ws.entry.subentries


async def test_private_number_is_available_for_matching_but_not_for_publication(ws):
    from custom_components.voip_stack.ha.configuration.store import manual_contact_dicts
    from custom_components.voip_stack.ha.contacts.runtime import export_contacts

    phone = account(ws, "alex-office", "104")
    contact = ok(await ws.call("save", contact={"name": "Alex", "account_links": [phone],
        "numbers": [{"raw": "+9613111111", "label": "cell", "private": True, "preferred": True},
                    {"raw": "+9613222222", "label": "work"}]}))["contact"]
    private = contact["numbers"][0]
    assert ws.runtime.directory.caller_display_name("03111111") == "Alex"
    public = next(r for r in manual_contact_dicts(ws.entry) if r["id"] == contact["id"])
    assert public["number"] == "+9613222222"
    assert public["metadata"]["contact_numbers"] == ["+9613222222"]
    assert "3111111" not in json.dumps(export_contacts(ws.entry, ws.store))
    for fmt in ("json", "vcf", "csv"):
        exported = ok(await ws.call("export", format=fmt, include_private=True))["content"]
        for forbidden in ("3111111", private["number_id"], phone["subentry_id"], SECRET):
            assert forbidden not in exported
        preview = ok(await ws.call("import_preview", format=fmt, content=exported))
        ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"], revision=preview["revision"]))
        assert ws.store.contact_for_account(**phone).number_by_id(private["number_id"]).private


async def test_account_picker_is_admin_only(ws, hass, hass_ws_client, hass_read_only_access_token):
    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json_auto_id({"type": PREFIX + "accounts"})
    failed(await client.receive_json(), "unauthorized")
    phone = account(ws, "alex-office", "104")
    result = ok(await ws.call("accounts", subentry_id=phone["subentry_id"]))
    assert SECRET not in json.dumps(result) and "password" not in json.dumps(result)
    assert result["entry_id"] == ws.entry.entry_id
    assert any(row["subentry_id"] == phone["subentry_id"] for row in result["accounts"])


@pytest.mark.parametrize("outcome", ["cancel", "stale", "create"])
async def test_new_phone_uses_the_native_flow_and_links_only_after_admission(ws, outcome):
    from .support.ha_frontend import prepare_frontend_dependency

    ws.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(ws.hass)
    before = set(ws.entry.subentries)
    opened = ok(await ws.call("save", contact={"name": "Field office",
        "numbers": [{"raw": "03123456", "label": "cell"}]}, create_account={"extension": "485"}))
    assert set(opened) == {"flow_id", "contact_id"}
    assert not ws.store.contacts("manual") and set(ws.entry.subentries) == before
    manager = ws.hass.config_entries.subentries
    result = await manager.async_configure(opened["flow_id"])
    assert result["step_id"] == "sip_account"
    defaults = {key.schema: key.default() for key in result["data_schema"].schema
                if key.schema in {"name", "username", "extension", "password"}}
    assert defaults["name"] == "Field office"
    assert defaults["username"] == defaults["extension"] == "485"
    assert defaults["password"] and defaults["password"] not in json.dumps(opened)
    if outcome == "cancel":
        manager.async_abort(opened["flow_id"])
    else:
        if outcome == "stale":
            ws.store.upsert_manual([manual("field_office", "Updated elsewhere", "03111111")])
        result = await manager.async_configure(opened["flow_id"], {
            "name": "Field office", "extension": "485", "username": "485", "password": SECRET,
        })
    if outcome != "create":
        assert set(ws.entry.subentries) == before
        if outcome == "stale":
            assert result["type"] == "abort" and result["reason"] == "account_changed"
            assert ws.store.manual_contact("field_office").name == "Updated elsewhere"
        else:
            assert not ws.store.contacts("manual")
        return
    assert result["type"] == "create_entry"
    new, = set(ws.entry.subentries) - before
    assert ws.entry.subentries[new].unique_id == "phone:485"
    contact = ws.store.contact_for_account(ws.entry.entry_id, new)
    assert contact.id == opened["contact_id"] and contact.numbers[0].private
    assert SECRET not in json.dumps(ok(await ws.call("accounts", subentry_id=new)))


async def test_invalid_or_duplicate_link_cannot_claim_another_contacts_phone(ws):
    phone = account(ws, "lab", "101")
    saved = ok(await ws.call("save", contact={"name": "Lab", "account_links": [phone]}))["contact"]
    assert saved["account_links"] == [phone]
    for bad_link in ({**phone, "entry_id": "different"}, {**phone, "password": SECRET}):
        failed(await ws.call("save", contact={"name": "Stranger", "account_links": [bad_link]}), "invalid_contact")
    for bad_link in (phone, {**phone, "subentry_id": "deleted"}):
        failed(await ws.call("save", contact={"name": "Stranger", "account_links": [bad_link]}), "contact_changed")
    failed(await ws.call("import_commit", mode="merge", contacts=[saved]), "invalid_contact")
    assert ws.store.contact_for_account(**phone).id == saved["id"]
    assert len(ws.store.contacts("manual")) == 1


async def test_combined_contact_search_preserves_both_account_routes_and_a_public_alias(ws):
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    links = [account(ws, "lab-a", "481", "Study"), account(ws, "lab-b", "482", "Cabin")]
    sync_registry_from_entry(ws.hass, ws.entry)
    await async_refresh_directory(ws.hass, peers=[])
    before = ws.runtime.directory.snapshot()
    targets = ("lab-a", "lab-b", "481", "482", "Study", "Cabin")
    previous = {key: ws.runtime.directory.resolve(key).id for key in targets}
    existing = ok(await ws.call("save", contact={"name": "Alex", "numbers": ["+9613222222"]}))["contact"]
    linked = ok(await ws.call("save", contact={**existing, "account_links": links}))["contact"]
    assert linked["id"] == existing["id"]
    await async_refresh_directory(ws.hass, peers=[])
    current = ws.runtime.directory.snapshot()
    assert len(current) == len(before) + 1
    assert {key: ws.runtime.directory.resolve(key).id for key in targets} == previous
    assert resolve_ha_router("Alex", list(current), trunk_ready=True).entry.id == "lab-a"
    route = resolve_ha_router("+9613222222", list(current), trunk_ready=True)
    assert route.action is RouteAction.TRUNK and route.target == "+9613222222"
    for query in ("Alex", "Study", "lab-b", "482"):
        listing = ok(await ws.call("list", query=query))
        assert listing["total"] == 1
        item = listing["items"][0]
        assert item["id"] == existing["id"]
        assert {account["extension"] for account in item["accounts"]} == {"481", "482"}
    assert ok(await ws.call("list", kind="sip_account", query="48"))["total"] == 2
    failed(await ws.call("save", contact={**linked, "extension": "481"}), "namespace_conflict")
    failed(await ws.call("save", contact=linked, previous_revision=existing["revision"]), "contact_changed")
    recovered = ok(await ws.call("accounts", subentry_id=links[1]["subentry_id"]))
    assert recovered["contact"]["id"] == existing["id"]
    assert SECRET not in json.dumps(recovered)


@pytest.mark.parametrize("imported", [True, False])
async def test_tel_matching_a_linked_line_is_one_choice_on_card_esp_and_assist(ws, imported):
    from dataclasses import replace

    from custom_components.voip_stack.ha.assist.contact_choices import contact_choice
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.ha.web.phonebook_search import directory_page
    from custom_components.voip_stack.pbx.contacts.model import AccountLink, ContactNumber

    links = (account(ws, "lab-a", "205", "Alex Studio"), account(ws, "lab-b", "206", "Portable"))
    sync_registry_from_entry(ws.hass, ws.entry)
    mobile = "+9613222222"
    saved = replace(manual("alex", "Alex"), directory_only=imported,
        account_links=tuple(AccountLink(**link) for link in links), numbers=(
            ContactNumber("205", label="work", preferred=imported),
            ContactNumber(mobile, label="cell", preferred=not imported),
            ContactNumber("+9613333333", label="cell", private=True)))
    ws.store.upsert_manual([saved])
    snapshot = await async_refresh_directory(ws.hass, peers=[])
    directory = ws.runtime.directory
    book = directory.contact_book
    server = LdapDirectoryServer(directory, lambda *_: None, contact_book=lambda: directory.contact_book)
    viewer = "other"
    visible = directory.listed_destinations(viewer)
    page = directory_page(book, "Alex", 0, 10, viewer, visible)
    row, = page["items"]
    assert {line["extension"] for line in row["metadata"]["linked_accounts"]} == {"205", "206"}
    assert row["number"] == mobile
    assert row["metadata"]["contact_numbers"] == [mobile]
    assert row["metadata"]["number_labels"] == {mobile: "cell"}
    published, = [r for r in ws.runtime.phonebook._published_rows(snapshot) if r.name == "Alex"]
    assert published.number == mobile
    assert published.metadata.get("contact_numbers", [mobile]) == [mobile]
    assert published.metadata["number_labels"] == {mobile: "cell"}
    line = directory.resolve("205")
    for own in ("", line.reference.endpoint_id):
        merged, = [attrs for _, attrs, _ in server.browse_records(viewer, own=own, labels=True)
                   if attrs.get("cn") == (b"Alex",)]
        assert merged["voipnumberlabel"] == (b"cell " + mobile.encode(),)
        assert merged.get("voippreferrednumber") == (None if imported else (mobile.encode(),))
        assert merged["telephonenumber"] == (mobile.encode(),)
        assert set(merged["voipsipaccount"]) == ({b"lab-b 206"} if own else {b"lab-a 205", b"lab-b 206"})
    assert {attrs["cn"] for _, attrs, _ in server.ranked_records(viewer) if "cn" in attrs} >= {
        (b"Alex",), (b"Alex Studio",), (b"Portable",)}
    choice = contact_choice(directory, directory.snapshot(), "Alex", "work", viewer=viewer, allowed=lambda _: True)
    assert choice.error == "contact_number_missing"
    assert [n.raw for n in ws.store.manual_contact("alex").numbers] == ["205", mobile, "+9613333333"]
    ws.store.set_destination_visibility(links[0]["subentry_id"], "hidden")
    await async_refresh_directory(ws.hass, peers=[])
    page = directory_page(directory.contact_book, "Alex", 0, 10, viewer, directory.listed_destinations(viewer))
    assert "205" not in json.dumps(page)
    assert "lab-a" not in json.dumps(page)
    merged, = [attrs for _, attrs, _ in server.browse_records(viewer, labels=True) if attrs.get("cn") == (b"Alex",)]
    assert merged["telephonenumber"] == (mobile.encode(),)
    assert merged["voipsipaccount"] == (b"lab-b 206",)


async def test_only_tel_is_a_linked_line_and_the_contact_name_keeps_its_own_audience(ws):
    from dataclasses import replace

    from custom_components.voip_stack.ha.assist.contact_choices import contact_choice
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.directory.call_photo import offered_photo
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.contacts.model import AccountLink, ContactNumber

    link = account(ws, "lab-a", "205", "Desk")
    viewer = account(ws, "source", "206")["subentry_id"]
    sync_registry_from_entry(ws.hass, ws.entry)
    card = replace(manual("chiara", "Chiara Example"), directory_only=True, share_override="share",
        visible_to=(viewer,), account_links=(AccountLink(**link),), photo="a" * 40,
        numbers=(ContactNumber("205", label="work", preferred=True), ContactNumber("+9613333333", private=True)))
    ws.store.upsert_manual([card])
    await async_refresh_directory(ws.hass, peers=[])
    directory = ws.runtime.directory

    def lookup(who):
        return contact_choice(directory, directory.snapshot(), "Chiara", viewer=who, allowed=lambda _: True)

    assert lookup(viewer).destination == "lab-a"
    assert lookup("") is None
    reference = (card.source_id, card.id)
    endpoint = directory.resolve("206").reference.endpoint_id
    assert offered_photo(ws.hass, endpoint, reference) == card.photo
    ws.store.set_destination_visibility(link["subentry_id"], "hidden")
    await async_refresh_directory(ws.hass, peers=[])
    assert lookup(viewer) is None
    assert not offered_photo(ws.hass, endpoint, reference)
    ws.store.set_destination_visibility(link["subentry_id"], "quick")
    ws.store.upsert_manual([replace(card, visible_to=(), share_override="hide")])
    await async_refresh_directory(ws.hass, peers=[])
    assert lookup(viewer) is None
    assert not offered_photo(ws.hass, endpoint, reference)


async def test_private_number_filter_reaches_the_sensor_and_both_ldap_views(ws):
    from custom_components.voip_stack.ha.device.ldap_server import LdapDirectoryServer
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

    ref = account(ws, "desk-privacy", "494")
    saved = ok(await ws.call("save", contact={"name": "Nina", "account_links": [ref],
        "numbers": [{"raw": "+9613111111", "label": "cell"}, {"raw": "+9613222222", "label": "work"}]}))["contact"]
    assert saved["numbers"][0]["private"]
    snapshot = await async_refresh_directory(ws.hass, peers=[])
    sensor = dump_roster_json(ws.runtime.phonebook._published_rows(snapshot))
    assert "3111111" not in sensor and "3222222" in sensor and "number_id" not in sensor
    directory = ws.runtime.directory
    server = LdapDirectoryServer(directory, lambda *_: None, contact_book=lambda: directory.contact_book)
    # Desk phones and managed ESPs consume the same ranked records before trimming.
    records = [(attrs, rank) for _, attrs, rank in server.ranked_records() if attrs.get("cn") == (b"Nina",)]
    assert len(records) == 1 and records[0][1] == 0
    assert records[0][0]["telephonenumber"] == (b"+9613222222",)
    assert b"3111111" not in str(records).encode()
    assert not directory.contact_book.search("3111111", shared=True)[1]
    saved["numbers"][1]["private"] = True
    ok(await ws.call("save", contact=saved))
    snapshot = await async_refresh_directory(ws.hass, peers=[])
    assert "Nina" not in dump_roster_json(ws.runtime.phonebook._published_rows(snapshot))
    assert not any(attrs.get("cn") == (b"Nina",) for _, attrs, _ in server.ranked_records())
    assert directory.caller_display_name("03111111") == "Nina"


async def test_replace_never_restores_local_link_or_reuses_a_deleted_number_id(ws):
    ref = account(ws, "desk-import", "495")
    saved = ok(await ws.call("save", contact={"name": "Nina", "account_links": [ref],
        "numbers": [{"raw": "+9613222222", "label": "cell", "private": False}]}))["contact"]
    old_id = saved["numbers"][0]["number_id"]
    raw = ok(await ws.call("export", format="json", source_id="manual"))["content"]
    assert old_id not in raw and "account_links" not in raw
    preview = ok(await ws.call("import_preview", format="json", content=raw, mode="replace"))
    accounts = set(ws.entry.subentries)
    ok(await ws.call("import_commit", mode="replace", contacts=preview["contacts"], revision=preview["revision"]))
    assert ws.store.contact_for_account(**ref) is None
    assert set(ws.entry.subentries) == accounts
    replacement = ws.store.manual_contact(saved["id"])
    assert replacement.numbers[0].number_id and replacement.numbers[0].number_id != old_id
    assert not replacement.account_links


async def test_old_store_allocates_number_ids_once_without_changing_user_choices(hass, hass_storage):
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    person = manual("nina", "Nina", "03111111", "03222222")
    hass_storage["voip_stack.contacts.upgrade"] = {"version": 1, "data": {
        "partitions": {"manual": [person.to_dict()]}, "people": {"nina": "person.nina"},
        "settings": {"home_region": "IT"},
    }}
    store = ContactStore(hass, "upgrade")
    await store.async_load()
    first = store.manual_contact("nina")
    keys = [n.number_id for n in first.numbers]
    assert first == person and all(keys) and len(set(keys)) == 2
    await store.async_flush()
    store = ContactStore(hass, "upgrade")
    await store.async_load()
    assert [n.number_id for n in store.manual_contact("nina").numbers] == keys
    assert store.settings().home_region == "IT" and store.person_for("nina") == "person.nina"


async def test_forwarding_counts_follow_number_edits_and_report_stale_selections(ws):
    from custom_components.voip_stack.ha.configuration.linked_numbers import selected_number

    ref = account(ws, "desk", "475")
    saved = ok(await ws.call("save", contact={"name": "Alex", "account_links": [ref],
        "numbers": [{"raw": "03111111", "label": "cell"}]}))["contact"]
    key = saved["numbers"][0]["number_id"]
    row = ws.entry.subentries[ref["subentry_id"]]
    rules = {name: {"kind": "mobile", "target": key} for name in ("busy", "unavailable")}
    ws.hass.config_entries.async_update_subentry(ws.entry, row, data={**row.data, "call_policy": rules})

    async def usage():
        data = ok(await ws.call("accounts", subentry_id=row.subentry_id))
        return next(r for r in data["accounts"] if r["subentry_id"] == row.subentry_id)["usage"]

    assert await usage() == {key: 2}
    saved["numbers"][0]["raw"] = "03222222"
    updated = ok(await ws.call("save", contact=saved))["contact"]
    assert selected_number(ws.entry, ws.runtime, "desk", key).number == "03222222"
    updated["numbers"] = []
    ok(await ws.call("save", contact=updated))
    assert not selected_number(ws.entry, ws.runtime, "desk", key) and await usage() == {key: 2}
    updated["numbers"] = [{"raw": "03222222", "label": "cell"}]
    new = ok(await ws.call("save", contact=updated))["contact"]
    assert new["numbers"][0]["number_id"] != key
    assert not selected_number(ws.entry, ws.runtime, "desk", key)


async def test_merge_cannot_publish_an_existing_private_number_or_claim_its_identity(ws):
    ref = account(ws, "desk", "475")
    saved = ok(await ws.call("save", contact={"name": "Alex", "account_links": [ref],
        "numbers": [{"raw": "03111111", "label": "cell"}, {"raw": "03222222", "label": "work"}]}))["contact"]
    key = saved["numbers"][0]["number_id"]
    incoming = manual(saved["id"], "Alex", "03222222", "+9613111111", "03111111", "03333333").to_dict()
    ok(await ws.call("import_commit", mode="merge", contacts=[incoming]))
    current = ws.store.contact_for_account(**ref)
    assert current.number_by_id(key).private
    assert [n.raw for n in current.public_copy().numbers] == ["03222222", "03333333"]
    for row in ({"number_id": key}, {"private": False}):
        edited = manual("other", "Other", "03444444").to_dict()
        edited["numbers"][0].update(row)
        failed(await ws.call("import_commit", mode="merge", contacts=[edited]), "invalid_contact")
    assert len(ws.store.contacts("manual")) == 1


@pytest.mark.parametrize("filters", [
    {"kind": "sip_account"},
    {"source_id": "internal"},
    {"shared": True},
])
async def test_filtered_account_skips_its_own_contact_but_finds_an_unrelated_namesake(ws, filters):
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from .test_contact_book_directory_ha import remote

    link = account(ws, "reception", "3000", "Reception")
    sync_registry_from_entry(ws.hass, ws.entry)
    await async_refresh_directory(ws.hass, peers=[])
    card = ok(await ws.call("save", contact={"name": "Reception", "account_links": [link]}))["contact"]

    async def visible_account():
        listing = ok(await ws.call("list", query="3000", limit=1, **filters))
        assert listing["total"] == 1
        item, = listing["items"]
        assert item["kind"] == "sip_account" and item["subentry_id"] == link["subentry_id"]
        return item

    combined = ok(await ws.call("list", query="Reception"))
    assert combined["total"] == 1 and combined["items"][0]["id"] == card["id"]
    assert not combined["items"][0]["duplicate_of"]
    assert not (await visible_account())["duplicate_of"]

    # A third record can be outside both the current filter and the page.
    other = remote(ws.source_id, "other-reception", "RECEPTION", "+9613888888")
    ws.store.replace_partition(ws.source_id, [other])
    assert (await visible_account())["duplicate_of"] == other.id


@pytest.mark.parametrize("selection", ["person.alex", "person.jamie", None])
async def test_new_account_commits_one_shared_person(ws, selection):
    from homeassistant.helpers import entity_registry as er
    from .support.ha_frontend import prepare_frontend_dependency

    ws.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(ws.hass)
    registry = er.async_get(ws.hass)
    alex = registry.async_get_or_create("person", "person", "alex-id", suggested_object_id="alex")
    registry.async_get_or_create("person", "person", "jamie-id", suggested_object_id="jamie")
    existing = account(ws, "desk", "401")
    row = ws.entry.subentries[existing["subentry_id"]]
    ws.hass.config_entries.async_update_subentry(ws.entry, row, data={**row.data, "person": "person.jamie"})
    failed(await ws.call("save", contact={"name": "Alex", "person": alex.entity_id,
        "account_links": [existing]}), "contact_changed")
    opened = ok(await ws.call("save", confirm_person_change=True, contact={"name": "Alex", "person": alex.entity_id,
        "account_links": [existing]}, selected_person_id=alex.unique_id, create_account={"extension": "485"}))
    manager = ws.hass.config_entries.subentries
    form = await manager.async_configure(opened["flow_id"])
    marker = next(key for key in form["data_schema"].schema if key.schema == "person")
    assert marker.description["suggested_value"] == "person.alex"
    fields = {"name": "Alex", "extension": "485", "username": "485", "password": SECRET}
    if selection:
        fields["person"] = selection
    result = await manager.async_configure(opened["flow_id"], fields)
    assert result["type"] == "create_entry"
    created = next(record for record in ws.entry.subentries.values() if record.unique_id == "phone:485")
    assert "person" not in created.data and "person" not in row.data
    assert ws.store.person_for(opened["contact_id"]) == (selection or "")
    assert ws.store.contact_for_account(ws.entry.entry_id, created.subentry_id).id == opened["contact_id"]


@pytest.mark.parametrize("registry_person", [True, False])
async def test_contact_person_cannot_be_replaced_during_account_creation(ws, registry_person):
    from homeassistant.helpers import entity_registry as er
    from .support.ha_frontend import prepare_frontend_dependency

    ws.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(ws.hass)
    registry = er.async_get(ws.hass)
    if registry_person:
        registry.async_get_or_create("person", "person", "alex-id", suggested_object_id="alex")
    ws.hass.states.async_set("person.alex", "home", {"id": "alex-id"})
    before = set(ws.entry.subentries)
    opened = ok(await ws.call("save", contact={"name": "Alex", "person": "person.alex"},
        selected_person_id="alex-id", create_account={"extension": "485"}))
    manager = ws.hass.config_entries.subentries
    await manager.async_configure(opened["flow_id"])
    ws.hass.states.async_remove("person.alex")
    if registry_person:
        registry.async_remove("person.alex")
        registry.async_get_or_create("person", "person", "other-id", suggested_object_id="alex")
    ws.hass.states.async_set("person.alex", "home", {"id": "other-id"})
    # Clearing the suggested account person cannot authorize a different
    # identity for the contact's independently selected photo source.
    result = await manager.async_configure(opened["flow_id"], {
        "name": "Alex", "extension": "485", "username": "485", "password": SECRET})
    assert result["type"] == "abort" and result["reason"] == "account_changed"
    assert set(ws.entry.subentries) == before
    assert not ws.store.contacts("manual")

async def test_standalone_identity_shared_link_unlink_and_rename(ws):
    from custom_components.voip_stack.ha.configuration.account_records import account_identity
    from custom_components.voip_stack.ha.configuration.phone_config import (
        update_phone_subentry, sip_account_dicts_from_subentries,
    )
    ws.hass.states.async_set("person.dan", "home")
    ws.hass.states.async_set("person.jo", "not_home")
    home = account(ws, "home", "", "Home")
    second = account(ws, "other", "422", "Work")
    row, work = (ws.entry.subentries[key["subentry_id"]] for key in (home, second))
    ws.hass.config_entries.async_update_subentry(ws.entry, row, data={**row.data, "person": "person.jo"})
    opened = ok(await ws.call("accounts", subentry_id=row.subentry_id))
    assert opened["contact"] is None
    target = next(x for x in opened["accounts"] if x["subentry_id"] == row.subentry_id)
    assert target["person"] == "person.jo" and "allow_presence" not in target
    details = {"name": "Home", "person": "person.dan", "account_links": [home]}
    options = dict(identity_account_id=row.subentry_id, identity_only=True,
                   previous_person="person.jo")
    assert not ok(await ws.call("save", contact=details, **options))["contact"]["id"]
    assert ws.store.contact_for_account(**home) is None
    failed(await ws.call("save", contact=details, **options), "contact_changed")
    assert account_identity(ws.entry, row) == "person.dan"
    shared = ok(await ws.call("save", contact={**details, "account_links": [home,second]},
                      identity_account_id=row.subentry_id, previous_person="person.dan"))["contact"]
    assert account_identity(ws.entry, work) == "person.dan"
    assert "person" not in row.data
    update_phone_subentry(ws.hass, ws.entry, "other", {"person": "person.jo"})
    assert account_identity(ws.entry, row) == "person.jo"
    assert "person" not in work.data
    assert all(x["person"] == "person.jo" for x in sip_account_dicts_from_subentries(ws.entry)
               if x["username"] in ("home", "other"))
    update_phone_subentry(ws.hass, ws.entry, "home", {"person": ""})
    assert account_identity(ws.entry, work) == ""
    saved = ok(await ws.call("save", contact={"id":shared["id"], "name":"Dan", "person":"person.dan",
        "account_links":[home,second]}))["contact"]
    ok(await ws.call("save", contact={"id":saved["id"], "name":"Dan","account_links":[home]}))
    assert work.data["person"] == "person.dan"
    ok(await ws.call("delete", ids=[shared["id"]]))
    assert row.data["person"] == "person.dan"


@pytest.mark.parametrize("old", ["", "person.jo", "person.dan"])
async def test_migrate_person_to_linked_contact_once(ws, old):
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    link = account(ws, "home", "410", "Home")
    contact = ok(await ws.call("save", contact={"name":"Home", "account_links":[link], "person":old}))["contact"]
    row = ws.entry.subentries[link["subentry_id"]]
    ws.hass.config_entries.async_update_subentry(ws.entry, row, data={**row.data, "person":"person.dan"})
    await ws.store.async_adopt_people(ws.entry)
    assert "person" not in row.data
    restored = ContactStore(ws.hass, ws.entry.entry_id)
    await restored.async_load()
    await restored.async_adopt_people(ws.entry)
    assert restored.person_for(contact["id"]) == "person.dan"


@pytest.mark.parametrize("failure", [None, OSError("write failed")])
async def test_migration_write_failure_keeps_sip_person(ws, monkeypatch, failure):
    from custom_components.voip_stack.ha.configuration.account_records import account_identity
    from unittest.mock import AsyncMock

    link = account(ws, "home", "410", "Home")
    ok(await ws.call("save", contact={"name":"Home", "account_links":[link]}))
    await ws.store.async_flush()
    row = ws.entry.subentries[link["subentry_id"]]
    ws.hass.config_entries.async_update_subentry(ws.entry, row, data={**row.data, "person":"person.dan"})
    with monkeypatch.context() as patch:
        patch.setattr(type(ws.store._store), "async_save", AsyncMock(side_effect=failure))
        await ws.store.async_adopt_people(ws.entry)
    assert row.data["person"] == "person.dan"
    assert account_identity(ws.entry, row) == "person.dan"
    contact = ws.store.contact_for_account(**link)
    assert not ws.store.person_for(contact.id)
    ws.store.remove_manual([contact.id])
    assert account_identity(ws.entry, row) == "person.dan"


@pytest.mark.parametrize("replacement", ["person.alex", ""])
async def test_conflicting_account_assignments_survive_until_shared_person_changes(ws, replacement):
    from custom_components.voip_stack.ha.configuration.account_records import account_identity
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry

    links = [account(ws, "home", "410", "Home"), account(ws, "work", "411", "Work")]
    saved = ok(await ws.call("save", contact={"name": "Office", "account_links": links}))["contact"]
    rows = [ws.entry.subentries[link["subentry_id"]] for link in links]
    people = ["person.jo", "person.dan"]
    for row, person in zip(rows, people, strict=True):
        ws.hass.states.async_set(person, "home")
        ws.hass.config_entries.async_update_subentry(ws.entry, row, data={**row.data, "person": person})
    await ws.store.async_adopt_people(ws.entry)
    assert [account_identity(ws.entry, row) for row in rows] == people
    ok(await ws.call("save", contact={"id": saved["id"], "name": "New office", "person": "", "account_links": links}))
    update_phone_subentry(ws.hass, ws.entry, "home", {"person": "person.jo"})
    assert [account_identity(ws.entry, row) for row in rows] == people
    ws.hass.states.async_set("person.alex", "home")
    update_phone_subentry(ws.hass, ws.entry, "home", {"person": replacement})
    assert all("person" not in row.data for row in rows)
    await ws.store.async_flush()
    await ws.store.async_load()
    await ws.store.async_adopt_people(ws.entry)
    assert all(account_identity(ws.entry, row) == replacement for row in rows)


async def test_new_link_does_not_restore_stale_person_from_open_editor(ws):
    link = account(ws, "home", "410", "Home")
    row = ws.entry.subentries[link["subentry_id"]]
    ws.hass.states.async_set("person.dan", "home")
    ws.hass.config_entries.async_update_subentry(ws.entry, row, data={**row.data, "person": "person.dan"})
    details = {"name":"Home","account_links":[link],"person":"person.dan"}
    failed(await ws.call("save", contact=details, confirm_person_change=True,
        previous_identities={row.subentry_id:"person.jo"}), "contact_changed")
    assert ws.store.contact_for_account(**link) is None
    assert row.data["person"] == "person.dan"
    saved = ok(await ws.call("save", contact=details,
        previous_identities={row.subentry_id:"person.dan"}))["contact"]
    assert ws.store.person_for(saved["id"]) == "person.dan"
    await ws.store.async_flush()
    await ws.store.async_load()
    assert ws.store.person_for(saved["id"]) == "person.dan"
    ws.store.update_person_references("person.dan", "person.renamed")
    assert ws.store.person_for(saved["id"]) == "person.renamed"
    ws.store.update_person_references("person.renamed", None)
    assert ws.store.person_for(saved["id"]) == ""


async def test_linked_contact_can_share_its_sip_login_without_redirecting_calls(ws):
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    home = account(ws, "casa", "", "Casa")
    account(ws, "studio", "482", "Studio")
    sync_registry_from_entry(ws.hass, ws.entry)
    await async_refresh_directory(ws.hass, peers=[])
    original = ws.runtime.directory.resolve("Casa")
    draft = {"name": "Casa", "account_links": [home], "email": "home@example.org",
             "numbers": [{"raw": "+9613222222", "label": "cell", "preferred": True, "private": False}]}
    saved = ok(await ws.call("save", contact=draft))["contact"]
    assert saved["id"].casefold() != "casa"
    saved = ok(await ws.call("save", contact={**saved, "email": "updated@example.org"}))["contact"]
    await async_refresh_directory(ws.hass, peers=[])
    directory = ws.runtime.directory
    assert directory.resolve("CASA").id == original.id
    assert directory.resolve_reference("Casa").id == original.id
    route = resolve_ha_router("Casa", list(directory.snapshot()), trunk_ready=True)
    assert route.entry.id == original.id and route.action != RouteAction.TRUNK
    mobile = resolve_ha_router("+9613222222", list(directory.snapshot()), trunk_ready=True)
    assert mobile.action == RouteAction.TRUNK
    assert ok(await ws.call("list", query="Casa"))["total"] == 1
    for changes, value, field in (({"name": "studio"}, "studio", "name"),
                                  ({"extension": "482"}, "482", "extension"),
                                  ({"numbers": ["482"]}, "482", "number")):
        error = failed(await ws.call("save", contact={**saved, **changes}), "namespace_conflict")
        message = error["message"].lower()
        assert field in message and value in message and "studio" in message


@pytest.mark.parametrize("private", [False, True])
async def test_casa_mobile_and_email_edits_survive_reload_without_claiming_sip_name(ws, private):
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.contacts.runtime import async_rebuild_contacts
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    home = account(ws, "casa", "", "Casa")
    sync_registry_from_entry(ws.hass, ws.entry)
    await async_refresh_directory(ws.hass, peers=[])
    original = resolve_ha_router("Casa", list(ws.runtime.directory.snapshot()), trunk_ready=True)
    assert original.entry.addressing.managed_account
    old, new = "+9613111111", "+9613222222"
    saved = ok(await ws.call("save", contact={
        "name": "Casa", "account_links": [home], "email": "before@example.org",
        "numbers": [{"raw": old, "label": "cell", "preferred": True, "private": not private}],
    }))["contact"]
    number, = saved["numbers"]
    edited = ok(await ws.call("save", contact={
        **saved, "numbers": [{**number, "raw": new, "private": private}],
    }))["contact"]
    updated = ok(await ws.call("save", contact={**edited, "email": "after@example.org"}))["contact"]
    assert updated["id"] == saved["id"]
    await ws.store.async_flush()
    await ws.store.async_load()
    async_rebuild_contacts(ws.hass, ws.entry, ws.runtime)
    await async_refresh_directory(ws.hass, peers=[])
    restored = ws.store.contact_for_account(**home)
    assert restored.id == saved["id"] and restored.email == "after@example.org"
    mobile, = restored.numbers
    assert mobile.number_id == number["number_id"] and mobile.raw == new and mobile.private is private
    directory = ws.runtime.directory
    assert directory.caller_display_name(new) == "Casa"
    entries = list(directory.snapshot())
    assert all(row.number != old for row in entries)
    for target in ("Casa", "casa", "CASA"):
        route = resolve_ha_router(target, entries, trunk_ready=True)
        assert route.action == original.action and route.entry.id == original.entry.id
        assert route.entry.addressing.managed_account and route.action != RouteAction.TRUNK
    published = [row for row in entries if row.id == saved["id"]]
    if private:
        assert not published
        assert all(row.number != new for row in entries)
    else:
        row, = published
        assert row.number == new
        route = resolve_ha_router(new, entries, trunk_ready=True)
        assert route.action == RouteAction.TRUNK and route.target == new and route.entry.id == saved["id"]


async def test_casa_unlink_requires_a_distinct_public_contact_name(ws):
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    home = account(ws, "casa", "", "Casa")
    sync_registry_from_entry(ws.hass, ws.entry)
    await async_refresh_directory(ws.hass, peers=[])
    mobile = "+9613222222"
    saved = ok(await ws.call("save", contact={
        "name": "Casa", "account_links": [home], "numbers": [{"raw": mobile, "label": "cell", "private": False}],
    }))["contact"]
    draft = {**saved, "account_links": []}
    conflict = failed(await ws.call("save", contact=draft), "namespace_conflict")
    assert "casa" in conflict["message"].casefold()
    assert ws.store.contact_for_account(**home).id == saved["id"]
    unlinked = ok(await ws.call("save", contact={**draft, "name": "Casa mobile"}))["contact"]
    assert unlinked["id"] == saved["id"] and ws.store.contact_for_account(**home) is None
    await async_refresh_directory(ws.hass, peers=[])
    entries = list(ws.runtime.directory.snapshot())
    named = resolve_ha_router("Casa", entries, trunk_ready=True)
    assert named.entry.addressing.managed_account and named.action != RouteAction.TRUNK
    alias = resolve_ha_router("Casa mobile", entries, trunk_ready=True)
    assert alias.action == RouteAction.TRUNK and alias.target == mobile


@pytest.mark.parametrize("private", [False, True])
async def test_clearing_last_preferred_number_keeps_follow_me_target(ws, private):
    from custom_components.voip_stack.ha.configuration.linked_numbers import linked_numbers
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    owner = account(ws, "casa", "", "Casa")
    original = ok(await ws.call("save", contact={"name": "Casa", "account_links": [owner],
        "numbers": [{"raw": "+9613222222", "label": "cell", "private": private, "preferred": True}]}))["contact"]
    number, = original["numbers"]
    options = linked_numbers(ws.entry, ws.runtime, owner["subentry_id"])
    saved = ok(await ws.call("save", contact={**original, "numbers": [{**number, "preferred": False}]}))["contact"]
    assert saved["numbers"][0]["preferred"] is False
    assert options and options == linked_numbers(ws.entry, ws.runtime, owner["subentry_id"])
    await ws.store.async_flush()
    store = ContactStore(ws.hass, ws.entry.entry_id)
    await store.async_load()
    after, = store.manual_contact(saved["id"]).numbers
    assert after.number_id == number["number_id"] and not after.preferred and after.private == private
