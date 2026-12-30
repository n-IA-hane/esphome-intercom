"""Local pictures share the Contacts panel, LDAP projection and scoped JPEG view."""

import asyncio
from dataclasses import replace
import os
from pathlib import Path
import time

from aiohttp import FormData
from homeassistant.components.http import ApiConfig
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.setup import async_setup_component
import pytest

from custom_components.voip_stack.ha.configuration.account_records import phone_endpoint_id, sip_account_subentries
from custom_components.voip_stack.ha.contacts import photo_http
from custom_components.voip_stack.ha.directory.call_photo import offered_photo
from custom_components.voip_stack.ha.contacts.photo_sources import ContactPhotoSources
from custom_components.voip_stack.ha.contacts.photos import normalize_photo, photo_id
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory

from .support.ha_frontend import prepare_frontend_dependency
from .test_automation_originate_ha import lab as lab
from .test_contact_book_directory_ha import book_lab as book_lab, manual, remote
from .test_contact_photo_http_ha import get, png
from .test_contact_sharing_ldap_ha import make_server as make_server, query
from .test_contacts_websocket_ha import failed, ok, photo_url, photo_ws as photo_ws, png_b64, ws as ws
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha


@pytest.fixture
async def local(hass, photo_ws, tmp_path):
    photo_ws.folder = tmp_path / "voip_stack" / "photos"
    photo_ws.folder.mkdir(parents=True)
    photo_ws.www = tmp_path / "www"
    photo_ws.www.mkdir()
    photo_ws.sources = ContactPhotoSources(hass, photo_ws.entry, photo_ws.runtime,
        lambda: ((phone_endpoint_id(row), row.data) for row in sip_account_subentries(photo_ws.entry)))
    photo_ws.sources.attach()
    try:
        yield photo_ws
    finally:
        await photo_ws.sources.close()


async def items(local):
    return {row["id"]: row for row in ok(await local.call("list"))["items"]}


def image_id(color):
    return photo_id(normalize_photo(png(color)))


async def test_manual_person_and_folder_priority_rotation_and_revocation(hass, local):
    (local.folder / "007.png").write_bytes(png("blue"))
    (local.folder / "Alex.jpg").write_bytes(png("green"))
    (local.www / "portrait.png").write_bytes(png("red"))
    hass.states.async_set("person.alex", "home", {"entity_picture": "/local/portrait.png"})
    ok(await local.call("settings", photo_folder="photos"))
    saved = ok(await local.call("save", contact={"name": "Alex", "extension": "007", "person": "person.alex"}))
    key = saved["contact"]["id"]
    displayed = (await items(local))[key]
    assert displayed["person"] == "person.alex" and not displayed["photo"]
    assert displayed["photo_url"] == photo_url(local, image_id("red"))
    token = local.store.photo_token(image_id("red"))
    assert (await get(hass, token, image_id("red") + ".jpg")).body == normalize_photo(png("red"))
    ok(await local.call("set_photo", contact_id=key, data=png_b64("orange")))
    uploaded = (await items(local))[key]
    assert uploaded["photo_url"] == photo_url(local, uploaded["photo"]) != displayed["photo_url"]
    assert (await get(hass, token, image_id("red") + ".jpg")).status == 404
    ok(await local.call("set_photo", contact_id=key, data=None))
    assert (await items(local))[key]["photo_url"] == displayed["photo_url"]
    await local.store.async_flush()
    restored = ContactStore(hass, local.entry.entry_id)
    await restored.async_load()
    assert restored.person_for(key) == "person.alex" and restored.settings().photo_folder == "photos"
    assert not restored.photo_ids(), "The derived picture must never become a stored manual upload"
    # An external URL is never fetched, even when it comes from a selected person.
    hass.states.async_set("person.alex", "home", {"entity_picture": "https://example.invalid/x.png"})
    await hass.async_block_till_done()
    assert (await items(local))[key]["photo_url"] == photo_url(local, image_id("blue"))
    (local.folder / "007.png").unlink()
    local.sources.refresh(force=True)
    assert (await items(local))[key]["photo_url"] == photo_url(local, image_id("green"))
    (local.folder / "Alex.jpg").write_bytes(png("pink"))
    local.sources.refresh(force=True)
    assert (await items(local))[key]["photo_url"] == photo_url(local, image_id("pink"))
    ok(await local.call("delete", ids=[key]))
    assert not local.store.photo_ids() and not local.store.person_for(key)


