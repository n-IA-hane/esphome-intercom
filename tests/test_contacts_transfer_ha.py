"""Admin contact files use the same directory and namespace as the Contacts panel."""

from dataclasses import replace
import json

import pytest
from homeassistant.config_entries import ConfigSubentry

from .test_contacts_websocket_ha import (
    PREFIX, SECRET, URL, book_lab as book_lab, failed, lab as lab, manual, ok, remote, row, ws as ws,
)

pytestmark = pytest.mark.ha


async def test_exports_are_admin_only_even_with_no_filters(hass, ws, hass_ws_client, hass_read_only_access_token):
    client = await hass_ws_client(hass, hass_read_only_access_token)
    for command, args in [("export", {"format": "json", "include_private": True}),
                          ("create_destination", {"reference": {}})]:
        await client.send_json_auto_id({"type": PREFIX + command, **args})
        failed(await client.receive_json(), "unauthorized")


@pytest.mark.parametrize("fmt", ["json", "csv", "vcf"])
async def test_admin_export_preserves_email_without_exposing_private_numbers_or_cloning_synced_contacts(ws, fmt):
    from custom_components.voip_stack.pbx.contacts.model import ContactNumber

    address = "+team@example.org"
    first = manual("ann", "Ann", "+9613111111")
    private = ContactNumber("+9613333333", label="cell", private=True)
    ws.store.upsert_manual([
        replace(first, numbers=(*first.numbers, private), email=address),
        replace(manual("ben", "Ben", "+9613222222"), share_override="hide", email=address),
        replace(manual("cy", "Cy"), numbers=(replace(private, raw="+9613555555"),), email="hidden@example.org"),
    ])
    ws.store.replace_partition(ws.source_id, [
        remote(ws.source_id, "dee", "Dee", "+9613444444", email="remote@example.org"),
    ])
    found = ok(await ws.call("list", query="TEAM@EXAMPLE.ORG"))["items"]
    assert {item["id"] for item in found} == {"ann", "ben"}
    assert all(item["email"] == address and not item["duplicate_of"] for item in found)
    public = ok(await ws.call("export", format=fmt, scope="contacts"))
    assert public["count"] == 1 and address in public["content"]
    data = ok(await ws.call("export", format=fmt, scope="contacts", include_private=True))
    assert data["count"] == 3 and "remote@example.org" in data["content"]
    assert private.raw not in data["content"] and "hidden@example.org" not in data["content"]
    if fmt == "csv":
        assert "'+team@example.org" in data["content"]
    elif fmt == "vcf":
        assert "EMAIL:+team@example.org\r\n" in data["content"]
    ws.store.remove_manual(["ann", "ben"])
    preview = ok(await ws.call("import_preview", format=fmt, content=data["content"]))
    assert not preview["errors"] and not preview["conflicts"]
    assert [(row["name"], row["status"]) for row in preview["references"]] == [("Dee", "matched")]
    assert [(c["id"], c["email"]) for c in preview["contacts"]] == [("ann", address), ("ben", address)]
    result = ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"], revision=preview["revision"]))
    assert result["added"] == 2 and result["updated"] == 0
    await ws.store.async_flush()
    await ws.store.async_load()
    assert ws.store.manual_contact("ann").email == ws.store.manual_contact("ben").email == address
    assert ws.store.contacts(ws.source_id)[0].email == "remote@example.org"


async def test_bulk_email_merge_preserves_distinct_people_and_older_files(ws):
    ws.store.upsert_manual([replace(manual("ann", "Ann", "+9613111111"), email="old@example.org")])
    for fields, expected in (("", "old@example.org"), (",new@example.org", "new@example.org")):
        content = ("Name,Phone,Email\n" if fields else "Name,Phone\n") + f"Ann,+9613111111{fields}\n"
        preview = ok(await ws.call("import_preview", format="csv", content=content))
        ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"], revision=preview["revision"]))
        assert ws.store.manual_contact("ann").email == expected
    content = "Name,Phone,Email\nBen,+9613222222,new@example.org\nNo number,,another@example.org\n"
    preview = ok(await ws.call("import_preview", format="csv", content=content))
    assert not preview["duplicates"] and len(preview["errors"]) == 1
    result = ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"]))
    assert result["added"] == 1 and result["updated"] == 0
    assert {c.name for c in ws.store.contacts("manual")} == {"Ann", "Ben"}


