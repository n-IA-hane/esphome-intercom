"""The source sync manager: sync rules, back-off, reconcile and lifecycle."""

import asyncio
from datetime import timedelta
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber
from custom_components.voip_stack.pbx.contacts.source import SourceError, SyncResult
from custom_components.voip_stack.pbx.contacts.vcard import ParsedCard

from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha

SECRET = "hunter2-secret"
USER = "alice-login"
URL = "https://dav.example.org/dav/secret-path/"


def card(uid, name="Person", number="+9613123456"):
    return ParsedCard(uid=uid, name=name, numbers=(ContactNumber(raw=number, preferred=True),), etag="e")


def full(*cards, state=None):
    return SyncResult(full=True, upserts=tuple(cards), removed_uids=(), state=state or {"ctag": "1"})


def delta(upserts=(), removed=(), state=None):
    return SyncResult(full=False, upserts=tuple(upserts), removed_uids=tuple(removed), state=state or {"ctag": "2"})


class Scripted:
    """An adapter that plays back results, exceptions or awaitables, in order."""

    def __init__(self, *script):
        self.script = list(script)
        self.states = []
        self.started = asyncio.Event()

    async def async_validate(self):
        raise AssertionError("sync never validates")

    async def async_fetch(self, state):
        self.states.append(None if state is None else dict(state))
        self.started.set()
        item = self.script.pop(0)
        if callable(item):
            item = await item()
        if isinstance(item, BaseException):
            raise item
        return item


def data(**fields):
    return {"provider": "carddav", "url": URL, "username": USER, "password": SECRET, "collections": [],
            "verify_tls": True, "allow_http": False, "interval_minutes": 60, "enabled": True,
            "share_mode": "caller_id_only", "share_categories": [], "precedence": 0, **fields}


@pytest.fixture
async def plain_env(hass, tmp_path):
    """The manager with real time: for tests that depend on asyncio timeouts."""
    from custom_components.voip_stack.ha.contacts.photos import PhotoStore
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.ha.contacts.sync import SourceSyncManager

    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    store.update_settings(home_region="LB")
    adapters = {}
    photos = PhotoStore(hass, entry.entry_id)
    manager = SourceSyncManager(hass, entry, store, lambda subentry: adapters[subentry.subentry_id], photos=photos)
    notified = []
    store.subscribe(lambda: notified.append(1))
    ctx = SimpleNamespace(hass=hass, entry=entry, store=store, adapters=adapters, manager=manager,
                          notified=notified, freezer=None, photos=photos)

    def add(name="ab", *script, **fields):
        row = ConfigSubentry(subentry_type="address_book", title=name,
                             unique_id=f"address_book:{name}|{USER}", data=data(**fields))
        hass.config_entries.async_add_subentry(entry, row)
        adapters[row.subentry_id] = Scripted(*script)
        return row.subentry_id

    ctx.add = add
    yield ctx
    await manager.async_stop()


@pytest.fixture
async def env(freezer, plain_env):
    """The manager under frozen time, so timers and timestamps are exact."""
    plain_env.freezer = freezer
    return plain_env


async def test_sync_full_then_delta(hass, env):
    sid = env.add("ab", full(card("u1"), card("u2"), card("u3"), state={"ctag": "1"}),
                  delta([card("u4"), card("u2", "Renamed")], ["u1"], state={"ctag": "2"}))
    await env.manager.async_reconcile()
    status = await env.manager.async_sync_now(sid)
    assert status.state == "idle" and status.count == 3 and status.last_error == ""
    assert status.last_success == dt_util.utcnow()
    assert env.store.sync_state(sid) == {"ctag": "1"}
    assert {c.id for c in env.store.contacts(sid)} == {f"{sid}:u1", f"{sid}:u2", f"{sid}:u3"}
    status = await env.manager.async_sync_now(sid)
    assert status.count == 3
    assert {c.id: c.name for c in env.store.contacts(sid)} == {
        f"{sid}:u2": "Renamed", f"{sid}:u3": "Person", f"{sid}:u4": "Person"}
    assert env.store.sync_state(sid) == {"ctag": "2"}
    # The adapter is handed the persisted state of the previous sync.
    assert env.adapters[sid].states == [None, {"ctag": "1"}]