async def test_local_files_cannot_escape_or_choose_an_ambiguous_contact(hass, local, tmp_path):
    local.store.upsert_manual([manual("1", "Alex", "012"), manual("2", "ALEX", "012"),
                               manual("3", "Carol", "003"), manual("4", "Dana", "004")])
    for bad in ("/etc", "..", "a/b", r"a\b"):
        failed(await local.call("settings", photo_folder=bad), "invalid_settings")
    failed(await local.call("save", contact={"name": "Invalid", "numbers": ["011"], "person": "camera.gate"}),
           "invalid_contact")
    for filename in ("Alex.png", "012.jpg", "003.jpg", "003.PNG"):
        (local.folder / filename).write_bytes(png())
    outside = tmp_path / "outside.png"
    outside.write_bytes(png())
    (local.folder / "004.png").symlink_to(outside)
    (local.folder / "Dana.jpg").write_bytes(b"bad")
    ok(await local.call("settings", photo_folder="photos"))
    assert not any(row["photo_url"] for row in (await items(local)).values())
    hass.states.async_set("person.dana", "home", {"entity_picture": "/local/%2e%2e/outside.png"})
    ok(await local.call("save", contact={"id": "4", "name": "Dana", "numbers": ["004"], "person": "person.dana"}))
    assert not (await items(local))["4"]["photo_url"]
    (local.folder / "003.jpg").unlink()
    local.sources.refresh(force=True)
    assert (await items(local))["3"]["photo_url"] == photo_url(local, image_id("red"))
    ok(await local.call("settings", photo_folder=""))
    assert not any(row["photo_url"] for row in (await items(local)).values())


async def test_uploaded_ha_picture_is_resolved_locally_and_only_exposes_the_jpeg(hass, local, hass_client):
    assert await async_setup_component(hass, "image_upload", {})
    assert await async_setup_component(hass, "media_source", {})
    await hass.async_block_till_done()
    client = await hass_client()
    form = FormData()
    form.add_field("file", png("purple"), filename="face.png", content_type="image/png")
    response = await client.post("/api/image/upload", data=form)
    assert response.status == 200
    image = await response.json()
    value = f"/api/image/serve/{image['id']}/256x256"
    hass.states.async_set("person.desk", "home", {"entity_picture": value})
    local.store.upsert_manual([manual("a", "Unrelated name", "017")], person="person.desk")
    row = (await items(local))["a"]
    assert row["photo_url"] == photo_url(local, image_id("purple"))
    assert value not in str(row) and image["id"] not in str(row)
    hass.states.async_remove("person.desk")
    await hass.async_block_till_done()
    assert not (await items(local))["a"]["photo_url"]


async def test_late_person_resolution_cannot_publish_after_unlink(hass, local, monkeypatch):
    from homeassistant.components import media_source

    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*_args):
        started.set()
        await release.wait()
        return media_source.PlayMedia("/ignored", "image/png", path=local.www / "portrait.png")

    monkeypatch.setattr(media_source, "async_resolve_media", delayed)
    (local.www / "portrait.png").write_bytes(png())
    hass.states.async_set("person.desk", "home", {"entity_picture": f"/api/image/serve/{'b' * 32}/original"})
    contact = manual("a", "Sam", "007")
    local.store.upsert_manual([contact], person="person.desk")
    try:
        await asyncio.wait_for(started.wait(), 1)
        local.store.upsert_manual([contact], person="")
    finally:
        release.set()
    await local.sources.wait()
    assert not local.store.photo_ids() and not (await items(local))["a"]["photo_url"]


