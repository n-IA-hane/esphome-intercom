"""A browser transfer answer keeps the retained SIP source's real video."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from .browser_document_test_inputs import connect_browser
import asyncio
from io import BytesIO
import json
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner
from custom_components.voip_stack.ha.web.websocket_owner import async_release_media_owner
from .test_owned_video_hold_sequence_ha import (
    BrowserBoundary, lab as lab,
    custom_integrations as custom_integrations, verify_browser_media, wait_until,
)
from .retained_video_peer import retained_source_call
from .test_parked_camera_resume_ha import verify_pcm_only
from .native_video_test_inputs import document_media, document_participant, native_relation, current_video

pytestmark = pytest.mark.ha

source_call = retained_source_call


async def verify_remote_picture(state):
    """Compare decoded pixels received from independent UDP JPEG RTP packets."""
    from PIL import Image
    from custom_components.voip_stack.core import rtp, video_rtp
    from .test_bridge_video_framerate_wire_ha import _jpeg_frame

    while not state.video_boundary.audio.empty():
        state.video_boundary.audio.get_nowait()
    if state.encoding == "H264":
        from .test_browser_video_lifecycle import encoded_picture
        frame = await asyncio.to_thread(encoded_picture, "H264", "red")
        packetizer = video_rtp.packetize_annex_b
    else:
        frame = await _jpeg_frame((8, 8))
        packetizer = video_rtp.packetize_jpeg
    sequence = getattr(state, "video_sequence", 1000)
    packets = list(packetizer(frame, payload_type=state.client.dialog.video_format.payload_type,
        sequence=sequence, timestamp=state.media_sequence * 90000, ssrc=0x4567))
    for packet in packets:
        await state.lab.hass.loop.sock_sendto(state.peer.video_socket, rtp.build_packet(packet),
            ("127.0.0.1", state.client.dialog.local_video_rtp_port))
    state.video_sequence = packets[-1].sequence + 1
    received = await asyncio.wait_for(state.video_boundary.audio.get(), 2)
    if state.encoding == "H264":
        from .test_browser_video_lifecycle import outgoing_center
        center = await asyncio.to_thread(outgoing_center, received, "H264")
        assert center[0] > 200 and center[1] < 30 and center[2] < 30
        return
    actual = Image.open(BytesIO(received[6:])).convert("RGB")
    expected = Image.open(BytesIO(frame)).convert("RGB")
    assert actual.size == expected.size == (8, 8)
    assert actual.tobytes() == expected.tobytes()


async def verify_browser_picture(state):
    if state.encoding == "JPEG":
        return await verify_browser_media(state)
    from .test_browser_video_lifecycle import encoded_picture, outgoing_center
    from custom_components.voip_stack.core import rtp, video_rtp
    await verify_pcm_only(state)
    frame = await asyncio.to_thread(encoded_picture, "H264", "red")
    state.video_boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
        data=struct.pack("!BBI", 1, 1, state.media_sequence * 10000) + frame))
    decoder = video_rtp.H264Depacketizer()
    async with asyncio.timeout(2):
        while True:
            raw = await state.lab.hass.loop.sock_recv(state.peer.video_socket, 65535)
            if len(raw) < 12 or raw[1] & 127 != state.client.dialog.video_format.payload_type:
                continue
            picture = decoder.push(rtp.parse_packet(raw))
            if picture is not None:
                center = await asyncio.to_thread(outgoing_center, b"\x01\x01\x00\x00\x00\x00" + picture.data, "H264")
                assert center[0] > 200 and center[1] < 30 and center[2] < 30
                return


async def attach_recipient_video(state, recipient, video):
    from custom_components.voip_stack.ha.web.websocket_owner import async_claim_call_media_owner
    from .document_media_test_inputs import document_context
    state.video_boundary = BrowserBoundary()
    document_id = video.document_id
    context = document_context(state.lab.runtime, recipient.endpoint_id, document_id)
    video_owner = MediaWebSocketOwner(websocket=state.video_boundary,
        client_id=document_id, user_id=context.user_id)
    owner_map, owner_lock, owner_key = await async_claim_call_media_owner(state.lab.runtime.media,
        state.lab.calls, state.call_id, recipient.endpoint_id, video_owner, channel="video", timeout=2)
    async def run_video():
        try:
            await video_ws_view._run_frame_video_session(state.lab.hass, state.video_boundary, video,
                document_owner=video_owner)
        finally:
            await async_release_media_owner(owner_map, owner_lock, owner_key, video_owner)
    state.tasks.append(asyncio.create_task(run_video()))
    await asyncio.wait_for(state.video_boundary.ready.wait(), 2)


async def attach_recipient_audio(state, recipient, *, ready=True, client_id="transfer-video-owner", command=None):
    from .document_media_test_inputs import connected_document
    boundary = BrowserBoundary()
    admitted = asyncio.get_running_loop().create_future()
    async def serve():
        try:
            async with connected_document(state.lab, recipient.endpoint_id, client_id,
                    call_id=state.call_id, boundary=boundary, ready=ready, command=command) as document:
                admitted.set_result(document)
                await document.worker
        except asyncio.CancelledError:
            if not admitted.done():
                admitted.cancel()
            raise
        except BaseException as error:
            if not admitted.done():
                admitted.set_exception(error)
            raise
    worker = asyncio.create_task(serve())
    state.tasks.append(worker)
    try:
        document = await asyncio.wait_for(asyncio.shield(admitted), 3)
        await asyncio.wait_for(boundary.ready.wait(), 2)
        return document.media, boundary
    except BaseException as failure:
        if not admitted.done():
            admitted.cancel()
        worker.cancel()
        outcome, = await asyncio.gather(worker, return_exceptions=True)
        if admitted.done() and not admitted.cancelled():
            admitted.exception()
        if (isinstance(outcome, BaseException)
                and not isinstance(outcome, asyncio.CancelledError)
                and outcome is not failure):
            raise outcome from failure
        raise


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAC", "H264"), ("UAS", "JPEG"), ("UAS", "H264")], indirect=True)
@pytest.mark.parametrize(("send_video", "accept_video"), [(True, True), (False, True), (True, False)],
    ids=["camera", "receive-only", "explicit-rejection"])
async def test_public_sip_source_browser_transfer_answer_negotiates_video(source_call, tmp_path, monkeypatch, send_video, accept_video):
    """Public call/transfer/answer use the real UDP peer and existing WS owner."""
    state = source_call
    runtime, registry = state.lab.runtime, state.lab.calls
    # This independent UA acknowledges the standard keyframe INFO caused by
    # receiving a picture. The shared audio-only phone fixture ignores INFO.
    from custom_components.voip_stack.core import sip
    native_receive = state.peer.phone.datagram_received

    def receive(raw, address):
        request = sip.parse_message(raw)
        if request.method == "INFO" or (request.method == "UPDATE" and not request.body):
            state.peer.phone.requests.append(request)
            state.peer.phone.respond(request, address, 200)
        else:
            native_receive(raw, address)

    monkeypatch.setattr(state.peer.phone, "datagram_received", receive)
    recipient = PhoneEndpoint(endpoint_id="transfer-video-browser", username="transfer_video_browser",
        name="transfer_video_browser", device_id="transfer-video-browser-device",
        kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "dtmf", "video"}))
    runtime.endpoints.register(recipient)
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.store import config_entry
    entity = er.async_get(state.lab.hass).async_get_or_create("event", "voip_stack", recipient.endpoint_id,
        config_entry=config_entry(state.lab.hass), suggested_object_id=recipient.username)
    switch = er.async_get(state.lab.hass).async_get_or_create("switch", "voip_stack", recipient.endpoint_id + "_camera",
        config_entry=config_entry(state.lab.hass), suggested_object_id=recipient.username + "_camera")
    runtime.endpoints.update(recipient.endpoint_id, entity_ids=(entity.entity_id, switch.entity_id))
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.configuration.store import config_entry
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title=recipient.name, unique_id="phone:" + recipient.endpoint_id,
        data={"endpoint_id": recipient.endpoint_id, "kind": "browser", "name": recipient.name,
            "username": recipient.username, "video_enabled": True}))
    connect_browser(runtime, recipient.endpoint_id, document_id="transfer-video-owner",
        user_id=state.context.user_id)
    state.lab.roster.append(RosterEntry(recipient.username,
        metadata={"local_ha": True, "endpoint_id": recipient.endpoint_id}))
    runtime.directory.replace(state.lab.roster)
    await verify_browser_picture(state)
    await verify_remote_picture(state)
    original_session = registry.get_session(state.call_id)
    original_clock = (original_session.event_context.connected_at, original_session.event_context.connected_at_epoch)
    original_wire_id = state.client.dialog.call_id
    original_audio_port = state.client.dialog.local_rtp_port
    wire_start = len(state.peer.events)
    transfer = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "transfer", {
        "device_id": state.endpoint.device_id, "call_id": state.call_id,
        "destination": recipient.username}, blocking=True, return_response=True, context=state.context))
    state.tasks.append(transfer)
    try:
        await wait_until(lambda: runtime.browser_phone_states.get(recipient.endpoint_id, {}).get("state") == "ringing")
        answer = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": recipient.device_id, "call_id": state.call_id,
            "media_client_id": "transfer-video-owner", "send_video": send_video,
            "accept_video": accept_video,
        }, blocking=True, context=state.context))
        state.tasks.append(answer)
        state.audio, state.boundary = await attach_recipient_audio(state, recipient, command=answer)
        await answer
        result = await asyncio.wait_for(transfer, 8)
        assert result["success"], result
        assert registry.get_session(state.call_id) is original_session
        descriptor = document_media(state)
        relation = native_relation(state)
        await wait_until(lambda: relation.component is not None and relation.component.connected)
        component = relation.component
        sip_media = state.source_leg.media
        audio_leg, stream = sip_media.audio, sip_media.video
        lease = stream.lease
        transport, frame_port = audio_leg.stream.rtp_transport, state.audio.frame_audio
        audio_identity = (audio_leg, audio_leg.sender, audio_leg.stream.lease,
            audio_leg.stream.rtp_socket, audio_leg.stream.rtcp_socket)
        video_identity = (stream, stream.rtp_socket, stream.rtcp_socket, lease)
        assert (original_session.event_context.connected_at, original_session.event_context.connected_at_epoch) == original_clock
        assert original_session.live and original_session.control.application is None
        assert document_participant(state).driver.current()
        assert state.client.dialog.call_id == original_wire_id
        assert state.client.dialog.local_rtp_port == original_audio_port == audio_leg.local_port
        assert state.endpoint.endpoint_id not in original_session.endpoint_claims
        assert recipient.endpoint_id in original_session.endpoint_claims
        assert not state.peer.events[wire_start:]
        assert relation.accept_video is accept_video
        if not accept_video:
            assert relation.send_camera is False
            assert current_video(state) is None
            assert component.frames.direction == "inactive"
            assert descriptor["video_receive_authorized"] is False
            assert descriptor["camera_send_authorized"] is False
            from custom_components.voip_stack.ha.services import service_handlers as voip_stack
            state.lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)
            await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
                "device_id": recipient.device_id, "send_video": False}, blocking=True, context=state.context)
            assert current_video(state) is None
            await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
                "device_id": recipient.device_id, "send_video": True}, blocking=True, context=state.context)
            assert relation.accept_video is False and relation.send_camera is True
            video = current_video(state)
            assert video is not None and video.port.direction == "sendonly"
            assert not state.peer.events[wire_start:]
            await attach_recipient_video(state, recipient, video)
            await verify_browser_picture(state)
            with pytest.raises(TimeoutError):
                await verify_remote_picture(state)
            return
        assert relation.send_camera is send_video
        video = current_video(state)
        expected = "sendrecv" if send_video and accept_video else "sendonly" if send_video else "recvonly"
        assert video is not None and video.port.direction == expected
        assert component.codec.camera_send_enabled is send_video
        await attach_recipient_video(state, recipient, video)
        await verify_pcm_only(state)
        if send_video:
            await verify_browser_picture(state)
        if accept_video:
            await verify_remote_picture(state)
        else:
            with pytest.raises(TimeoutError):
                await verify_remote_picture(state)
        from custom_components.voip_stack.ha.services import service_handlers as voip_stack
        state.lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)
        both_off = state.encoding == "JPEG" and send_video and accept_video
        if both_off:
            from .retained_video_peer import remote_video_offer
            from custom_components.voip_stack.core import sdp
            from custom_components.voip_stack.ha.presentation.browser_phone_data import _browser_phone_store
            reply = await remote_video_offer(state, monkeypatch, enabled=False, sequence=57)
            (tmp_path / "remote-camera-off-response.sdp").write_bytes(reply.body)
            assert reply.status_code == 200, reply.body.decode()
            _host, _direction, sections = sdp.parse_media_sections(reply.body)
            assert next(section for section in sections if section["media"] == "video")["port"] == 0
            assert state.client.dialog.video_format is None
            assert not _browser_phone_store(state.lab.hass, recipient.endpoint_id)["video_negotiated"]
            await verify_pcm_only(state)
        for enabled in (False, True):
            before_invites = len(state.peer.phone.invites)
            await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
                "device_id": recipient.device_id, "send_video": enabled}, blocking=True, context=state.context)
            # Revoking consent never creates a new SIP capability negotiation.
            if not enabled:
                assert len(state.peer.phone.invites) == before_invites
            assert document_media(state) is descriptor
            assert native_relation(state) is relation
            assert state.audio.frame_audio is frame_port
            assert (audio_leg, audio_leg.sender, audio_leg.stream.lease,
                audio_leg.stream.rtp_socket, audio_leg.stream.rtcp_socket) == audio_identity
            assert (sip_media.video, stream.rtp_socket, stream.rtcp_socket, stream.lease) == video_identity
            assert not lease.released and audio_leg.stream.rtp_transport is transport
            assert state.client.dialog.remote_rtp_port == audio_leg.contract.remote_rtp_port
            assert state.client.dialog.send_format == audio_leg.contract.send_format
            assert state.client.dialog.recv_format == audio_leg.contract.recv_format
            assert component.codec.camera_send_enabled is enabled
            assert relation.accept_video is accept_video
            await verify_pcm_only(state)
            if both_off and not enabled:
                reply = await remote_video_offer(state, monkeypatch, enabled=True, sequence=58)
                (tmp_path / "remote-camera-on-response.sdp").write_bytes(reply.body)
                assert reply.status_code == 200, reply.body.decode()
                assert sdp.parse_video_sdp(reply.body)["media_port"] == stream.local_port
            if accept_video:
                await verify_remote_picture(state)
            if enabled:
                await verify_browser_picture(state)
            else:
                from .test_bridge_video_framerate_wire_ha import _jpeg_frame
                while True:
                    try:
                        state.peer.video_socket.recv(65535)
                    except BlockingIOError:
                        break
                if state.encoding == "H264":
                    from .test_browser_video_lifecycle import encoded_picture
                    frame = await asyncio.to_thread(encoded_picture, "H264", "red")
                else:
                    frame = await _jpeg_frame((8, 8))
                state.video_boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=struct.pack("!BBI", 1, 1, 1234000) + frame))
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(.1):
                        while True:
                            raw = await state.lab.hass.loop.sock_recv(state.peer.video_socket, 65535)
                            if len(raw) > 12 and raw[1] & 127 == state.client.dialog.video_format.payload_type:
                                raise AssertionError("The disabled browser camera reached the SIP peer")
        if both_off:
            await original_session.video_intent_lock.acquire()
            try:
                reply = await remote_video_offer(state, monkeypatch, enabled=True, sequence=59)
                assert reply.status_code == 491
            finally:
                original_session.video_intent_lock.release()
            await verify_pcm_only(state)
        await state.lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": recipient.device_id, "call_id": state.call_id}, blocking=True)
        await wait_until(lambda: not registry.sessions)
        assert not runtime.rtp_port_pool.snapshot().used_ports
        if both_off:
            # A stale gateway must not modify the next actual participation.
            # The HA cache is a renderer, so assigning a fake call_id there
            # cannot create the authority that this assertion is exercising.
            from custom_components.voip_stack.pbx.call.causes import TerminalReason
            with registry.state_operation():
                newer = registry.upsert("newer-browser-call", state="in_call",
                    owner='browser_phone', caller="New caller", callee=recipient.name,
                    endpoint_id=recipient.endpoint_id, source_endpoint_id=recipient.endpoint_id)
                registry.claim_endpoint(newer.call_id, recipient.endpoint_id, role="source")
                registry.observe_leg(newer.call_id, f"browser:{recipient.endpoint_id}",
                    kind=LegKind.BROWSER, role='browser_phone', projects_account=True, endpoint_id=recipient.endpoint_id,
                    state="in_call", generation=newer.generation)
            try:
                store = _browser_phone_store(state.lab.hass, recipient.endpoint_id)
                assert store["call_id"] == newer.call_id
                assert find_document_participant(newer, recipient.endpoint_id) is not None
                snapshot = dict(store)
                assert not relation.current
                with pytest.raises(RuntimeError, match="audio owner changed"):
                    relation._publish(component)
                assert store == snapshot
            finally:
                await registry.terminate_call_wait(newer.call_id,
                    reason=TerminalReason.COMPLETED, generation=newer.generation)
    finally:
        source_dialogs = []
        if state.role == "UAS":
            for server in state.server._dialog_endpoints():
                dialog = server.active_dialogs.get(state.call_id)
                if dialog is not None:
                    source_dialogs.append({"target": dialog.remote_target_uri, "remote_uri": dialog.remote_uri,
                        "address": dialog.addr, "source_port": state.peer.phone.transport.get_extra_info("sockname"),
                        "update_locked": dialog.update_lock.locked(), "media_locked": dialog.media_lock.locked()})
        pending = []
        for task in asyncio.all_tasks():
            chain, coroutine = [], task.get_coro()
            for _ in range(25):
                frame = getattr(coroutine, "cr_frame", None)
                if frame is not None:
                    chain.append(f"{frame.f_code.co_name}:{frame.f_lineno}")
                coroutine = getattr(coroutine, "cr_await", None)
                if coroutine is None:
                    break
            if any("reinvite" in name or "dialog_request" in name or "video_hold" in name for name in chain):
                pending.append({"task": task.get_name(), "stack": chain})
        (tmp_path / "retained-browser-transfer-wire.json").write_text(json.dumps({
            "offers": state.peer.events, "recipient": runtime.browser_phone_states.get(recipient.endpoint_id),
            "call_id": state.call_id, "pending": pending, "source_dialogs": source_dialogs,
            "requests": [{"method": item.method, "cseq": item.header("CSeq")} for item in state.peer.phone.requests],
        }, indent=2, default=str) + "\n")
        session = registry.get_session(state.call_id)
        if session is not None and session.live:
            controller = recipient if recipient.endpoint_id in session.endpoint_claims else state.endpoint
            await state.lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": controller.device_id, "call_id": state.call_id}, blocking=True)
        await wait_until(lambda: not registry.sessions)
        assert not runtime.rtp_port_pool.snapshot().used_ports
        await wait_until(lambda: not runtime.media.owners_for("audio") and not runtime.media.owners_for("video")
            and not runtime.media.sessions_for("audio") and not runtime.media.sessions_for("video"))
        assert not runtime.media.owners_for("audio") and not runtime.media.owners_for("video")
        assert not runtime.media.sessions_for("audio") and not runtime.media.sessions_for("video")


async def offer_transfer(state):
    recipient = PhoneEndpoint(endpoint_id="fault-video-browser", username="fault_video_browser",
        name="fault_video_browser", device_id="fault-video-browser-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf", "video"}))
    runtime = state.lab.runtime
    runtime.endpoints.register(recipient)
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.store import config_entry
    entity = er.async_get(state.lab.hass).async_get_or_create("event", "voip_stack", recipient.endpoint_id,
        config_entry=config_entry(state.lab.hass), suggested_object_id=recipient.username)
    switch = er.async_get(state.lab.hass).async_get_or_create("switch", "voip_stack", recipient.endpoint_id + "_camera",
        config_entry=config_entry(state.lab.hass), suggested_object_id=recipient.username + "_camera")
    runtime.endpoints.update(recipient.endpoint_id, entity_ids=(entity.entity_id, switch.entity_id))
    connect_browser(runtime, recipient.endpoint_id, document_id="transfer-video-owner",
        user_id=state.context.user_id)
    state.lab.roster.append(RosterEntry(recipient.username,
        metadata={"local_ha": True, "endpoint_id": recipient.endpoint_id}))
    runtime.directory.replace(state.lab.roster)
    task = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "transfer", {
        "device_id": state.endpoint.device_id, "call_id": state.call_id,
        "destination": recipient.username}, blocking=True, return_response=True, context=state.context))
    state.tasks.append(task)
    await wait_until(lambda: runtime.browser_phone_states.get(recipient.endpoint_id, {}).get("state") == "ringing")
    return recipient, task


def hold_committed_source_answer(state, fault):
    """Stop the retained SIP driver's answer inside its Call-owned completion."""
    source = state.source_leg.driver
    answer = type(source).answer
    entered = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def hold(driver, **kwargs):
        if driver is source:
            entered.set_result(asyncio.current_task())
            await release.wait()
        return await answer(driver, **kwargs)

    fault.setattr(type(source), "answer", hold)
    return entered, release


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
async def test_cancel_after_transfer_commit_keeps_recipient_media(source_call, monkeypatch, caplog):
    state = source_call
    session = state.lab.calls.get_session(state.call_id)
    dialog = state.client.dialog
    audio, video = state.source_leg.media.audio, state.source_leg.media.video
    sockets = (audio.stream.rtp_socket, audio.stream.rtcp_socket, video.rtp_socket, video.rtcp_socket)
    offers = len(state.peer.phone.invites)
    ports = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    entered, release = hold_committed_source_answer(state, monkeypatch)
    recipient, transfer = await offer_transfer(state)
    answer = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": True,
        "accept_video": True}, blocking=True, context=state.context))
    state.tasks.append(answer)
    try:
        state.audio, state.boundary = await attach_recipient_audio(state, recipient, command=answer)
        worker = await asyncio.wait_for(entered, 2)
        assert worker in session.tasks
        assert recipient.endpoint_id in session.endpoint_claims
        assert state.endpoint.endpoint_id not in session.endpoint_claims
        assert not transfer.done()
        transfer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(transfer, 2)
        assert not worker.done()
    finally:
        release.set()
    await asyncio.wait_for(asyncio.shield(worker), 2)
    await answer
    assert session.live and session.control.application is None
    assert document_participant(state).driver.current()
    current = state.client.dialog
    assert (current.call_id, current.local_rtp_port, current.local_video_rtp_port) == (
        dialog.call_id, dialog.local_rtp_port, dialog.local_video_rtp_port)
    assert state.source_leg.media.audio is audio and state.source_leg.media.video is video
    assert (audio.stream.rtp_socket, audio.stream.rtcp_socket, video.rtp_socket, video.rtcp_socket) == sockets
    assert len(state.peer.phone.invites) == offers
    assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == ports
    assert not any(request.method == "BYE" for request in state.peer.phone.requests)
    await wait_until(lambda: current_video(state) is not None)
    state.video = current_video(state)
    await attach_recipient_video(state, recipient, state.video)
    await verify_browser_picture(state)
    await verify_remote_picture(state)
    assert not any(record.name == "custom_components.voip_stack.pbx.dial.dial_attempt"
                   and record.levelname == "ERROR" for record in caplog.records)


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("failure", ["install", "reject", "decline", "cancel_ringing", "cancel", "cancel_twice",
    "activate", "flush", "claim"])