async def test_invalid_email_rejected_before_preview_and_direct_commit(ws):
    ws.store.upsert_manual([manual("ann", "Ann", "+9613111111")])
    data = json.loads(ok(await ws.call("export", format="json", scope="contacts"))["content"])
    ws.writes.clear()
    for bad in (None, False, 0, ["a@example.org"], "ann@example.org\r\nBcc: other@example.org"):
        data["contacts"][0]["email"] = bad
        failed(await ws.call("import_preview", format="json", content=json.dumps(data)), "invalid_format")
        failed(await ws.call("import_commit", mode="replace", contacts=data["contacts"]), "invalid_contact")
    assert not ws.writes


@pytest.mark.parametrize("fmt", ["json", "csv", "vcf"])
async def test_export_applies_filters_before_pagination_and_excludes_private_by_default(ws, fmt):
    entries = [replace(manual(f"desk{i}", f"Studio {i}", f"+9613{i:06d}"), email=f"team{i // 2}@example.org")
               for i in range(125)]
    ws.store.upsert_manual(entries)
    ws.store.upsert_manual([replace(manual("secret", "Studio hidden", "+9613222222"), share_override="hide")])
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, URL, "Family", "+9613123456")])
    ws.writes.clear()
    export = ok(await ws.call("export", format=fmt, kind="address_book", query="studio"))
    assert export["count"] == 125
    for private in ("Studio hidden", "Family", "bedroom0", "3222222", "photo_url", "remote_uid"):
        assert private not in export["content"]
    preview = ok(await ws.call("import_preview", format=fmt, content=export["content"]))
    assert len(preview["contacts"]) == len(preview["duplicates"]) == len(preview["unchanged"]) == 125
    assert {row["id"]: row["email"] for row in preview["contacts"]} == {c.id: c.email for c in entries}
    assert not preview["conflicts"] and not preview["errors"]
    assert preview["duplicates"][0]["existing_name"].startswith("Studio ")
    result = ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"], revision=preview["revision"]))
    assert result == {"added": 0, "updated": 0, "removed": 0, "skipped": []}
    assert ok(await ws.call("export", format=fmt, shared=False))["count"] == 0
    private = ok(await ws.call("export", format=fmt, include_private=True, shared=False))
    assert private["count"] == 2 and "Studio hidden" in private["content"] and "Family" in private["content"]
    assert URL not in private["content"]
    assert ws.writes == []


async def test_replace_only_managed_or_all_conflicts_is_never_an_empty_replacement(ws):
    ws.store.upsert_manual([manual("keep", "Keep", "+9613111111")])
    ws.writes.clear()
    failed(await ws.call("import_commit", contacts=[], mode="replace"), "invalid_contact")
    blocked = [manual("blocked", "bedroom0", "+9613222222").to_dict()]
    failed(await ws.call("import_commit", contacts=blocked, mode="replace", skip_conflicts=True), "namespace_conflict")
    assert ws.writes == [] and ws.store.manual_contact("keep").name == "Keep"


async def test_partial_or_wrong_json_is_never_a_replacement(ws):
    ws.store.upsert_manual([manual("keep", "Keep", "+9613111111")])
    ws.writes.clear()
    for payload in (
        "", "{}", "null", "[]", '{"contacts":[]}', '{"roster_json":"[]"}',
        '{"format":"voip_stack.contacts","version":2,"contacts":[],"references":[]}',
        '{"format":"voip_stack.contacts","version":1,"contacts":[false],"references":[]}',
        '{"format":"voip_stack.contacts","version":1,"contacts":[],"contacts":[],"references":[]}',
    ):
        failed(await ws.call("import_preview", format="json", mode="replace", content=payload), "invalid_format")
    assert ws.writes == [] and ws.store.manual_contact("keep")