async def test_one_unreadable_card_keeps_its_contact_and_updates_the_others(env):
    sid = env.add("ab", full(card("u1"), card("u2"), card("u3")), SyncResult(
        full=True, upserts=(card("u2", "Renamed"), card("u4")), removed_uids=(), state={"ctag": ""}, kept_uids=("u1",)),
        full(card("u2", "Renamed")))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    env.store.set_share_override(f"{sid}:u1", "share")
    status = await env.manager.async_sync_now(sid)
    assert (status.state, status.last_error) == ("idle", "")
    stored = {c.remote_uid: c for c in env.store.contacts(sid)}
    assert {uid: c.name for uid, c in stored.items()} == {"u1": "Person", "u2": "Renamed", "u4": "Person"}
    assert stored["u1"].share_override == "share"
    # Once the server reads the whole book again, a missing card is a deleted one.
    await env.manager.async_sync_now(sid)
    assert [c.remote_uid for c in env.store.contacts(sid)] == ["u2"]


async def test_synced_email_is_owned_by_the_card_and_survives_reload(env):
    from custom_components.voip_stack.pbx.contacts.vcard import parse_vcards

    def person(address):
        data = f"BEGIN:VCARD\nUID:u1\nFN:Ann\nTEL:03123456\nEMAIL:{address}\nEND:VCARD\n"
        cards, errors = parse_vcards(data)
        assert not errors
        return cards[0]

    sid = env.add("ab", full(person("a@example.org")), delta([person("new@example.org")]),
                  delta([card("u1", "Ann")]))
    await env.manager.async_reconcile()
    for expected in ("a@example.org", "new@example.org", ""):
        status = await env.manager.async_sync_now(sid)
        assert status.count == 1 and status.state == "idle"
        await env.store.async_flush()
        await env.store.async_load()
        assert env.store.contacts(sid)[0].email == expected


def png(color="red"):
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (48, 48), color).save(out, format="PNG")
    return out.getvalue()


def photo_card(uid, photo, etag="e"):
    from dataclasses import replace

    return replace(card(uid), photo=photo, etag=etag)


async def test_sync_stores_card_photos(hass, env):
    sid = env.add("ab", full(photo_card("u1", png()), card("u2")))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    photos = {c.remote_uid: c.photo for c in env.store.contacts(sid)}
    assert photos["u2"] == "" and env.photos.has(photos["u1"])


async def test_sync_reuses_photo_for_an_unchanged_etag(hass, env, monkeypatch):
    from custom_components.voip_stack.ha.contacts import photos as photo_module

    calls = []
    original = photo_module.normalize_photo

    def counting(data):
        calls.append(len(data))
        return original(data)

    monkeypatch.setattr(photo_module, "normalize_photo", counting)
    sid = env.add("ab", full(photo_card("u1", png())), full(photo_card("u1", png())),
                  full(photo_card("u1", png("blue"), etag="f")))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    first = env.store.contacts(sid)[0].photo
    await env.manager.async_sync_now(sid)
    assert len(calls) == 1 and env.store.contacts(sid)[0].photo == first
    await env.manager.async_sync_now(sid)
    assert len(calls) == 2 and env.store.contacts(sid)[0].photo not in ("", first)


async def test_sync_restores_a_missing_photo_file(hass, env):
    sid = env.add("ab", full(photo_card("u1", png())), full(photo_card("u1", png())))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    pid = env.store.contacts(sid)[0].photo
    (env.photos.root / f"{pid}.jpg").unlink()
    await env.manager.async_sync_now(sid)
    assert env.store.contacts(sid)[0].photo == pid and env.photos.has(pid)


