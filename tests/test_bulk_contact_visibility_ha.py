"""Bulk visibility shares the admin list filters and the existing address book policies."""

from dataclasses import replace
import time

import pytest

from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount, SipRegistration
from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view
from custom_components.voip_stack.ha.contacts.runtime import build_book
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from .favorite_lists import arrange
from .test_contacts_websocket_ha import book_lab as book_lab, lab as lab, ws as ws, manual, remote, ok, failed
from .test_group_configuration_native_ha import add_account

pytestmark = pytest.mark.ha


async def selection(ws, filters, value, **options):
    listing = ok(await ws.call("list", **filters, include_quick=True, limit=1))
    return dict(filters=filters, value=value, all_results=True, revision=listing["visibility_revision"], **options)


async def commit(ws, request):
    preview = ok(await ws.call("bulk_visibility", **request))
    result = ok(await ws.call("bulk_visibility", **request, confirmation=preview.pop("confirmation")))
    assert result == preview
    return result


async def test_whole_carddav_source_saves_one_rule_and_an_exclusion_beyond_page_one(ws):
    source = ws.source_id
    rows = [remote(source, str(i), f"Peer {i:04}", f"+1202555{i:04}") for i in range(903)]
    ws.store.replace_partition(source, rows)
    last = rows[-1]
    proposal = await selection(ws, {"source_id":source}, "share", apply_to_new=True,
                               exclude=[{"source_id": source, "id":last.id}])
    writes = len(ws.writes)
    preview = ok(await ws.call("bulk_visibility", **proposal))
    assert preview["changed"] == preview["selected"] == 902
    assert ws.entry.subentries[source].data["share_mode"] == "caller_id_only"
    assert len(ws.writes) == writes
    failed(await ws.call("bulk_visibility", **{**proposal, "exclude":[]},
                         confirmation=preview["confirmation"]), "contact_changed")
    ok(await ws.call("bulk_visibility", **proposal, confirmation=preview["confirmation"]))
    assert len(ws.writes) == writes+1
    assert ws.entry.subentries[source].data["share_mode"] == "all"
    assert ws.store._snapshot()["overrides"] == {last.id:"hide"}
    assert len(ws.runtime.directory.contact_book.shared()) == 902
    fresh = remote(source, "fresh", "New", "+12025559999")
    ws.store.replace_partition(source, [*rows, fresh])
    current = ws.runtime.directory.contact_book.shared()
    assert len(current) == 903 and fresh.id in {c.id for c in current}
    assert last.id not in {c.id for c in current}
    assert not ws.store.quick.snapshot()


async def test_a_phone_that_registers_does_not_discard_the_selected_contacts(ws):
    add_account(ws, "mobile", extension="201")
    await ws.hass.async_block_till_done()
    registrar = sip_registrar(ws.hass)
    registrar.enabled = True
    registrar.accounts["mobile"] = SipAccount("mobile", "Mobile", "fixture-only-password", extension="201")
    ws.store.upsert_manual([manual(str(i), f"Person {i}", f"+1202555000{i}") for i in range(4)])
    await async_refresh_directory(ws.hass, peers=[])
    chosen = {"filters": {"source_id": "manual"}, "value": "hide", "all_results": False,
              "targets": [{"source_id": "manual", "id": "1"}]}
    for contacts in ({"k": 5060}, {"k": 5099}, {}):
        revision = ok(await ws.call("list", include_quick=True))["visibility_revision"]
        before = ws.runtime.directory.generation
        registrar.registrations.clear()
        for key, port in contacts.items():
            registrar.registrations[key] = SipRegistration(
                "mobile", f"sip:mobile@192.0.2.9:{port}", "192.0.2.9", port, "UDP", time.time() + 600)
        await async_refresh_directory(ws.hass, peers=[])
        assert ws.runtime.directory.generation > before
        assert ok(await ws.call("bulk_visibility", **chosen, revision=revision))["selected"] == 1
    # A new destination still asks for a second look at the list.
    add_account(ws, "workshop", extension="202")
    await async_refresh_directory(ws.hass, peers=[])
    failed(await ws.call("bulk_visibility", **chosen, revision=revision), "contact_changed")


