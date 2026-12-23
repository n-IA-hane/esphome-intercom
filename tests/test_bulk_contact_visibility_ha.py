"""Bulk visibility shares the admin list filters and the existing address book policies."""

from dataclasses import replace

import pytest

from custom_components.voip_stack.ha.contacts.runtime import build_book
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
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


async def test_local_rule_survives_reload_and_current_only_filter_never_changes_the_rule(ws):
    rows = [replace(manual(str(i), "Alice" if not i else f"Person {i}", f"+1202555000{i}"),
                    quick_dial=i != 0) for i in range(4)]
    ws.store.upsert_manual(rows)
    proposal = await selection(ws, {"source_id":"manual"}, "hide", apply_to_new=True,
                               exclude=[{"source_id":"manual","id":"3"}])
    assert (await commit(ws, proposal))["changed"] == 3
    assert ws.store.manual_share_mode == "caller_id_only"
    assert [row.share_override for row in ws.store.contacts("manual")] == ["inherit","inherit","inherit","share"]
    assert ws.store.manual_contact("0").quick_dial is False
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
    assert ws.store.manual_contact("0").quick_dial is False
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


async def test_current_native_rows_keep_quick_settings_and_no_type_rule(ws):
    first,_ = add_account(ws,"sales",extension="403")
    second,_ = add_account(ws,"office",extension="404")
    await async_refresh_directory(ws.hass,peers=[])
    ws.store.set_destination_visibility(first.subentry_id,"book")
    filters = {"kind":"sip_account"}
    proposal = await selection(ws,filters,"hide")
    failed(await ws.call("bulk_visibility",**proposal,apply_to_new=True),"contact_changed")
    assert (await commit(ws, proposal))["changed"] >= 2
    assert ws.store.destination_visibility(first.subentry_id) == "hidden"
    assert ws.store.destination_visibility(second.subentry_id) == "hidden"
    fresh,_ = add_account(ws,"desk",extension="405")
    assert ws.store.destination_visibility(fresh.subentry_id) == "quick"
    await async_refresh_directory(ws.hass,peers=[])
    proposal = await selection(ws,filters,"share")
    await commit(ws,proposal)
    assert ws.store.destination_visibility(first.subentry_id) == "book"
    assert ws.store.destination_visibility(second.subentry_id) == "quick"
    assert not ws.store.quick.snapshot()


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
    assert ws.store.manual_contact("friend").quick_dial
    assert not ws.store.quick.snapshot()
