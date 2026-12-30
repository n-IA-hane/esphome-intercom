"""Pending Dial resume and committed media rollback keep distinct owners."""

from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_video, document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import base64
import json
import time

import pytest

from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.ha.automation.automation_routing import automation_event_type

from .test_browser_phone_policy_ha import browser_lab as browser_lab, originate, outgoing_client
from .test_automation_originate_ha import lab as lab
from .test_local_source_runtime import local_source_lab as local_source_lab
from .document_media_test_inputs import connected_document
from .native_document_test_inputs import DocumentBoundary, exchange_pcm, until

pytestmark = pytest.mark.ha


def observe_peer_datagrams(peer, monkeypatch):
    """Record exact datagrams at the existing UDP peer, without a second reader."""
    from custom_components.voip_stack.core import sip

    trace = []
    received = peer.datagram_received
    sendto = peer.transport.sendto
    local = peer.transport.get_extra_info("sockname")[:2]

    def record(raw, source, destination, direction):
        message = sip.parse_message(raw)
        trace.append({
            "ordinal": len(trace), "monotonic_ns": time.monotonic_ns(),
            "direction": direction, "source": source, "destination": destination,
            "method": message.method, "status": message.status_code,
            "call_id": message.header("Call-ID"), "cseq": message.header("CSeq"),
            "via_branch": sip.parse_via(message.header("Via")).branch,
            "original_datagram_base64": base64.b64encode(raw).decode("ascii"),
        })

    def incoming(raw, address):
        record(bytes(raw), address, local, "client_to_peer")
        received(raw, address)

    def outgoing(raw, address=None):
        sendto(raw, address)
        record(bytes(raw), local, address, "peer_to_client")

    monkeypatch.setattr(peer, "datagram_received", incoming)
    monkeypatch.setattr(peer.transport, "sendto", outgoing)
    return trace


def assert_retired_invite_trace(trace, wire_id, *, late_answer):
    """Separate retransmissions from independently generated CANCEL/BYE requests."""
    rows = [row for row in trace if row["call_id"] == wire_id]
    requests = [row for row in rows if row["direction"] == "client_to_peer"]
    invite = next(row for row in requests if row["method"] == "INVITE")
    cancels = [row for row in requests if row["method"] == "CANCEL"]
    assert cancels and len({(row["cseq"], row["via_branch"]) for row in cancels}) == 1
    cancel = cancels[0]
    assert cancel["via_branch"] == invite["via_branch"]
    assert cancel["cseq"].split()[0] == invite["cseq"].split()[0]
    assert any(row["direction"] == "peer_to_client" and row["status"] == 200
        and row["cseq"] == cancel["cseq"] for row in rows)
    final = next(row for row in rows if row["direction"] == "peer_to_client"
        and row["cseq"] == invite["cseq"] and row["status"] == (200 if late_answer else 487))
    ack = next(row for row in requests if row["method"] == "ACK")
    assert cancel["ordinal"] < final["ordinal"] < ack["ordinal"]
    byes = [row for row in requests if row["method"] == "BYE"]
    if late_answer:
        assert byes and len({(row["cseq"], row["via_branch"]) for row in byes}) == 1
        bye = byes[0]
        response = next(row for row in rows if row["direction"] == "peer_to_client"
            and row["status"] == 200 and row["cseq"] == bye["cseq"]
            and row["via_branch"] == bye["via_branch"])
        assert ack["ordinal"] < bye["ordinal"] < response["ordinal"]
    else:
        assert not byes