async def test_sync_with_a_broken_photo_keeps_the_contact(hass, env):
    sid = env.add("ab", full(photo_card("u1", b"not an image"), card("u2")))
    await env.manager.async_reconcile()
    status = await env.manager.async_sync_now(sid)
    assert status.state == "idle"
    assert {c.remote_uid: c.photo for c in env.store.contacts(sid)} == {"u1": "", "u2": ""}


async def test_sync_stores_numbers_in_the_home_region(hass, env):
    sid = env.add("ab", full(card("u1", number="03123456")))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    (contact,) = env.store.contacts(sid)
    assert contact.source_id == sid and contact.numbers[0].e164 == "+9613123456"


async def test_one_store_notification_per_sync(hass, env):
    sid = env.add("ab", full(card("u1"), card("u2")))
    await env.manager.async_reconcile()
    env.notified.clear()
    await env.manager.async_sync_now(sid)
    assert env.notified == [1]


async def test_failure_keeps_last_snapshot_and_backs_off(hass, env):
    sid = env.add("ab", full(card("u1"), card("u2")), SourceError("unreachable"), SourceError("unreachable"),
                  SourceError("unreachable"))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    before = env.store.contacts(sid)
    state_before = env.store.sync_state(sid)
    env.notified.clear()
    status = await env.manager.async_sync_now(sid)
    assert status.state == "error" and status.last_error == "unreachable"
    assert env.store.contacts(sid) == before and env.store.sync_state(sid) == state_before
    assert status.count == 2 and status.last_success is not None
    assert env.notified == []
    assert status.next_sync - dt_util.utcnow() == timedelta(seconds=60)
    status = await env.manager.async_sync_now(sid)
    assert status.next_sync - dt_util.utcnow() == timedelta(seconds=120)
    status = await env.manager.async_sync_now(sid)
    assert status.next_sync - dt_util.utcnow() == timedelta(seconds=240)


async def test_backoff_never_exceeds_the_interval(hass, env):
    sid = env.add("ab", *[SourceError("unreachable") for _ in range(4)], interval_minutes=5)
    await env.manager.async_reconcile()
    waits = [(await env.manager.async_sync_now(sid)).next_sync - dt_util.utcnow() for _ in range(4)]
    assert [w.total_seconds() for w in waits] == [60, 120, 240, 300]


async def test_success_resets_the_backoff(hass, env):
    sid = env.add("ab", SourceError("auth"), full(card("u1")), SourceError("auth"))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    ok = await env.manager.async_sync_now(sid)
    assert ok.state == "idle" and ok.next_sync - dt_util.utcnow() == timedelta(minutes=60)
    again = await env.manager.async_sync_now(sid)
    assert again.last_error == "auth" and again.next_sync - dt_util.utcnow() == timedelta(seconds=60)


async def test_error_text_carries_kind_and_http_status_only(hass, env, caplog):
    caplog.set_level(logging.DEBUG)
    sid = env.add("ab", SourceError("protocol", f"unexpected HTTP status 503 from {URL} as {USER}:{SECRET}"),
                  SourceError("tls", "certificate failed"))
    await env.manager.async_reconcile()
    status = await env.manager.async_sync_now(sid)
    assert status.last_error == "protocol HTTP 503"
    assert (await env.manager.async_sync_now(sid)).last_error == "tls"
    assert SECRET not in caplog.text and URL not in caplog.text and USER not in caplog.text


async def test_unexpected_exception_is_a_sync_error(hass, env, caplog):
    caplog.set_level(logging.DEBUG)
    sid = env.add("ab", RuntimeError(f"boom {URL} {SECRET}"), full(card("u1")))
    await env.manager.async_reconcile()
    status = await env.manager.async_sync_now(sid)
    assert status.state == "error" and status.last_error == "RuntimeError"
    assert SECRET not in caplog.text and URL not in caplog.text
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    # The manager survives and the next sync works.
    assert (await env.manager.async_sync_now(sid)).state == "idle"