async def test_failed_gateway_transfer_restores_original_wire_media_and_budget(source_call, monkeypatch, failure, tmp_path):
    from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
    from custom_components.voip_stack.drivers.ws.document_connections import PreparedDocumentEndpoint
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection

    state = source_call
    registry, runtime = state.lab.calls, state.lab.runtime
    await verify_browser_picture(state)
    original_media = document_media(state)
    original_relation = native_relation(state)
    source_audio = state.source_leg.media.audio
    source_video = state.source_leg.media.video
    identity = (source_audio, source_audio.sender, source_audio.receiver, source_audio.encoder,
        source_audio.attachment, source_audio.stream.rtp_transport, source_audio.stream.rtp_socket,
        source_audio.stream.rtcp_socket, source_audio.stream.lease, source_video,
        source_video.attachment, source_video.rtp_socket, source_video.rtcp_socket, source_video.lease)
    original_ports = set(runtime.rtp_port_pool.snapshot().used_ports)
    original_video_port = state.client.dialog.local_video_rtp_port
    original_offer_count = len(state.peer.phone.invites)
    session = registry.get_session(state.call_id)
    original_parties = (session.caller, session.callee)
    original_clock = (session.event_context.connected_at, session.event_context.connected_at_epoch)
    seen, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    rollback_started = asyncio.Event()
    if failure == "install":
        own_resource = registry.own_resource
        def install(call_id, name, value, *args, **kwargs):
            result = own_resource(call_id, name, value, *args, **kwargs)
            if name.startswith("softphone_media_endpoint:fault-video-browser:"):
                seen.set()
                raise ValueError("injected document descriptor publication failure")
            return result
        monkeypatch.setattr(registry, "own_resource", install)
    elif failure in {"reject", "cancel", "cancel_twice"}:
        native_prepare = PcmDuplexConnection.prepare
        async def prepare(connection, *args, **kwargs):
            result = await native_prepare(connection, *args, **kwargs)
            seen.set()
            if failure == "reject":
                raise RuntimeError("injected destination connection rejection")
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return result
        monkeypatch.setattr(PcmDuplexConnection, "prepare", prepare)
        if failure == "cancel_twice":
            native_rollback = PcmDuplexConnection.rollback
            async def rollback(connection):
                rollback_started.set()
                await release.wait()
                await native_rollback(connection)
            monkeypatch.setattr(PcmDuplexConnection, "rollback", rollback)
    elif failure == "activate":
        activate = PcmDuplexConnection.activate
        def fail_activation(connection):
            activate(connection)
            seen.set()
            raise RuntimeError("injected common connection activation failure")
        monkeypatch.setattr(PcmDuplexConnection, "activate", fail_activation)
    elif failure == "flush":
        flush = MediaConnection.flush
        def fail_flush(connection):
            flush(connection)
            if any(isinstance(getattr(item, "owner", None), PcmDuplexConnection) for item in connection.prepared):
                seen.set()
                raise RuntimeError("injected common connection flush failure")
        monkeypatch.setattr(MediaConnection, "flush", fail_flush)
    elif failure == "claim":
        native_adopt = PreparedDocumentEndpoint.adopt_connection
        def refuse_claim(endpoint, receipt):
            native_adopt(endpoint, receipt)
            seen.set()
            raise RuntimeError("injected document claim publication failure")
        monkeypatch.setattr(PreparedDocumentEndpoint, "adopt_connection", refuse_claim)
    recipient, transfer = await offer_transfer(state)
    answer = None
    try:
        if failure == "decline":
            await state.lab.hass.services.async_call("voip_stack", "decline", {
                "device_id": recipient.device_id, "call_id": state.call_id}, blocking=True, context=state.context)
        elif failure == "cancel_ringing":
            transfer.cancel()
        else:
            answer = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": recipient.device_id, "call_id": state.call_id,
                "media_client_id": "transfer-video-owner", "send_video": True,
                "accept_video": True}, blocking=True, context=state.context))
            state.tasks.append(answer)
            if failure != "install":
                await attach_recipient_audio(state, recipient, command=answer)
            if failure in {"cancel", "cancel_twice"}:
                await asyncio.wait_for(seen.wait(), 2)
                transfer.cancel()
                await asyncio.wait_for(cancelled.wait(), 2)
                if failure == "cancel_twice":
                    await asyncio.wait_for(rollback_started.wait(), 2)
                    assert not transfer.done()
                    transfer.cancel()
                release.set()
        if failure.startswith("cancel"):
            with pytest.raises(asyncio.CancelledError):
                await transfer
        else:
            result = await asyncio.wait_for(transfer, 4)
            assert not result["success"], result
        if answer is not None:
            from homeassistant.exceptions import ServiceValidationError
            rejected = (await asyncio.gather(answer, return_exceptions=True))[0]
            assert isinstance(rejected, (ServiceValidationError, asyncio.CancelledError)), rejected
        if failure not in {"decline", "cancel_ringing"}:
            assert seen.is_set(), "The injected failure must cross the actual native preparation"
        assert registry.get_session(state.call_id) is session and session.live
        assert session.state == "in_call" and session.control.application is None
        assert document_participant(state).driver.current()
        assert (session.caller, session.callee) == original_parties
        assert (session.event_context.connected_at, session.event_context.connected_at_epoch) == original_clock
        assert document_media(state) is original_media and native_relation(state) is original_relation
        assert (state.source_leg.media.audio, source_audio.sender, source_audio.receiver, source_audio.encoder,
            source_audio.attachment, source_audio.stream.rtp_transport, source_audio.stream.rtp_socket,
            source_audio.stream.rtcp_socket, source_audio.stream.lease, state.source_leg.media.video,
            source_video.attachment, source_video.rtp_socket, source_video.rtcp_socket, source_video.lease) == identity
        assert state.endpoint.endpoint_id in session.endpoint_claims
        assert recipient.endpoint_id not in session.endpoint_claims
        assert not runtime.endpoints.require(recipient.endpoint_id).active_call_id
        assert set(runtime.rtp_port_pool.snapshot().used_ports) == original_ports
        assert state.client.dialog.local_video_rtp_port == original_video_port
        assert len(state.peer.phone.invites) == original_offer_count
        assert state.peer.direction == "sendrecv"
        assert not any(request.method == "BYE" for request in state.peer.phone.requests)
        await verify_browser_picture(state)
    finally:
        release.set()
        (tmp_path / "failed-gateway-transfer-wire.json").write_text(json.dumps({
            "failure": failure, "offers": state.peer.events, "session_owner": session.owner,
            "ports": sorted(runtime.rtp_port_pool.snapshot().used_ports),
        }, indent=2, default=str) + "\n")