async def test_import_detects_stale_preview_and_rechecks_after_deleting_and_replacing(ws):
    ws.store.upsert_manual([manual("desk", "Desk", "+9613123456")])
    for mode in ("merge", "replace"):
        preview = ok(await ws.call("import_preview", format="csv", mode=mode, content="Name,Extension\nLibrary,0031\n"))
        assert preview["contacts"][0]["extension"] == "0031"
        ws.store.upsert_manual([manual(mode, "Someone else", "+9613000000")])
        ws.writes.clear()
        failed(await ws.call("import_commit", mode=mode, contacts=preview["contacts"],
                             revision=preview["revision"]), "preview_changed")
        assert not ws.writes and ws.store.manual_contact(mode)


async def test_json_round_trip_preserves_contact_fields_but_never_turns_a_reference_into_a_contact(hass, ws):
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory

    original = replace(manual("workshop", "Workshop", "+9613111111", "+9613222222"),
                       organization="Studio", categories=frozenset({"Work", "Night"}),
                       extension="031", share_override="hide", remote_uid=SECRET, photo="a" * 40)
    ws.store.upsert_manual([original])
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, URL, "Remote", "+9613333333")])
    for data in (
        row("welcome", "IVR", ha_bridge=True, metadata={"virtual_endpoint": "automation", "automation_timeout": 39}),
        row("speaker", "Speaker", extension="104", ha_bridge=True,
            metadata={"virtual_endpoint": "media", "media_target": "media.kitchen", "secret": SECRET}),
    ):
        hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
            subentry_type="contact", title=data["name"], unique_id="contact:" + data["id"], data=data))
    await async_refresh_directory(hass, peers=[])
    exported = ok(await ws.call("export", format="json", include_private=True))
    for forbidden in (URL, SECRET, "a" * 40, "password", "remote_uid", "photo_token", "device_id", "sip_contacts"):
        assert forbidden not in exported["content"]
    document = json.loads(exported["content"])
    assert document["format"] == "voip_stack.contacts" and document["version"] == 1
    assert [item["id"] for item in document["contacts"]] == ["workshop"]
    by_name = {item["name"]: item for item in document["references"]}
    assert by_name["Speaker"]["settings"] == {"media_player": "media_player.kitchen"}
    assert by_name["IVR"]["settings"] == {"timeout": 39, "fallback_destination": ""}
    assert by_name["Remote"]["source"] == "synced"
    assert exported["count"] == 1 + len(by_name)
    ws.store.remove_manual(["workshop"])
    preview = ok(await ws.call("import_preview", format="json", content=exported["content"]))
    assert {ref["status"] for ref in preview["references"]} == {"matched"}
    assert all(not ref.get("can_create") for ref in preview["references"])
    assert not preview["conflicts"]
    result = ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"], revision=preview["revision"]))
    assert result["added"] == 1
    stored, = ws.store.contacts("manual")
    assert (stored.id, stored.name, stored.organization, stored.extension, stored.categories, stored.share_override) == (
        original.id, original.name, original.organization, original.extension, original.categories, original.share_override)
    assert [n.raw for n in stored.numbers] == [n.raw for n in original.numbers]
    assert len(ws.store.contacts(ws.source_id)) == 1
    by_name["Speaker"]["extension"] = "999"
    by_name["Remote"]["id"] = "missing"
    preview = ok(await ws.call("import_preview", format="json", content=json.dumps(document)))
    refs = {ref["name"]: ref for ref in preview["references"]}
    assert refs["Speaker"]["status"] == "changed" and refs["Remote"]["status"] == "missing"
    assert not refs["Speaker"].get("can_create") and not refs["Remote"].get("can_create")