async def test_adapter_construction_failure_is_a_sync_error(hass, env):
    sid = env.add("ab")
    del env.adapters[sid]
    await env.manager.async_reconcile()
    status = await env.manager.async_sync_now(sid)
    assert status.state == "error" and status.last_error == "KeyError"


async def test_bad_result_is_a_sync_error_and_changes_nothing(hass, env):
    sid = env.add("ab", full(card("u1")), SyncResult(full=True, upserts=("not a card",), removed_uids=(), state={}))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    before = env.store.contacts(sid)
    status = await env.manager.async_sync_now(sid)
    assert status.state == "error" and env.store.contacts(sid) == before


async def test_sync_timeout_is_a_failure(hass, plain_env, monkeypatch):
    env = plain_env
    from custom_components.voip_stack.ha.contacts import sync

    monkeypatch.setattr(sync, "SYNC_TIMEOUT", 0.05)

    async def forever():
        await asyncio.sleep(3600)

    sid = env.add("ab", forever)
    await env.manager.async_reconcile()
    status = await env.manager.async_sync_now(sid)
    assert status.state == "error" and status.last_error == "timeout"


async def test_one_in_flight_sync_per_source(hass, env):
    gate = asyncio.Event()

    async def blocked():
        await gate.wait()
        return full(card("u1"))

    sid = env.add("ab", blocked)
    await env.manager.async_reconcile()
    first = hass.async_create_task(env.manager.async_sync_now(sid))
    await env.adapters[sid].started.wait()
    assert env.manager.status()[sid].state == "syncing"
    second = hass.async_create_task(env.manager.async_sync_now(sid))
    await asyncio.sleep(0)
    gate.set()
    a, b = await asyncio.gather(first, second)
    assert a.state == b.state == "idle" and a.count == b.count == 1
    assert env.adapters[sid].states == [None]


async def test_removed_source_mid_sync_not_resurrected(hass, env):
    gate = asyncio.Event()

    async def blocked():
        await gate.wait()
        return full(card("u1"))

    sid = env.add("ab1", blocked)
    await env.manager.async_reconcile()
    task = hass.async_create_task(env.manager.async_sync_now(sid))
    await env.adapters[sid].started.wait()
    hass.config_entries.async_remove_subentry(env.entry, sid)
    await env.manager.async_reconcile()
    gate.set()
    await task
    await hass.async_block_till_done()
    assert env.store.contacts(sid) == () and env.store.sync_state(sid) is None
    assert sid not in env.manager.status()


async def test_result_is_discarded_when_the_source_vanished_before_reconcile(hass, env):
    """The entry changed but reconcile has not run yet: the live entry still decides."""
    gate = asyncio.Event()

    async def uninterruptible():
        while not gate.is_set():
            try:
                await gate.wait()
            except asyncio.CancelledError:
                continue
        return full(card("u1"))

    sid = env.add("ab", uninterruptible)
    await env.manager.async_reconcile()
    task = hass.async_create_task(env.manager.async_sync_now(sid))
    await env.adapters[sid].started.wait()
    hass.config_entries.async_remove_subentry(env.entry, sid)
    gate.set()
    await task
    assert env.store.contacts(sid) == () and env.store.sync_state(sid) is None


async def test_source_disabled_mid_sync_is_discarded(hass, env):
    gate = asyncio.Event()

    async def blocked():
        await gate.wait()
        return full(card("u1"))

    sid = env.add("ab", blocked)
    await env.manager.async_reconcile()
    task = hass.async_create_task(env.manager.async_sync_now(sid))
    await env.adapters[sid].started.wait()
    row = env.entry.subentries[sid]
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, "enabled": False})
    await env.manager.async_reconcile()
    gate.set()
    await task
    assert env.store.contacts(sid) == ()
    assert env.manager.status()[sid].state == "disabled"