@pytest.mark.parametrize("source_call", [("UAC", "JPEG")], indirect=True)
async def test_obsolete_gateway_answer_preserves_replacement_owner(source_call, monkeypatch, tmp_path):
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
    from custom_components.voip_stack.drivers.ws.participants import DocumentRelease
    from custom_components.voip_stack.pbx.bridge.connection import publish_conversation

    state = source_call
    registry, session = state.lab.calls, state.lab.calls.get_session(state.call_id)
    source_media = document_media(state)
    document_driver = document_participant(state).driver
    retained_audio = state.source_leg.media.audio
    entered, release = asyncio.Event(), asyncio.Event()
    native_prepare = PcmDuplexConnection.prepare

    async def prepare(control, *args, **kwargs):
        result = await native_prepare(control, *args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(PcmDuplexConnection, "prepare", prepare)
    recipient, transfer = await offer_transfer(state)
    answer = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": True,
        "accept_video": True}, blocking=True, context=state.context))
    state.tasks.append(answer)
    await attach_recipient_audio(state, recipient, command=answer)
    await asyncio.wait_for(entered.wait(), 2)
    successor_media = dict(source_media)
    successor = PcmDuplexConnection(session,
        retained_audio, state.audio.frame_audio)
    successor.bind_participants(state.source_leg.driver, document_driver)
    await native_prepare(successor)
    previous_connection = registry.resource_for(state.call_id, "relay")
    previous_control = session.control
    descriptor_name = f"softphone_media_endpoint:{state.endpoint.endpoint_id}:{state.call_id}"

    def publish_successor(connection):
        registry.release_resource(state.call_id, descriptor_name, value=source_media)
        registry.own_resource(state.call_id, descriptor_name, successor_media, None,
            generation=session.generation)
        publish_conversation(session, state.source_leg.driver, document_driver, connection,
            connected_party="Successor")
        session.install_conversation_control("successor")
        session.update_participants(endpoint_id=state.endpoint.endpoint_id)
        session.update_metadata(marker="preserve")
        assert DocumentRelease.capture(session.state_runtime.endpoint_claim_receipt(session.call_id, recipient.endpoint_id)).release(TerminalReason.CANCELLED)
        session.add_resource("test_superseded_connection", previous_connection,
            lambda _reason: previous_connection.stop())

    with SessionHandoff(registry, session):
        successor.commit(commit_owner=publish_successor)
    successor_control = session.control
    assert successor_control is not previous_control
    assert recipient.endpoint_id not in session.endpoint_claims
    identity = (retained_audio, retained_audio.sender, retained_audio.encoder,
        retained_audio.receiver, retained_audio.attachment, retained_audio.stream.rtp_socket.fileno())
    wire_before = len(state.peer.phone.invites)
    release.set()
    result = await asyncio.wait_for(transfer, 3)
    (tmp_path / "obsolete-gateway-wire.json").write_text(json.dumps({
        "offers": state.peer.events, "result": result, "owner": session.owner,
    }, indent=2, default=str) + "\n")
    assert not result["success"]
    from homeassistant.exceptions import ServiceValidationError
    with pytest.raises(ServiceValidationError):
        await answer
    assert len(state.peer.phone.invites) == wire_before
    assert session.live and session.owner == "successor" and session.callee == "Successor"
    assert registry.resource_for(state.call_id, "relay") is successor
    assert document_media(state) is successor_media
    assert session.control is successor_control
    assert session.participants.endpoint_id == state.endpoint.endpoint_id and session.metadata["marker"] == "preserve"
    assert successor.connected
    assert (retained_audio, retained_audio.sender, retained_audio.encoder,
        retained_audio.receiver, retained_audio.attachment, retained_audio.stream.rtp_socket.fileno()) == identity
    assert recipient.endpoint_id not in session.endpoint_claims
    await verify_pcm_only(state)