def _destination(name, identity, kind, extension, **settings):
    return {"source": "subentry", "id": identity, "kind": kind, "name": name, "extension": extension,
            "enabled": True, "shared": True, "numbers": [], "sip_uris": [], "categories": [], "settings": settings}


async def test_explicit_native_creation_rechecks_player_and_never_replaces_existing_destinations(hass, ws):
    speaker = _destination("Kitchen speaker", "kitchen", "media", "104", media_player="media_player.kitchen")
    ivr = _destination("Welcome", "office.menu", "automation", "", timeout=27, fallback_destination="")
    content = json.dumps({"format": "voip_stack.contacts", "version": 1, "contacts": [], "references": [speaker, ivr]})
    ws.store.upsert_manual([manual("original", "Original", "00001")])
    ws.writes.clear()

    async def preview():
        result = ok(await ws.call("import_preview", format="json", mode="replace", content=content))
        assert not result["contacts"] and not result["conflicts"]
        return {r["kind"]: r for r in result["references"]}

    before = dict(ws.entry.subentries)
    missing = await preview()
    assert missing["media"]["status"] == "missing" and not missing["media"].get("can_create")
    assert missing["automation"]["can_create"]
    hass.states.async_set("media_player.kitchen", "idle")
    addable = await preview()
    assert addable["media"]["can_create"] and addable["automation"]["can_create"]
    assert before == dict(ws.entry.subentries) and not ws.writes
    media_payload = addable["media"]["record"]
    hass.states.async_remove("media_player.kitchen")
    failed(await ws.call("create_destination", reference=media_payload), "invalid_contact")
    assert before == dict(ws.entry.subentries)
    hass.states.async_set("media_player.kitchen", "idle")
    for record in (media_payload, addable["automation"]["record"]):
        failed(await ws.call("create_destination", reference={**record, "extra": True}), "invalid_contact")
        failed(await ws.call("create_destination", reference={**record, "kind": "sip_account"}), "invalid_contact")
        assert ok(await ws.call("create_destination", reference=record)) == {}
        failed(await ws.call("create_destination", reference=record), "invalid_contact")
    added = {s.data["id"]: s for s in ws.entry.subentries.values() if s.subentry_type == "contact"}
    assert added["kitchen"].data["extension"] == "104"
    assert added["kitchen"].data["metadata"]["media_target"] == "media.kitchen"
    assert added["office.menu"].data["metadata"]["automation_timeout"] == 27
    assert all(not ref.get("can_create") for ref in (await preview()).values())
    assert all(ws.entry.subentries[key] == sub for key, sub in before.items())
    assert ws.store.manual_contact("original") and not ws.writes


async def test_export_errors_do_not_truncate_a_book_or_write_contacts(ws, monkeypatch):
    from custom_components.voip_stack.ha.contacts import websocket

    ws.store.upsert_manual([manual("one", "One", "031"), manual("two", "Two", "042")])
    ws.writes.clear()
    monkeypatch.setattr(websocket, "MAX_BATCH", 1)
    failed(await ws.call("export", format="csv"), "content_too_large")
    exported = ok(await ws.call("export", format="json", query="One"))
    assert exported["count"] == 1
    monkeypatch.setattr(websocket, "MAX_IMPORT_BYTES", 10)
    failed(await ws.call("export", format="json", query="One"), "content_too_large")
    assert not ws.writes


