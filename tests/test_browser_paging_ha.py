"""Browser paging shares call ownership and waits for receive-only playback."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from .browser_document_test_inputs import connect_browser
from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
from .browser_paging_inputs import PagingOutputHandle, offer_browser_outputs
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.services.browser_answer import async_answer_browser_call
from custom_components.voip_stack.ha.services.browser_commands import BrowserCallCommand

from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


class Browser:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.frames = []
        self.contracts = []
        self.closed = False

    async def send_json(self, value):
        self.contracts.append(value)

    async def send_bytes(self, value):
        self.frames.append(decode_audio_frame(value))

    def force_close(self):
        if not self.closed:
            self.closed = True
            self.incoming.put_nowait(SimpleNamespace(type=WSMsgType.CLOSED, data=""))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.closed:
            raise StopAsyncIteration
        return await self.incoming.get()

    def ready(self):
        self.incoming.put_nowait(SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"audio_ready"}'))


@pytest.fixture
def browser_lab(lab):
    phone = PhoneEndpoint(endpoint_id="paging-browser", name="Paging browser", device_id="paging-browser-device",
                          kind=EndpointKind.BROWSER, availability="available")
    lab.runtime.endpoints.register(phone)
    connect_browser(lab.runtime, phone.endpoint_id, document_id="browser-client-identity")
    assert lab.calls.has_termination_observer
    job = SimpleNamespace(manager=SimpleNamespace(hass=lab.hass), identity="job-identity", data={"answer_timeout": 2})
    return lab, phone, job


async def _ringing(lab, phone, job):
    task = asyncio.create_task(offer_browser_outputs(lab, phone, job))
    async with asyncio.timeout(2):
        while not any(session.metadata.get("application") == "browser_paging" for session in lab.calls.sessions.values()):
            await asyncio.sleep(0)
    session = next(session for session in lab.calls.sessions.values() if session.metadata.get("application") == "browser_paging")
    return task, session


async def _answer(lab, phone, session, *, document_id="browser-client-identity"):
    record = next(row for row in lab.runtime.browser_documents.documents_for(phone.endpoint_id)
        if row.document_id == document_id)
    dial = session.artifacts.dial_attempt
    call = ServiceCall(lab.hass, "voip_stack", "answer", {"call_id": session.call_id,
        "media_client_id": document_id, "expected_generation": session.generation,
        "dial_id": dial.operation.operation_id}, context=Context(user_id=record.user_id))
    command = BrowserCallCommand(phone.endpoint_id, phone, phone.name, phone.device_id, session.call_id, lab.calls)
    task = session.create_task(async_answer_browser_call(lab.hass, call, command),
        name=f"test-document-answer:{document_id}")
    application = lab.calls.resource_for(session.call_id, "browser_paging")
    async with asyncio.timeout(2):
        while (output := application.output_for(document_id)) is None:
            if task.done():
                await task
            await asyncio.sleep(0)
    return PagingOutputHandle(application, output, task)


async def test_browser_waits_for_answer_and_ready_then_receives_exact_pcm_without_rtp_or_capture(browser_lab):
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state

    lab, phone, job = browser_lab
    task, session = await _ringing(lab, phone, job)
    browser, worker = Browser(), None
    try:
        assert not task.done() and session.state == "ringing"
        assert _account_state(lab.hass, phone.endpoint_id)["can_answer"] is True
        assert lab.runtime.endpoints.get(phone.endpoint_id).active_call_id == session.call_id
        assert session.metadata["announcement_id"] == job.identity
        application = await _answer(lab, phone, session)
        assert session.state in {"ringing", "connecting"} and not task.done()
        assert not application.answer_task.done()
        media_session = audio_ws_view._active_softphone_media_session(lab.hass, phone.endpoint_id, document_id="browser-client-identity")
        assert media_session.application_playback is application.media
        assert media_session.frame_audio is None and not hasattr(media_session, "local_rtp_port")
        application.playback.attach(browser)
        worker = asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, browser, media_session,
                                    endpoint_id=phone.endpoint_id, playback=application.playback))
        await asyncio.sleep(0)
        assert browser.contracts[0]["audio_direction"] == "recvonly" and not browser.frames
        assert not task.done()
        browser.ready()
        token = await asyncio.wait_for(task, 2)
        await asyncio.wait_for(application.answer_task, 2)
        assert token == {"call_id": session.call_id, "generation": session.generation}
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports and not sip_calls.sip_client_for(lab.calls, session.call_id)
        payload = b"\x12\x34" * 960
        async def stream():
            yield payload[:713]
            yield payload[713:]
        # Recipient microphone frames must never feed the source or other outputs.
        browser.incoming.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=encode_audio_frame(b"\x55\x55" * 320)))
        await application.media.play_pcm_stream(stream())
        await application.media.drain_output()
        assert b"".join(browser.frames) == payload
        assert application.media.counters["drop_direction"] == 1
        assert application.media.counters["tx_error"] == 0
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "paging_complete"))
        await asyncio.wait_for(worker, 2)
        assert not lab.calls.sessions
        assert not lab.runtime.endpoints.get(phone.endpoint_id).active_call_id
        assert application.media.closed.is_set() and browser.closed
        assert not lab.runtime.media.owners_for("audio")
    finally:
        if session.live:
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        task.cancel()
        if worker is not None:
            worker.cancel()
        await asyncio.gather(task, *( [worker] if worker is not None else []), return_exceptions=True)


@pytest.mark.parametrize("blocked", ["offline", "busy", "dnd", "unavailable"])
async def test_browser_rejects_unready_or_busy_recipient_before_claim(browser_lab, blocked):
    lab, phone, job = browser_lab
    if blocked == "offline":
        lab.runtime.browser_documents.close()
    elif blocked == "busy":
        lab.runtime.endpoints.claim_call(phone.endpoint_id, "existing-call")
    else:
        lab.runtime.endpoints.update(phone.endpoint_id, **{
            "dnd": {"dnd": True},
            "unavailable": {"availability": "unavailable"},
        }[blocked])
    with pytest.raises(ServiceValidationError):
        await offer_browser_outputs(lab, phone, job)
    assert not lab.calls.sessions


@pytest.mark.parametrize("finish", ["timeout", "cancel", "hangup"])
async def test_browser_admission_never_leaks_call_before_token(browser_lab, finish):
    lab, phone, job = browser_lab
    job.data["answer_timeout"] = .03 if finish == "timeout" else 2
    task, session = await _ringing(lab, phone, job)
    if finish == "cancel":
        task.cancel()
    elif finish == "hangup":
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "local_hangup"))
    with pytest.raises(ServiceValidationError if finish == "timeout" else asyncio.CancelledError):
        await task
    assert not lab.calls.sessions
    assert not lab.runtime.endpoints.get(phone.endpoint_id).active_call_id


async def test_browser_pcm_queue_backpressure_and_disconnect_wake_producer(browser_lab):
    lab, phone, job = browser_lab
    task, session = await _ringing(lab, phone, job)
    application = await _answer(lab, phone, session)
    connection = object()
    application.playback.attach(connection)
    application.playback.ready(connection)
    await task
    consumed = 0
    async def stream():
        nonlocal consumed
        for _ in range(50):
            consumed += 1
            yield b"\0" * 640
    sender = asyncio.create_task(application.media.play_pcm_stream(stream()))
    async with asyncio.timeout(2):
        while application.media.tx_queue.qsize() < 8:
            await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not sender.done() and consumed <= 9
    await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "browser_disconnected"))
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(sender, 2)
    assert not lab.calls.sessions and not application.media.tx_queue.qsize()


async def test_browser_announcement_fields_are_call_scoped_and_not_sticky(browser_lab):
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.presentation.browser_phone_runtime import _set_browser_phone_call_state

    lab, phone, job = browser_lab
    task, session = await _ringing(lab, phone, job)
    snapshot = _account_state(lab.hass, phone.endpoint_id)
    assert snapshot["announcement_id"] == job.identity
    assert (snapshot["answer_mode"], snapshot["audio_direction"]) == ("auto", "recvonly")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    _set_browser_phone_call_state(lab.hass, "ringing", endpoint_id=phone.endpoint_id,
                                call_id="ordinary-next-call", caller="Ordinary", callee=phone.name)
    snapshot = _account_state(lab.hass, phone.endpoint_id)
    assert not snapshot["announcement_id"] and not snapshot["answer_mode"]


async def test_mixed_browser_and_sip_page_waits_for_playback_then_synthesizes_once(browser_lab, monkeypatch):
    from custom_components.voip_stack.ha.services import paging
    from custom_components.voip_stack.core import rtp
    from .test_automation_originate_ha import tts_fixture
    from .test_paging_ha import manager

    lab, phone, _job = browser_lab
    owner = manager(lab)
    stream = tts_fixture(monkeypatch, lab)
    call = ServiceCall(lab.hass, "voip_stack", "announce", {
        "targets": [phone.endpoint_id, "bedroom0"], "tts_entity_id": "tts.test",
        "message": "Wake up", "wait": False,
    }, context=Context())
    result = await paging.async_announce(call)
    browser, worker = Browser(), None
    try:
        async with asyncio.timeout(3):
            while not any(item.metadata.get("application") == "browser_paging" for item in lab.calls.sessions.values()):
                await asyncio.sleep(0)
        session = next(item for item in lab.calls.sessions.values() if item.metadata.get("application") == "browser_paging")
        application = await _answer(lab, phone, session)
        media_session = audio_ws_view._active_softphone_media_session(lab.hass, phone.endpoint_id, document_id="browser-client-identity")
        application.playback.attach(browser)
        worker = asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, browser, media_session,
                                    endpoint_id=phone.endpoint_id, playback=application.playback))
        await asyncio.wait_for(lab.phones[0].answered.wait(), 3)
        # A ready SIP output starts immediately while this HA output still
        # waits for authenticated playback readiness. Its later reader replays.
        await asyncio.wait_for(stream.started.wait(), 3)
        assert len(stream.calls) == 1 and not browser.frames
        browser.ready()
        async with asyncio.timeout(5):
            while result["announcement_id"] in owner.jobs:
                await asyncio.sleep(.001)
        await asyncio.wait_for(worker, 2)
        report = owner.completed[result["announcement_id"]]
        assert report["state"] == "completed", report
        assert len(stream.calls) == 1
        assert all(target["status"] == "completed" for target in report["targets"])
        assert b"".join(browser.frames) == stream.pcm
        wire_pcm = bytearray()
        while not lab.phones[0].audio.empty():
            raw, _ = lab.phones[0].audio.get_nowait()
            payload = rtp.parse_packet(raw).payload
            if any(payload):
                wire_pcm.extend(payload)
        assert bytes(wire_pcm) == b"".join(stream.pcm[index:index + 2][::-1] for index in range(0, len(stream.pcm), 2))
        assert lab.phones[0].bye.is_set() and browser.closed
        assert not lab.calls.sessions and not owner.jobs
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
    finally:
        await owner.close()
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


async def test_two_documents_of_one_account_receive_complete_independent_outputs(browser_lab, monkeypatch):
    from custom_components.voip_stack.ha.services import paging
    from custom_components.voip_stack.ha.web.websocket_owner import (
        MediaWebSocketOwner, async_claim_call_media_owner, async_release_media_owner,
    )
    from .test_automation_originate_ha import tts_fixture, assert_call_resources_released
    from .test_paging_ha import manager

    lab, phone, _job = browser_lab
    second = connect_browser(lab.runtime, phone.endpoint_id,
        document_id="second-document", user_id="second-user")
    owner = manager(lab)
    speech = tts_fixture(monkeypatch, lab)
    result = await paging.async_announce(ServiceCall(lab.hass, "voip_stack", "announce", {
        "targets": [phone.endpoint_id], "tts_entity_id": "tts.test", "message": "Wake up",
        "wait": False, "answer_timeout": 2,
    }, context=Context()))
    workers, browsers, claims, handles = [], [], [], []
    try:
        async with asyncio.timeout(2):
            while not (call_id := lab.runtime.endpoints.require(phone.endpoint_id).active_call_id):
                await asyncio.sleep(0)
            session = lab.calls.get_session(call_id)
            while lab.calls.resource_for(call_id, "browser_paging") is None:
                await asyncio.sleep(0)
        application = lab.calls.resource_for(call_id, "browser_paging")
        records = lab.runtime.browser_documents.documents_for(phone.endpoint_id)
        assert {record.document_id for record in records} == {"browser-client-identity", second.document_id}
        offers = application.dial_attempt.offers.pending
        assert all(offer.participant is session.legs[offer.leg.candidate_id]
            for offer in offers.values())
        for record in records:
            handle = await _answer(lab, phone, session, document_id=record.document_id)
            handles.append(handle)
            offer = next(offer for offer in offers.values()
                if offer.leg.media_client_id == record.document_id)
            assert offer.participant is handle.output.participant
            assert offer.controller_grant is handle.output.controller_grant.grant
            assert offer.controller_grant is not None
            browser = Browser()
            browsers.append(browser)
            claim = MediaWebSocketOwner(websocket=browser, user_id=record.user_id,
                client_id=record.document_id)
            owners, lock, key = await async_claim_call_media_owner(lab.runtime.media, lab.calls,
                call_id, phone.endpoint_id, claim, channel="audio", timeout=1)
            claims.append((owners, lock, key, claim))
            media = audio_ws_view._active_softphone_media_session(lab.hass,
                phone.endpoint_id, document_id=record.document_id, call_id=call_id)
            handle.playback.attach(browser)

            async def serve(handle=handle, browser=browser, media=media, claim=claim,
                            owners=owners, lock=lock, key=key):
                try:
                    await audio_ws_view._run_audio_session(lab.hass, browser, media,
                        endpoint_id=phone.endpoint_id, playback=handle.playback,
                        handoff_requested=claim.handoff_requested, document_owner=claim)
                finally:
                    handle.playback.detach(browser)
                    await async_release_media_owner(owners, lock, key, claim)

            workers.append(asyncio.create_task(serve()))
        assert len(application.outputs) == 2
        assert handles[0].output.participant is not handles[1].output.participant
        assert handles[0].media is not handles[1].media
        assert len({key for _owners, _lock, key, _claim in claims}) == 2
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        browsers[0].ready()
        await asyncio.wait_for(speech.started.wait(), 2)
        await asyncio.wait_for(handles[0].answer_task, 2)
        assert not handles[1].answer_task.done() and not browsers[1].frames
        assert session.live and handles[0].output.committed and not handles[1].output.committed
        browsers[1].ready()
        await asyncio.wait_for(handles[1].answer_task, 2)
        async with asyncio.timeout(5):
            while result["announcement_id"] in owner.jobs:
                await asyncio.sleep(.001)
        await asyncio.wait_for(asyncio.gather(*workers), 2)
        report = owner.completed[result["announcement_id"]]
        assert report["state"] == "completed" and len(report["targets"]) == 1
        assert len(speech.calls) == 1
        target = report["targets"][0]
        assert target["status"] == "completed" and len(target["clients"]) == 2
        assert all(client["status"] == "completed" for client in target["clients"])
        assert all(b"".join(browser.frames) == speech.pcm and browser.closed for browser in browsers)
        assert all(claim.released.is_set() for _owners, _lock, _key, claim in claims)
        assert not lab.calls.sessions and not owner.jobs
        assert not lab.runtime.media.owners_for("audio") and not lab.runtime.media.identity_locks
        assert not any(phone.invites for phone in lab.phones)
        assert_call_resources_released(lab)
    finally:
        await owner.close()
        for browser in browsers:
            browser.force_close()
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, *(handle.answer_task for handle in handles), return_exceptions=True)
        for owners, lock, key, claim in claims:
            await async_release_media_owner(owners, lock, key, claim)


async def test_paging_uses_existing_websocket_claim_and_rejects_other_media_client(browser_lab):
    from custom_components.voip_stack.ha.web.media_ws_session import async_media_websocket_session
    from custom_components.voip_stack.ha.web.websocket_owner import (
        MediaWebSocketOwner, WebSocketOwnerBusyError, async_claim_call_media_owner,
    )

    lab, phone, job = browser_lab
    task, session = await _ringing(lab, phone, job)
    application = await _answer(lab, phone, session)
    browser = Browser()
    owner = MediaWebSocketOwner(websocket=browser, user_id="fixture", client_id="browser-client-identity")

    allow_release = asyncio.Event()

    async def reject_other_client():
        key = f"{phone.endpoint_id}|{session.call_id}|{owner.client_id}"
        assert lab.runtime.media.owners_for("audio")[key] is owner
        other = MediaWebSocketOwner(websocket=Browser(), user_id="fixture", client_id="another-browser-client")
        with pytest.raises(WebSocketOwnerBusyError):
            await async_claim_call_media_owner(lab.runtime.media, lab.calls, session.call_id,
                phone.endpoint_id, other, channel="audio", timeout=1)
        assert not owner.handoff_requested.is_set() and not owner.released.is_set()

    async def serve_document():
        # The HTTP request owns this context until its audio worker returns.
        # The task requesting hangup must be free to wait for that release.
        async with async_media_websocket_session(lab.runtime.media, lab.calls, session.call_id, phone.endpoint_id,
            owner, channel="audio", timeout=1, shutdown_event=lab.runtime.media.shutdown,
            publish_state=lambda: None):
            await reject_other_client()
            media_session = audio_ws_view._active_softphone_media_session(
                lab.hass, phone.endpoint_id, document_id=owner.client_id, call_id=session.call_id)
            application.playback.attach(browser)
            try:
                await audio_ws_view._run_audio_session(lab.hass, browser, media_session,
                    endpoint_id=phone.endpoint_id, playback=application.playback,
                    handoff_requested=owner.handoff_requested, document_owner=owner)
            finally:
                application.playback.detach(browser)
            # Delay only the request's exit so we can observe the real barrier.
            await allow_release.wait()

    hangup = None
    worker = asyncio.create_task(serve_document())
    try:
        browser.ready()
        await asyncio.wait_for(task, 2)
        await asyncio.wait_for(application.answer_task, 2)
        await reject_other_client()

        hangup = asyncio.create_task(lab.calls.terminate_call_wait(session.call_id,
            intent=legacy_intent_for(lab.calls.terminate_call_wait, "local_hangup")))
        await asyncio.wait_for(owner.handoff_requested.wait(), 2)
        assert not hangup.done() and not owner.released.is_set()
        allow_release.set()
        await asyncio.wait_for(hangup, 2)
        assert owner.released.is_set()
        await asyncio.wait_for(worker, 2)
        assert not lab.runtime.media.owners_for("audio")
        assert not lab.runtime.media.identity_locks and not lab.calls.sessions
        termination = await session.terminate(session.termination_intent)
        assert not termination.errors, (termination.errors, session.task_failures)
        assert not session.task_failures
        resource = f"paging_output:{application.output.participant.leg_id}:{session.call_id}"
        assert termination.closed_resources.count(resource) == 1
        assert not session.cleanup_tasks and application.media.closed.is_set() and browser.closed
    finally:
        allow_release.set()
        if hangup is not None:
            await asyncio.gather(hangup, return_exceptions=True)
        if session.live:
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "local_hangup"))
        task.cancel()
        worker.cancel()
        await asyncio.gather(task, worker, application.answer_task, return_exceptions=True)


async def test_failed_browser_contract_send_immediately_closes_pending_media(browser_lab):
    lab, phone, job = browser_lab
    task, session = await _ringing(lab, phone, job)
    application = await _answer(lab, phone, session)
    browser = Browser()
    async def disconnected(_contract):
        raise ConnectionError("Disconnected before the media contract")
    browser.send_json = disconnected
    application.playback.attach(browser)
    media_session = audio_ws_view._active_softphone_media_session(lab.hass, phone.endpoint_id, document_id="browser-client-identity")
    try:
        with pytest.raises(ConnectionError, match="before the media contract"):
            await audio_ws_view._run_audio_session(lab.hass, browser, media_session,
                endpoint_id=phone.endpoint_id, playback=application.playback)
        assert application.media.closed.is_set()
        with pytest.raises(ServiceValidationError):
            await asyncio.wait_for(task, .2)
        assert not lab.calls.sessions
        assert not lab.runtime.endpoints.get(phone.endpoint_id).active_call_id
    finally:
        if session.live:
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "local_hangup"))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_terminal_state_keeps_the_name_of_the_peer_the_call_already_had(browser_lab):
    """The card showed "Call with 54da57...06 has ended": after answer the callee of an outgoing
    call is the internal id of the dialed endpoint, and the terminal update carried no name."""
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.presentation.browser_phone_runtime import _set_browser_phone_call_state

    lab, phone, _job = browser_lab
    endpoint_id, name = "54da57478a40e69420df7586730f6706", "Waveshare P4 Touch"
    common = {"endpoint_id": phone.endpoint_id, "call_id": "ha-outgoing", "direction": "outgoing", "caller": phone.name}
    _set_browser_phone_call_state(lab.hass, "calling", callee=name, peer_name=name, **common)
    _set_browser_phone_call_state(lab.hass, "in_call", callee=endpoint_id, peer_name=name, **common)
    _set_browser_phone_call_state(lab.hass, "idle", callee=endpoint_id, reason="local_hangup", **common)
    snapshot = _account_state(lab.hass, phone.endpoint_id)
    assert (snapshot["state"], snapshot["peer_name"]) == ("idle", name)
    # A different call must not inherit that name.
    _set_browser_phone_call_state(lab.hass, "idle", endpoint_id=phone.endpoint_id, call_id="ha-other",
                                direction="outgoing", caller=phone.name, callee="unknown-target", reason="busy")
    assert _account_state(lab.hass, phone.endpoint_id)["peer_name"] == "unknown-target"


async def test_partial_phone_updates_accept_new_identity_and_isolate_a_replacement_call(browser_lab):
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.presentation.browser_phone_runtime import _set_browser_phone_call_state

    lab, phone, _job = browser_lab
    scope = {"endpoint_id": phone.endpoint_id, "direction": "outgoing", "caller": phone.name}

    def update(identity, state, **values):
        _set_browser_phone_call_state(lab.hass, state, call_id=identity, **scope, **values)
        return _account_state(lab.hass, phone.endpoint_id)

    update("first", "calling", callee="Casa")
    assert update("first", "in_call", connected_party="Mario Rossi")["peer_name"] == "Mario Rossi"
    assert update("first", "in_call", connected_party="Reception")["peer_name"] == "Reception"
    assert update("first", "in_call", peer_name="Operator")["peer_name"] == "Operator"
    assert update("first", "in_call")["peer_name"] == "Operator"
    assert update("first", "in_call", connected_party="Reception")["peer_name"] == "Reception"

    second = update("second", "in_call", callee="204")
    assert (second["peer_name"], second["connected_party"]) == ("204", "")
    assert update("second", "idle", connected_party="Kitchen")["peer_name"] == "Kitchen"
    assert update("second", "idle")["peer_name"] == "Kitchen"
