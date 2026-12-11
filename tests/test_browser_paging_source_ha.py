"""One isolated HA service witness for a caller included in local paging."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from
from .browser_document_test_inputs import connect_browser
import asyncio
import struct
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context, callback
from homeassistant.auth.const import GROUP_ID_ADMIN
from aiohttp import WSMsgType, WSMessage

from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.ha.sip import invite_router
from custom_components.voip_stack.ha.directory import peer_snapshot
from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame
from custom_components.voip_stack.ha.web.websocket_owner import (
    MediaWebSocketOwner, async_claim_call_media_owner, async_release_media_owner,
)
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
from custom_components.voip_stack.ha.composition.paging_runtime import async_setup_paging
from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group, paging_group_entries
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json
from custom_components.voip_stack.ha.web.websocket_api import ACCOUNT_STATE_EVENT
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
from tests.test_automation_originate_ha import lab as lab, assert_call_resources_released
from tests.test_browser_paging_ha import Browser, _answer, _ringing, browser_lab as browser_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("two_way", [False, True])
async def test_local_paging_group_does_not_offer_the_call_back_to_its_browser_caller(lab, monkeypatch, two_way):
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    accounts = []
    user = await lab.hass.auth.async_create_user("Paging document", group_ids=[GROUP_ID_ADMIN])
    for role in ("caller", "receiver"):
        endpoint = PhoneEndpoint(endpoint_id="sip:paging-"+role, name="Paging "+role,
            username="paging-"+role, device_id="paging-"+role+"-device", kind=EndpointKind.SIP_ACCOUNT,
            entity_ids=frozenset({"event.voip_paging_"+role}),
            availability="available", capabilities=frozenset({"audio", "dtmf"}))
        accounts.append(endpoint)
        lab.runtime.endpoints.register(endpoint)
        connect_browser(lab.runtime, endpoint.endpoint_id, document_id="paging-"+role+"-browser", user_id=user.id)
        lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="phone",
            title=endpoint.name, unique_id="phone:"+endpoint.endpoint_id, data={
                "name": endpoint.name, "kind": endpoint.kind.value, "username": endpoint.username,
                "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:"+role}]}))
        lab.roster.append(RosterEntry(endpoint.username, name=endpoint.name,
            metadata={"endpoint_id": endpoint.endpoint_id, "endpoint_kind": endpoint.kind.value, "local_ha": True}))
    bindings = lab.runtime.ha_bindings = HaCardBindings(lab.hass, entry, lab.runtime, lambda _changed: None)
    await bindings.async_start()
    group = normalize_paging_group({"name": "Local paging", "extension": "402", "two_way": two_way,
        "members": [endpoint.endpoint_id for endpoint in accounts], "answer_timeout": 2, "timeout": 5}, identity="local-paging")
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="paging", title=group["name"],
        unique_id="paging:local-paging", data=group))
    lab.roster.extend(paging_group_entries(entry))
    lab.runtime.directory.replace(lab.roster)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
    manager = await async_setup_paging(lab.hass, entry)
    events = []
    receiver_offered = asyncio.Event()
    caller_connected = asyncio.Event()

    @callback
    def observe(event):
        data = dict(event.data)
        events.append(data)
        if data.get("endpoint_id") == accounts[1].endpoint_id and data.get("state") == "ringing":
            receiver_offered.set()
        if data.get("endpoint_id") == accounts[0].endpoint_id and data.get("state") == "in_call":
            caller_connected.set()

    remove = lab.hass.bus.async_listen(ACCOUNT_STATE_EVENT, observe)
    workers, browsers = [], []
    seen_ids = set()
    try:
        for cycle in range(2):
            receiver_offered.clear()
            caller_connected.clear()
            events.clear()
            start = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
                "device_id": accounts[0].device_id, "destination": group["name"],
                "media_client_id": "paging-caller-browser",
            }, blocking=True, context=Context(user_id=user.id)))
            workers.append(start)
            # The native source descriptor precedes application answer and its
            # command result. No SIP client, REGISTER or RTP port is synthesized.
            async with asyncio.timeout(2):
                while True:
                    state = _account_state(lab.hass, accounts[0].endpoint_id)
                    source_view = audio_ws_view._active_softphone_media_session(lab.hass,
                        accounts[0].endpoint_id, document_id="paging-caller-browser")
                    if source_view is not None:
                        break
                    if start.done():
                        await start
                    await asyncio.sleep(0)
            caller_session = lab.calls.get_session(state["call_id"])
            source = find_document_participant(caller_session, accounts[0].endpoint_id,
                media_client_id="paging-caller-browser").driver.media_source()
            assert source_view.frame_audio is source.audio_leg
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            assert sip_calls.sip_client_for(lab.calls, state["call_id"]) is None
            microphone = Browser()
            browsers.append(microphone)
            source.playback.attach(microphone)
            document_owner = MediaWebSocketOwner(websocket=microphone,
                user_id=user.id, client_id="paging-caller-browser")
            owner_map, owner_lock, owner_key = await async_claim_call_media_owner(
                lab.runtime.media, lab.calls, caller_session.call_id, accounts[0].endpoint_id,
                document_owner, channel="audio", timeout=1)

            async def source_audio():
                try:
                    await audio_ws_view._run_audio_session(lab.hass, microphone, source_view,
                        endpoint_id=accounts[0].endpoint_id, playback=source.playback,
                        document_owner=document_owner)
                finally:
                    source.playback.detach(microphone)
                    await async_release_media_owner(owner_map, owner_lock, owner_key, document_owner)

            source_worker = asyncio.create_task(source_audio())
            workers.append(source_worker)
            microphone.ready()
            await asyncio.wait_for(receiver_offered.wait(), 2)
            offered = _account_state(lab.hass, accounts[1].endpoint_id)
            assert state["call_id"] not in seen_ids and offered["call_id"] not in seen_ids
            seen_ids.update((state["call_id"], offered["call_id"]))
            assert state["direction"] == "outgoing" and not state["can_answer"]
            assert offered["direction"] == "incoming" and offered["can_answer"]
            assert offered["audio_direction"] == ("sendrecv" if two_way else "recvonly")
            assert offered["answer_mode"] == ("manual" if two_way else "auto")
            receiver_session = lab.calls.get_session(offered["call_id"])
            assert caller_session.participants.source_endpoint_id == accounts[0].endpoint_id
            application = await _answer(lab, accounts[1], receiver_session,
                document_id="paging-receiver-browser")
            browser = Browser()
            browsers.append(browser)
            media = audio_ws_view._active_softphone_media_session(lab.hass, accounts[1].endpoint_id,
                document_id="paging-receiver-browser")
            application.playback.attach(browser)
            worker = asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, browser, media,
                endpoint_id=accounts[1].endpoint_id, playback=application.playback))
            workers.append(worker)
            assert not application.answer_task.done()
            browser.ready()
            await asyncio.wait_for(application.answer_task, 2)
            await asyncio.wait_for(caller_connected.wait(), 2)
            await asyncio.wait_for(start, 2)
            assert source.leg.phase.value == "answered"
            fmt = source.audio_leg.input_format
            count = fmt.nominal_frame_samples * fmt.channels
            sample = 6000 + cycle * 1000
            # Actual browser PCM traverses its permanent frame port, the
            # application input and the recipient's exact WebSocket.
            assert browser.contracts[0]["audio_direction"] == offered["audio_direction"]
            reply = struct.pack("<h", -2500) * 320
            for _index in range(12):
                browser.incoming.put_nowait(WSMessage(WSMsgType.BINARY, encode_audio_frame(reply), ""))
                microphone.incoming.put_nowait(WSMessage(WSMsgType.BINARY,
                    encode_audio_frame(struct.pack(f"<{count}h", *([sample] * count))), ""))
                await asyncio.sleep(fmt.frame_ms / 1000)
            if source_worker.done():
                await source_worker
            if worker.done():
                await worker
            job = next(iter(manager.jobs.values()))
            assert not job.source_error
            assert source.audio_leg.rx_packets > 0
            assert job.live_application.media._accepting_input
            async with asyncio.timeout(2):
                while not any(any(frame) for frame in browser.frames):
                    await asyncio.sleep(0)
            levels = [struct.unpack(f"<{len(frame)//2}h", frame) for frame in browser.frames if any(frame)]
            # The actual48k->16k resampler has an initial filter transient
            # and quantizes this constant signal by one signed16bit unit.
            stable = [values for values in levels if all(abs(value - sample) <= 2 for value in values)]
            assert len(stable) >= 2, (sample, [(min(v), max(v)) for v in levels])
            if two_way:
                assert any(all(abs(value + 2500) <= 2 for value, in struct.iter_unpack("<h", frame))
                           for frame in microphone.frames)
            else:
                assert not any(any(frame) for frame in microphone.frames)
                assert application.media.counters["drop_direction"] == 12
            assert not any(event.get("endpoint_id") == accounts[0].endpoint_id
                and event.get("direction") == "incoming" and event.get("state") == "ringing" for event in events)
            job = caller_session and next(iter(manager.jobs.values()))
            assert accounts[0].endpoint_id not in job.results
            assert accounts[0].endpoint_id not in job.clients
            assert accounts[0].endpoint_id not in job.calls
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": accounts[0].device_id, "call_id": state["call_id"],
            }, blocking=True)
            await asyncio.wait_for(caller_session.terminated.wait(), 2)
            await asyncio.wait_for(receiver_session.terminated.wait(), 2)
            await asyncio.wait_for(worker, 2)
            await asyncio.wait_for(source_worker, 2)
            assert not manager.jobs
            assert_call_resources_released(lab)
        assert len(seen_ids) == 4
    finally:
        remove()
        for session in tuple(lab.calls.sessions.values()):
            barrier = lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if barrier is not None:
                await barrier
        await manager.close()
        for browser in browsers:
            browser.force_close()
        await asyncio.gather(*workers, return_exceptions=True)
        await bindings.async_close()
        assert_call_resources_released(lab)
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)


@pytest.mark.parametrize("during_termination", [False, True], ids=["live-error", "terminal-close"])
async def test_paging_audio_readiness_close_uses_its_call_owner(browser_lab, monkeypatch, during_termination):
    """A terminal playback close is normal, but a live output error still fails."""
    lab, phone, job = browser_lab
    originate, owner = await _ringing(lab, phone, job)
    application = await _answer(lab, phone, owner)
    browser = Browser()
    application.playback.attach(browser)
    media_session = audio_ws_view._active_softphone_media_session(lab.hass, phone.endpoint_id, document_id="browser-client-identity")
    token = owner.token
    worker = asyncio.create_task(audio_ws_view._run_audio_session(
        lab.hass, browser, media_session, endpoint_id=phone.endpoint_id, playback=application.playback))
    barrier = None
    release_stop = asyncio.Event()
    try:
        browser.ready()
        assert await asyncio.wait_for(originate, 2) == {"call_id": owner.call_id, "generation": token.generation}
        await asyncio.wait_for(application.answer_task, 2)

        async def frame():
            yield b"\x12\x34" * 320

        await application.media.play_pcm_stream(frame())
        async with asyncio.timeout(2):
            while not browser.frames:
                await asyncio.sleep(0)
        assert browser.frames[0] == b"\x12\x34" * 320
        # Reset readiness through the real connection lifecycle and let the
        # output reach its next real readiness wait, without replacing results.
        application.playback.detach(browser)
        waiting = asyncio.Event()
        real_wait = application.playback.wait_ready

        async def observed_wait(*args, **kwargs):
            waiting.set()
            return await real_wait(*args, **kwargs)

        monkeypatch.setattr(application.playback, "wait_ready", observed_wait)
        await application.media.play_pcm_stream(frame())
        await asyncio.wait_for(waiting.wait(), 2)
        assert owner.live and owner.token == token

        if during_termination:
            stopping = asyncio.Event()
            worker_finalizing = asyncio.Event()
            real_stop = application.media.stop
            stop_count = 0

            async def paused_stop(reason="ended"):
                nonlocal stop_count
                stop_count += 1
                (stopping if stop_count == 1 else worker_finalizing).set()
                await release_stop.wait()
                await real_stop(reason)

            monkeypatch.setattr(application.media, "stop", paused_stop)
            barrier = lab.calls.request_termination(owner.call_id, legacy_intent_from(TerminationIntent, "test_hangup"))
            await asyncio.wait_for(stopping.wait(), 2)
            await asyncio.wait_for(worker_finalizing.wait(), 2)
            assert owner.termination_started.is_set() and not owner.live
            assert owner.token == token and not application.media.closed.is_set()
            release_stop.set()
            await asyncio.wait_for(worker, 2)
            await asyncio.wait_for(barrier, 2)
        else:
            await application.playback.close("live_output_failure")
            with pytest.raises(ConnectionError, match="The announcement call has ended"):
                await asyncio.wait_for(worker, 2)
            assert owner.live and not owner.termination_started.is_set()
        assert browser.closed
    finally:
        release_stop.set()
        if owner.live:
            barrier = lab.calls.request_termination(owner.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        if barrier is not None:
            await barrier
        browser.force_close()
        await asyncio.gather(originate, worker, return_exceptions=True)
        assert_call_resources_released(lab)


async def test_paging_audio_unexpected_write_error_survives_terminal_decision(browser_lab):
    """A call's terminal flag cannot hide an unrelated WebSocket write error."""
    lab, phone, job = browser_lab
    originate, owner = await _ringing(lab, phone, job)
    application = await _answer(lab, phone, owner)

    class BrokenBrowser(Browser):
        async def send_bytes(self, _value):
            raise RuntimeError("WebSocket write failed")

    browser = BrokenBrowser()
    application.playback.attach(browser)
    media_session = audio_ws_view._active_softphone_media_session(lab.hass, phone.endpoint_id, document_id="browser-client-identity")
    worker = asyncio.create_task(audio_ws_view._run_audio_session(
        lab.hass, browser, media_session, endpoint_id=phone.endpoint_id, playback=application.playback))
    try:
        browser.ready()
        await asyncio.wait_for(originate, 2)
        await asyncio.wait_for(application.answer_task, 2)
        # This is the real synchronous terminal decision; resource cleanup has
        # not started yet, so the actual output task still observes the write.
        assert owner.claim_termination(legacy_intent_from(TerminationIntent, "test_hangup"))
        assert owner.termination_started.is_set() and not application.media.closed.is_set()

        async def frame():
            yield b"\x12\x34" * 320

        await application.media.play_pcm_stream(frame())
        with pytest.raises(RuntimeError, match="WebSocket write failed"):
            await asyncio.wait_for(worker, 2)
        assert application.media.counters["tx_error"] == 1
        assert browser.closed
    finally:
        await lab.calls.request_termination(owner.call_id, legacy_intent_from(TerminationIntent, "test_hangup"))
        browser.force_close()
        await asyncio.gather(originate, worker, return_exceptions=True)
        assert_call_resources_released(lab)
