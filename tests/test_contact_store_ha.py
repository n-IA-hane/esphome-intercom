"""Persistent contact store: manual contacts, synced partitions, overrides, settings."""

import pytest

from custom_components.voip_stack.pbx.contacts.model import (
    MANUAL_SOURCE,
    Contact,
    ContactNumber,
)

pytestmark = pytest.mark.ha


def _manual(cid, name="Ann"):
    return Contact(
        id=cid,
        source_id=MANUAL_SOURCE,
        name=name,
        numbers=(ContactNumber(raw="+1 555 0100", e164="+15550100", label="cell", preferred=True),),
        categories=frozenset({"family"}),
        extension="101",
    )


def _remote(source, uid, name="Bob", **kw):
    return Contact(
        id=f"{source}:{uid}",
        source_id=source,
        name=name,
        remote_uid=uid,
        remote_etag="e1",
        **kw,
    )


def _store(hass, entry_id="e1"):
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    return ContactStore(hass, entry_id)


async def test_persist_and_reload(hass, hass_storage):
    store = _store(hass)
    await store.async_load()
    a, b = _manual("m1"), _manual("m2", "Cy")
    store.upsert_manual([a, b])
    store.replace_partition("ab1", [_remote("ab1", "u1")])
    store.set_share_override("ab1:u1", "hide")
    store.set_sync_state("ab1", {"ctag": "x"})
    store.update_settings(home_region="lb", esp_reserve=4)
    await store.async_flush()

    again = _store(hass)
    await again.async_load()
    assert set(again.contacts(MANUAL_SOURCE)) == {a, b}
    assert again.contacts("ab1")[0].share_override == "hide"
    assert again.sync_state("ab1") == {"ctag": "x"}
    assert again.settings().home_region == "LB"
    assert again.settings().esp_reserve == 4


async def test_native_destination_visibility_persists_only_exceptions(hass, hass_storage):
    store = _store(hass)
    await store.async_load()
    owner = "1bff86aed5dd42018092ebfff4de27fb"
    assert store.destination_visibility(owner) == "quick"
    calls = []
    store.subscribe(lambda: calls.append((store.revision, store.destination_visibility(owner))))
    original = store.revision
    store.set_destination_visibility(owner, "quick")
    assert not calls and store.revision == original
    store.set_destination_visibility(owner, "book")
    changed = store.revision
    assert changed != original and calls == [(changed, "book")]
    store.set_destination_visibility(owner, "book")
    assert store.revision == changed and len(calls) == 1
    await store.async_flush()

    again = _store(hass)
    await again.async_load()
    assert again.destination_visibility(owner) == "book"
    assert again.destination_visibility("another-owner") == "quick"
    again.set_destination_visibility(owner, "hidden")
    await again.async_flush()
    await again.async_load()
    assert again.destination_visibility(owner) == "hidden"
    again.set_destination_visibility(owner, "quick")
    await again.async_flush()
    assert "destination_visibility" not in hass_storage["voip_stack.contacts.e1"]["data"]
    await again.async_load()
    assert again.destination_visibility(owner) == "quick"


async def test_native_visibility_is_independent_of_contact_sharing(hass, hass_storage):
    store = _store(hass)
    await store.async_load()
    store.upsert_manual([_manual("local")])
    store.replace_partition("remote", [_remote("remote", "u1")])
    store.set_share_override("local", "share")
    store.set_share_override("remote:u1", "hide")
    store.set_destination_visibility("local", "hidden")
    store.set_destination_visibility("remote:u1", "book")
    await store.async_flush()
    await store.async_load()
    assert store.manual_contact("local").share_override == "share"
    assert store.contacts("remote")[0].share_override == "hide"
    store.drop_partition("remote")
    store.replace_manual([])
    assert store.destination_visibility("local") == "hidden"
    assert store.destination_visibility("remote:u1") == "book"
    await store.async_remove()
    assert store.destination_visibility("local") == "quick"


async def test_destination_visibility_rejects_bad_writes_and_ignores_invalid_storage(hass, hass_storage):
    store = _store(hass)
    with pytest.raises(RuntimeError):
        store.set_destination_visibility("owner", "hidden")
    hass_storage["voip_stack.contacts.e1"] = {"version": 1, "data": {"destination_visibility": {
        "owner": "hidden", "": "hidden", "bad": "hide", "default": "quick", "invalid": [],
    }}}
    await store.async_load()
    revision = store.revision
    for owner, value in (("", "book"), ("  ", "hidden"), ("owner", "hide"), ("owner", "inherit")):
        with pytest.raises(ValueError):
            store.set_destination_visibility(owner, value)
    assert store.revision == revision and store.destination_visibility("bad") == "quick"
    await store.async_flush()
    assert hass_storage["voip_stack.contacts.e1"]["data"]["destination_visibility"] == {"owner": "hidden"}