async def test_password_change_mid_sync_discards_the_stale_result(hass, env):
    gate = asyncio.Event()

    async def blocked():
        await gate.wait()
        return full(card("u1"))

    sid = env.add("ab", blocked)
    await env.manager.async_reconcile()
    task = hass.async_create_task(env.manager.async_sync_now(sid))
    await env.adapters[sid].started.wait()
    row = env.entry.subentries[sid]
    # Entry changed, reconcile not yet run: the live connection still decides.
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, "password": "new"})
    gate.set()
    await task
    assert env.store.contacts(sid) == () and env.store.sync_state(sid) is None


async def test_url_change_mid_sync_discards_the_stale_result(hass, env):
    gate = asyncio.Event()

    async def blocked():
        await gate.wait()
        return full(card("u1"))

    sid = env.add("ab", blocked)
    await env.manager.async_reconcile()
    task = hass.async_create_task(env.manager.async_sync_now(sid))
    await env.adapters[sid].started.wait()
    row = env.entry.subentries[sid]
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, "url": "https://other.example.net/"})
    gate.set()
    await task
    assert env.store.contacts(sid) == ()


async def test_collection_change_drops_state_and_contacts(hass, env):
    sid = env.add("ab", full(card("u1"), state={"ctag": "1"}), full(card("u2")), collections=["https://a/"])
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    row = env.entry.subentries[sid]
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, "collections": ["https://b/"]})
    await env.manager.async_reconcile()
    assert env.store.sync_state(sid) is None
    assert not env.store.contacts(sid)
    await env.manager.async_sync_now(sid)
    assert env.adapters[sid].states == [None, None]


@pytest.mark.parametrize("field,value", [("url", "https://other.example.net/"), ("username", "bob")])
async def test_url_or_username_change_clears_state(hass, env, field, value):
    sid = env.add("ab", full(card("u1"), state={"ctag": "1"}))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    row = env.entry.subentries[sid]
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, field: value})
    await env.manager.async_reconcile()
    assert env.store.sync_state(sid) is None and not env.store.contacts(sid)


async def test_password_or_interval_change_keeps_the_state(hass, env):
    sid = env.add("ab", full(card("u1"), state={"ctag": "1"}), delta([], state={"ctag": "2"}))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    row = env.entry.subentries[sid]
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, "password": "new", "interval_minutes": 10})
    await env.manager.async_reconcile()
    assert env.store.sync_state(sid) == {"ctag": "1"}
    await env.manager.async_sync_now(sid)
    assert env.adapters[sid].states[-1] == {"ctag": "1"}


async def test_adapter_ignoring_cancellation_cannot_hang_reconcile_or_stop(hass, plain_env, monkeypatch):
    from custom_components.voip_stack.ha.contacts import sync

    env = plain_env
    monkeypatch.setattr(sync, "CANCEL_WAIT", 0.05)
    gate = asyncio.Event()

    async def stubborn():
        while not gate.is_set():
            try:
                await gate.wait()
            except asyncio.CancelledError:
                continue
        return full(card("u1"))

    sid = env.add("ab", stubborn)
    await env.manager.async_reconcile()
    task = hass.async_create_task(env.manager.async_sync_now(sid))
    await env.adapters[sid].started.wait()
    hass.config_entries.async_remove_subentry(env.entry, sid)
    await asyncio.wait_for(env.manager.async_reconcile(), 2)
    await asyncio.wait_for(env.manager.async_stop(), 2)
    gate.set()
    await task
    assert env.store.contacts(sid) == ()


async def test_source_repr_hides_the_credentials(hass, env):
    sid = env.add("ab")
    await env.manager.async_reconcile()
    assert SECRET not in repr(env.manager._sources[sid])


