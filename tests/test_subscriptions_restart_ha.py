"""One powered desk keeps its own DND and mailbox dialogs across an orderly restart."""

import asyncio
from contextlib import AsyncExitStack
import json
from xml.etree import ElementTree

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_feature_sync import CONTENT_TYPE, NAMESPACE
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_CHANGED
from custom_components.voip_stack.ha.media.mailbox import get_archive
from custom_components.voip_stack.ha.services.account_policy import async_set_endpoint_dnd

from .test_blf_restart_ha import (
    _EXTENSIONS, _USER, _phone, _running, hass_config_dir as hass_config_dir,
    hass_storage as hass_storage, pbx as pbx,
)

pytestmark = pytest.mark.ha
DND = "as-feature-event"
MWI = "message-summary"
DEVICE = "synthetic-telephone-device"


@pytest.fixture
def line(hass, pbx, tmp_path):
    hass.config.config_dir = str(tmp_path)
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    row = phone_subentry_by_endpoint_id(pbx, _USER)
    hass.config_entries.async_update_subentry(pbx, row, data={
        **row.data, "voicemail": {"enabled": True, "max_seconds": 10}})
    return pbx


async def subscribe(desk, event, *, seq=1, tag="", uri="", enabled=None, target=_USER, expires=60, extra=()):
    body = b""
    if enabled is not None:
        body = (f'<SetDoNotDisturb xmlns="{NAMESPACE}"><device>{DEVICE}</device>'
                f'<doNotDisturbOn>{str(enabled).lower()}</doNotDisturbOn></SetDoNotDisturb>').encode()
        assert len(body) == (185 if enabled else 186)
        extra = (*extra, ("Content-Type", CONTENT_TYPE))
    return await desk.request("SUBSCRIBE", uri or f"sip:{target}@127.0.0.1", "watch-" + event.partition(";")[0], seq,
        target=target, tag=tag, extra=(("Event", event), ("Expires", str(expires)), *extra), body=body)


def continued(previous, current):
    assert current.header("Call-ID") == previous.header("Call-ID")
    assert current.header("Event") == previous.header("Event")
    for field in ("From", "To"):
        tag = sip.extract_tag(previous.header(field))
        assert tag and sip.extract_tag(current.header(field)) == tag
    assert sip.parse_cseq(current.header("CSeq")).number > sip.parse_cseq(previous.header("CSeq")).number


def dnd(notice):
    return ElementTree.fromstring(notice.body).findtext(f"{{{NAMESPACE}}}doNotDisturbOn")


async def test_first_dnd_write_after_restart_keeps_the_original_dialog(hass, line):
    async with _phone(hass, line) as desk:
        async with _running(hass, line):
            await desk.register()
            first = await subscribe(desk, DND)
            assert first.status_code == 200
            tag = sip.extract_tag(first.header("To"))
            before = (await desk.notifications(1))["watch-" + DND]
            assert dnd(before) == "false"
            contact = sip.contact_target_uri(before)
        async with _running(hass, line) as runtime:
            # No REGISTER and no bodyless retry. The first request is the button press.
            result = await subscribe(desk, DND, seq=2, tag=tag, uri=contact, enabled=True)
            assert result.status_code == 200 and sip.extract_tag(result.header("To")) == tag
            assert runtime.endpoints.require(_USER).dnd is True
            assert phone_subentry_by_endpoint_id(line, _USER).data["dnd"] is True
            async with asyncio.timeout(2):
                while not desk.received or dnd(desk.received[-1]) != "true":
                    await asyncio.sleep(.005)
            previous = before
            for notice in desk.received:
                continued(previous, notice)
                previous = notice
            desk.received.clear()
            await async_set_endpoint_dnd(hass, _USER, False)
            changed = (await desk.notifications(1))["watch-" + DND]
            continued(previous, changed)
            assert dnd(changed) == "false"