async def test_partition_methods_never_touch_manual(hass):
    store = _store(hass)
    await store.async_load()
    store.upsert_manual([_manual("m1")])
    store.replace_partition("ab1", [])
    store.drop_partition("ab1")
    assert [c.id for c in store.contacts()] == ["m1"]
    with pytest.raises(ValueError):
        store.replace_partition(MANUAL_SOURCE, [])
    with pytest.raises(ValueError):
        store.drop_partition(MANUAL_SOURCE)
    with pytest.raises(ValueError):
        store.apply_delta(MANUAL_SOURCE, [], [])


async def test_override_survives_resync(hass):
    store = _store(hass)
    await store.async_load()
    contact = _remote("ab1", "u1")
    store.replace_partition("ab1", [contact])
    store.set_share_override("ab1:u1", "share")
    store.replace_partition("ab1", [contact])
    assert store.contacts("ab1")[0].share_override == "share"
    store.set_share_override("ab1:u1", "inherit")
    assert store.contacts("ab1")[0].share_override == "inherit"
    store.set_share_override("ab1:u1", "hide")
    store.drop_partition("ab1")
    store.replace_partition("ab1", [contact])
    assert store.contacts("ab1")[0].share_override == "inherit"


async def test_manual_override_and_unknown_id(hass):
    store = _store(hass)
    await store.async_load()
    store.upsert_manual([_manual("m1")])
    store.set_share_override("m1", "hide")
    assert store.contacts(MANUAL_SOURCE)[0].share_override == "hide"
    with pytest.raises(KeyError):
        store.set_share_override("nope", "share")


async def test_one_callback_per_bulk_change(hass):
    store = _store(hass)
    await store.async_load()
    calls = []
    unsub = store.subscribe(lambda: calls.append(1))
    store.replace_partition("ab1", [_remote("ab1", f"u{i}") for i in range(500)])
    assert calls == [1]
    assert len(store.contacts("ab1")) == 500
    unsub()
    store.drop_partition("ab1")
    assert calls == [1]


async def test_sync_state_persists_without_notifying_subscribers(hass, hass_storage):
    """Sync bookkeeping never changes the book, so it must not rebuild it."""
    store = _store(hass)
    await store.async_load()
    calls = []
    store.subscribe(lambda: calls.append(1))
    store.set_sync_state("ab1", {"ctag": "x"})
    assert calls == []
    assert store.sync_state("ab1") == {"ctag": "x"}
    await store.async_flush()
    again = _store(hass)
    await again.async_load()
    assert again.sync_state("ab1") == {"ctag": "x"}


async def test_clear_sync_state_keeps_contacts_and_does_not_notify(hass):
    store = _store(hass)
    await store.async_load()
    store.replace_partition("ab1", [_remote("ab1", "u1")])
    store.set_sync_state("ab1", {"ctag": "x"})
    calls = []
    store.subscribe(lambda: calls.append(1))
    store.clear_sync_state("ab1")
    store.clear_sync_state("unknown")
    assert store.sync_state("ab1") is None and len(store.contacts("ab1")) == 1 and calls == []


async def test_apply_delta(hass):
    store = _store(hass)
    await store.async_load()
    store.replace_partition("ab1", [_remote("ab1", "u1"), _remote("ab1", "u2")])
    store.apply_delta("ab1", [_remote("ab1", "u3"), _remote("ab1", "u1", "New")], ["u2"])
    by_id = {c.id: c for c in store.contacts("ab1")}
    assert set(by_id) == {"ab1:u1", "ab1:u3"}
    assert by_id["ab1:u1"].name == "New"


async def test_manual_duplicates_and_removal(hass):
    store = _store(hass)
    await store.async_load()
    with pytest.raises(ValueError):
        store.upsert_manual([_manual("m1"), _manual("m1")])
    store.upsert_manual([_manual("m1"), _manual("m2")])
    with pytest.raises(ValueError):
        store.replace_manual([_manual("x"), _manual("x")])
    store.replace_manual([_manual("m3")])
    assert [c.id for c in store.contacts()] == ["m3"]
    assert store.remove_manual(["m3", "zz"]) == 1
    assert store.contacts() == ()


async def test_settings_defaults_and_validation(hass):
    hass.config.country = "LB"
    store = _store(hass)
    await store.async_load()
    assert store.settings().home_region == "LB"
    assert store.settings().esp_reserve == 8
    with pytest.raises(ValueError):
        store.update_settings(esp_reserve=57)
    with pytest.raises(ValueError):
        store.update_settings(esp_reserve=-1)
    with pytest.raises(ValueError):
        store.update_settings(home_region="ZZ")
    store.update_settings(home_region="")
    assert store.settings().home_region == ""