@pytest.mark.parametrize("failure", ["before_publication", "after_publication"])
async def test_outgoing_browser_redirect_fault_preserves_exact_sip_receiver_and_retry(
    browser_lab, monkeypatch, failure, tmp_path,
):
    """Resume a pending plan with a new wire leg, preserving its exact source."""
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.sip.endpoint_termination import EndpointTerminationHandler
    from custom_components.voip_stack.pbx.bridge import connection as membership
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    from .support.answered_ringback import check_document_progress

    lab = browser_lab
    lab.hass.config.country = "IT"
    original_peer = lab.phones[0]
    original_peer.auto_answer = False
    original_peer.answer_on_cancel = failure == "after_publication"
    trace = observe_peer_datagrams(original_peer, monkeypatch)
    session = await originate(lab)
    original_client = outgoing_client(lab, session)
    wire_id = original_client.dialog_ids.call_id
    original_leg = session.legs[wire_id]
    old_dial = session.artifacts.dial_attempt
    token = session.token
    caller = find_document_participant(session, "browser")
    driver, port = caller.driver, document_audio_port(caller)
    lease = port.document
    grant = session.controllers.document_grant_for(caller.leg_id)
    caller_media = lab.calls.resource_for(session.call_id, "softphone_media")
    reservation = original_client.media_reservation
    assert reservation is not None and not reservation.released
    sockets = tuple(reservation.audio_socket(port)
        for port in (original_client.local_rtp_port, original_client.local_rtp_port + 1))
    assert sockets and all(sock is not None and sock.fileno() >= 0 for sock in sockets)
    actual_publish, actual_capture = membership.publish_conversation, lab.calls.capture_view_facts
    observed, records, tasks = [], [], []
    detach = lab.calls.subscribe_committed(records.append)

    def assert_source():
        assert lab.calls.get_session(session.call_id) is session and session.owns(token)
        assert find_document_participant(session, "browser") is caller
        assert caller.driver is driver and driver.current()
        assert document_audio_port(caller) is port and not port.closed
        assert port.document is lease and lease.current
        assert session.controllers.document_grant_for(caller.leg_id) is grant
        assert lab.calls.resource_for(session.call_id, "softphone_media") is caller_media

    def fail_publish(current, source, destination, connection, **kwargs):
        if current is session and destination.endpoint_id == "kitchen":
            assert_source()
            # A successor can publish while the retiring SIP dialog drains.
            # Its old occurrence cannot reenter the Call even in that interval.
            assert old_dial.route_retirement is not None and not old_dial.accepting
            assert session.legs.get(wire_id) is not original_leg
            assert not original_leg.driver.current()
            observed.append(failure)
            raise RuntimeError("injected local browser publication failure")
        return actual_publish(current, source, destination, connection, **kwargs)

    def fail_capture(current):
        result = actual_capture(current)
        if current is session and current.participants.dest_endpoint_id == "kitchen":
            assert_source()
            assert find_document_participant(current, "kitchen").state == "in_call"
            observed.append(failure)
            raise RuntimeError("injected local browser publication failure")
        return result

    async def forward():
        route = await lab.runtime.forwarding.forward(call_id=session.call_id,
            destination="kitchen", on_failure="resume",
            **({"control_endpoint_id": "bedroom0"} if session.state == "in_call" else {}))
        tasks.append(route)
        await until(lambda: lab.runtime.browser_phone_states.get("kitchen", {}).get("state") == "ringing",
            command=route)
        answer = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": "device-kitchen", "call_id": session.call_id,
            "media_client_id": "kitchen-owner"}, blocking=True, context=lab.context))
        tasks.append(answer)
        boundary = DocumentBoundary()
        document = await lab.document_stack.enter_async_context(connected_document(lab,
            "kitchen", "kitchen-owner", call_id=session.call_id, command=answer, boundary=boundary))
        return route, answer, document

    try:
        with monkeypatch.context() as fault:
            if failure == "before_publication":
                fault.setattr(membership, "publish_conversation", fail_publish)
            else:
                fault.setattr(lab.calls, "capture_view_facts", fail_capture)
            route, answer, failed_document = await forward()
            with pytest.raises(ServiceValidationError):
                await answer
            await until(lambda: len(original_peer.invites) == 2, command=route)
            resumed = outgoing_client(lab, session)
            resumed_wire = resumed.dialog_ids.call_id
            resumed_leg = session.legs[resumed_wire]
            resumed_dial = session.artifacts.dial_attempt
            assert resumed_wire != wire_id and resumed is not original_client
            assert resumed_leg is not original_leg and resumed_dial is not old_dial
            assert original_peer.invites[0].header("Via") != original_peer.invites[1].header("Via")
            retirement = old_dial.route_retirement
            assert retirement is not None
            await asyncio.wait_for(asyncio.shield(retirement.drain), 3)
            assert_retired_invite_trace(trace, wire_id, late_answer=original_peer.answer_on_cancel)
            assert original_leg.closed and not original_leg.driver.current()
            assert sip_calls.sip_client_for(lab.calls, wire_id) is None
            assert reservation.released and all(sock.fileno() == -1 for sock in sockets)
            # The old close and callback must not find a new owner under a
            # Call/account label shared by the independent resumed Dial.
            await original_leg.close("late_cleanup")
            await old_dial.close()
            await EndpointTerminationHandler(lab.hass).handle(wire_id, "remote_hangup")
            assert not await original_leg.driver.report_termination(TerminationIntent(TerminalReason.REMOTE_HANGUP))
            assert session.artifacts.dial_attempt is resumed_dial and resumed_dial.accepting
            assert sip_calls.sip_client_for(lab.calls, resumed_wire) is resumed
            assert not resumed_leg.closed and len(original_peer.invites) == 2
            assert_source()
            original_peer.answer()
            result = await route
        assert result.status == "failed_resumed", result
        assert result.cause is TerminalReason.PROTOCOL_ERROR
        assert result.detail == "injected local browser publication failure"
        assert observed == [failure]
        assert result.receipt.current and result.receipt.session is session
        assert session.state == "in_call" and session.callee == "bedroom0"
        assert not any(record.snapshot.state == "in_call"
            and dict(record.snapshot.topology)["dest_endpoint_id"] == "kitchen" for record in records)
        assert_source()
        failed_document.socket.force_close()
        await failed_document.worker

        route, answer, winner = await forward()
        await answer
        result = await route
        assert result.status == "connected" and result.committed_for(session), result
        assert_source()
        assert session.state == "in_call" and session.participants.dest_endpoint_id == "kitchen"
        await until(lambda: resumed_leg.closed)
        assert sip_calls.sip_client_for(lab.calls, resumed_wire) is None
        assert any(request.method == "BYE" and request.header("Call-ID") == resumed_wire
            for request in original_peer.requests)
        assert lab.runtime.endpoints.require("bedroom0").active_call_id == ""
        assert len(original_peer.invites) == 2
        # The source document uses DocumentSocket; the peer boundary uses the
        # same protocol with an encoded output queue for the PCM witness.
        from .test_local_source_runtime import microphone
        caller_document = lab.documents["browser"]
        check_document_progress(caller_document)
        pcm = b"\x3c\x00" * (port.output_format.nominal_frame_bytes // 2)
        microphone(caller_document, pcm)
        async with asyncio.timeout(2):
            from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
            while not any(received := decode_audio_frame(await winner.socket.frames.get())):
                pass
        assert received == pcm
        payload = b"\x65\x00" * (port.input_format.nominal_frame_bytes // 2)
        from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame
        from aiohttp import WSMsgType
        from types import SimpleNamespace
        for _ in range(2):
            winner.socket.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=encode_audio_frame(payload)))
        assert await caller_document.receive_signal() == payload * 2
        (tmp_path / "browser-to-winner.pcm").write_bytes(received)
        (tmp_path / "winner-to-browser.pcm").write_bytes(payload * 2)
    finally:
        detach()
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        (tmp_path / "peer-datagrams.json").write_text(json.dumps({
            "scope": "Original datagrams at the existing UDP peer and responses sent by its transport; not tcpdump.",
            "datagrams": trace}, indent=2) + "\n")
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


