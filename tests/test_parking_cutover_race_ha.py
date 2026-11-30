"""Interruptions cannot strand a committed card pickup between media owners."""

import asyncio
import json

import pytest

from custom_components.voip_stack.endpoint_session import EndpointCallSession, TerminationIntent
from custom_components.voip_stack.parking import ParkingCall, get_parking_lot
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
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
    queue_lab, monkeypatch, tmp_path, pickup_method, boundary, interruption,
):
    runtime = queue_lab
    operator = PhoneEndpoint(endpoint_id="cutover-operator", username="cutover-operator",
        name="Operator", device_id="cutover-operator-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    runtime.runtime.endpoints.register(operator)
    runtime.runtime.softphone_presence[operator.endpoint_id] = 1
    runtime.roster.append(RosterEntry(operator.username, name=operator.name,
        metadata={"local_ha": True, "endpoint_id": operator.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    reached, continue_cutover, terminating, continue_cleanup = (
        asyncio.Event() for _ in range(4))
    application = session = service_task = cutover_task = None
    evidence = {"pickup_method": pickup_method, "boundary": boundary, "interruption": interruption}
    original_release = ParkingCall.release_media_for_forward
    original_cleanup = EndpointCallSession._run_termination
    from custom_components.voip_stack import browser_dialog_updates
    original_bind = browser_dialog_updates.attach_browser_dialog_updates
    original_attach = runtime.calls.attach_media
    late_updates = []

    def bind_browser(*args, **kwargs):
        if session is not None and not session.live and kwargs.get("source_call_id") == session.call_id:
            late_updates.append("browser_binding")
        return original_bind(*args, **kwargs)

    def attach_media(call_id, *args, **kwargs):
        if session is not None and not session.live and call_id == session.call_id:
            late_updates.append("media_attachment")
        return original_attach(call_id, *args, **kwargs)

    monkeypatch.setattr(browser_dialog_updates, "attach_browser_dialog_updates", bind_browser)
    monkeypatch.setattr(runtime.calls, "attach_media", attach_media)

    async def pause_cutover(current):
        nonlocal cutover_task
        if current is not application or cutover_task is not None:
            return await original_release(current)
        assert session.owner == "ha_softphone" and session.state == "in_call"
        assert session.answer_committed
        media = runtime.calls.resource_for(session.call_id, "softphone_media")
        assert media is not None and media["rtp_reservation"] is retained_reservation
        assert runtime.calls.resource_for(session.call_id, "preanswered") is None
        evidence["commit_observed"] = True
        cutover_task = asyncio.current_task()
        if boundary == "after_media_stop":
            await original_release(current)
        reached.set()
        await continue_cutover.wait()
        if boundary == "before_media_stop":
            await original_release(current)

    async def pause_termination(current, intent):
        if current is session:
            terminating.set()
            await continue_cleanup.wait()
        return await original_cleanup(current, intent)

    monkeypatch.setattr(ParkingCall, "release_media_for_forward", pause_cutover)
    monkeypatch.setattr(EndpointCallSession, "_run_termination", pause_termination)

    try:
        await runtime.hass.services.async_call("voip_stack", "call", {
            "device_id": operator.device_id, "destination": "bedroom0",
            "media_client_id": "cutover-browser",
        }, blocking=True)
        call_id = runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
        await wait_until(lambda: runtime.calls.get_session(call_id).state == "in_call")
        session = runtime.calls.get_session(call_id)
        generation = session.generation
        parked = await runtime.hass.services.async_call("voip_stack", "park", {
            "device_id": operator.device_id, "call_id": call_id,
        }, blocking=True, return_response=True)
        application = runtime.calls.resource_for(call_id, "parking")
        retained_reservation = application.media.reservation
        retained_preanswered = runtime.calls.resource_for(call_id, "preanswered")
        ports = set(runtime.runtime.rtp_port_pool["used"])
        command = {"device_id": operator.device_id, "media_client_id": "cutover-browser"}
        service = "call" if pickup_method == "dial" else "pickup"
        command.update({"destination": parked["slot"]} if pickup_method == "dial" else {
            "slot": parked["slot"], "call_id": call_id, "expected_generation": generation})
        service_task = asyncio.create_task(runtime.hass.services.async_call(
            "voip_stack", service, command, blocking=True, return_response=True))
        await asyncio.wait_for(reached.wait(), 3)
        assert runtime.runtime.rtp_port_pool["used"] == ports
        if interruption == "caller_bye":
            runtime.phones[0].remote_hangup()
            await asyncio.wait_for(terminating.wait(), 3)
            assert not session.live
        else:
            # Cancel the actual HA answer coroutine, not merely an HTTP client
            # waiting for it; HA may deliberately shield that external waiter.
            cutover_task.cancel()
        continue_cutover.set()
        result = (await asyncio.wait_for(asyncio.gather(service_task, return_exceptions=True), 3))[0]
        evidence["service_result"] = type(result).__name__
        if interruption == "caller_bye":
            assert isinstance(result, BaseException), "A terminated caller cannot be reported as picked up"
            assert not session.live and session.generation == generation
        elif session.live:
            lot = get_parking_lot(runtime.hass)
            evidence["after_cancel"] = {"owner": session.owner, "slot_present": parked["slot"] in lot.calls,
                "preanswered_retained": runtime.calls.resource_for(call_id, "preanswered") is retained_preanswered,
                "has_softphone_media": runtime.calls.resource_for(call_id, "softphone_media") is not None}
            (tmp_path / "postcommit-interruption.json").write_text(json.dumps(evidence, indent=2) + "\n")
            if parked["slot"] in lot.calls:
                assert session.owner == "parking", "An occupied slot cannot point at a browser-owned call"
                assert application.media is not None and not application.media.closed.is_set()
                restored = runtime.calls.resource_for(call_id, "preanswered")
                assert restored is not None and restored.get("rtp_reservation") is retained_reservation, \
                    "A restored slot must retain its original media lease for the next pickup"
                assert runtime.calls.resource_for(call_id, "softphone_media") is None
                assert not runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
                await runtime.hass.services.async_call("voip_stack", "pickup", {
                    "device_id": operator.device_id, "media_client_id": "cutover-browser",
                    "slot": parked["slot"], "call_id": call_id, "expected_generation": generation,
                }, blocking=True, return_response=True)
            else:
                assert session.owner == "ha_softphone"
                assert runtime.calls.resource_for(call_id, "softphone_media") is not None
                assert runtime.calls.resource_for(call_id, "parking") is None
            evidence["duplex_after_cancel"] = await measured_browser_duplex(runtime, operator.endpoint_id)
            runtime.phones[0].remote_hangup()
            await asyncio.wait_for(terminating.wait(), 3)
        else:
            # This fault cancels the actual owner after its answer commit,
            # while its old media receiver may already be irreversibly closed.
            # It may complete or tear down through the session owner; it must
            # never claim that a half-retired receiver is a recoverable slot.
            assert isinstance(result, BaseException)
            assert session.terminal_reason == "parking_answer_cutover_failed"
            evidence["postcommit_failure"] = session.terminal_reason
        continue_cleanup.set()
        await wait_until(lambda: not runtime.calls.sessions)
        assert not get_parking_lot(runtime.hass).calls
        assert not runtime.calls.endpoint_claims_snapshot()
        assert not runtime.runtime.rtp_port_pool["used"]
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
        for active in tuple(runtime.calls.sessions.values()):
            if active.live:
                await runtime.calls.request_termination(active.call_id, TerminationIntent("test_cleanup"))
            if active._termination_task is not None:
                await asyncio.shield(active._termination_task)
        (tmp_path / "postcommit-interruption.json").write_text(json.dumps(evidence, indent=2) + "\n")