@pytest.mark.parametrize("rename", [True, False])
async def test_manual_photo_follows_person_identity_when_an_entity_id_is_reused(hass, local, rename):
    from homeassistant.helpers import entity_registry as er

    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook

    registry = er.async_get(hass)
    original = registry.async_get_or_create("person", "person", "member", suggested_object_id="member").entity_id
    (local.www / "original.png").write_bytes(png("blue"))
    (local.www / "other.png").write_bytes(png("green"))
    hass.states.async_set(original, "home", {"entity_picture": "/local/original.png"})
    local.store.upsert_manual([manual("desk", "Desk", "292")], person=original)
    local.store.upsert_manual([manual("hall", "Hall", "293")], person=original)
    ok(await local.call("set_photo", contact_id="hall", data=png_b64("orange")))
    assert (await items(local))["desk"]["photo_url"] == photo_url(local, image_id("blue"))
    book = entry_phonebook(hass, local.runtime)
    await book.async_start()
    try:
        hass.states.async_remove(original)
        await hass.async_block_till_done()
        assert local.store.person_for("desk") == original  # State loss alone is temporary.
        if rename:
            target = registry.async_update_entity(original, new_entity_id="person.home_member").entity_id
            hass.states.async_set(target, "home", {"entity_picture": "/local/original.png"})
        else:
            registry.async_remove(original)
            target = ""
        await hass.async_block_till_done()
        other = registry.async_get_or_create("person", "person", "other", suggested_object_id="member")
        assert other.entity_id == original
        hass.states.async_set(original, "home", {"entity_picture": "/local/other.png"})
        await hass.async_block_till_done()
        rows = await items(local)
        assert rows["desk"]["photo_url"] == (photo_url(local, image_id("blue")) if rename else "")
        assert rows["hall"]["photo_url"] == photo_url(local, image_id("orange"))
        assert image_id("green") not in local.store.photo_ids()
        await local.store.async_flush()
        restored = ContactStore(hass, local.entry.entry_id)
        await restored.async_load()
        assert restored.person_for("desk") == restored.person_for("hall") == target
        assert restored.photo_ids() == {image_id("orange")}
    finally:
        await book.async_close()


async def test_stale_editor_cannot_restore_an_old_person(local):
    record = manual("desk", "Desk", "292")
    local.store.upsert_manual([record], person="person.first")
    initial = (await items(local))["desk"]["person"]
    local.store.upsert_manual([record], person="person.second")
    old = {"id": "desk", "name": "Edited", "numbers": ["292"], "person": initial}
    failed(await local.call("save", contact=old, previous_person=initial), "contact_changed")
    assert local.store.person_for("desk") == "person.second"
    assert local.store.manual_contact("desk").name == "Desk"
    ok(await local.call("save", contact={**old, "person": ""}, previous_person="person.second"))
    assert not local.store.person_for("desk")
    ok(await local.call("save", contact=old))  # Earlier clients omit the optional precondition.
    assert local.store.person_for("desk") == initial


async def test_new_contact_cannot_pick_up_another_person_with_the_same_entity_id(hass, local):
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    member = registry.async_get_or_create("person", "person", "member", suggested_object_id="member")
    contact = {"name": "Reception", "numbers": ["292"], "person": member.entity_id}
    registry.async_remove(member.entity_id)
    replacement = registry.async_get_or_create("person", "person", "replacement", suggested_object_id="member")
    assert replacement.entity_id == member.entity_id
    failed(await local.call("save", contact=contact, selected_person_id=member.unique_id), "contact_changed")
    assert not local.store.contacts("manual")
    saved = ok(await local.call("save", contact=contact, selected_person_id=replacement.unique_id))
    assert saved["contact"]["person"] == replacement.entity_id
    assert replacement.unique_id not in str(await items(local))


