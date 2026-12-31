"""CardDAV quick contacts follow an unambiguous vCard 4 TEL across synchronizations."""

import json

import pytest

from custom_components.voip_stack.ha.configuration.quick_contacts import arranged, choices, quick_view
from custom_components.voip_stack.ha.contacts.quick import number_key
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.pbx.contacts.vcard import cards_to_contacts, parse_vcards
from .test_contacts_websocket_ha import book_lab as book_lab, lab as lab, ok, ws as ws
from .test_group_configuration_native_ha import add_account

pytestmark = pytest.mark.ha

CLIENT = "urn:uuid:aaaaaaaa-1111-2222-3333-0123456789ab"
OTHER = "urn:uuid:bbbbbbbb-1111-2222-3333-0123456789ab"


def contact(source, phones, *, clients=None, uid="person", name="Shop", version="4.0"):
    lines = ["BEGIN:VCARD", f"VERSION:{version}", f"UID:{uid}", f"FN:{name}"]
    for pid, number in phones:
        lines.append("TEL" + (f";PID={pid}" if pid else "") + f";VALUE=uri:tel:{number}")
    for index, uri in clients if clients is not None else [(1, CLIENT), (2, OTHER)]:
        lines.append(f"CLIENTPIDMAP:{index};{uri}")
    lines.append("END:VCARD")
    cards, errors = parse_vcards("\r\n".join(lines))
    assert not errors
    item, = cards_to_contacts(cards, source_id=source, region="US")
    return item


async def test_quick_tel_follows_native_identity_instead_of_position_or_number(ws):
    source, store = ws.source_id, ws.store
    viewer, _ = add_account(ws, "reception", extension="403")
    original = contact(source, [("1.1", "+12025550122"), ("2.1", "+12025550123")])
    store.replace_partition(source, [original])
    store.set_share_override(original.id, "share")
    assert not store.quick.snapshot() and "quick_pids" not in store._snapshot()
    available = [item for item in choices(ws.entry, viewer.subentry_id, include_all=True)
                 if item["kind"] == "contact"]
    key = next(x["key"] for x in available if x["number"] == "+12025550123")
    store.save_quick(viewer.subentry_id, arranged([key], {}))
    updated = contact(source, [("2.7", "+12025550124"), ("1.7", "+12025550123")],
                      clients=[(7, CLIENT)], name="Updated")
    store.apply_delta(source, [updated], [])
    item, = quick_view(ws.hass, viewer.subentry_id)["items"]
    assert item["key"] == key and item["number"] == "+12025550124" and item["name"] == "Updated"
    assert list(store.quick.selected_pids()) == [key]
    assert all(not n.number_id for n in store.contacts(source)[0].numbers)
    page = ok(await ws.call("list", include_quick=True, source_id=source))
    assert page["items"][0]["assignments"][0]["selected"] == [viewer.subentry_id]
    exported = ok(await ws.call("export", format="json", source_id=source))
    for value in (page, exported, item, updated.to_dict(), updated.public_copy().to_dict()):
        assert not any(field in json.dumps(value) for field in ("pids", CLIENT, "selected_ref", "CLIENTPIDMAP"))
    revision = store.revision
    store.replace_partition(source, [updated])
    assert store.revision == revision
    store.drop_partition(source)
    assert store.quick.layout(viewer.subentry_id).order == () and not store.quick.selected_pids()


async def test_shared_pid_alias_survives_absence_reload_and_later_return(hass):
    store = ContactStore(hass, "fixture")
    await store.async_load()
    original = contact("dav", [("5.1,2.2", "100"), ("3.2", "300")])
    store.replace_partition("dav", [original])
    key = number_key(original, original.numbers[0])
    store.save_quick("desk", arranged([key], {}))
    store.apply_delta("dav", [], ["person"])
    await store.async_flush()
    restored = ContactStore(hass, "fixture")
    await restored.async_load()
    assert restored.quick.layout("desk").order == (key,)
    for alias in ("2.2", "5.1"):
        updated = contact("dav", [(alias, "200")])
        restored.apply_delta("dav", [updated], [])
        saved, = restored.contacts("dav")
        assert number_key(saved, saved.numbers[0]) == key
    restored.save_quick("desk", None)
    assert not restored.quick.selected_pids()


