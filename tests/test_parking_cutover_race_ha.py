"""Interruptions cannot strand a committed card pickup between media owners."""

from tests.terminal_test_inputs import legacy_intent_from

from .test_parking_browser_rollback_ha import install_documents, originate_document
import asyncio
import json
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.call.session import CallSession
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_browser_logical_availability_ha import resources
from .test_parking_browser_rollback_ha import measured_browser_duplex
from .test_queue_call_ha import queue_lab as queue_lab, wait_until
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = [pytest.mark.ha, pytest.mark.fault]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("pickup_method", ["dial", "service"])
@pytest.mark.parametrize("boundary", ["before_media_stop", "after_media_stop"])
@pytest.mark.parametrize("interruption", ["caller_bye", "answer_cancel"])
async def test_interruption_after_answer_commit_never_strands_cutover_owners(
    queue_lab, monkeypatch, tmp_path, pickup_method, boundary, interruption, hass_admin_user,
):
    runtime = queue_lab
    operator = PhoneEndpoint(endpoint_id="cutover-operator", username="cutover-operator",
        name="Operator", device_id="cutover-operator-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    install_documents(runtime, operator, hass_admin_user, "cutover-browser")
    reached, continue_cutover, terminating, continue_cleanup = (
        asyncio.Event() for _ in range(4))
    application = session = service_task = cutover_task = None
    browser_tasks = []
    parking_media = None
    document_resource = f"softphone_media_endpoint:{operator.endpoint_id}"
    evidence = {"pickup_method": pickup_method, "boundary": boundary, "interruption": interruption}
    original_stop = LocalCallMedia.stop
    original_cleanup = CallSession._run_termination
    original_own = runtime.calls.own_resource
    original_attach = runtime.calls.attach_relay
    live_updates = set()
    late_updates = []

    def observe(call_id, name):
        if session is not None and call_id == session.call_id:
            if session.live:
                live_updates.add(name)
            else:
                late_updates.append(name)

    def own_resource(call_id, name, *args, **kwargs):
        if name == f"{document_resource}:{call_id}":
            observe(call_id, "document")
        return original_own(call_id, name, *args, **kwargs)

    def attach_relay(call_id, relay):
        observe(call_id, "relay")
        return original_attach(call_id, relay)

    monkeypatch.setattr(runtime.calls, "own_resource", own_resource)
    monkeypatch.setattr(runtime.calls, "attach_relay", attach_relay)

    async def pause_cutover(current):
        nonlocal cutover_task
        if application is None or current is not parking_media or cutover_task is not None:
            return await original_stop(current)
        assert session.owner == 'browser_phone' and session.state == "in_call"
        connection = runtime.calls.resource_for(session.call_id, "relay")
        assert connection.connected and connection.left_media is retained_audio
        media = runtime.calls.resource_for(session.call_id, document_resource)
        assert media is not None and media["frame_audio"] is connection.right_media
        assert retained_audio.stream.lease is retained_reservation
        assert runtime.calls.resource_for(session.call_id, "preanswered") is None
        evidence["commit_observed"] = True
        cutover_task = asyncio.current_task()
        if boundary == "after_media_stop":
            await original_stop(current)
        reached.set()
        await continue_cutover.wait()
        if boundary == "before_media_stop":
            await original_stop(current)

    async def pause_termination(current, intent):
        if current is session:
            terminating.set()
            await continue_cleanup.wait()
        return await original_cleanup(current, intent)

    monkeypatch.setattr(LocalCallMedia, "stop", pause_cutover)
    monkeypatch.setattr(CallSession, "_run_termination", pause_termination)

    try:
        document = SimpleNamespace(lab=runtime, tasks=browser_tasks, call_id="")
        await originate_document(document, operator, "cutover-browser")
        call_id = document.call_id
        session = runtime.calls.get_session(call_id)
        generation = session.generation
        parked = await runtime.hass.services.async_call("voip_stack", "park", {
            "device_id": operator.device_id, "call_id": call_id,
        }, blocking=True, return_response=True)
        application = runtime.calls.resource_for(call_id, "parking")
        parking_media = application.media
        retained_audio = parking_media.audio_leg
        retained_reservation = retained_audio.stream.lease
        retained_preanswered = runtime.calls.resource_for(call_id, "preanswered")
        ports = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
        live_updates.clear()
        command = {"device_id": operator.device_id, "media_client_id": "cutover-browser"}
        service = "call" if pickup_method == "dial" else "pickup"
        command.update({"destination": parked["slot"]} if pickup_method == "dial" else {
            "slot": parked["slot"], "call_id": call_id, "expected_generation": generation})
        service_task = asyncio.create_task(runtime.hass.services.async_call(
            "voip_stack", service, command, blocking=True, return_response=True, context=runtime.context))
        from .test_retained_browser_video_handoff_ha import attach_recipient_audio
        await wait_until(lambda: service_task.done() or runtime.calls.resource_for(call_id,
            f"softphone_media_endpoint:{operator.endpoint_id}") is not None)
        if service_task.done():
            await service_task
        browser_state = SimpleNamespace(lab=runtime, call_id=call_id, tasks=browser_tasks)
        frame, browser = await attach_recipient_audio(browser_state, operator, client_id="cutover-browser")
        await asyncio.wait_for(reached.wait(), 3)
        assert live_updates == {"document", "relay"}
        assert runtime.runtime.rtp_port_pool.snapshot().used_ports == ports
        if interruption == "caller_bye":
            runtime.phones[0].remote_hangup()
            await asyncio.wait_for(terminating.wait(), 3)
            assert not session.live
        else:
            # Cancel the actual HA answer coroutine, not merely an HTTP client
            # waiting for it; HA may deliberately shield that external waiter.
            cutover_task.cancel()
        continue_cutover.set()
        # The common connection drains any postcommit termination before it
        # returns. Observe that owner, then release the deliberate cleanup gate.
        stopping = asyncio.create_task(terminating.wait())
        try:
            done, _ = await asyncio.wait((service_task, stopping), timeout=3,
                return_when=asyncio.FIRST_COMPLETED)
            assert done, "The committed handoff lost both result and termination owner"
            if stopping in done:
                continue_cleanup.set()
        finally:
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)
        result = (await asyncio.wait_for(asyncio.gather(service_task, return_exceptions=True), 3))[0]
        evidence["service_result"] = type(result).__name__
        if interruption == "caller_bye":
            assert isinstance(result, BaseException), "A terminated caller cannot be reported as picked up"
            assert not session.live and session.generation == generation
        elif session.live:
            lot = get_parking_lot(runtime.hass)
            evidence["after_cancel"] = {"owner": session.owner, "slot_present": parked["slot"] in lot.calls,
                "preanswered_retained": runtime.calls.resource_for(call_id, "preanswered") is retained_preanswered,
                "has_softphone_media": runtime.calls.resource_for(call_id, document_resource) is not None}
            (tmp_path / "postcommit-interruption.json").write_text(json.dumps(evidence, indent=2) + "\n")
            if parked["slot"] in lot.calls:
                assert session.owner == "parking", "An occupied slot cannot point at a browser-owned call"
                assert application.media is not None and not application.media.closed.is_set()
                restored = runtime.calls.resource_for(call_id, "preanswered")
                assert restored is not None and restored.get("audio_leg") is retained_audio
                assert retained_audio.stream.lease is retained_reservation, \
                    "A restored slot must retain its original media lease for the next pickup"
                assert runtime.calls.resource_for(call_id, document_resource) is None
                assert not runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
                await runtime.hass.services.async_call("voip_stack", "pickup", {
                    "device_id": operator.device_id, "media_client_id": "cutover-browser",
                    "slot": parked["slot"], "call_id": call_id, "expected_generation": generation,
                }, blocking=True, return_response=True, context=runtime.context)
            else:
                assert session.owner == 'browser_phone'
                assert runtime.calls.resource_for(call_id, document_resource) is not None
                assert runtime.calls.resource_for(call_id, "parking") is None
            evidence["duplex_after_cancel"] = await measured_browser_duplex(runtime, frame, browser)
            runtime.phones[0].remote_hangup()
            await asyncio.wait_for(terminating.wait(), 3)
        else:
            # This fault cancels the actual owner after its answer commit,
            # while its old media receiver may already be irreversibly closed.
            # It may complete or tear down through the session owner; it must
            # never claim that a half-retired receiver is a recoverable slot.
            assert isinstance(result, BaseException)
            assert session.terminal_reason == "media_error"
            assert session.termination_intent.detail == "media_handoff_failed"
            evidence["postcommit_failure"] = session.terminal_reason
        continue_cleanup.set()
        await wait_until(lambda: not runtime.calls.sessions)
        assert not get_parking_lot(runtime.hass).calls
        assert not runtime.calls.endpoint_claims_snapshot()
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        state = resources(runtime)
        assert state["call_scoped_quiescent"]
        assert not any(state["resource_counts"].values())
        assert not late_updates, "A completed drain cannot rebind a terminated call"
        evidence["quiescent"] = state
    finally:
        continue_cutover.set()
        continue_cleanup.set()
        if service_task is not None:
            await asyncio.gather(service_task, return_exceptions=True)
        for browser_task in browser_tasks:
            browser_task.cancel()
        await asyncio.gather(*browser_tasks, return_exceptions=True)
        for active in tuple(runtime.calls.sessions.values()):
            if active.live:
                await runtime.calls.request_termination(active.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
            if active._termination_task is not None:
                await asyncio.shield(active._termination_task)
        (tmp_path / "postcommit-interruption.json").write_text(json.dumps(evidence, indent=2) + "\n")