async def test_local_rule_survives_reload_and_current_only_filter_never_changes_the_rule(ws):
    rows = [manual(str(i), "Alice" if not i else f"Person {i}", f"+1202555000{i}") for i in range(4)]
    ws.store.upsert_manual(rows)
    proposal = await selection(ws, {"source_id":"manual"}, "hide", apply_to_new=True,
                               exclude=[{"source_id":"manual","id":"3"}])
    assert (await commit(ws, proposal))["changed"] == 3
    assert ws.store.manual_share_mode == "caller_id_only"
    assert [row.share_override for row in ws.store.contacts("manual")] == ["inherit","inherit","inherit","share"]
    await ws.store.async_flush()
    keep = ContactStore(ws.hass,ws.entry.entry_id)
    await keep.async_load()
    assert keep.manual_share_mode == "caller_id_only"
    assert [row.id for row in build_book(ws.entry,keep).shared()] == ["3"]
    ws.store.upsert_manual([manual("new","New","+12025550999")])
    assert [row.id for row in ws.runtime.directory.contact_book.shared()] == ["3"]
    proposal = await selection(ws, {"source_id":"manual","query":"Alice"}, "share")
    failed(await ws.call("bulk_visibility", **proposal,apply_to_new=True),"contact_changed")
    assert (await commit(ws, proposal))["changed"] == 1
    assert ws.store.manual_share_mode == "caller_id_only"
    assert {row.id for row in ws.runtime.directory.contact_book.shared()} == {"0","3"}


async def test_bulk_preserves_private_rows_viewers_and_rejects_stale_preview(ws):
    owner,_ = add_account(ws,"sales",extension="401")
    private = manual("private","Private","+12025550056")
    ws.store.upsert_manual([
        replace(private,numbers=(replace(private.numbers[0],private=True),)),
        replace(manual("restricted","Restricted","+12025550057"),visible_to=(owner.subentry_id,),share_override="share"),
        manual("current","Current","+12025550058"),
    ])
    ws.store.replace_partition(ws.source_id,[remote(ws.source_id,"secret","Private book","+12025550059")])
    proposal = await selection(ws, {"kind":"address_book"}, "share")
    failed(await ws.call("bulk_visibility", **proposal,apply_to_new=True),"contact_changed")
    result = await commit(ws,proposal)
    assert result["changed"] == 0 and result["protected"]==3
    assert ws.store.manual_contact("restricted").visible_to == (owner.subentry_id,)
    assert {row.id for row in ws.runtime.directory.contact_book.shared()} == {"current"}
    proposal = await selection(ws, {"source_id":"manual"}, "hide")
    preview = ok(await ws.call("bulk_visibility",**proposal))
    ws.store.upsert_manual([manual("new","New","+12025550000")])
    failed(await ws.call("bulk_visibility",**proposal,confirmation=preview["confirmation"]),"contact_changed")
    assert {row.id for row in ws.runtime.directory.contact_book.shared()} == {"current","new"}
    failed(await ws.call("bulk_visibility", **{**proposal,"value":"selected"},visible_to=[]),"contact_changed")


async def test_hiding_and_showing_native_rows_keeps_every_star_and_no_type_rule(ws):
    first,_ = add_account(ws,"sales",extension="403")
    second,_ = add_account(ws,"office",extension="404")
    await async_refresh_directory(ws.hass,peers=[])
    arrange(ws.hass, second.subentry_id, ())
    saved = ws.store.quick.snapshot()
    filters = {"kind":"sip_account"}
    proposal = await selection(ws,filters,"hide")
    failed(await ws.call("bulk_visibility",**proposal,apply_to_new=True),"contact_changed")
    assert (await commit(ws, proposal))["changed"] >= 2
    assert ws.store.destination_visibility(first.subentry_id) == "hidden"
    assert ws.store.destination_visibility(second.subentry_id) == "hidden"
    fresh,_ = add_account(ws,"desk",extension="405")
    assert ws.store.destination_visibility(fresh.subentry_id) == "visible"
    await async_refresh_directory(ws.hass,peers=[])
    proposal = await selection(ws,filters,"share")
    await commit(ws,proposal)
    assert ws.store.destination_visibility(first.subentry_id) == "visible"
    assert ws.store.destination_visibility(second.subentry_id) == "visible"
    assert ws.store.quick.snapshot() == saved


async def test_selected_accounts_and_explicit_targets_require_a_matching_preview(ws):
    viewer, _ = add_account(ws, "sales", extension="403")
    ws.store.upsert_manual([manual("friend", "Friend", "+12025550123")])
    proposal = await selection(ws, {"source_id": "manual"}, "selected", visible_to=[viewer.subentry_id])
    pending = ok(await ws.call("bulk_visibility", **proposal))
    specific = {**proposal, "all_results": False, "targets": [{"source_id": "manual", "id": "friend"}]}
    failed(await ws.call("bulk_visibility", **specific, confirmation=pending["confirmation"]), "contact_changed")
    assert not ws.store.manual_contact("friend").visible_to
    assert (await commit(ws, specific))["changed"] == 1
    assert ws.store.manual_contact("friend").visible_to == (viewer.subentry_id,)
    assert not ws.store.quick.snapshot()