@pytest.mark.parametrize("fmt", ["csv", "vcf"])
async def test_own_portable_file_does_not_clone_carddav_or_managed_destinations(ws, fmt):
    ws.store.replace_partition(ws.source_id, [remote(ws.source_id, "friend", "Friend", "+9613222222")])
    ws.store.set_share_override(f"{ws.source_id}:friend", "share")
    ws.store.upsert_manual([manual("local", "Local", "+9613111111")])
    ws.writes.clear()
    result = ok(await ws.call("export", format=fmt))
    assert result["count"] > 2
    preview = ok(await ws.call("import_preview", content=result["content"], format=fmt))
    assert [c["name"] for c in preview["contacts"]] == ["Local"]
    assert len(preview["references"]) == result["count"] - 1
    assert {r["status"] for r in preview["references"]} == {"matched"}
    assert not preview["conflicts"] and not preview["errors"]
    assert not ws.writes


async def test_preview_and_write_share_the_same_route_decisions(ws):
    """Two updates cannot both own the old contact, or silently create a new route."""
    ws.store.upsert_manual([manual("uid701", "Desk", "+9613111111")])
    data = ("BEGIN:VCARD\nVERSION:3.0\nUID:uid701\nFN:Office\nTEL:+9613222222\nEND:VCARD\n"
            "BEGIN:VCARD\nVERSION:3.0\nUID:other\nFN:Desk\nTEL:+9613111111\nEND:VCARD\n")
    preview = ok(await ws.call("import_preview", format="vcf", content=data))
    assert [r["incoming"] for r in preview["conflicts"]] == ["other"]
    failed(await ws.call("import_commit", mode="merge", contacts=preview["contacts"]), "namespace_conflict")
    written = ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"],
                               skip_conflicts=True, revision=preview["revision"]))
    assert written == {"added": 0, "updated": 1, "removed": 0, "skipped": ["Desk"]}
    assert [item.name for item in ws.store.contacts()] == ["Office"]


async def test_preview_reports_dependent_conflicts_and_never_uses_a_stale_route(ws, hass):
    ws.store.upsert_manual([manual("old", "Old Name", "+9613222222")])
    data = ("BEGIN:VCARD\nVERSION:3.0\nUID:old\nFN:bedroom0\nTEL:+9613222222\nEND:VCARD\n"
            "BEGIN:VCARD\nVERSION:3.0\nUID:other\nFN:Other\nTEL:+9613222222\nEND:VCARD\n"
            "BEGIN:VCARD\nVERSION:3.0\nUID:free\nFN:Support\nTEL:+9613333333\nEND:VCARD\n")
    preview = ok(await ws.call("import_preview", format="vcf", content=data))
    assert [r["incoming"] for r in preview["conflicts"]] == ["old", "other"]
    hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Support", unique_id="contact:support",
        data=row("support", "Support", number="+9613333333")))
    failed(await ws.call("import_commit", mode="merge", contacts=preview["contacts"],
                         skip_conflicts=True, revision=preview["revision"]), "preview_changed")
    assert [item.name for item in ws.store.contacts()] == ["Old Name"]


async def test_default_export_respects_hidden_native_roster_import_before_directory_refresh(ws, hass):
    hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Hidden", unique_id="contact:hidden",
        data=row("hidden", "Hidden", number="0033", metadata={"contact_source": "manual", "directory_shared": False})))
    listing = ok(await ws.call("list", source_id="subentry"))
    assert [r["shared"] for r in listing["items"]] == [False]
    for fmt in ("csv", "vcf", "json"):
        assert "Hidden" not in ok(await ws.call("export", format=fmt))["content"]
        assert "Hidden" in ok(await ws.call("export", format=fmt, include_private=True))["content"]


@pytest.mark.parametrize("fmt", ["json", "csv", "vcf"])
async def test_merge_identical_portable_uri_preserves_nonexported_sip_parameters(ws, fmt):
    original = replace(manual("entry", "Entrance"), sip_uris=("sip:door@example.org;transport=tcp;lr",))
    ws.store.upsert_manual([original])
    file = ok(await ws.call("export", format=fmt, source_id="manual"))
    assert ";lr" not in file["content"]
    preview = ok(await ws.call("import_preview", format=fmt, content=file["content"]))
    assert preview["unchanged"] == ["entry"]
    result = ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"], revision=preview["revision"]))
    assert result["updated"] == 0 and ws.store.manual_contact("entry") == original