async def test_mutators_require_load(hass):
    store = _store(hass)
    calls = [
        lambda: store.upsert_manual([_manual("m1")]),
        lambda: store.replace_manual([]),
        lambda: store.remove_manual(["m1"]),
        lambda: store.replace_partition("ab1", []),
        lambda: store.apply_delta("ab1", [], []),
        lambda: store.drop_partition("ab1"),
        lambda: store.set_share_override("m1", "hide"),
        lambda: store.set_sync_state("ab1", {}),
        lambda: store.update_settings(esp_reserve=1),
    ]
    for call in calls:
        with pytest.raises(RuntimeError, match="contact store not loaded"):
            call()
    await store.async_load()
    store.replace_manual([])


async def test_failing_subscriber_is_isolated(hass):
    store = _store(hass)
    await store.async_load()
    counter = []

    def boom():
        raise RuntimeError("bad subscriber")

    store.subscribe(boom)
    store.subscribe(lambda: counter.append(1))
    store.upsert_manual([_manual("m1")])
    assert counter == [1]
    assert len(store.contacts()) == 1


async def test_orphan_overrides(hass):
    store = _store(hass)
    await store.async_load()
    store.replace_partition("ab1", [_remote("ab1", "u1"), _remote("ab1", "u2")])
    store.set_share_override("ab1:u1", "hide")
    store.set_share_override("ab1:u2", "share")
    store.apply_delta("ab1", [], ["u1"])
    # A later contact with a recycled UID must never inherit earlier sharing consent.
    with pytest.raises(KeyError):
        store.set_share_override("ab1:u1", "inherit")
    store.apply_delta("ab1", [_remote("ab1", "u1")], [])
    assert next(c for c in store.contacts("ab1") if c.id == "ab1:u1").share_override == "inherit"
    store.replace_partition("ab1", [_remote("ab1", "u3")])
    assert store._overrides == {}
    with pytest.raises(KeyError):
        store.set_share_override("ab1:u2", "share")


async def test_invalid_stored_settings_dropped(hass, hass_storage):
    hass.config.country = "LB"
    for bad in ({"esp_reserve": True, "home_region": "ZZ"},
                {"esp_reserve": 99, "home_region": 5},
                {"esp_reserve": "8", "home_region": None}):
        hass_storage["voip_stack.contacts.e1"] = {"version": 1, "data": {"settings": bad}}
        store = _store(hass)
        await store.async_load()
        assert store.settings().home_region == "LB"
        assert store.settings().esp_reserve == 8
    hass_storage["voip_stack.contacts.e1"] = {
        "version": 1, "data": {"settings": {"esp_reserve": 5, "home_region": ""}}}
    store = _store(hass)
    await store.async_load()
    assert store.settings().home_region == ""
    assert store.settings().esp_reserve == 5


async def test_non_mapping_parts_tolerated(hass, hass_storage):
    good = _manual("m1").to_dict()
    hass_storage["voip_stack.contacts.e1"] = {"version": 1, "data": {
        "partitions": {"manual": [good], "ab1": "junk", "ab2": 5},
        "overrides": ["x"], "sync_state": 3, "settings": "bad"}}
    store = _store(hass)
    await store.async_load()
    assert [c.id for c in store.contacts()] == ["m1"]
    hass_storage["voip_stack.contacts.e1"] = {"version": 1, "data": {
        "partitions": [1], "overrides": {"ab1:u": "hide"}, "sync_state": {"ab1": {"k": "v"}}}}
    store = _store(hass)
    await store.async_load()
    assert store.contacts() == ()
    assert store.sync_state("ab1") == {"k": "v"}


async def test_mistagged_contacts_rejected(hass):
    store = _store(hass)
    await store.async_load()
    store.upsert_manual([_manual("m1")])
    store.replace_partition("ab1", [_remote("ab1", "u1")])
    with pytest.raises(ValueError):
        store.replace_partition("ab1", [_remote("ab2", "u1")])
    with pytest.raises(ValueError):
        store.apply_delta("ab1", [_remote("ab2", "u9")], ["u1"])
    with pytest.raises(ValueError):
        store.upsert_manual([_remote("ab1", "u5")])
    with pytest.raises(ValueError):
        store.replace_manual([_manual("m2"), _remote("ab1", "u5")])
    assert [c.id for c in store.contacts("ab1")] == ["ab1:u1"]
    assert [c.id for c in store.contacts(MANUAL_SOURCE)] == ["m1"]


async def test_flush_before_load_raises_and_keeps_storage(hass, hass_storage):
    import copy

    seeded = _store(hass)
    await seeded.async_load()
    seeded.upsert_manual([_manual("m1")])
    await seeded.async_flush()
    before = copy.deepcopy(hass_storage["voip_stack.contacts.e1"])

    store = _store(hass)
    with pytest.raises(RuntimeError, match="contact store not loaded"):
        await store.async_flush()
    assert hass_storage["voip_stack.contacts.e1"] == before