async def test_category_counts_include_a_linked_person_once_and_keep_the_sip_filter(ws):
    desk, _ = add_account(ws, "reception", extension="403")
    await async_refresh_directory(ws.hass, peers=[])
    linked = ok(await ws.call("save", contact={"name": "Reception", "account_links": [
        {"entry_id": ws.entry.entry_id, "subentry_id": desk.subentry_id}]}))["contact"]
    ws.store.upsert_manual([manual("friend", "Friend", "+12025550123")])
    await async_refresh_directory(ws.hass, peers=[])
    page = ok(await ws.call("list", include_quick=True, limit=1))
    counts = page["categories"]
    assert counts["all"] == page["total"] == sum(n for k, n in counts.items() if k != "all")
    assert counts["phonebook"] == 1
    extensions = ok(await ws.call("list", include_quick=True, category="extensions"))
    assert extensions["total"] == counts["extensions"]
    assert [item["id"] for item in extensions["items"]].count(linked["id"]) == 1
    assert all(item.get("subentry_id") != desk.subentry_id for item in extensions["items"])
    direct = ok(await ws.call("list", include_quick=True, kind="sip_account"))
    assert any(item.get("subentry_id") == desk.subentry_id for item in direct["items"])
    assert direct["total"] == page["kinds"]["sip_account"]


async def test_bulk_presentation_checks_the_filter_and_exclusions_over_903_contacts(ws):
    from homeassistant.config_entries import ConfigSubentry

    tone = ConfigSubentry(subentry_type="ringtone", title="Desk", unique_id="ringtone:desk",
                          data={"name": "Desk", "alert_info": "desk"})
    ws.hass.config_entries.async_add_subentry(ws.entry, tone)
    ws.store.upsert_manual([manual(f"s{i}", f"Shop {i:04}", f"+1202555{i:04}") for i in range(903)])
    ws.store.set_share_override("s2", "hide")
    filters = {"category": "phonebook", "query": "Shop"}
    last = ok(await ws.call("list", **filters, include_quick=True, offset=900, limit=100))
    assert len(last["items"]) == 3 and last["categories"] == {"all": 903, "phonebook": 903}
    assert last["address_book_count"] == 903
    selection = dict(all_results=True, filters=filters, exclude=[{"source_id": "manual", "id": "s1"}])
    desk, _ = add_account(ws, "desk", extension="403")
    other, _ = add_account(ws, "other", extension="404")
    await async_refresh_directory(ws.hass, peers=[])
    chosen = {"accounts": [desk.subentry_id]}
    failed(await ws.call("bulk_presentation", **selection, favorite=True,
                         revision=ok(await ws.call("list", **filters, include_quick=True))["visibility_revision"]),
           "invalid_contact")

    def stars(account):
        return [r["name"] for r in quick_view(ws.hass, account.subentry_id)["items"] if r["kind"] == "contact"]

    # A hidden contact has no star to give. Every visible one gets one star, in the order shown.
    for settings, changed, starred in (
        ({"favorite": True, **chosen}, 901, 901), ({"favorite": False, **chosen}, 901, 0),
        ({"ringtone_id": tone.subentry_id}, 902, 0),
    ):
        page = ok(await ws.call("list", **filters, include_quick=True, limit=1))
        request = {**selection, **settings, "revision": page["visibility_revision"]}
        before, lists = len(ws.writes), ws.store.quick.generation
        preview = ok(await ws.call("bulk_presentation", **request))
        assert preview["selected"] == 902 and preview["changed"] == changed
        assert before == len(ws.writes)
        confirmed = {**request, "confirmation": preview["confirmation"]}
        failed(await ws.call("bulk_presentation", **{**confirmed, "exclude": []}), "contact_changed")
        ok(await ws.call("bulk_presentation", **confirmed))
        failed(await ws.call("bulk_presentation", **confirmed), "contact_changed")
        # One write each time, and a star never rewrites the address book.
        assert (len(ws.writes) - before, ws.store.quick.generation != lists) == ((0, True) if "favorite" in settings else (1, False))
        assert len(stars(desk)) == starred and stars(desk) == sorted(stars(desk)) and not stars(other)
    assert not ws.store.manual_contact("s1").ringtone_id
    assert ws.store.manual_contact("s902").ringtone_id == tone.subentry_id
    assert ws.store.manual_contact("s2").share_override == "hide"