async def test_sync_never_touches_manual(hass, env):
    manual = Contact(id="m1", source_id=MANUAL_SOURCE, name="Manual",
                     numbers=(ContactNumber(raw="+9613999999", preferred=True),))
    env.store.upsert_manual([manual])
    sid = env.add("ab", full(card("u1")), SourceError("auth"), delta([card("u2")]))
    await env.manager.async_reconcile()
    before = env.store.contacts(MANUAL_SOURCE)
    for _ in range(3):
        await env.manager.async_sync_now(sid)
        assert env.store.contacts(MANUAL_SOURCE) == before == (manual,)
    env.hass.config_entries.async_remove_subentry(env.entry, sid)
    await env.manager.async_reconcile()
    assert env.store.contacts(MANUAL_SOURCE) == (manual,)


async def test_sources_are_independent(hass, env):
    a = env.add("a", full(card("u1")))
    b = env.add("b", SourceError("auth"))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(a)
    await env.manager.async_sync_now(b)
    status = env.manager.status()
    assert status[a].state == "idle" and status[b].state == "error"
    assert env.store.contacts(b) == ()


async def test_unknown_source_is_rejected(hass, env):
    with pytest.raises(KeyError):
        await env.manager.async_sync_now("nope")


async def test_start_schedules_a_first_sync_then_the_interval(hass, env):
    sid = env.add("ab", full(card("u1")), delta([card("u2")]), interval_minutes=30)
    await env.manager.async_start()
    assert env.manager.status()[sid].state == "idle" and env.manager.status()[sid].next_sync is not None
    first_due = env.manager.status()[sid].next_sync
    env.freezer.move_to(first_due)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    status = env.manager.status()[sid]
    assert status.count == 1 and status.state == "idle"
    assert status.next_sync - dt_util.utcnow() == timedelta(minutes=30)
    env.freezer.move_to(status.next_sync)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert env.manager.status()[sid].count == 2


async def test_failed_sync_retries_on_the_back_off_timer(hass, env):
    sid = env.add("ab", SourceError("unreachable"), full(card("u1")))
    await env.manager.async_start()
    env.freezer.move_to(env.manager.status()[sid].next_sync)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    status = env.manager.status()[sid]
    assert status.state == "error" and status.next_sync - dt_util.utcnow() == timedelta(seconds=60)
    env.freezer.tick(timedelta(seconds=60))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert env.manager.status()[sid].state == "idle" and env.manager.status()[sid].count == 1


async def test_stop_cancels_timers_and_running_syncs(hass, env):
    gate = asyncio.Event()

    async def blocked():
        await gate.wait()
        return full(card("u1"))

    sid = env.add("ab", blocked, full(card("u9")))
    await env.manager.async_reconcile()
    task = hass.async_create_task(env.manager.async_sync_now(sid))
    await env.adapters[sid].started.wait()
    await env.manager.async_stop()
    await task
    assert env.store.contacts(sid) == ()
    env.freezer.tick(timedelta(days=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert env.adapters[sid].states == [None]


async def test_disabled_source_drops_its_partition_and_stops_syncing(hass, env):
    sid = env.add("ab", full(card("u1")), full(card("u2")))
    await env.manager.async_start()
    await env.manager.async_sync_now(sid)
    assert len(env.store.contacts(sid)) == 1
    row = env.entry.subentries[sid]
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, "enabled": False})
    await env.manager.async_reconcile()
    assert env.store.contacts(sid) == () and env.store.sync_state(sid) is None
    status = env.manager.status()[sid]
    assert status.state == "disabled" and status.count == 0 and status.next_sync is None
    env.freezer.tick(timedelta(days=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(env.adapters[sid].script) == 1
    # Enabling brings it back.
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, "enabled": True})
    await env.manager.async_reconcile()
    assert env.manager.status()[sid].state == "idle" and env.manager.status()[sid].next_sync is not None


async def test_removed_source_drops_its_partition(hass, env):
    sid = env.add("ab", full(card("u1")))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    hass.config_entries.async_remove_subentry(env.entry, sid)
    changed = await env.manager.async_reconcile_entry()
    assert changed is True
    assert env.store.contacts(sid) == () and env.store.sync_state(sid) is None
    assert env.manager.status() == {}