async def test_sip_person_icon_requires_the_exact_linked_account_without_ldap(hass, local):
    from homeassistant.config_entries import ConfigEntryState

    account, other = sip_account_subentries(local.entry)[:2]
    identity = phone_endpoint_id(account)
    hass.config.api = ApiConfig("pbx.example", "0.0.0.0", 8123, False)
    local.runtime.transport_config["advertise_host"] = "pbx.example"
    assert local.runtime.ldap_server is None
    (local.www / "portrait.png").write_bytes(png("blue"))
    hass.states.async_set("person.alex", "home", {"entity_picture": "/local/portrait.png"})
    # A linked contact with the same id and display name cannot supply the SIP icon.
    local.store.upsert_manual([manual(identity, "Alex", "271")], person="person.alex")
    await local.sources.wait()
    assert not photo_http.person_photo_url(hass, identity)
    hass.config_entries.async_update_subentry(local.entry, account, data={
        **account.data, "name": "Alex", "extension": "292", "person": "person.alex"})
    hass.config_entries.async_update_subentry(local.entry, other, data={**other.data, "name": "Alex"})
    await hass.async_block_till_done()
    url = "http://pbx.example:8123" + photo_url(local, image_id("blue"))
    assert photo_http.person_photo_url(hass, identity) == url
    assert photo_http.person_photo_url(hass, identity, png=True) == photo_http.phone_photo_url(
        hass, local.runtime, image_id("blue"), png=True)
    for wrong in ("", "Alex", "292", "person.alex", phone_endpoint_id(other)):
        assert not photo_http.person_photo_url(hass, wrong)
        assert not photo_http.person_photo_url(hass, wrong, png=True)
    local.store.update_settings(photo_folder="photos")
    assert photo_http.person_photo_url(hass, identity) == url
    await local.sources.wait()
    local.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    assert not photo_http.person_photo_url(hass, identity)
    local.entry.mock_state(hass, ConfigEntryState.LOADED)
    hass.config_entries.async_update_subentry(local.entry, account, data={**account.data, "enabled": False})
    assert not photo_http.person_photo_url(hass, identity)


async def test_sip_person_icon_never_uses_an_identical_folder_photo(hass, local):
    account = sip_account_subentries(local.entry)[0]
    identity = phone_endpoint_id(account)
    hass.config.api = ApiConfig("pbx.example", "0.0.0.0", 8123, True)
    local.runtime.transport_config["advertise_host"] = "pbx.example"
    (local.folder / "292.jpg").write_bytes(png("red"))
    (local.www / "alice.png").write_bytes(png("red"))
    local.store.update_settings(photo_folder="photos")
    hass.states.async_set("person.alice", "home", {"entity_picture": "/local/alice.png"})
    hass.config_entries.async_update_subentry(local.entry, account, data={
        **account.data, "extension": "292", "person": "person.alice"})
    await hass.async_block_till_done()
    expected = "https://pbx.example:8123" + photo_url(local, image_id("red"))
    assert photo_http.person_photo_url(hass, identity) == expected

    # The normalized content id stays the same when the person file disappears.
    # LDAP can keep the folder picture. The SIP header must stop advertising it.
    (local.www / "alice.png").unlink()
    local.sources.refresh(force=True)
    await local.sources.wait()
    assert local.store.fallback_photo("sip_account", identity) == image_id("red")
    assert not photo_http.person_photo_url(hass, identity)
    (local.www / "alice.png").write_bytes(png("blue"))
    local.sources.refresh(force=True)
    await local.sources.wait()
    assert photo_http.person_photo_url(hass, identity).endswith(photo_url(local, image_id("blue")))
    hass.states.async_set("person.alice", "home", {"entity_picture": "https://example.invalid/alice.jpg"})
    assert not photo_http.person_photo_url(hass, identity)
    await hass.async_block_till_done()
    assert local.store.fallback_photo("sip_account", identity) == image_id("red")
    assert not photo_http.person_photo_url(hass, identity)