@pytest.mark.parametrize("fmt", ["json", "csv", "vcf"])
async def test_exported_manual_sharing_survives_replace(ws, fmt):
    ws.store.upsert_manual([
        replace(manual("private", "Unlisted", "0033"), share_override="hide"),
        replace(manual("disabled", "Disabled person", "0044"), enabled=False),
    ])
    file = ok(await ws.call("export", format=fmt, source_id="manual", include_private=True))
    preview = ok(await ws.call("import_preview", mode="replace", format=fmt, content=file["content"]))
    assert not preview["conflicts"] and len(preview["contacts"]) == 2
    ok(await ws.call("import_commit", mode="replace", contacts=preview["contacts"], revision=preview["revision"]))
    assert not ws.runtime.directory.contact_book.shared()
    assert ws.store.manual_contact("private").share_override == "hide"
    assert not ws.store.manual_contact("disabled").enabled


async def test_manual_file_rejects_empty_targets_before_replace(ws):
    ws.store.upsert_manual([manual("desk", "Desk", "00123")])
    file = ok(await ws.call("export", format="json", source_id="manual"))
    for fields in ({"numbers": [{"raw": "", "preferred": True, "label": "work"}]},
                   {"numbers": [{"raw": "  ", "preferred": True, "label": "work"}]},
                   {"numbers": [], "sip_uris": [""]}, {"numbers": [], "extension": "  "}):
        doc = json.loads(file["content"])
        doc["contacts"][0].update(fields)
        failed(await ws.call("import_preview", mode="replace", format="json", content=json.dumps(doc)), "invalid_format")
        failed(await ws.call("import_commit", mode="replace", contacts=doc["contacts"]), "invalid_contact")
    assert ws.store.manual_contact("desk").numbers[0].raw == "00123"


async def test_duplicate_uid_suffix_never_matches_someone_elses_contact(ws):
    ws.store.upsert_manual([manual("abc~2", "Unrelated", "+9613888888")])
    data = ("BEGIN:VCARD\nVERSION:3.0\nUID:abc\nFN:Alice\nTEL:+9613222222\nEND:VCARD\n"
            "BEGIN:VCARD\nVERSION:3.0\nUID:abc\nFN:Bob\nTEL:+9613111111\nEND:VCARD\n")
    preview = ok(await ws.call("import_preview", format="vcf", content=data))
    assert not preview["duplicates"]
    assert [c["name"] for c in preview["conflicts"]] == ["Bob"]
    result = ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"],
                              skip_conflicts=True, revision=preview["revision"]))
    assert result["added"] == 1 and result["updated"] == 0 and result["skipped"] == ["Bob"]
    assert ws.store.manual_contact("abc~2").name == "Unrelated"


async def test_json_preserves_included_aliases_but_not_filtered_fallbacks(hass, ws):
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory

    hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="phone", title="Front desk", unique_id="phone:account-1",
        data={"name": "Front desk", "kind": "sip_account", "username": "desk", "username_source": "user",
              "extension": "204", "password": SECRET}))
    hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
        subentry_type="contact", title="Menu", unique_id="contact:menu",
        data=row("menu", "Menu", ha_bridge=True, metadata={
            "virtual_endpoint": "automation", "automation_timeout": 27, "fallback_destination": "desk"})))
    sync_registry_from_entry(hass, ws.entry)
    await async_refresh_directory(hass, peers=[])
    for filters in ({}, {"query": "Menu"}):
        content = ok(await ws.call("export", format="json", **filters))["content"]
        menu = next(item for item in json.loads(content)["references"] if item["name"] == "Menu")
        assert menu["settings"].get("fallback_destination") == (None if filters else "desk")
        preview = ok(await ws.call("import_preview", content=content, format="json"))
        assert all(r["status"] == "matched" for r in preview["references"])