@pytest.mark.parametrize("source_call", [("UAC", "JPEG")], indirect=True)
async def test_local_gateway_camera_offer_adopts_accepted_audio_endpoint(source_call, monkeypatch, tmp_path):
    """An independent 200 moves audio; browser PCM must reach it before learning."""
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
    from custom_components.voip_stack.core import rtp, sdp, sip
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from homeassistant.config_entries import ConfigSubentry
    from .sip_peer_sockets import bind_media_pair

    state = source_call
    registry = state.lab.calls
    receive = state.peer.phone.datagram_received

    def dispatch(raw, address):
        request = sip.parse_message(raw)
        if request.method in {"INFO", "UPDATE"}:
            state.peer.phone.requests.append(request)
            state.peer.phone.respond(request, address, 200)
        else:
            receive(raw, address)

    monkeypatch.setattr(state.peer.phone, "datagram_received", dispatch)
    recipient, transfer = await offer_transfer(state)
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title=recipient.name, unique_id="phone:" + recipient.endpoint_id,
        data={"endpoint_id": recipient.endpoint_id, "kind": "browser", "name": recipient.name,
            "username": recipient.username, "video_enabled": True}))
    answer = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": True,
        "accept_video": True}, blocking=True, context=state.context))
    state.tasks.append(answer)
    state.audio, state.boundary = await attach_recipient_audio(state, recipient, command=answer)
    _retained_audio = state.audio
    await answer
    assert (await transfer)["success"]
    video = current_video(state)
    await attach_recipient_video(state, recipient, video)
    await verify_browser_picture(state)
    await verify_remote_picture(state)
    descriptor, _retained_relay = document_media(state), registry.resource_for(state.call_id, "relay")
    audio_leg = state.source_leg.media.audio
    _initial_invite, initial_transport, initial_clock = state.client.dialog, audio_leg.stream.rtp_transport, state.audio.frame_audio
    initial_lease = audio_leg.stream.lease
    original_audio_port = state.peer.phone.rtp_socket.getsockname()[1]
    new_audio, new_rtcp = bind_media_pair()
    new_port = new_audio.getsockname()[1]
    responses = []
    respond = state.peer.phone.respond

    def moved_answer(request, address, status, body=b""):
        if request.method == "INVITE" and status == 200 and body:
            body = body.replace(f"m=audio {original_audio_port} ".encode(), f"m=audio {new_port} ".encode())
            body = body.replace(b"a=ptime:10\r\n", b"a=ptime:10\r\na=maxptime:10\r\n")
            responses.append({"cseq": request.header("CSeq"), "sdp": body.decode()})
        respond(request, address, status, body)

    monkeypatch.setattr(state.peer.phone, "respond", moved_answer)
    state.lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)
    try:
        # OFF only gates the browser sender. The peer then authors a real
        # send-only contract, so ON needs a legitimate capability upgrade.
        # Its independent 200 is free to change the complete audio answer.
        offers_before = len(state.peer.events)
        await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
            "device_id": recipient.device_id, "send_video": False}, blocking=True)
        assert len(state.peer.events) == offers_before and not responses
        from .retained_video_peer import remote_video_offer
        reply = await remote_video_offer(state, monkeypatch, enabled=True,
            direction="sendonly", sequence=210)
        assert reply.status_code == 200
        assert not sdp.remote_can_receive(state.client.dialog.video_format)
        for enabled in (True, False, True):
            await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
                "device_id": recipient.device_id, "send_video": enabled}, blocking=True)
            accepted = state.client.dialog
            assert accepted.remote_rtp_port == new_port
            # The answer's ptime/maxptime constrain HA transmission toward
            # the peer; HA's independently offered receive quantum remains.
            assert accepted.send_format.frame_ms == accepted.send_format.max_frame_ms == 10
            assert document_media(state) is descriptor
            assert audio_leg.stream.lease is initial_lease and not initial_lease.released
            assert audio_leg.contract.remote_rtp_port == new_port
            assert state.client.dialog.remote_rtp_port == new_port
            assert audio_leg.stream.rtp_transport is initial_transport and state.audio.frame_audio is initial_clock
            # Send browser microphone first. No RTP from the new source port
            # has been sent, so symmetric RTP cannot repair a stale destination.
            capture = parse_audio_format_token(state.boundary.json[0]["tx_format"])
            for _ in range(12):
                state.boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=encode_audio_frame(struct.pack(f"<{capture.nominal_frame_samples}h",
                        *([-2345] * capture.nominal_frame_samples)))))
                await asyncio.sleep(capture.frame_ms / 1000)
            async with asyncio.timeout(.5):
                while True:
                    packet = rtp.parse_packet(await state.lab.hass.loop.sock_recv(new_audio, 65535))
                    samples = struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)
                    if samples and abs(sum(samples) / len(samples) + 2345) < 20:
                        assert len(packet.payload) == accepted.send_format.audio_format.nominal_frame_bytes
                        break
            # The independent peer now transmits on that same accepted pair.
            while not state.boundary.audio.empty():
                state.boundary.audio.get_nowait()
            count = accepted.recv_format.audio_format.nominal_frame_samples
            for _ in range(8):
                sequence = state.media_sequence
                packet = rtp.RtpPacket(accepted.recv_format.payload_type, sequence,
                    sequence * count, 0x1111, struct.pack(f"!{count}h", *([3456] * count)))
                await state.lab.hass.loop.sock_sendto(new_audio, rtp.build_packet(packet), ("127.0.0.1", state.source_leg.media.audio.local_port))
                state.media_sequence += 1
                await asyncio.sleep(.01)
            async with asyncio.timeout(2):
                while True:
                    raw = decode_audio_frame(await state.boundary.audio.get())
                    samples = struct.unpack(f"<{len(raw)//2}h", raw)
                    if samples and abs(sum(samples) / len(samples) - 3456) < 20:
                        break
        assert len(responses) == 1
    finally:
        (tmp_path / "local-camera-accepted-audio-delta.json").write_text(json.dumps({
            "responses": responses, "original_audio_port": original_audio_port, "accepted_audio_port": new_port,
            "dialog_audio_port": state.client.dialog.remote_rtp_port if state.client.dialog is not None else None,
            "relay_audio_port": state.source_leg.media.audio.contract.remote_rtp_port, "old_peer_received_packets": state.peer.phone.audio.qsize(),
            "relay_send_format": str(state.source_leg.media.audio.contract.send_format),
            "dialog_send_format": str(state.client.dialog.send_format) if state.client.dialog is not None else None,
        }, indent=2) + "\n")
        new_audio.close()
        new_rtcp.close()