async def test_sip_account_and_shared_contacts_use_scoped_links_on_ldap(hass, local, make_server):
    account = next(row for row in sip_account_subentries(local.entry) if row.data["username"] == "bedroom0")
    (local.www / "account.jpg").write_bytes(png("lime"))
    hass.states.async_set("person.speaker", "home", {"entity_picture": "/local/account.jpg"})
    hass.config_entries.async_update_subentry(local.entry, account, data={
        **account.data, "extension": "292", "person": "person.speaker"})
    (local.folder / "292.jpg").write_bytes(png("olive"))
    (local.folder / "003.png").write_bytes(png("red"))
    (local.folder / "004.png").write_bytes(png("blue"))
    local.store.update_settings(photo_folder="photos")
    local.store.upsert_manual([manual("family", "Family", "003")])
    local.store.replace_partition(local.source_id, [
        replace(remote(local.source_id, "a", "Hidden", "004"), share_override="hide")])
    await local.sources.wait()
    hass.config.api = ApiConfig("192.0.2.10", "0.0.0.0", 8123, False)
    runtime = local.runtime
    runtime.transport_config["advertise_host"] = "192.0.2.10"
    await async_refresh_directory(hass, peers=[])
    server = await make_server(runtime.directory, photo_uri=lambda pid: photo_http.phone_photo_url(hass, runtime, pid))
    rows = await query(server, "desk")
    assert "Hidden" not in str(rows) and "person.speaker" not in str(rows) and "/local/" not in str(rows)
    by_id = {attrs["uid"][0]: attrs for _, attrs in rows if "uid" in attrs}
    desk = by_id["bedroom0"]
    assert desk["labeleduri"][-1] == photo_http.person_photo_url(hass, phone_endpoint_id(account)) + " photo"
    family = next(attrs for _, attrs in rows if attrs.get("cn") == ("Family",))
    for row, color in [(desk, "lime"), (family, "red")]:
        assert row["labeleduri"][-1] == "http://192.0.2.10:8123" + photo_url(local, image_id(color)) + " photo"
    hass.config_entries.async_update_subentry(local.entry, account, data={k: v for k, v in account.data.items() if k != "person"})
    assert not photo_http.person_photo_url(hass, phone_endpoint_id(account))
    await hass.async_block_till_done()
    await async_refresh_directory(hass, peers=[])
    rows = await query(server, "desk")
    assert image_id("lime") not in str(rows) and image_id("red") in str(rows)
    desk = next(attrs for _, attrs in rows if attrs.get("uid") == ("bedroom0",))
    assert desk["labeleduri"][-1] == "http://192.0.2.10:8123" + photo_url(local, image_id("olive")) + " photo"
    assert not photo_http.person_photo_url(hass, phone_endpoint_id(account))