async def test_reconcile_without_store_changes_reports_none(hass, env):
    env.add("ab", full(card("u1")))
    assert await env.manager.async_reconcile_entry() is False


async def test_orphan_partition_is_dropped(hass, env):
    from custom_components.voip_stack.pbx.contacts.model import Contact

    env.store.replace_partition("gone", [Contact(id="gone:u1", source_id="gone", name="Ghost", remote_uid="u1")])
    await env.manager.async_reconcile()
    assert env.store.contacts("gone") == ()


async def test_editing_the_connection_restarts_the_timer(hass, env):
    sid = env.add("ab", full(card("u1")), full(card("u1"), card("u2")), interval_minutes=60)
    await env.manager.async_start()
    await env.manager.async_sync_now(sid)
    old_next = env.manager.status()[sid].next_sync
    row = env.entry.subentries[sid]
    hass.config_entries.async_update_subentry(env.entry, row, data={**row.data, "interval_minutes": 5})
    await env.manager.async_reconcile()
    status = env.manager.status()[sid]
    assert status.state == "idle" and status.next_sync < old_next
    assert status.last_success is not None
    env.freezer.move_to(status.next_sync)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert env.manager.status()[sid].count == 2


async def test_policy_edits_do_not_resync(hass, env):
    sid = env.add("ab", full(card("u1")))
    await env.manager.async_reconcile()
    await env.manager.async_sync_now(sid)
    next_sync = env.manager.status()[sid].next_sync
    row = env.entry.subentries[sid]
    hass.config_entries.async_update_subentry(
        env.entry, row, data={**row.data, "share_mode": "all", "precedence": 7})
    assert await env.manager.async_reconcile_entry() is False
    assert env.manager.status()[sid].next_sync == next_sync
    assert len(env.store.contacts(sid)) == 1


# -- adapter construction ----------------------------------------------------


def test_default_adapter_uses_the_shared_session(hass, monkeypatch):
    from custom_components.voip_stack.drivers.contacts.carddav import CardDavAdapter
    from custom_components.voip_stack.ha.contacts import sync

    calls = []
    session = object()

    def session_for(hass_arg, verify_ssl=True):
        calls.append(verify_ssl)
        return session

    monkeypatch.setattr(sync, "async_get_clientsession", session_for)
    row = ConfigSubentry(subentry_type="address_book", title="t", unique_id="u",
                         data=data(verify_tls=False, collections=["https://dav.example.org/dav/home/"]))
    adapter = sync.default_adapter_for(hass)(row)
    assert isinstance(adapter, CardDavAdapter) and calls == [False]
    assert adapter._session is session and adapter._verify_tls is False
    assert adapter._collections == ("https://dav.example.org/dav/home/",)


def test_default_adapter_refuses_http_without_opt_in(hass, monkeypatch):
    from custom_components.voip_stack.ha.contacts import sync

    monkeypatch.setattr(sync, "async_get_clientsession", lambda *_a, **_k: object())
    row = ConfigSubentry(subentry_type="address_book", title="t", unique_id="u",
                         data=data(url="http://dav.example.org/"))
    with pytest.raises(SourceError) as error:
        sync.default_adapter_for(hass)(row)
    assert error.value.kind == "protocol"
    allowed = ConfigSubentry(subentry_type="address_book", title="t", unique_id="v",
                             data=data(url="http://dav.example.org/", allow_http=True))
    assert sync.default_adapter_for(hass)(allowed) is not None


# -- diagnostics, entry updates and removal -----------------------------------


async def test_diagnostics_redact_credentials(hass, lab):
    from custom_components.voip_stack.diagnostics import async_get_config_entry_diagnostics

    entry = next(iter(hass.config_entries.async_entries("voip_stack")))
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="address_book", title="dav.example.org", unique_id=f"address_book:{URL}|{USER}",
        data=data(collections=[URL + "home/"])))
    text = json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
    assert SECRET not in text and USER not in text and "dav.example.org" not in text
    assert "address_book" in text


