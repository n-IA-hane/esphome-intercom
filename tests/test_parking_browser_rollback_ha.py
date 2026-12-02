"""A failed card pickup leaves the same parked SIP caller recoverable."""

import asyncio
import json
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack import audio_ws, audio_ws_view, forward_plan
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.parking_lot import ParkingError
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from .test_browser_logical_availability_ha import resources
from .test_queue_call_ha import queue_lab as queue_lab, wait_until
from .test_retained_browser_video_handoff_ha import attach_recipient_audio
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


async def measured_browser_duplex(runtime, media, browser, *, sequence=1000):
    """Decode each direction using the same real WS that admitted pickup."""
    peer = runtime.phones[0]
    while not peer.audio.empty():
        peer.audio.get_nowait()
    rate, width, channels, frame_ms = browser.json[0]["tx_format"].split(":")
    assert width == "s16le"
    samples = round(int(rate) * float(frame_ms) / 1000 * int(channels))
    browser_pcm = audio_ws.encode_audio_frame(struct.pack("<h", -2345) * samples)
    for index in range(10):
        await runtime.hass.loop.sock_sendto(peer.rtp_socket,
            rtp.build_packet(rtp.RtpPacket(peer.payload_type, sequence + index,
                320 * (sequence + index), 0x9878, struct.pack("!h", 1234) * 320)),
            ("127.0.0.1", media.local_rtp_port))
        for _ in range(round(20 / float(frame_ms))):
            browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=browser_pcm))
        await asyncio.sleep(.02)
    async with asyncio.timeout(2):
        while True:
            pcm = audio_ws.decode_audio_frame(await browser.audio.get())
            values = struct.unpack(f"<{len(pcm) // 2}h", pcm)
            if values and abs(sum(values) / len(values) - 1234) < 20:
                break
    received_at_browser = list(values[-16:])
    async with asyncio.timeout(2):
        while True:
            packet = rtp.parse_packet((await peer.audio.get())[0])
            assert packet.payload_type == peer.payload_type
            values = struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)
            if values and abs(sum(values) / len(values) + 2345) < 20:
                break
    return {"browser_decoded_tail": received_at_browser, "SIP_decoded_tail": list(values[-16:])}


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("pickup_method", ["dial", "service"])
@pytest.mark.parametrize("failure", ["claim_rejected", "claim_exception", "caller_hangup"])
async def test_failed_browser_answer_preserves_audio_parking_and_allows_second_pickup(
    queue_lab, monkeypatch, tmp_path, pickup_method, failure,
):
    runtime = queue_lab
    operator = PhoneEndpoint(endpoint_id="rollback-operator", username="rollback-operator",
        name="Operator", device_id="rollback-operator-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    runtime.runtime.endpoints.register(operator)
    runtime.runtime.softphone_presence[operator.endpoint_id] = 1
    runtime.roster.append(RosterEntry(operator.username, name=operator.name,
        metadata={"local_ha": True, "endpoint_id": operator.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    evidence = {"first_pickup_method": pickup_method, "failure": failure}

    def save():
        (tmp_path / "failed-browser-pickup-retry.json").write_text(json.dumps(evidence, indent=2) + "\n")

    state = SimpleNamespace(lab=runtime, tasks=[])
    boundaries = []

    async def pickup(method, slot):
        data = {"device_id": operator.device_id, "media_client_id": "rollback-browser"}
        if method == "dial":
            request = runtime.hass.services.async_call("voip_stack", "call",
                {**data, "destination": slot}, blocking=True)
        else:
            request = runtime.hass.services.async_call("voip_stack", "pickup",
                {**data, "slot": slot}, blocking=True, return_response=True)
        pending = asyncio.create_task(request)
        state.tasks.append(pending)
        await wait_until(lambda: pending.done() or (
            audio_ws_view._active_softphone_media_session(runtime.hass, operator.endpoint_id) is not None
            and runtime.calls.resource_for(state.call_id, "browser_playback") is not None))
        if pending.done():
            await pending
            pytest.fail("Pickup completed before the selected browser acknowledged audio readiness")
        audio, boundary = await attach_recipient_audio(state, operator, ready=False,
            client_id="rollback-browser")
        boundaries.append(boundary)
        assert not pending.done(), "Welcome alone must not admit the pickup"
        boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"audio_ready"}'))
        try:
            await asyncio.wait_for(pending, 3)
        except BaseException:
            boundary.force_close()
            raise
        return audio, boundary

    try:
        await runtime.hass.services.async_call("voip_stack", "call", {
            "device_id": operator.device_id, "destination": "bedroom0",
            "media_client_id": "before-park-browser",
        }, blocking=True)
        call_id = runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
        await wait_until(lambda: runtime.calls.get_session(call_id).state == "in_call")
        state.call_id = call_id
        session = runtime.calls.get_session(call_id)
        generation = session.generation
        source_client = runtime.calls.sip_client_for(call_id)
        source_ids = source_client.dialog_ids
        result = await runtime.hass.services.async_call("voip_stack", "park", {
            "device_id": operator.device_id, "call_id": call_id,
        }, blocking=True, return_response=True)
        lot = get_parking_lot(runtime.hass)
        application = runtime.calls.resource_for(call_id, "parking")
        media = application.media
        assert media.video_relay is None
        audio = media.audio_leg
        transport, lease, rtcp_owner = media.transport, audio.stream.lease, media.rtcp
        owner = runtime.calls.get_leg_media(call_id, source_ids.call_id)
        assert owner.audio is audio
        identities = (audio, audio.receiver, audio.encoder, audio.sender,
            audio.stream.rtp_transport, audio.stream.rtcp_transport, lease)
        source_fd = transport.get_extra_info("socket").fileno()
        preanswered = runtime.calls.resource_for(call_id, "preanswered")
        rtcp_transport = rtcp_owner.transport
        ports = set(runtime.runtime.rtp_port_pool["used"])
        evidence["before"] = {"call_id": call_id, "generation": generation, "slot": result["slot"],
            "reserved_ports": sorted(ports), "claims": dict(session.endpoint_claims)}
        original_control = session.control
        original_transition = runtime.calls.transition
        original_forward_result = forward_plan.await_forward_result
        forward_results = []
        failure_injected = False

        async def observe_forward_result(task):
            receipt = await original_forward_result(task)
            forward_results.append(receipt)
            return receipt

        def reject_first_browser_answer(target, *args, **kwargs):
            nonlocal failure_injected
            if (not failure_injected and target == call_id
                    and kwargs.get("owner") == "ha_softphone" and kwargs.get("state") == "in_call"):
                failure_injected = True
                if failure == "claim_exception":
                    raise RuntimeError("injected answer claim failure")
                if failure == "caller_hangup":
                    runtime.phones[0].remote_hangup()
                return None
            return original_transition(target, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(runtime.calls, "transition", reject_first_browser_answer)
            fault.setattr(forward_plan, "await_forward_result", observe_forward_result)
            if failure == "caller_hangup":
                # The actual caller BYE retires the session's owned pickup
                # task; it is not a still-live parking refusal.
                with pytest.raises(asyncio.CancelledError):
                    await pickup(pickup_method, result["slot"])
            else:
                # Slot and directed pickup now share the same operation and
                # public refusal; the retained route receipt owns its cause.
                with pytest.raises(ParkingError, match=r"^The selected phone did not answer the pickup$"):
                    await pickup(pickup_method, result["slot"])
        evidence["after_failed_answer"] = {"fault_reached": failure_injected,
            "live": session.live, "owner": session.owner, "state": session.state,
            "slot_present": result["slot"] in lot.calls,
            "same_preanswered": runtime.calls.resource_for(call_id, "preanswered") is preanswered,
            "same_media": application.media is media, "RTP_closed": transport.is_closing(),
            "RTCP_closed": rtcp_owner.closed, "reserved_ports": sorted(runtime.runtime.rtp_port_pool["used"])}
        save()
        assert failure_injected, "The injected boundary must be the real browser answer claim"
        if failure == "caller_hangup":
            await wait_until(lambda: not runtime.calls.sessions)
            assert not lot.calls and not runtime.calls.endpoint_claims_snapshot()
            assert resources(runtime)["call_scoped_quiescent"]
            assert not any(resources(runtime)["resource_counts"].values())
            evidence["caller_hangup_cleanup"] = resources(runtime)
            save()
            return
        assert len(forward_results) == 1
        receipt = forward_results[0]
        assert receipt.status == "failed_resumed"
        assert receipt.reason is TerminalReason.PROTOCOL_ERROR
        assert not receipt.committed and not receipt.committed_for(session)
        assert receipt.detail == ("injected answer claim failure" if failure == "claim_exception"
            else "The browser source changed before commit")
        assert session.control is original_control and session.termination_intent is None
        evidence["failed_route"] = {"status": receipt.status, "reason": receipt.reason.value,
            "detail": receipt.detail, "committed": receipt.committed}
        assert session.live and session.owner == "parking" and session.state == "in_call"
        assert session.generation == generation and session.call_id == call_id
        assert lot.calls[result["slot"]].session is session and lot.calls[result["slot"]].claim is None
        assert runtime.calls.resource_for(call_id, "preanswered") is preanswered
        assert application.media is media and runtime.calls.resource_for(call_id, "relay") is media
        assert media.transport is transport and not transport.is_closing()
        assert media.audio_leg is audio and runtime.calls.get_leg_media(call_id, source_ids.call_id) is owner
        assert (audio, audio.receiver, audio.encoder, audio.sender,
            audio.stream.rtp_transport, audio.stream.rtcp_transport, audio.stream.lease) == identities
        assert not lease.released and transport.get_extra_info("socket").fileno() == source_fd
        assert runtime.runtime.rtp_port_pool["used"] == ports
        assert media.rtcp is rtcp_owner and rtcp_owner.transport is rtcp_transport
        assert not rtcp_owner.closed and not rtcp_transport.is_closing()
        assert not runtime.phones[0].bye.is_set() and source_client.dialog_ids == source_ids
        assert not runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
        resumed, boundary = await pickup("service" if pickup_method == "dial" else "dial", result["slot"])
        assert session.live and session.owner == "ha_softphone" and not lot.calls
        assert source_client.dialog_ids == source_ids
        assert session.generation == generation and session.call_id == call_id
        evidence["second_pickup"] = await measured_browser_duplex(runtime, resumed, boundary)
        runtime.phones[0].remote_hangup()
        await wait_until(lambda: not runtime.calls.sessions)
        assert resources(runtime)["call_scoped_quiescent"]
        assert not any(resources(runtime)["resource_counts"].values())
        evidence["cleanup"] = resources(runtime)
        save()
    finally:
        for boundary in boundaries:
            boundary.force_close()
        for task in state.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*state.tasks, return_exceptions=True)
        for session in tuple(runtime.calls.sessions.values()):
            if session.live:
                await runtime.calls.request_termination(session.call_id, TerminationIntent.from_external("test_cleanup"))


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("successor", "failure"), [
    ("ringing", "error"), ("ringing", "cancel"),
    ("answered", "error"), ("answered", "complete"), ("browser", "complete"),
    ("none", "error"), ("none", "cancel"),
])
async def test_late_park_finish_cannot_terminate_or_release_successor_pickup(
    queue_lab, monkeypatch, tmp_path, successor, failure,
):
    """Public pickup may adopt committed parking while its old worker retires."""
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.owned_sip_source import OwnedSipSource
    from .test_parking_audio_rtcp_adoption_ha import measured_duplex

    runtime = queue_lab
    operator = PhoneEndpoint(endpoint_id="late-park-operator", username="late-park-operator",
        name="Operator", device_id="late-park-operator-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    runtime.runtime.endpoints.register(operator)
    runtime.runtime.softphone_presence[operator.endpoint_id] = 1
    runtime.roster.append(RosterEntry(operator.username, name=operator.name,
        metadata={"local_ha": True, "endpoint_id": operator.endpoint_id}))
    runtime.runtime.directory.replace(runtime.roster)
    entered, finish = asyncio.Event(), asyncio.Event()
    state = SimpleNamespace(lab=runtime, tasks=[])
    parking = picking = browser = next_browser = None
    evidence = {"successor": successor, "late_failure": failure}

    def save():
        (tmp_path / "late-parking-finish.json").write_text(json.dumps(evidence, indent=2) + "\n")

    original_retire = OwnedSipSource._finish_retire_browser_connection

    async def delayed_retirement(source):
        if source.session is session and successor == "browser":
            # A replacement document can attach to the same endpoint/call
            # before asynchronous retirement starts. Its owner is not ours.
            entered.set()
            await finish.wait()
        # Drain the genuine old connection first. The barrier extends its
        # asynchronous retirement, without replacing a call/control/media.
        await original_retire(source)
        if source.session is session and successor != "browser":
            entered.set()
            await finish.wait()
            if failure == "error":
                raise RuntimeError("injected old parking retirement failure")

    monkeypatch.setattr(OwnedSipSource, "_finish_retire_browser_connection", delayed_retirement)
    try:
        await runtime.hass.services.async_call("voip_stack", "call", {
            "device_id": operator.device_id, "destination": "bedroom0",
            "media_client_id": "late-parking-browser",
        }, blocking=True)
        call_id = runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
        await wait_until(lambda: runtime.calls.get_session(call_id).state == "in_call")
        session = runtime.calls.get_session(call_id)
        token = session.token
        state.call_id = call_id
        active, browser = await attach_recipient_audio(state, operator,
            client_id="late-parking-browser")
        owner_key = f"{operator.endpoint_id}|{call_id}"
        old_owner = runtime.runtime.media.owners_for("audio")[owner_key]
        evidence["before_park_PCM"] = await measured_browser_duplex(runtime, active, browser)
        source_client = runtime.calls.sip_client_for(call_id)
        source_ids = source_client.dialog_ids
        audio = active.audio_leg
        audio_transport, lease, rtcp = audio.stream.rtp_transport, audio.stream.lease, audio.rtcp
        rtcp_transport = rtcp.transport
        rtp_socket = audio_transport.get_extra_info("socket")
        rtp_fd = rtp_socket.fileno()
        parking = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "park", {
            "device_id": operator.device_id, "call_id": call_id,
            "expected_generation": token.generation,
        }, blocking=True, return_response=True))
        await asyncio.wait_for(entered.wait(), 3)
        assert not parking.done()
        lot = get_parking_lot(runtime.hass)
        application = runtime.calls.resource_for(call_id, "parking")
        parked, parking_control = application.parked, session.control
        assert lot.calls[parked.slot] is parked
        assert application.media.audio_leg is audio
        assert runtime.calls.resource_for(call_id, "relay") is application.media
        assert operator.endpoint_id not in session.endpoint_claims
        assert not runtime.runtime.endpoints.require(operator.endpoint_id).active_call_id
        from custom_components.voip_stack.call_scope import call_belongs_to_endpoint
        assert not call_belongs_to_endpoint(runtime.calls, call_id, operator.endpoint_id)
        if successor == "browser":
            # The old document disconnects, then public pickup admits a new
            # browser participation with the same endpoint and canonical call.
            old_owner.revoke()
            await asyncio.wait_for(old_owner.released.wait(), 2)
        # Revocation releases the attachment before its wrapper's final turn.
        await wait_until(state.tasks[0].done)
        assert state.tasks[0].done(), "The actual retired browser worker must have drained"

        if successor == "browser":
            picking = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
                "device_id": operator.device_id, "slot": parked.slot,
                "call_id": call_id, "expected_generation": token.generation,
                "media_client_id": "replacement-browser", "answer_timeout": 5,
            }, blocking=True, return_response=True))
            await wait_until(lambda: picking.done() or (
                audio_ws_view._active_softphone_media_session(runtime.hass, operator.endpoint_id) is not None
                and runtime.calls.resource_for(call_id, "browser_playback") is not None))
            assert not picking.done(), "The replacement browser must acknowledge audio readiness"
            next_active, next_browser = await attach_recipient_audio(state, operator,
                client_id="replacement-browser")
            await asyncio.wait_for(asyncio.shield(picking), 3)
            next_owner = runtime.runtime.media.owners_for("audio")[owner_key]
            successor_control = session.control
            successor_browser_leg = session.browser_participant(operator.endpoint_id)
            assert next_owner is not old_owner and not next_owner.handoff_requested.is_set()
            assert not lot.calls and session.state == "in_call"
            evidence["pickup_before_late_finish_PCM"] = await measured_browser_duplex(
                runtime, next_active, next_browser, sequence=2000)
        elif successor != "none":
            peer = runtime.phones[1]
            peer.auto_answer = successor == "answered"
            picking = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
                "device_id": "device-bedroom1", "slot": parked.slot,
                "call_id": call_id, "expected_generation": token.generation, "answer_timeout": 5,
            }, blocking=True, return_response=True))
            await asyncio.wait_for(peer.invited.wait(), 3)
            if successor == "answered":
                await asyncio.wait_for(asyncio.shield(picking), 3)
                assert not lot.calls and session.state == "in_call"
                relay = runtime.calls.resource_for(call_id, "relay")
                evidence["pickup_before_late_finish_PCM"] = await measured_duplex(runtime, relay)
            else:
                assert not picking.done() and not peer.answered.is_set()
                assert lot.calls[parked.slot] is parked and parked.claim.current
                assert runtime.calls.resource_for(call_id, "parking") is application
                assert runtime.calls.resource_for(call_id, "relay") is application.media
            successor_control = session.control
            assert successor_control is not parking_control
        else:
            assert session.control is parking_control
        if successor != "none":
            successor_claims = dict(session.endpoint_claims)

        evidence["before_late_finish"] = {"call_id": call_id, "generation": token.generation,
            "owner": session.owner, "slot_present": lot.calls.get(parked.slot) is parked,
            "pickup_claim_current": bool(parked.claim and parked.claim.current),
            "RTP_fd": rtp_fd, "claims": dict(session.endpoint_claims)}
        save()
        if failure == "cancel":
            parking.cancel()
        finish.set()
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(parking), 3)
        elif failure == "error":
            with pytest.raises(ServiceValidationError, match="injected old parking retirement failure"):
                await asyncio.wait_for(asyncio.shield(parking), 3)
        else:
            result = await asyncio.wait_for(asyncio.shield(parking), 3)
            assert result["call_id"] == call_id and result["slot"] == parked.slot

        evidence["after_late_finish"] = {"live": session.live, "owner": session.owner,
            "slot_present": lot.calls.get(parked.slot) is parked,
            "termination": None if session.termination_intent is None
                else session.termination_intent.reason.value,
            "caller_BYE": runtime.phones[0].bye.is_set(),
            "picker_BYE": runtime.phones[1].bye.is_set()}
        save()
        if successor == "none":
            await wait_until(lambda: not runtime.calls.sessions)
            assert session.termination_intent.reason is TerminalReason.ROUTE_FAILED
            assert session.termination_intent.detail == "parking_failed"
            assert not lot.calls and runtime.phones[0].bye.is_set()
        else:
            if successor == "ringing":
                assert lot.calls.get(parked.slot) is parked, "Old park cleanup released the successor's slot"
                assert parked.claim.current
            assert session.live and session.termination_intent is None
            assert session.control is successor_control and session.token == token
            assert session.endpoint_claims == successor_claims
            assert runtime.calls.get_session(call_id, generation=token.generation) is session
            assert source_client.dialog_ids == source_ids
            assert not any(peer.bye.is_set() for peer in runtime.phones)
            if successor == "ringing":
                runtime.phones[1].answer()
                await asyncio.wait_for(asyncio.shield(picking), 3)
            assert session.live and session.state == "in_call" and not lot.calls
            if successor == "browser":
                assert session.browser_participant(operator.endpoint_id) is successor_browser_leg
                assert call_belongs_to_endpoint(runtime.calls, call_id, operator.endpoint_id)
                assert runtime.runtime.media.owners_for("audio")[owner_key] is next_owner
                assert not next_owner.handoff_requested.is_set() and not next_owner.released.is_set()
                assert not state.tasks[-1].done()
                assert next_active.audio_leg is audio
                evidence["pickup_after_late_finish_PCM"] = await measured_browser_duplex(
                    runtime, next_active, next_browser, sequence=3000)
            else:
                relay = runtime.calls.resource_for(call_id, "relay")
                assert relay.left_media is audio and relay.left_transport is audio_transport
                evidence["pickup_after_late_finish_PCM"] = await measured_duplex(runtime, relay, sequence=300)
            assert audio.rtcp is rtcp and rtcp.transport is rtcp_transport
            assert not rtcp.closed and not audio_transport.is_closing() and not rtcp_transport.is_closing()
            assert not lease.released and rtp_socket.fileno() == rtp_fd
            runtime.phones[0].remote_hangup()
            await wait_until(lambda: not runtime.calls.sessions)
        assert resources(runtime)["call_scoped_quiescent"]
        assert not any(resources(runtime)["resource_counts"].values())
        evidence["cleanup"] = resources(runtime)
        save()
    finally:
        finish.set()
        for task in (parking, picking, *state.tasks):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (parking, picking, *state.tasks) if task is not None),
            return_exceptions=True)
        if browser is not None:
            browser.force_close()
        if next_browser is not None:
            next_browser.force_close()
        for current in tuple(runtime.calls.sessions.values()):
            if current.live:
                await runtime.calls.request_termination(current.call_id,
                    TerminationIntent.from_external("test_cleanup"))