async def test_native_sip_account_photo_person_is_explicit_and_clearable(phone_lab):
    lab = phone_lab
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    lab.hass.states.async_set("person.sam", "home")
    manager = lab.hass.config_entries.subentries
    form = await manager.async_init((lab.entry.entry_id, "phone"), context={"source": SOURCE_USER})
    selector = next(value for key, value in form["data_schema"].schema.items() if key.schema == "person")
    assert "person" in selector.config["domain"]
    fields = {"name": "Sam", "username": "sam", "password": "fixture-long-account-password", "extension": "230"}
    result = await manager.async_configure(form["flow_id"], {**fields, "person": "person.sam"})
    assert result["type"] == "create_entry"
    account = next(row for row in sip_account_subentries(lab.entry) if row.data["username"] == "sam")
    assert account.data["person"] == "person.sam"
    form = await manager.async_init((lab.entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": account.subentry_id})
    marker = next(key for key in form["data_schema"].schema if key.schema == "person")
    assert marker.description["suggested_value"] == "person.sam"
    result = await manager.async_configure(form["flow_id"], fields)
    assert result["type"] == "abort" and "person" not in account.data


async def test_cleanup_rechecks_young_orphans_without_another_edit(hass, local, monkeypatch):
    timers = {}
    pruned = asyncio.Event()
    prune = local.runtime.contact_photos.async_prune

    async def observe(ids):
        result = await prune(ids)
        pruned.set()
        return result

    def schedule(_hass, delay, callback):
        timers[callback] = delay
        return lambda: timers.pop(callback, None)

    monkeypatch.setattr(photo_http, "async_call_later", schedule)
    monkeypatch.setattr(local.runtime.contact_photos, "async_prune", observe)
    close = photo_http.async_attach_photo_cleanup(hass, local.entry, local.runtime)
    try:
        await asyncio.wait_for(pruned.wait(), 2)
        pruned.clear()
        pid = await local.runtime.contact_photos.async_store(png())
        run, delay = timers.popitem()
        assert delay == 60
        run()
        await asyncio.wait_for(pruned.wait(), 2)
        pruned.clear()
        run, delay = timers.popitem()
        assert 3500 < delay <= 3601
        path = Path(local.runtime.contact_photos.root) / f"{pid}.jpg"
        assert path.is_file()
        old = time.time() - 3700
        os.utime(path, (old, old))
        run()
        await asyncio.wait_for(pruned.wait(), 2)
        assert not path.exists() and not timers
    finally:
        close()


async def test_caller_photo_follows_the_admitted_number_and_current_viewer(hass, local):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.composition.routing.incoming_offer import incoming_presentation
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
    from .test_contact_book_directory_ha import MOM

    first, second = sip_account_subentries(local.entry)[:2]
    selected = phone_endpoint_id(first)
    other = phone_endpoint_id(second)
    contact = replace(manual("outside", "Customer", MOM), photo=image_id("red"), directory_only=True,
                      visible_to=(first.subentry_id,), share_override="share")
    local.store.upsert_manual([contact])
    target = RouteDecision(RouteAction.FORWARD, target=selected)
    def offer(number, name):
        invite = SimpleNamespace(routing_caller=number, caller=name, received_via_trunk=True)
        return incoming_presentation(hass, invite, "", target, None).caller_photo_ref

    ref = offer(MOM, "Customer")
    assert ref == ("manual", contact.id)
    assert offered_photo(hass, selected, ref) == contact.photo
    assert not offered_photo(hass, other, ref)
    assert not offered_photo(hass, "unknown", ref)
    assert not offer("anonymous", "Anonymous")
    assert not offer(MOM, "Wrong person")
    local.store.upsert_manual([replace(contact, visible_to=(), share_override="hide")])
    assert not offered_photo(hass, selected, ref)
    local.store.upsert_manual([replace(contact, visible_to=(), share_override="share"),
                               replace(contact, id="duplicate", name="Another person")])
    assert not offer(MOM, "Customer")


async def test_linked_account_photo_without_a_second_number_obeys_extension_visibility(hass, local):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.composition.routing.incoming_offer import incoming_presentation
    from custom_components.voip_stack.pbx.contacts.model import AccountLink
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
    first, second = sip_account_subentries(local.entry)[:2]
    source, viewer = phone_endpoint_id(first), phone_endpoint_id(second)
    contact = replace(manual("linked", "Alex"), photo=image_id("red"),
                      account_links=(AccountLink(local.entry.entry_id, first.subentry_id),))
    local.store.upsert_manual([contact])
    invite = SimpleNamespace(routing_caller=source, caller="Alex", received_via_trunk=False)
    target = RouteDecision(RouteAction.FORWARD, target=viewer)
    ref = incoming_presentation(hass, invite, source, target, None).caller_photo_ref
    assert offered_photo(hass, viewer, ref) == contact.photo
    local.store.set_destination_visibility(first.subentry_id, "hidden")
    assert not offered_photo(hass, viewer, ref)