async def test_address_book_change_rebuilds_once_and_does_not_reload(hass, env, monkeypatch):
    from custom_components.voip_stack.ha.contacts import runtime as contacts_runtime
    from custom_components.voip_stack.ha.contacts.sync import async_apply_address_book_update

    runtime = SimpleNamespace(contact_sync=env.manager, entry_address_book_signature=(), contacts=env.store)
    rebuilt = []
    monkeypatch.setattr(contacts_runtime, "async_rebuild_contacts", lambda *a: rebuilt.append(a))
    env.hass.config_entries.async_reload = AsyncMock()
    sid = env.add("ab", full(card("u1")))
    await async_apply_address_book_update(hass, env.entry, runtime)
    assert len(rebuilt) == 1 and runtime.entry_address_book_signature
    # Unchanged signature: nothing happens.
    await async_apply_address_book_update(hass, env.entry, runtime)
    assert len(rebuilt) == 1
    await env.manager.async_sync_now(sid)
    hass.config_entries.async_remove_subentry(env.entry, sid)
    await async_apply_address_book_update(hass, env.entry, runtime)
    # The partition drop notifies the store subscriber, which rebuilds on its
    # own, so the explicit rebuild is skipped: one rebuild per change.
    assert len(rebuilt) == 1 and env.store.contacts(sid) == ()
    env.hass.config_entries.async_reload.assert_not_called()


async def test_address_book_subentry_change_does_not_restart_the_entry(hass, lab, monkeypatch):
    """The entry update path applies it in place; SIP transports are not reloaded."""
    from custom_components.voip_stack.ha.composition import config_entry_runtime as module

    entry = next(iter(hass.config_entries.async_entries("voip_stack")))
    runtime = lab.runtime
    manager = MagicMock()
    manager.async_reconcile_entry = AsyncMock(return_value=False)
    runtime.contact_sync = manager
    runtime.entry_address_book_signature = ()
    runtime.contacts = MagicMock()
    runtime.entry_runtime_signature = module.entry_runtime_signature(entry)
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    rebuild = MagicMock()
    from custom_components.voip_stack.ha.contacts import runtime as contacts_runtime

    monkeypatch.setattr(contacts_runtime, "async_rebuild_contacts", rebuild)
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="address_book", title="dav.example.org", unique_id="address_book:z|z", data=data()))
    await module._async_apply_full_config_update(hass, entry)
    manager.async_reconcile_entry.assert_awaited_once()
    rebuild.assert_called_once()
    reload.assert_not_called()


async def test_removing_the_entry_deletes_the_contact_store_file(hass, hass_storage):
    from custom_components.voip_stack import async_remove_entry
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    entry = MockConfigEntry(domain="voip_stack", entry_id="entry-id", data={})
    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    store.upsert_manual([Contact(id="m1", source_id=MANUAL_SOURCE, name="Manual",
                                 numbers=(ContactNumber(raw="+9613999999", preferred=True),))])
    await store.async_flush()
    assert "voip_stack.contacts.entry-id" in hass_storage
    await async_remove_entry(hass, entry)
    assert "voip_stack.contacts.entry-id" not in hass_storage


async def test_removing_the_entry_removes_a_live_stores_pending_write(hass, hass_storage):
    from custom_components.voip_stack import async_remove_entry
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config

    entry = MockConfigEntry(domain="voip_stack", entry_id="entry-id", data=initialize_duration_config({}))
    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    store.upsert_manual([Contact(id="m1", source_id=MANUAL_SOURCE, name="Manual",
                                 numbers=(ContactNumber(raw="+9613999999", preferred=True),))])
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry

    entry.runtime_data = VoipStackRuntime(entry_transport_config(entry), {}, {}, EndpointRegistry(), MagicMock(),
                                          contacts=store)
    await async_remove_entry(hass, entry)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()
    assert "voip_stack.contacts.entry-id" not in hass_storage