@pytest.mark.parametrize("target", [_USER, "*97"])
async def test_restart_rebuilds_mailbox_counts_and_observes_new_changes(hass, line, target):
    async with _phone(hass, line) as desk:
        async with _running(hass, line):
            await desk.register()
            first = await subscribe(desk, MWI, target=target)
            assert first.status_code == 200
            tag = sip.extract_tag(first.header("To"))
            before = (await desk.notifications(1))["watch-" + MWI]
            assert b"Voice-Message: 0/0" in before.body
            archive = await get_archive(hass)
            writer = await archive.begin(_USER, caller="Demo")
            assert writer.offer(b"\x01\x00" * 320, AudioFormat(16000, frame_ms=20))
            message = await writer.finish()
        async with _running(hass, line):
            current = (await desk.notifications(1))["watch-" + MWI]
            continued(before, current)
            assert b"Voice-Message: 1/0" in current.body
            archive = await get_archive(hass)
            await archive.mark_read(message["id"], _USER)
            hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": _USER})
            changed = (await desk.notifications(1))["watch-" + MWI]
            continued(current, changed)
            assert b"Voice-Message: 0/1" in changed.body
            renewal = await subscribe(desk, MWI, seq=2, tag=tag, uri=sip.contact_target_uri(changed), target=target)
            assert renewal.status_code == 200 and sip.extract_tag(renewal.header("To")) == tag
            continued(changed, (await desk.notifications(1))["watch-" + MWI])


async def test_restored_feature_watch_never_replays_the_old_write_or_private_headers(hass, line):
    event = DND + ";id=desk"
    async with _phone(hass, line) as desk:
        async with _running(hass, line) as original:
            await desk.register()
            first = await subscribe(desk, event, seq=7, enabled=True,
                extra=(("Authorization", "Digest discard-auth"), ("X-Private", "discard-private")))
            assert first.status_code == 200
            before = (await desk.notifications(1))["watch-" + DND]
            assert dnd(before) == "true"
            store = original.services.get("registrar_leases").store
        saved = json.dumps(await store.async_load())
        assert event in saved
        assert all(item not in saved for item in (DEVICE, "SetDoNotDisturb", "Authorization", "discard-", CONTENT_TYPE))
        # HA changed the authoritative state while the listener was stopped.
        row = phone_subentry_by_endpoint_id(line, _USER)
        hass.config_entries.async_update_subentry(line, row, data={**row.data, "dnd": False})
        async with _running(hass, line) as current:
            after = (await desk.notifications(1))["watch-" + DND]
            continued(before, after)
            assert dnd(after) == "false" and not current.endpoints.require(_USER).dnd
            watch, = current.services.get("sip_application").subscriptions.values()
            assert not watch.request.body
            assert "dialog_restart" not in await store.async_load()
            tag, uri = sip.extract_tag(first.header("To")), sip.contact_target_uri(after)
            assert (await subscribe(desk, event, seq=8, tag="unknown", uri=uri, enabled=True)).status_code == 481
            assert (await subscribe(desk, event, seq=7, tag=tag, uri=uri, enabled=True)).status_code == 500
            assert not current.endpoints.require(_USER).dnd and not desk.received
            assert (await subscribe(desk, event, seq=9, tag=tag, uri=uri, enabled=True)).status_code == 200
            assert dnd((await desk.notifications(1))["watch-" + DND]) == "true"


@pytest.mark.parametrize("reason", [
    "credentials", "removed", "rebound", "expired", "foreign", "address", "resource", "other-package",
])
async def test_restart_rejects_revoked_or_misdirected_personal_watches(hass, line, reason):
    async with _phone(hass, line) as desk:
        async with _running(hass, line) as original:
            await desk.register()
            tags = {}
            for event in (DND, MWI):
                first = await subscribe(desk, event)
                assert first.status_code == 200
                tags[event] = sip.extract_tag(first.header("To"))
            await desk.notifications(2)
            store = original.services.get("registrar_leases").store
            if reason in {"removed", "rebound"}:
                await desk.register(expires=0)
                if reason == "rebound":
                    await desk.register()
        if reason == "credentials":
            row = phone_subentry_by_endpoint_id(line, _USER)
            hass.config_entries.async_update_subentry(line, row, data={**row.data, "password": "new-fixture"})
        elif reason not in {"removed", "rebound"}:
            data = await store.async_load()
            watches = data["bindings"][0]["dialogs"]
            assert len(watches) == 2
            for record in watches:
                if reason == "expired":
                    record["expires_at"] = 0
                elif reason == "foreign":
                    record["local_uri"] = record["uri"] = f"sip:{_EXTENSIONS[0]}@127.0.0.1"
                elif reason == "address":
                    record["contact"] = f"sip:{_USER}@127.0.0.2:{desk.peer.port}"
                elif reason == "resource":
                    record["resource"] = _EXTENSIONS[0]
                else:
                    record["event"] = "refer" if record["event"] == DND else "presence"
            await store.async_save(data)
        async with _running(hass, line) as current:
            methods = current.services.get("sip_application")
            assert not methods.subscriptions and not methods.subscription_timers
            assert methods.mailbox_unsubscribe is methods.feature_unsubscribe is None
            expected = 403 if reason in {"credentials", "removed"} else 481
            for event, tag in tags.items():
                request = await subscribe(desk, event, seq=2, tag=tag, enabled=True if event == DND else None)
                assert request.status_code == expected
            assert not current.endpoints.require(_USER).dnd and not desk.received


