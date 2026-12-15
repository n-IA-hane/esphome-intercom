"""Archive preparation cannot race a retired SIP leg or consume a new owner."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio
import signal
from types import SimpleNamespace
import wave

import numpy as np
import pytest
from homeassistant.components import tts
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core.media_archive import MediaArchive
from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_RECEIVED
from custom_components.voip_stack.ha.media.mailbox import get_archive
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import lab as lab, trunks as trunks


pytestmark = [
    pytest.mark.ha,
    pytest.mark.parametrize("trunks", [True], indirect=True),
    pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True),
]


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.fixture
async def mailbox_route(trunks, registered_phones, tmp_path, monkeypatch):
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {
        "enabled": True, "tts_entity_id": "tts.test", "language": "en",
    }})
    mailbox = next(row for row in entry.subentries.values()
                   if row.subentry_type == "phone" and row.data.get("username") == "transfer_b")
    runtime.hass.config_entries.async_update_subentry(entry, mailbox,
        data={**mailbox.data, "voicemail": {"enabled": True, "max_seconds": 2}})

    class Speech:
        def async_set_message(self, _text):
            pass

        async def async_stream_result(self):
            yield bytes(640)

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args: Speech())
    archive_entered, release_archive, recording = asyncio.Event(), asyncio.Event(), asyncio.Event()
    saved = asyncio.Queue()
    original_load = MediaArchive.load

    async def cold_load(archive):
        archive_entered.set()
        await release_archive.wait()
        return await original_load(archive)

    monkeypatch.setattr(MediaArchive, "load", cold_load)

    @callback
    def state(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    @callback
    def message(event):
        saved.put_nowait(event.data)

    remove_state = runtime.hass.bus.async_listen(CALL_EVENT, state)
    remove_saved = runtime.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, message)
    try:
        yield SimpleNamespace(runtime=runtime, phones=registered_phones, entry=entry,
            mailbox=mailbox, archive_entered=archive_entered, release_archive=release_archive,
            recording=recording, saved=saved)
    finally:
        release_archive.set()
        remove_state()
        remove_saved()


async def ringing_call(fixture):
    runtime = fixture.runtime
    await asyncio.to_thread(fixture.phones[0].command, "/dial transfer_b")
    await wait_until(lambda: any(session.state == "remote_ringing"
                                for session in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    await wait_until(lambda: any(leg.endpoint_id == "transfer_b" and leg.dialog is not None
        for leg in session.legs.values()))
    leg, = (leg for leg in session.legs.values()
        if leg.endpoint_id == "transfer_b" and leg.dialog is not None)
    return session, leg, leg.dialog


@pytest.mark.parametrize("boundary", ["attachment", "media"])
async def test_failed_mailbox_publication_restores_the_original_control_and_media(
    mailbox_route, monkeypatch, boundary,
):
    from custom_components.voip_stack.pbx.plan.plan import ApplicationRequest
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection

    fixture, runtime = mailbox_route, mailbox_route.runtime
    fixture.release_archive.set()
    await get_archive(runtime.hass)
    session, destination, client = await ringing_call(fixture)
    source = next(leg for leg in session.legs.values() if leg.endpoint_id == "transfer_a")
    supplied = await source.driver.acquire_source()
    control, owner, phase, callee, route_kind = (
        session.control, session.owner, session.phase, session.callee, session.route_kind)
    media, attachment = source.media, source.media.audio.attachment
    staged = []
    prepare_state = runtime.calls._prepare_state

    def fail_publication(candidate):
        application = candidate.control.application
        if (candidate is session and application is not None and application.owner == "voicemail"
                and not staged and (boundary == "attachment" or application.media is not None)):
            staged.append(application)
            raise RuntimeError("Injected mailbox publication failure")
        return prepare_state(candidate)

    monkeypatch.setattr(runtime.calls, "_prepare_state", fail_publication)
    plan = runtime.runtime.plan
    selected = DestinationSelection("voicemail.transfer_b")
    execution = plan.resolve(session.routing_origin, session.routing_permissions,
        selected, selected.destination)
    try:
        with pytest.raises(RuntimeError):
            await plan.execute(execution, ApplicationRequest(session, supplied.invite,
                execution.step.decision, source_driver=source.driver, selection=selected))
        assert staged
        if staged[0]._run_task is not None:
            await asyncio.gather(staged[0]._run_task, return_exceptions=True)
        assert session.live and session.control is control
        assert (session.owner, session.phase, session.callee, session.route_kind) == (
            owner, phase, callee, route_kind)
        assert session.legs[destination.leg_id] is destination and not client._cancel_sent
        assert source.media is media and media.audio.attachment is attachment
        assert runtime.calls.resource_for(session.call_id, "voicemail") is None
        assert not fixture.recording.is_set() and fixture.saved.empty()
        monkeypatch.setattr(runtime.calls, "_prepare_state", prepare_state)
        await asyncio.to_thread(fixture.phones[1].command, "/accept")
        await wait_until(lambda: session.state == "in_call")
        relay = runtime.calls.resource_for(session.call_id, "relay")
        await wait_until(lambda: relay.left_tx_packets >= 10 and relay.right_tx_packets >= 10)
    finally:
        monkeypatch.setattr(runtime.calls, "_prepare_state", prepare_state)
        await asyncio.to_thread(fixture.phones[0].hangup)
        await wait_until(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("cancel_pending", [False, True])
async def test_noanswer_prepares_cold_archive_before_retiring_destination(
    mailbox_route, cancel_pending,
):
    fixture = mailbox_route
    runtime = fixture.runtime
    runtime.runtime.endpoints.update("transfer_b", policy=PhonePolicy.from_data({
        "ringing_timeout": 1,
        "no_answer": {"kind": "voicemail", "target": "transfer_b"},
    }))
    original_phone = fixture.phones[1]
    stopped = False
    session, original_leg, client = await ringing_call(fixture)
    generation = session.generation
    try:
        await asyncio.wait_for(fixture.archive_entered.wait(), 3)
        # Keep archive loading blocked across the SIP leg's former second
        # ringing deadline. Only the fork may retire this offer after preflight.
        await asyncio.sleep(0.15)
        assert session.legs.get(original_leg.leg_id) is original_leg, (
            "Cold archive IO must finish before consuming the ringing destination"
        )
        assert session.control.application is None and not client._cancel_sent
        assert runtime.calls.resource_for(session.call_id, "voicemail") is None
        if cancel_pending:
            # The actual peer cannot answer CANCEL until recording has started.
            # This exercises the independent old SIP transaction, not a sleep
            # or a fake successful closer in the PBX.
            original_phone.proc.send_signal(signal.SIGSTOP)
            stopped = True
        fixture.release_archive.set()
        await asyncio.wait_for(fixture.recording.wait(), 3)
        assert runtime.calls.get_session(session.call_id) is session
        assert session.generation == generation and session.owner == "voicemail"
        assert client._cancel_sent
        if cancel_pending:
            assert client._invite_transaction_active and not original_leg.closed
            assert not runtime.runtime.endpoints.get("transfer_b").active_call_id
            assert "transfer_b" not in session.endpoint_claims
            original_phone.proc.send_signal(signal.SIGCONT)
            stopped = False
        await wait_until(lambda: original_leg.closed and not
                         runtime.runtime.endpoints.get("transfer_b").active_call_id)
        assert not runtime.runtime.endpoints.get("transfer_b").active_call_id
        message = await asyncio.wait_for(fixture.saved.get(), 4)
        assert message["mailbox_id"] == "transfer_b"
        archive = await get_archive(runtime.hass)
        messages = archive.list("transfer_b")
        assert len(messages) == 1 and messages[0]["caller"] == "transfer_a"
        with wave.open(str(archive.segment_path(message["message_id"], "transfer_b")), "rb") as wav:
            rate = wav.getframerate()
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(float)
        spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
        peak = float(np.argmax(spectrum[1:]) + 1) * rate / len(samples)
        assert abs(peak - 450) < 5
        await wait_until(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        assert not archive._active and archive._reserved == 0
    finally:
        fixture.release_archive.set()
        if stopped:
            original_phone.proc.send_signal(signal.SIGCONT)


@pytest.mark.parametrize("change", ["takeover", "forward_task", "caller_cancel", "mailbox_disabled"])
async def test_archive_preflight_cannot_take_over_changed_call_or_disabled_mailbox(
    mailbox_route, change,
):
    fixture = mailbox_route
    runtime = fixture.runtime
    session, original_leg, client = await ringing_call(fixture)
    endpoint = runtime.runtime.endpoints.require("transfer_b")
    runtime.runtime.endpoints.update(endpoint.endpoint_id, device_id="mailbox-test-phone")
    pending = asyncio.create_task(runtime.hass.services.async_call(
        "voip_stack", "forward",
        {"device_id": "mailbox-test-phone", "call_id": session.call_id,
         "destination": "voicemail.transfer_b", "on_failure": "resume"},
        blocking=True,
    ))
    successor = None
    try:
        await asyncio.wait_for(fixture.archive_entered.wait(), 3)
        assert session.legs.get(original_leg.leg_id) is original_leg and not client._cancel_sent
        if change == "takeover":
            session.install_conversation_control("automation")
        elif change == "forward_task":
            successor = asyncio.create_task(asyncio.Event().wait())
            assert runtime.calls.own_task(session.call_id, successor, name="forward")
        elif change == "caller_cancel":
            await asyncio.to_thread(fixture.phones[0].hangup)
            await wait_until(lambda: not session.live)
        else:
            runtime.hass.config_entries.async_update_subentry(fixture.entry, fixture.mailbox,
                data={**fixture.mailbox.data, "voicemail": {"enabled": False}})
        winner = session.owner, session.revision, session.generation, session.state, session.route_kind
        fixture.release_archive.set()
        with pytest.raises(ServiceValidationError):
            await pending
        assert not fixture.recording.is_set() and fixture.saved.empty()
        assert runtime.calls.resource_for(session.call_id, "voicemail") is None
        if change != "caller_cancel":
            assert (session.owner, session.revision, session.generation, session.state, session.route_kind) == winner
            assert session.legs.get(original_leg.leg_id) is original_leg
            assert not client._cancel_sent
            if successor is not None:
                assert runtime.calls.task_for(session.call_id, "forward") is successor
                assert not successor.done()
            if change == "mailbox_disabled":
                # The refused preparation leaves the original phone usable.
                await asyncio.to_thread(fixture.phones[1].command, "/accept")
                await wait_until(lambda: session.state == "in_call")
                relay = runtime.calls.resource_for(session.call_id, "relay")
                await wait_until(lambda: relay.left_tx_packets >= 10 and relay.right_tx_packets >= 10)
            await asyncio.to_thread(fixture.phones[0].hangup)
        await wait_until(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        fixture.release_archive.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        if successor is not None and not successor.done():
            successor.cancel()
            await asyncio.gather(successor, return_exceptions=True)


async def test_remote_bye_during_established_transfer_archive_preflight_wins(mailbox_route):
    fixture = mailbox_route
    runtime = fixture.runtime
    session, _original_leg, _client = await ringing_call(fixture)
    await asyncio.to_thread(fixture.phones[1].command, "/accept")
    await wait_until(lambda: session.state == "in_call")
    transfer = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "transfer", {
        "device_id": "transfer_b", "call_id": session.call_id,
        "destination": "voicemail.transfer_b",
    }, blocking=True, return_response=True))
    try:
        await asyncio.wait_for(fixture.archive_entered.wait(), 3)
        await asyncio.to_thread(fixture.phones[0].hangup)
        await wait_until(lambda: not session.live)
        fixture.release_archive.set()
        result = (await asyncio.gather(transfer, return_exceptions=True))[0]
        assert isinstance(result, BaseException) or not result.get("success", False), result
        assert not fixture.recording.is_set() and fixture.saved.empty()
        await wait_until(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        fixture.release_archive.set()
        if not transfer.done():
            transfer.cancel()
        await asyncio.gather(transfer, return_exceptions=True)


@pytest.mark.parametrize("repair_pending", [False, True])
async def test_cached_archive_does_not_yield_to_initialization_waiters(
    mailbox_route, monkeypatch, repair_pending,
):
    fixture = mailbox_route
    hass = fixture.runtime.hass
    order, archives = [], []
    repair_entered, release_repair = asyncio.Event(), asyncio.Event()
    if repair_pending:
        from custom_components.voip_stack.ha.runtime import archive_quarantine as repairs

        original_sync = repairs.async_sync_archive_record_issues

        async def pending_repair(*args):
            repair_entered.set()
            await release_repair.wait()
            return await original_sync(*args)

        monkeypatch.setattr(repairs, "async_sync_archive_record_issues", pending_repair)

    async def initialize_then_reuse():
        archive = await get_archive(hass)
        order.append("initialized")
        # A mailbox takeover uses the warmed archive after retiring its old
        # destination. This lookup must not yield to that destination's drain,
        # even while other first-open callers are queued on archive_lock.
        reused = await get_archive(hass)
        order.append("reused")
        assert reused is archive
        archives.append(archive)

    async def queued_lookup(entered):
        entered.set()
        archives.append(await get_archive(hass))
        order.append("waiter")

    first = asyncio.create_task(initialize_then_reuse())
    waiters = []
    try:
        await asyncio.wait_for(fixture.archive_entered.wait(), 3)
        entered = [asyncio.Event() for _ in range(3)]
        waiters = [asyncio.create_task(queued_lookup(event)) for event in entered]
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), 3)
        fixture.release_archive.set()
        if repair_pending:
            await asyncio.wait_for(repair_entered.wait(), 3)
            assert _integration_services(fixture.runtime.hass).get("media_archive") is not None
            entered_during_repair = asyncio.Event()
            reader = asyncio.create_task(queued_lookup(entered_during_repair))
            waiters.append(reader)
            await asyncio.wait_for(entered_during_repair.wait(), 3)
            assert not reader.done(), "A published archive still needs its initial repair quarantine"
            release_repair.set()
        await asyncio.wait_for(asyncio.gather(first, *waiters), 3)
        assert order[:2] == ["initialized", "reused"], order
        assert len(archives) == 4 + repair_pending
        assert all(archive is archives[0] for archive in archives)
        assert not archives[0]._active and archives[0]._reserved == 0
        assert not fixture.runtime.calls.sessions
    finally:
        fixture.release_archive.set()
        release_repair.set()
        await asyncio.gather(first, *waiters, return_exceptions=True)