@pytest.mark.parametrize("source_call", [("UAC", "AUDIO")], indirect=True)
async def test_audio_only_source_transfer_camera_on_keeps_pcm_after_browser_reconnect(source_call, monkeypatch, tmp_path):
    """A standard video addition cannot replace the browser's audio gateway."""
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
    from custom_components.voip_stack.core import rtp, sip
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from homeassistant.config_entries import ConfigSubentry

    state = source_call
    runtime, registry = state.lab.runtime, state.lab.calls
    assert state.client.dialog.video_format is None
    await verify_pcm_only(state)
    receive = state.peer.phone.datagram_received

    def dispatch(raw, address):
        request = sip.parse_message(raw)
        if request.method in {"INFO", "UPDATE"}:
            state.peer.phone.requests.append(request)
            state.peer.phone.respond(request, address, 200)
        else:
            receive(raw, address)

    monkeypatch.setattr(state.peer.phone, "datagram_received", dispatch)
    recipient, transfer = await offer_transfer(state)
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title=recipient.name, unique_id="phone:" + recipient.endpoint_id,
        data={"endpoint_id": recipient.endpoint_id, "kind": "browser", "name": recipient.name,
            "username": recipient.username, "video_enabled": True}))
    answer = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": False,
        "accept_video": True}, blocking=True, context=state.context))
    state.tasks.append(answer)
    state.audio, state.boundary = await attach_recipient_audio(state, recipient, command=answer)
    _retained_audio_901 = state.audio
    await answer
    assert (await transfer)["success"]
    await verify_pcm_only(state)
    _retained_descriptor = document_media(state)
    _retained_relay_906 = registry.resource_for(state.call_id, "relay")
    original = state.client.dialog
    state.lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)
    reconnected = None
    try:
        await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
            "device_id": recipient.device_id, "send_video": True}, blocking=True)
        assert state.client.dialog.video_format is not None
        # A real disconnect/reconnect must resolve the same canonical media
        # contract. Keeping only the already-created WS object can hide drift.
        state.boundary.force_close()
        await wait_until(lambda: (state.call_id, recipient.endpoint_id) not in runtime.media.sessions_for("audio")
            and f"{recipient.endpoint_id}|{state.call_id}" not in runtime.media.owners_for("audio"))
        reconnected, state.boundary = await attach_recipient_audio(state, recipient)
        assert reconnected.frame_audio is state.audio.frame_audio
        state.audio = reconnected
        wire = state.client.dialog.recv_format
        count = wire.audio_format.nominal_frame_samples
        for _ in range(12):
            sequence = state.media_sequence
            packet = rtp.RtpPacket(wire.payload_type, sequence, sequence * count, 0x1111,
                struct.pack(f"!{count}h", *([3456] * count)))
            await state.lab.hass.loop.sock_sendto(state.peer.phone.rtp_socket, rtp.build_packet(packet),
                ("127.0.0.1", state.source_leg.media.audio.local_port))
            state.media_sequence += 1
            await asyncio.sleep(wire.frame_ms / 1000)
        async with asyncio.timeout(1):
            while True:
                raw = decode_audio_frame(await state.boundary.audio.get())
                samples = struct.unpack(f"<{len(raw)//2}h", raw)
                if samples and abs(sum(samples) / len(samples) - 3456) < 20:
                    break
        assert state.client.dialog.remote_rtp_port == original.remote_rtp_port
        assert state.client.dialog.recv_format == original.recv_format
    finally:
        (tmp_path / "audio-only-source-camera-addition.json").write_text(json.dumps({
            "before_audio_port": original.remote_rtp_port, "after_audio_port": state.client.dialog.remote_rtp_port,
            "sip_leg_local_port": state.source_leg.media.audio.local_port,
            "before_recv_format": str(original.recv_format), "after_recv_format": str(state.client.dialog.recv_format),
            "reconnected_remote_port": getattr(reconnected, "remote_rtp_port", None),
            "reconnected_recv_format": str(getattr(reconnected, "recv_format", None)),
        }, indent=2) + "\n")