@pytest.mark.parametrize("change", ["disabled", "alias", "archive"])
async def test_mailbox_revalidated_independently_of_the_feature_and_blf_watches(hass, line, change):
    async with _phone(hass, line) as desk:
        async with _running(hass, line):
            await desk.register()
            assert (await subscribe(desk, MWI, target="*97")).status_code == 200
            assert (await subscribe(desk, DND)).status_code == 200
            assert (await desk.subscribe(_EXTENSIONS[0])).status_code == 200
            await desk.notifications(3)
        if change == "disabled":
            row = phone_subentry_by_endpoint_id(line, _USER)
            hass.config_entries.async_update_subentry(line, row, data={**row.data, "voicemail": {"enabled": False}})
        elif change == "alias":
            hass.config_entries.async_update_entry(line, data={**line.data, "voicemail_own_code": "*71"})
        else:
            hass.config.media_dirs = {}
        async with _running(hass, line) as current:
            observed = await desk.notifications(2)
            assert set(observed) == {"watch-" + DND, "watch-" + _EXTENSIONS[0]}
            assert current.services.get("sip_application").mailbox_unsubscribe is None
            assert (await subscribe(desk, MWI, target=_EXTENSIONS[0])).status_code == 403
            assert (await subscribe(desk, DND, target=_EXTENSIONS[0], enabled=True)).status_code == 403
            assert not current.endpoints.require(_EXTENSIONS[0]).dnd


async def test_dnd_works_while_mailbox_opens_and_a_new_binding_cannot_inherit_pending_mwi(
    hass, line, monkeypatch,
):
    from custom_components.voip_stack.ha.media import mailbox

    async with _phone(hass, line) as desk:
        async with _running(hass, line):
            await desk.register()
            # MWI was saved first. Its archive must not block restoring the DND button.
            mwi = await subscribe(desk, MWI)
            feature = await subscribe(desk, DND)
            before = await desk.notifications(2)
        started, release = asyncio.Event(), asyncio.Event()
        open_archive = mailbox.get_archive

        async def delayed_archive(hass):
            started.set()
            await release.wait()
            return await open_archive(hass)

        monkeypatch.setattr(mailbox, "get_archive", delayed_archive)
        async with AsyncExitStack() as stack:
            boot = asyncio.create_task(stack.enter_async_context(_running(hass, line)))
            try:
                await asyncio.wait_for(started.wait(), 2)
                result = await subscribe(desk, DND, seq=2, tag=sip.extract_tag(feature.header("To")),
                    uri=sip.contact_target_uri(before["watch-" + DND]), enabled=True)
                assert result.status_code == 200
                await desk.register(expires=0)
                await desk.register()
            finally:
                release.set()
                current = await asyncio.wait_for(boot, 3)
            assert current.endpoints.require(_USER).dnd is True
            assert current.services.get("sip_application").mailbox_unsubscribe is None
            assert not any(msg.header("Event") == MWI for msg in desk.received)
            retry = await subscribe(desk, MWI, seq=2, tag=sip.extract_tag(mwi.header("To")))
            assert retry.status_code == 481
            stale = await subscribe(desk, DND, seq=3, tag=sip.extract_tag(feature.header("To")), enabled=False)
            assert stale.status_code == 481
            assert current.endpoints.require(_USER).dnd is True


async def test_personal_notifications_follow_a_renewal_but_never_a_reused_socket(hass, line):
    async with _phone(hass, line) as desk:
        async with _running(hass, line):
            await desk.register()
            first = await subscribe(desk, DND)
            mailbox = await subscribe(desk, MWI)
            await desk.notifications(2)
        async with _running(hass, line) as current:
            await desk.notifications(2)
            await desk.register()
            for event, previous in ((DND, first), (MWI, mailbox)):
                renewal = await subscribe(desk, event, seq=2, tag=sip.extract_tag(previous.header("To")))
                assert renewal.status_code == 200
            await desk.notifications(2)
            await desk.register(expires=0)
            await desk.register()
            await async_set_endpoint_dnd(hass, _USER, True)
            hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": _USER})
            await hass.async_block_till_done()
            methods = current.services.get("sip_application")
            assert not methods.subscriptions and not methods.subscription_timers
            assert not desk.received