@pytest.mark.parametrize("phones,clients", [
    ([("1.1", "200"), ("1.1", "300")], [(1, CLIENT)]),
    ([("1.1", "200")], [(1, CLIENT), (1, OTHER)]),
    ([("1.1", "200")], [(1, OTHER)]),
    ([("1.1", "200")], []),
    ([("1", "200")], [(1, CLIENT)]),
    ([(None, "200")], [(1, CLIENT)]),
])
async def test_ambiguous_or_unmapped_property_never_takes_a_previous_number(hass, phones, clients):
    store = ContactStore(hass, "fixture")
    await store.async_load()
    original = contact("dav", [("1.1","100")])
    store.replace_partition("dav", [original])
    key = number_key(original, original.numbers[0])
    store.save_quick("desk", arranged([key], {}))
    store.replace_partition("dav", [contact("dav", phones, clients=clients)])
    saved, = store.contacts("dav")
    assert key not in {number_key(saved,n) for n in saved.numbers}
    assert store.quick.layout("desk").order == (key,)
    store.replace_partition("dav", [contact("dav", [("1.1", "400")])])
    saved, = store.contacts("dav")
    assert number_key(saved, saved.numbers[0]) == key


async def test_legacy_reference_can_only_adopt_a_pid_on_the_same_normalized_number(hass):
    store = ContactStore(hass, "fixture")
    await store.async_load()
    old = contact("dav", [(None, "+1-202-555-0123")], version="3.0")
    store.replace_partition("dav", [old])
    key = number_key(old, old.numbers[0])
    store.save_quick("desk", arranged([key], {}))
    store.replace_partition("dav", [contact("dav", [("1.1", "+12025550123")])])
    store.replace_partition("dav", [contact("dav", [("2.1", "+12025550123"), ("1.1", "+12025550124")])])
    saved, = store.contacts("dav")
    assert [number_key(saved,n) == key for n in saved.numbers] == [False, True]
    for wrong_source, uid in (("other","person"), ("dav","another")):
        other = contact(wrong_source, [("1.1", "+12025550124")], uid=uid)
        assert number_key(other, other.numbers[0]) != key


async def test_two_tel_identities_must_not_merge_or_split_into_different_destinations(hass):
    store = ContactStore(hass, "fixture")
    await store.async_load()
    original = contact("dav", [("1.1", "100"), ("2.1", "200")])
    store.replace_partition("dav", [original])
    keys = tuple(number_key(original, n) for n in original.numbers)
    store.save_quick("desk", arranged(keys, {}))
    store.replace_partition("dav", [contact("dav", [("1.1,2.1", "400")])])
    merged, = store.contacts("dav")
    assert number_key(merged, merged.numbers[0]) not in keys
    await store.async_flush()
    restored = ContactStore(hass, "fixture")
    await restored.async_load()
    assert restored.quick.layout("desk").order == keys
    restored.replace_partition("dav", [contact("dav", [("2.1", "500"), ("1.1", "600")])])
    separate, = restored.contacts("dav")
    assert tuple(number_key(separate, n) for n in separate.numbers) == keys[::-1]


async def test_duplicate_card_uid_never_supplies_a_stable_property_identity():
    cards, errors = parse_vcards("".join(
        f"BEGIN:VCARD\nVERSION:4.0\nUID:one\nFN:Name\nTEL;PID=1.1:{n}\nCLIENTPIDMAP:1;{CLIENT}\nEND:VCARD\n"
        for n in ("100", "200")))
    assert not errors
    assert cards[0].numbers[0].pids
    assert not cards_to_contacts(cards[:1], source_id="manual", region="US")[0].numbers[0].pids
    synced = cards_to_contacts(cards, source_id="dav", region="US")
    assert all(not c.numbers[0].pids for c in synced)