class BackpressuredDocument(DocumentBoundary):
    """An actual socket writer can stall without transferring media ownership."""

    def __init__(self):
        super().__init__()
        self.writer_entered = asyncio.Event()
        self.writer_release = asyncio.Event()

    async def send_bytes(self, value):
        self.writer_entered.set()
        await self.writer_release.wait()
        await super().send_bytes(value)


@pytest.mark.parametrize("failure", ["before_answer", "after_answer", "snapshot_flush"])
@pytest.mark.parametrize("winner_frames", ["absent", "unleased", "leased"])
async def test_local_browser_winner_failure_preserves_ringing_call_and_caller_lease(
    local_source_lab, monkeypatch, failure, winner_frames, hass_admin_user, tmp_path,
):
    """Roll back preparation, then submit one still-unconsumed real HA answer."""
    from contextlib import AsyncExitStack
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from homeassistant.core import callback
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT, CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.drivers.ws.document_connections import DocumentAdmission
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
    from custom_components.voip_stack.drivers.ws.frame_video_port import FrameVideoPort
    from custom_components.voip_stack.pbx.bridge import connection as membership
    from custom_components.voip_stack.pbx.call.phases import LegPhase
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.ha.diagnostics.runtime_diagnostics import runtime_resource_snapshot
    from custom_components.voip_stack.drivers.ws.video_ws_frames import _VIDEO_ACCESS_UNIT, _VIDEO_HEADER
    from custom_components.voip_stack.ha.web.websocket_owner import (
        MediaWebSocketOwner, async_claim_call_media_owner, async_release_media_owner,
    )
    from .native_document_test_inputs import begin_call, connect_video, ready_audio, register_documents
    from .test_forwarded_local_redirect_ha import _add_group

    lab = local_source_lab
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    for identity in ("browser", "kitchen"):
        lab.runtime.endpoints.update(identity, capabilities=frozenset({"audio", "video", "dtmf"}))
    winner_phone = PhoneEndpoint(endpoint_id="winner", name="Winner", username="winner",
        kind=EndpointKind.BROWSER, device_id="winner-device", availability="offline",
        capabilities=frozenset({"audio", "video", "dtmf"}))
    await register_documents(lab, (winner_phone,), hass_admin_user, ("winner-owner",))
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    recompute_account_availability(lab.hass)
    assert lab.runtime.endpoints.require("winner").availability == "available"
    _add_group(lab, ["kitchen", "winner"])
    tasks, records, events = [], [], []
    session = None
    video_claim = video_owner = previous_video_lease = None
    detach_records = detach_events = lambda: None
    initial_stack = AsyncExitStack()
    trial_stack = AsyncExitStack()
    boundary = BackpressuredDocument()
    try:
        caller_boundary = DocumentBoundary()
        caller_phone = lab.runtime.endpoints.require("browser")
        session, caller, command = await begin_call(lab, caller_phone, "Redirect team",
            "browser-owner", lab.context, tasks, send_video=True, boundary=caller_boundary)
        await command
        await until(lambda: find_document_participant(session, "winner") is not None
            and session.artifacts.dial_attempt is not None)
        dial = session.artifacts.dial_attempt
        offer = dial.offers.pending["browser:winner:winner-owner"]
        winner_leg = find_document_participant(session, "winner")
        caller_leg = find_document_participant(session, "browser")
        caller_port, caller_lease = document_audio_port(caller_leg), document_audio_port(caller_leg).document
        caller_driver = caller_leg.driver
        caller_grant = session.controllers.document_grant_for(caller_leg.leg_id)
        token = session.token
        source = await caller_driver.acquire_source()
        winner_leg.media_client_id = "winner-owner"
        session.bind_media_owner("winner", "winner-owner")
        winner_claim = next(resource for resource in session.resources
            if resource.name == "endpoint_claim:winner")
        frames = video = previous_audio_lease = previous_attachment = previous_video_attachment = None
        if winner_frames != "absent":
            initial = prepare_document_endpoint(lab.hass, session, "winner", "winner-owner",
                state="ringing", send_video=True, accept_video=True,
                admission=DocumentAdmission.capture(session, required=True))
            initial.adopt()
            frames = document_audio_port(winner_leg)
            previous_attachment = frames.prepare_consumer(object(), on_pcm=lambda *_args: None).commit()
            video = bind_document_video(winner_leg, FrameVideoPort())
            video.configure("sendrecv")
            lab.calls.attach_leg_media(session.call_id, winner_leg.leg_id, "video", video)
            previous_video_attachment = video.prepare_consumer(object(), lambda *_args: None).commit()
            if winner_frames == "leased":
                existing = await initial_stack.enter_async_context(connected_document(lab,
                    "winner", "winner-owner", call_id=session.call_id, boundary=boundary))
                await initial.playback.wait_ready()
                previous_audio_lease = frames.document
                assert previous_audio_lease is not None and previous_audio_lease.current
                video_owner = MediaWebSocketOwner(user_id=hass_admin_user.id,
                    client_id="winner-owner")
                video_claim = await async_claim_call_media_owner(lab.runtime.media, lab.calls,
                    session.call_id, "winner", video_owner, channel="video", timeout=1)
                previous_video_lease = video.acquire_document(video_owner,
                    is_current=lambda: session.owns(token) and winner_leg.driver.current())
            else:
                assert frames.document is None and video.document is None

        original_descriptor = browser_media_descriptor(lab.calls, session.call_id,
            "winner", document_id="winner-owner")
        original_media = lab.calls.resource_for(session.call_id, "softphone_media")
        original_connection = lab.calls.resource_for(session.call_id, "relay")
        original_control = session.control
        original_controllers = session.controllers
        original_state = (session.state, session.phase, session.owner, session.participants,
            session.relations, session.caller, session.callee, dict(session.endpoint_claims))
        original_claims = {endpoint.endpoint_id: endpoint.active_call_id
            for endpoint in lab.runtime.endpoints.endpoints}
        original_pending = session.artifacts.pending_route
        original_invite = original_pending.invite
        caller_attachment = caller_port.attachment
        faults, queued_audio = [], ()
        queued_pcm = b"\x3c\x00" * (caller_port.output_format.nominal_frame_bytes // 2)
        queued_video = _VIDEO_HEADER.pack(_VIDEO_ACCESS_UNIT, 1, 9000) + b"winner-queued-video"
        queued_control = {"type": "force_key_frame", "feedback": "document"}
        detach_records = lab.calls.subscribe_committed(records.append)

        @callback
        def event_received(event):
            if event.data.get("call_id") == session.call_id:
                events.append(dict(event.data))

        detach_events = lab.hass.bus.async_listen(CALL_EVENT, event_received)
        endpoint = prepare_document_endpoint(lab.hass, session, "winner", "winner-owner",
            state="ringing", send_video=True, accept_video=True,
            admission=DocumentAdmission.capture(session, required=True))
        if previous_audio_lease is None:
            candidate = await trial_stack.enter_async_context(connected_document(lab,
                "winner", "winner-owner", call_id=session.call_id, boundary=boundary))
        else:
            candidate = existing
        await endpoint.wait_ready()
        candidate_lease = endpoint.audio.document
        assert candidate_lease is not None and candidate_lease.current
        assert endpoint.audio is document_audio_port(winner_leg)
        if frames is not None:
            # Queue through the real port, then block only the socket writer.
            # The second complete quantum stays tagged by the old consumer.
            assert frames.send_pcm(queued_pcm * 2, frames.output_format) == 2
            await asyncio.wait_for(boundary.writer_entered.wait(), 1)
            queued_audio = tuple(candidate_lease.frames._queue)
            assert queued_audio == ((previous_attachment, queued_pcm),)
            if previous_video_lease is not None:
                assert video.emit(queued_video) and video.notify(queued_control)
                assert tuple(previous_video_lease.frames._queue) == ((previous_video_attachment, queued_video),)
                assert tuple(previous_video_lease.controls._queue) == (queued_control,)
            else:
                # No unleased document has authority to receive video/control.
                assert not video.emit(queued_video) and not video.notify(queued_control)
        prepared = await membership.prepare_participant_connection(session, caller_driver, winner_leg.driver)
        actual_publish, actual_capture = membership.publish_conversation, lab.calls.capture_view_facts

        def fail_publish(current, left, right, connection, **kwargs):
            if current is not session or right is not winner_leg.driver:
                return actual_publish(current, left, right, connection, **kwargs)
            assert winner_leg.phase is LegPhase.RINGING
            if failure == "before_answer":
                faults.append(failure)
                raise RuntimeError("injected local winner publication failure")
            result = actual_publish(current, left, right, connection, **kwargs)
            assert winner_leg.phase is LegPhase.ANSWERED
            assert session.participants.dest_endpoint_id == "winner"
            if failure == "after_answer":
                faults.append(failure)
                raise RuntimeError("injected local winner publication failure")
            return result

        def fail_capture(current):
            result = actual_capture(current)
            if current is session and current.participants.dest_endpoint_id == "winner":
                assert prepared.committed and endpoint.committed
                faults.append(failure)
                raise RuntimeError("injected local winner publication failure")
            return result

        with monkeypatch.context() as fault:
            fault.setattr(membership, "publish_conversation", fail_publish)
            if failure == "snapshot_flush":
                fault.setattr(lab.calls, "capture_view_facts", fail_capture)
            with pytest.raises(RuntimeError, match="injected local winner publication failure"):
                prepared.commit(publish=lambda _connection: endpoint.adopt_connection(prepared.receipt),
                    route_kind="group", connected_party="Winner")
        await prepared.rollback()
        await endpoint.rollback()
        assert faults == [failure]
        assert not prepared.committed and prepared.receipt is None
        assert not endpoint.committed and endpoint.retired
        assert not any(leg.endpoint_id == "winner" and leg.phase is LegPhase.ANSWERED
            for record in records for leg in record.snapshot.legs)
        await lab.hass.async_block_till_done()
        assert not any(event.get("endpoint_id") == "winner" and event.get("type") == "answered"
            for event in events)
        assert lab.calls.get_session(session.call_id) is session and session.owns(token)
        assert session.control is original_control and session.controllers == original_controllers
        assert session.controllers.context is original_controllers.context
        assert all(session.controllers.document_grant_for(item.leg.leg_id) is item
            for item in original_controllers.document_grants)
        assert (session.state, session.phase, session.owner, session.participants,
            session.relations, session.caller, session.callee, dict(session.endpoint_claims)) == original_state
        assert session.legs[winner_leg.leg_id] is winner_leg and winner_leg.phase is LegPhase.RINGING
        assert document_audio_port(winner_leg) is frames
        assert winner_leg.media_client_id == "winner-owner"
        assert next(resource for resource in session.resources
            if resource.name == "endpoint_claim:winner") is winner_claim
        assert session.artifacts.pending_route is original_pending and original_pending.invite is original_invite
        assert session.artifacts.dial_attempt is dial and dial.accepting
        assert dial.offers.pending[offer.leg.candidate_id] is offer
        assert not offer.response.done() and not offer.completion.done() and not dial.adoption.done()
        assert lab.calls.resource_for(session.call_id, "relay") is original_connection
        assert lab.calls.resource_for(session.call_id, "softphone_media") is original_media
        assert browser_media_descriptor(lab.calls, session.call_id, "winner",
            document_id="winner-owner") is original_descriptor
        assert {item.endpoint_id: item.active_call_id for item in lab.runtime.endpoints.endpoints} == original_claims
        assert document_audio_port(caller_leg) is caller_port and caller_port.document is caller_lease
        assert caller_leg.driver is caller_driver and caller_driver.current()
        assert caller_driver.media_source() is source and source.validate() is session
        assert caller_lease.current and caller_port.attachment is caller_attachment
        assert session.controllers.document_grant_for(caller_leg.leg_id) is caller_grant
        if frames is not None:
            assert not frames.closed and not frames.quiesced and frames.attachment is previous_attachment
            assert tuple(candidate_lease.frames._queue) == queued_audio
            assert document_video_port(winner_leg) is video and not video.closed
            assert video.attachment is previous_video_attachment
            if previous_audio_lease is not None:
                assert frames.document is previous_audio_lease and previous_audio_lease.current
                assert video.document is previous_video_lease and previous_video_lease.current
                assert await previous_video_lease.receive() == queued_video
                assert await previous_video_lease.receive_control() == queued_control
            boundary.writer_release.set()
            await until(lambda: boundary.frames.qsize() == 2)
            delivered = tuple(audio_ws.decode_audio_frame(boundary.frames.get_nowait()) for _ in range(2))
            assert delivered == (queued_pcm, queued_pcm)
            (tmp_path / "rollback-queued-audio.pcm").write_bytes(b"".join(delivered))
        await trial_stack.aclose()
        if previous_audio_lease is None:
            assert candidate_lease.released.is_set() and candidate.owner.released.is_set()
            if frames is not None:
                assert frames.document is None
        else:
            assert not previous_audio_lease.released.is_set()

        records.clear()
        events.clear()
        answer = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": winner_phone.device_id, "call_id": session.call_id,
            "media_client_id": "winner-owner", "send_video": True, "accept_video": True},
            blocking=True, context=lab.context))
        tasks.append(answer)
        if previous_audio_lease is None:
            boundary = DocumentBoundary()
            winner = await ready_audio(lab, "winner", "winner-owner", tasks,
                call_id=session.call_id, command=answer, boundary=boundary)
        else:
            winner = existing
        await answer
        # Originate's command already completed at ringing; its task name is
        # not the authority for the accepted answer. Join the captured Dial.
        receipt = await asyncio.shield(dial.adoption)
        assert receipt is not None and receipt.current and receipt.session is session
        assert document_audio_port(winner_leg).document.owner is winner.owner
        assert dial.adoption.done() and dial.adoption.result().leg is winner_leg
        assert dial.adoption.result().current and len(dial.adoptions) == 1
        assert offer.response.done() and offer.completion.result() is dial.adoption.result()
        assert session.answer_committed and session.state == "in_call"
        assert find_document_participant(session, "browser") is caller_leg
        assert find_document_participant(session, "winner") is winner_leg
        assert [leg for leg in session.legs.values() if leg.endpoint_id == "winner"] == [winner_leg]
        assert winner_leg.media_client_id == "winner-owner" and winner_leg.driver.current()
        # Rollback above preserved the exact candidate's claim. An actual
        # committed destination receives new authority for the same account.
        destination_claim = lab.calls.endpoint_claim_receipt(session.call_id, "winner")
        assert destination_claim is not winner_claim.value
        assert destination_claim.current and destination_claim.role == "destination"
        assert not winner_claim.value.current and not winner_claim.value.retained
        assert not lab.calls.release_endpoint_claim(session.call_id, "winner", receipt=winner_claim.value)
        assert lab.calls.endpoint_claim_receipt(session.call_id, "winner") is destination_claim
        if frames is not None:
            assert document_audio_port(winner_leg) is frames
        if previous_audio_lease is not None:
            assert frames.document is previous_audio_lease and previous_audio_lease.current
            assert video.document is previous_video_lease and previous_video_lease.current
        assert document_audio_port(caller_leg) is caller_port and caller_port.document is caller_lease
        assert caller_lease.current and session.controllers.document_grant_for(caller_leg.leg_id) is caller_grant
        assert session.participants.dest_endpoint_id == "winner"
        assert lab.runtime.endpoints.require("kitchen").active_call_id == ""
        await lab.hass.async_block_till_done()
        winner_events = [event for event in events if event.get("endpoint_id") == "winner"]
        (tmp_path / "winner-event-projections.json").write_text(
            json.dumps(winner_events, indent=2) + "\n")
        from dataclasses import fields
        (tmp_path / "winner-committed-changes.json").write_text(json.dumps([
            {"sequence": current.sequence, "changes": {
                item.name: repr(getattr(current.snapshot, item.name))
                for item in fields(current.snapshot)
                if getattr(previous.snapshot, item.name) != getattr(current.snapshot, item.name)
            }} for previous, current in zip(records, records[1:])
        ], indent=2) + "\n")
        # ``type`` retains the state-derived legacy label. The Event Entity
        # and native triggers consume the committed occurrence instead. The
        # preparation record precedes the one answer and its two updates.
        assert [(event["type"], automation_event_type(event)) for event in winner_events] == [
            ("connecting", "state_changed"),
            ("answered", "answered"),
            ("answered", "state_changed"),
            ("answered", "state_changed"),
        ]
        answered = [event for event in winner_events if automation_event_type(event) == "answered"]
        assert len(answered) == 1
        by_sequence = {record.sequence: record.snapshot for record in records}
        assert [event["sequence"] for event in winner_events] == sorted({
            event["sequence"] for event in winner_events})
        for event in winner_events:
            committed = by_sequence[event["sequence"]]
            assert (event["call_id"], event["generation"], event["revision"]) == (
                committed.call_id, committed.generation, committed.revision)
            committed_leg = next(leg for leg in committed.legs
                if leg.leg_id == winner_leg.leg_id)
            assert committed_leg.state == event["state"]
            if event["state"] == "in_call":
                assert committed_leg.phase is LegPhase.ANSWERED
                assert dict(committed.topology)["dest_endpoint_id"] == "winner"
            else:
                assert event["state"] == "connecting"
                assert committed_leg.phase is not LegPhase.ANSWERED
        published = by_sequence[answered[0]["sequence"]]
        assert any(leg.leg_id == winner_leg.leg_id and leg.phase is LegPhase.ANSWERED
            for leg in published.legs)
        assert dict(published.topology)["dest_endpoint_id"] == "winner"
        assert [record.sequence for record in records] == sorted(set(by_sequence))
        # Repeated cleanup of the failed preparation cannot close its successor.
        current_lease = document_audio_port(winner_leg).document
        current_grant = session.controllers.document_grant_for(winner_leg.leg_id)
        current_attachment = document_audio_port(winner_leg).attachment
        await endpoint.rollback()
        await prepared.rollback()
        assert document_audio_port(winner_leg).document is current_lease and current_lease.current
        assert document_audio_port(winner_leg).attachment is current_attachment and current_attachment.current
        assert session.controllers.document_grant_for(winner_leg.leg_id) is current_grant
        left = await exchange_pcm(caller_boundary, boundary, 60)
        right = await exchange_pcm(boundary, caller_boundary, 101)
        (tmp_path / "caller-to-winner.pcm").write_bytes(left)
        (tmp_path / "winner-to-caller.pcm").write_bytes(right)
        caller_video, caller_video_boundary = await connect_video(lab, session,
            "browser", "browser-owner", tasks)
        if previous_video_lease is None:
            _winner_video, winner_video_boundary = await connect_video(lab, session,
                "winner", "winner-owner", tasks)
        frame = _VIDEO_HEADER.pack(_VIDEO_ACCESS_UNIT, 1, 18000) + b"caller-video"
        caller_video_boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=frame))
        if previous_video_lease is not None:
            assert await asyncio.wait_for(previous_video_lease.receive(), 1) == frame
        else:
            assert await asyncio.wait_for(winner_video_boundary.frames.get(), 1) == frame
        assert caller_video.port.rx_frames == 1
        (tmp_path / "caller-to-winner.video").write_bytes(frame)
        (tmp_path / "adoption.json").write_text(json.dumps({
            "call_id": session.call_id, "generation": session.generation,
            "participant": winner_leg.leg_id, "failure": failure, "frames": winner_frames,
            "record_sequences": list(by_sequence), "answered": answered,
            "winner_observations": winner_events}, indent=2) + "\n")
    finally:
        if isinstance(boundary, BackpressuredDocument):
            boundary.writer_release.set()
        await trial_stack.aclose()
        detach_events()
        detach_records()
        if session is not None and session.live:
            await lab.calls.terminate_call_wait(session.call_id,
                intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        await initial_stack.aclose()
        if previous_video_lease is not None:
            previous_video_lease.release()
        if video_claim is not None:
            await async_release_media_owner(*video_claim, video_owner)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        resources = runtime_resource_snapshot(lab.calls, rtp_port_pool=lab.runtime.rtp_port_pool,
            call_artifacts=lab.calls, browser_media=lab.runtime.media, runtime_tasks=lab.runtime.tasks)
        (tmp_path / "resource-cleanup.json").write_text(json.dumps(resources, indent=2) + "\n")
        assert resources["call_scoped_quiescent"], resources