async def test_loaded_rows_must_match_their_bucket(hass, hass_storage):
    remote_ok = _remote("ab1", "u1").to_dict()
    remote_wrong = _remote("ab2", "u2").to_dict()
    manual_ok = _manual("m1").to_dict()
    manual_wrong = _remote("ab1", "u3").to_dict()
    hass_storage["voip_stack.contacts.e1"] = {"version": 1, "data": {"partitions": {
        "ab1": [remote_ok, remote_wrong, manual_ok],
        "manual": [manual_ok, manual_wrong],
    }}}
    store = _store(hass)
    await store.async_load()
    assert [c.id for c in store.contacts("ab1")] == ["ab1:u1"]
    assert [c.id for c in store.contacts(MANUAL_SOURCE)] == ["m1"]


async def test_noop_sync_results_do_not_notify(hass):
    """An unchanged ctag or an identical fetch must not rebuild the book."""
    store = _store(hass)
    await store.async_load()
    contact = _remote("ab1", "u1")
    store.replace_partition("ab1", [contact])
    calls = []
    store.subscribe(lambda: calls.append(1))

    store.apply_delta("ab1", [], [])
    store.apply_delta("ab1", [contact], [])
    store.apply_delta("ab1", [], ["unknown-uid"])
    store.replace_partition("ab1", [contact])
    assert calls == []

    store.apply_delta("ab1", [_remote("ab1", "u1", name="Bobby")], [])
    assert calls == [1]
    store.apply_delta("ab1", [], ["u1"])
    assert calls == [1, 1]
    store.replace_partition("ab1", [_remote("ab1", "u2")])
    assert calls == [1, 1, 1]
    store.apply_delta("ab1", [], [])
    store.replace_partition("ab1", [_remote("ab1", "u2")])
    assert calls == [1, 1, 1]

async def test_invalid_manual_rows_survive_unrelated_sync_and_reload(hass, hass_storage):
    rows = [_manual("m1").to_dict(), {"id": "m2", "bad": True}]
    hass_storage["voip_stack.contacts.e1"] = {"version": 1, "data": {"partitions": {"manual": rows}}}
    store = _store(hass)
    await store.async_load()
    store.replace_partition("remote", [_remote("remote", "u1")])
    await store.async_flush()
    assert hass_storage["voip_stack.contacts.e1"]["data"]["partitions"]["manual"] == rows
    with pytest.raises(ValueError):
        store.upsert_manual([_manual("m3")])
    with pytest.raises(ValueError):
        store.remove_manual(["m1"])
    store.replace_manual([_manual("new")])
    await store.async_flush()
    # A newly admitted number also gets its own persistent forwarding reference.
    expected = _manual("new").to_dict()
    number_id = store.manual_contact("new").numbers[0].number_id
    assert number_id
    expected["numbers"][0]["number_id"] = number_id
    assert hass_storage["voip_stack.contacts.e1"]["data"]["partitions"]["manual"] == [expected]


async def test_owner_change_across_restart_drops_old_contacts_and_override(hass):
    store = _store(hass)
    await store.async_load()
    assert not store.bind_partition("ab", "first")
    store.replace_partition("ab", [_remote("ab", "u1")])
    store.set_share_override("ab:u1", "share")
    store.set_sync_state("ab", {"ctag": "1"})
    await store.async_flush()
    fresh = _store(hass)
    await fresh.async_load()
    assert not fresh.bind_partition("ab", "first")
    assert fresh.bind_partition("ab", "second")
    assert fresh.sync_state("ab") is None
    assert fresh.contacts("ab") == ()
    fresh.replace_partition("ab", [_remote("ab", "u1")])
    assert fresh.contacts("ab")[0].share_override == "inherit"


async def test_reapplying_individual_and_bulk_choices_preserves_the_book_revision(hass):
    store = _store(hass)
    await store.async_load()
    store.upsert_manual([_manual("local")])
    store.replace_partition("remote", [_remote("remote", "card")])
    changed = []
    store.subscribe(lambda: changed.append(store.revision))
    for source, identity in ((MANUAL_SOURCE, "local"), ("remote", "remote:card")):
        store.set_contact_visibility(source, identity, value="share", quick_dial=True, visible_to=())
        original = store.revision
        changed.clear()
        store.set_contact_visibility(source, identity, value="share", quick_dial=True, visible_to=())
        store.set_share_override(identity, "share")
        store.set_presentation([(source, identity)], quick_dial=True, ringtone_id=None)
        assert not changed and store.revision == original
        store.set_presentation([(source, identity)], quick_dial=False, ringtone_id=None)
        assert len(changed) == 1 and store.revision != original
    await store.async_flush()
