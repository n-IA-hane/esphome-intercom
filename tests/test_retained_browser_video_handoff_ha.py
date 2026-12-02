"""A browser transfer answer keeps the retained SIP source's real video."""

import asyncio
from io import BytesIO
import json
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack import audio_ws_view, video_ws_view
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner, async_release_media_owner
from .test_owned_video_hold_sequence_ha import (
    BrowserBoundary, lab as lab,
    custom_integrations as custom_integrations, verify_browser_media, wait_until,
)
from .retained_video_peer import retained_source_call
from .test_parked_camera_resume_ha import verify_pcm_only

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
    from custom_components.voip_stack.media_ws_session import async_media_websocket_session
    state.video_boundary = BrowserBoundary()
    video_ws_view._bind_video_stream(state.lab.hass, video)

    async def run_video():
        video_owner = MediaWebSocketOwner(websocket=state.video_boundary, client_id="transfer-video-owner")
        async with async_media_websocket_session(state.lab.runtime.media, state.lab.calls, state.call_id,
                recipient.endpoint_id, video_owner, channel="video", timeout=2,
                shutdown_event=None, pin_client_identity=True, local_bridge=None,
                publish_state=lambda: None):
            await video_ws_view._run_video_session(state.lab.hass, state.video_boundary, video,
                endpoint_id=recipient.endpoint_id)

    state.tasks.append(asyncio.create_task(run_video()))
    await asyncio.wait_for(state.video_boundary.ready.wait(), 2)


async def attach_recipient_audio(state, recipient, *, ready=True, client_id="transfer-video-owner"):
    runtime, registry = state.lab.runtime, state.lab.calls
    audio = audio_ws_view._active_softphone_media_session(state.lab.hass, recipient.endpoint_id)
    assert audio is not None
    boundary = BrowserBoundary()
    owner_key = f"{recipient.endpoint_id}|{state.call_id}"
    owner = MediaWebSocketOwner(websocket=boundary, client_id=client_id)
    runtime.media.owners_for("audio")[owner_key] = owner
    playback = registry.resource_for(state.call_id, "browser_playback")
    if playback is not None:
        playback.attach(boundary)

    async def run_browser():
        try:
            await audio_ws_view._run_audio_session(state.lab.hass, boundary, audio,
                endpoint_id=recipient.endpoint_id, playback=playback,
                handoff_requested=owner.handoff_requested)
        finally:
            if playback is not None:
                playback.detach(boundary)
            await async_release_media_owner(runtime.media.owners_for("audio"),
                runtime.media.owner_lock_for("audio"), owner_key, owner)

    state.tasks.append(asyncio.create_task(run_browser()))
    await asyncio.wait_for(boundary.ready.wait(), 2)
    if ready:
        boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"audio_ready"}'))
    return audio, boundary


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
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.store import config_entry
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title=recipient.name, unique_id="phone:" + recipient.endpoint_id,
        data={"endpoint_id": recipient.endpoint_id, "kind": "browser", "name": recipient.name,
            "username": recipient.username, "video_enabled": True}))
    runtime.softphone_presence[recipient.endpoint_id] = 1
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
        "destination": recipient.username}, blocking=True, return_response=True))
    state.tasks.append(transfer)
    try:
        await wait_until(lambda: runtime.softphones.get(recipient.endpoint_id, {}).get("state") == "ringing")
        await state.lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": recipient.device_id, "call_id": state.call_id,
            "media_client_id": "transfer-video-owner", "send_video": send_video, "accept_video": accept_video,
        }, blocking=True)
        await wait_until(lambda: registry.resource_for(state.call_id,
            f"softphone_media_endpoint:{recipient.endpoint_id}") is not None or transfer.done())
        if transfer.done():
            assert (await transfer)["success"], await transfer
        staged_descriptor = registry.resource_for(state.call_id, f"softphone_media_endpoint:{recipient.endpoint_id}")
        audio, state.boundary = await attach_recipient_audio(state, recipient)
        result = await asyncio.wait_for(transfer, 8)
        assert result["success"], result
        assert registry.get_session(state.call_id) is original_session
        assert registry.resource_for(state.call_id, "softphone_media") is staged_descriptor
        assert (original_session.event_context.connected_at, original_session.event_context.connected_at_epoch) == original_clock
        assert original_session.owner == "ha_softphone" and original_session.live
        assert state.client.dialog.call_id == original_wire_id
        assert state.client.dialog.local_rtp_port == original_audio_port
        assert registry.resource_for(state.call_id, "relay").audio_leg.local_port == original_audio_port
        assert state.endpoint.endpoint_id not in original_session.endpoint_claims
        assert recipient.endpoint_id in original_session.endpoint_claims
        # Prove the transfer itself and independent decoded PCM before video.
        await verify_pcm_only(state)
        offers = state.peer.events[wire_start:]
        video = video_ws_view._active_video_session(state.lab.hass, recipient.endpoint_id)
        from custom_components import voip_stack
        state.lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)
        if not accept_video:
            assert video is None
            assert not offers  # Hold consumes the existing leg without a SIP re-offer.
            assert staged_descriptor["gateway_video"].hold.current
            assert staged_descriptor["video_receive_allowed"] is False
            assert staged_descriptor["camera_send_authorized"] is False
            assert staged_descriptor["local_video_rtp_port"] == 0
            await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
                "device_id": recipient.device_id, "send_video": False}, blocking=True)
            assert video_ws_view._active_video_session(state.lab.hass, recipient.endpoint_id) is None
            await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
                "device_id": recipient.device_id, "send_video": True}, blocking=True)
            assert staged_descriptor["video_receive_allowed"] is False
            video = video_ws_view._active_video_session(state.lab.hass, recipient.endpoint_id)
            assert video is not None and video.local_direction == "sendonly"
            await attach_recipient_video(state, recipient, video)
            await verify_browser_picture(state)
            with pytest.raises(TimeoutError):
                await verify_remote_picture(state)
            return
        assert video is not None, {
            "answer": {"send_video": True, "accept_video": True},
            "offers": offers, "recipient": runtime.softphones.get(recipient.endpoint_id),
        }
        assert state.peer.direction == "sendrecv"
        assert video.camera_send_enabled is send_video
        assert video.local_direction == ("sendrecv" if send_video else "recvonly")
        # The existing shared media boundary must also deliver an actual frame.
        await attach_recipient_video(state, recipient, video)
        if send_video:
            await verify_browser_picture(state)
        await verify_remote_picture(state)
        descriptor = registry.resource_for(state.call_id, "softphone_media")
        original_invite, lease = descriptor["invite"], descriptor["video_stream"].lease
        original_transport, audio_clock = audio.audio_leg.stream.rtp_transport, audio.rtp_source
        current_video = runtime.media.sessions_for("video")[(state.call_id, recipient.endpoint_id)]
        both_off = state.encoding == "JPEG" and send_video
        if both_off:
            from .retained_video_peer import remote_video_offer
            reply = await remote_video_offer(state, monkeypatch, enabled=False, sequence=57)
            (tmp_path / "remote-camera-off-response.sdp").write_bytes(reply.body)
            assert reply.status_code == 200, reply.body.decode()
            from custom_components.voip_stack.core import sdp
            from custom_components.voip_stack.browser_phone_data import _ha_softphone_store
            _host, _direction, sections = sdp.parse_media_sections(reply.body)
            assert next(section for section in sections if section["media"] == "video")["port"] == 0
            assert state.client.dialog.video_format is None and descriptor["invite"].video_format is None
            assert not _ha_softphone_store(state.lab.hass, recipient.endpoint_id)["video_negotiated"]
            await verify_pcm_only(state)
        for enabled in (False, True):
            before_invites = len(state.peer.phone.invites)
            await state.lab.hass.services.async_call("voip_stack", "set_send_video", {
                "device_id": recipient.device_id, "send_video": enabled}, blocking=True)
            if both_off and not enabled:
                assert len(state.peer.phone.invites) == before_invites
            assert registry.resource_for(state.call_id, "softphone_media") is descriptor
            assert descriptor["video_stream"].lease is lease and not lease.released
            assert audio.audio_leg.stream.rtp_transport is original_transport and audio.rtp_source is audio_clock
            assert descriptor["invite"].remote_rtp_port == original_invite.remote_rtp_port
            assert descriptor["invite"].send_format == descriptor["audio_leg"].contract.send_format
            assert descriptor["invite"].recv_format == descriptor["audio_leg"].contract.recv_format
            assert runtime.media.sessions_for("video")[(state.call_id, recipient.endpoint_id)] is current_video
            relay_video = registry.resource_for(state.call_id, "relay").video_relay
            assert relay_video.left.receive_state is not relay_video.right.receive_state
            assert current_video.camera_send_enabled is enabled
            await verify_pcm_only(state)
            if both_off and not enabled:
                reply = await remote_video_offer(state, monkeypatch, enabled=True, sequence=58)
                (tmp_path / "remote-camera-on-response.sdp").write_bytes(reply.body)
                assert reply.status_code == 200, reply.body.decode()
                assert sdp.parse_video_sdp(reply.body)["media_port"] == registry.resource_for(state.call_id, "relay").video_relay.left_port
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
        assert not runtime.rtp_port_pool["used"]
        if both_off:
            # A stale gateway must not modify the next actual participation.
            # The HA cache is a renderer, so assigning a fake call_id there
            # cannot create the authority that this assertion is exercising.
            from custom_components.voip_stack.fsm import TerminalReason
            with registry.state_operation():
                newer = registry.upsert("newer-browser-call", state="in_call",
                    owner="ha_softphone", caller="New caller", callee=recipient.name,
                    endpoint_id=recipient.endpoint_id, source_endpoint_id=recipient.endpoint_id)
                registry.claim_endpoint(newer.call_id, recipient.endpoint_id, role="source")
                registry.observe_leg(newer.call_id, f"browser:{recipient.endpoint_id}",
                    role="ha_softphone", endpoint_id=recipient.endpoint_id,
                    state="in_call", generation=newer.generation)
            try:
                store = _ha_softphone_store(state.lab.hass, recipient.endpoint_id)
                assert store["call_id"] == newer.call_id
                assert newer.browser_participant(recipient.endpoint_id) is not None
                snapshot = dict(store)
                descriptor["gateway_video"].publish()
                assert store == snapshot
            finally:
                await registry.terminate_call_wait(newer.call_id,
                    reason=TerminalReason.COMPLETED, generation=newer.generation)
    finally:
        source_dialogs = []
        if state.role == "UAS":
            for server in state.owned.server._dialog_endpoints():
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
            "offers": state.peer.events, "recipient": runtime.softphones.get(recipient.endpoint_id),
            "call_id": state.call_id, "pending": pending, "source_dialogs": source_dialogs,
            "requests": [{"method": item.method, "cseq": item.header("CSeq")} for item in state.peer.phone.requests],
        }, indent=2, default=str) + "\n")
        session = registry.get_session(state.call_id)
        if session is not None and session.live:
            controller = recipient if recipient.endpoint_id in session.endpoint_claims else state.endpoint
            await state.lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": controller.device_id, "call_id": state.call_id}, blocking=True)
        await wait_until(lambda: not registry.sessions)
        assert not runtime.rtp_port_pool["used"]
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
    runtime.softphone_presence[recipient.endpoint_id] = 1
    state.lab.roster.append(RosterEntry(recipient.username,
        metadata={"local_ha": True, "endpoint_id": recipient.endpoint_id}))
    runtime.directory.replace(state.lab.roster)
    task = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "transfer", {
        "device_id": state.endpoint.device_id, "call_id": state.call_id,
        "destination": recipient.username}, blocking=True, return_response=True))
    state.tasks.append(task)
    await wait_until(lambda: runtime.softphones.get(recipient.endpoint_id, {}).get("state") == "ringing")
    return recipient, task


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("failure", ["install", "reject", "decline", "cancel_ringing", "cancel", "cancel_twice",
    "activate", "flush", "claim"])
async def test_failed_gateway_transfer_restores_original_wire_media_and_budget(source_call, monkeypatch, failure, tmp_path):
    from custom_components.voip_stack.browser_gateway_video import BrowserGatewayVideo
    from custom_components.voip_stack.media_connections import DirectBrowserConnection

    state = source_call
    registry, runtime = state.lab.calls, state.lab.runtime
    await verify_browser_picture(state)
    original_media = registry.resource_for(state.call_id, "softphone_media")
    original_transport = state.audio.audio_leg.stream.rtp_transport
    original_ports = set(runtime.rtp_port_pool["used"])
    original_video_port = state.client.dialog.local_video_rtp_port
    original_offer_count = len(state.peer.phone.invites)
    session = registry.get_session(state.call_id)
    original_parties = (session.caller, session.callee)
    original_clock = (session.event_context.connected_at, session.event_context.connected_at_epoch)
    seen, pending = asyncio.Event(), []
    if failure == "install":
        def install(_self, _peer):
            raise ValueError("injected gateway descriptor failure")
        monkeypatch.setattr(BrowserGatewayVideo, "install", install)
    elif failure in {"reject", "cancel", "cancel_twice"}:
        native_prepare = DirectBrowserConnection.prepare
        release = asyncio.Event()
        async def prepare(connection, *args, **kwargs):
            result = await native_prepare(connection, *args, **kwargs)
            if connection.endpoint_id != "fault-video-browser":
                return result
            if failure == "reject":
                raise RuntimeError("injected destination connection rejection")
            pending.append(release.set)
            seen.set()
            await release.wait()
            return result
        monkeypatch.setattr(DirectBrowserConnection, "prepare", prepare)
    elif failure == "activate":
        from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay
        activate = SipVideoRtpRelay.activate
        def fail_activation(video):
            activate(video)
            raise RuntimeError("injected gateway video activation failure")
        monkeypatch.setattr(SipVideoRtpRelay, "activate", fail_activation)
    elif failure == "flush":
        from custom_components.voip_stack.media_leg import MediaConnection
        from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay
        flush = MediaConnection.flush
        def fail_flush(connection):
            flush(connection)
            if any(isinstance(getattr(item, "owner", None), SipVideoRtpRelay) for item in connection.prepared):
                raise RuntimeError("injected gateway flush failure")
        monkeypatch.setattr(MediaConnection, "flush", fail_flush)
    elif failure == "claim":
        transition = registry.transition
        refused = []
        def refuse_claim(*args, **kwargs):
            if kwargs.get("owner") == "ha_softphone" and kwargs.get("state") == "in_call" and not refused:
                refused.append(True)
                return None
            return transition(*args, **kwargs)
        monkeypatch.setattr(registry, "transition", refuse_claim)
    recipient, transfer = await offer_transfer(state)
    try:
        if failure == "decline":
            await state.lab.hass.services.async_call("voip_stack", "decline", {
                "device_id": recipient.device_id, "call_id": state.call_id}, blocking=True)
        elif failure == "cancel_ringing":
            transfer.cancel()
        else:
            await state.lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": recipient.device_id, "call_id": state.call_id,
                "media_client_id": "transfer-video-owner", "send_video": True, "accept_video": True}, blocking=True)
            if failure != "install":
                await wait_until(lambda: registry.resource_for(state.call_id,
                    f"softphone_media_endpoint:{recipient.endpoint_id}") is not None)
                await attach_recipient_audio(state, recipient)
            if failure in {"cancel", "cancel_twice"}:
                await asyncio.wait_for(seen.wait(), 2)
                transfer.cancel()
                await asyncio.sleep(0)
                if failure == "cancel_twice":
                    transfer.cancel()
                    await asyncio.sleep(0)
                pending[-1]()
        if failure.startswith("cancel"):
            with pytest.raises(asyncio.CancelledError):
                await transfer
        else:
            result = await asyncio.wait_for(transfer, 4)
            assert not result["success"], result
        assert registry.get_session(state.call_id) is session and session.live
        assert session.owner == "ha_softphone" and session.state == "in_call"
        assert (session.caller, session.callee) == original_parties
        assert (session.event_context.connected_at, session.event_context.connected_at_epoch) == original_clock
        assert registry.resource_for(state.call_id, "softphone_media") is original_media
        assert state.audio.audio_leg.stream.rtp_transport is original_transport
        assert state.endpoint.endpoint_id in session.endpoint_claims
        assert recipient.endpoint_id not in session.endpoint_claims
        assert not runtime.endpoints.require(recipient.endpoint_id).active_call_id
        assert set(runtime.rtp_port_pool["used"]) == original_ports
        assert state.client.dialog.local_video_rtp_port == original_video_port
        assert len(state.peer.phone.invites) == original_offer_count
        assert state.peer.direction == "sendrecv"
        assert not any(request.method == "BYE" for request in state.peer.phone.requests)
        await verify_browser_picture(state)
    finally:
        (tmp_path / "failed-gateway-transfer-wire.json").write_text(json.dumps({
            "failure": failure, "offers": state.peer.events, "session_owner": session.owner,
            "ports": sorted(runtime.rtp_port_pool["used"]),
        }, indent=2, default=str) + "\n")


@pytest.mark.parametrize("source_call", [("UAC", "JPEG")], indirect=True)
async def test_obsolete_gateway_answer_preserves_replacement_owner(source_call, monkeypatch, tmp_path):
    from custom_components.voip_stack.endpoint_session import SessionHandoff
    from custom_components.voip_stack.fsm import TerminalReason
    from custom_components.voip_stack.media_connections import DirectBrowserConnection
    from custom_components.voip_stack.participant_control import release_browser_participant

    state = source_call
    registry, session = state.lab.calls, state.lab.calls.get_session(state.call_id)
    entered, release = asyncio.Event(), asyncio.Event()
    native_prepare = DirectBrowserConnection.prepare

    async def prepare(control, *args, **kwargs):
        result = await native_prepare(control, *args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(DirectBrowserConnection, "prepare", prepare)
    recipient, transfer = await offer_transfer(state)
    await state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": True, "accept_video": True}, blocking=True)
    await wait_until(lambda: registry.resource_for(state.call_id,
        f"softphone_media_endpoint:{recipient.endpoint_id}") is not None)
    await attach_recipient_audio(state, recipient)
    await asyncio.wait_for(entered.wait(), 2)
    source_media = registry.resource_for(state.call_id, "softphone_media") or {
        "invite": state.owned.invite, "rtp_reservation": state.owned.reservation}
    successor_media = dict(source_media)
    successor = DirectBrowserConnection(state.lab.hass, state.owned.audio_leg,
        session_call_id=state.call_id, endpoint_id=state.endpoint.endpoint_id,
        active_session=state.audio)
    await native_prepare(successor)
    previous_connection = registry.resource_for(state.call_id, "relay")
    previous_control = session.control

    def publish_successor(_connection):
        registry.take_media(state.call_id)
        registry.attach_media(state.call_id, successor_media)
        if previous_connection is not None:
            registry.release_resource(state.call_id, f"relay:{state.call_id}", value=previous_connection)
        registry.transition(state.call_id, owner="successor", state="in_call", callee="Successor")
        session.update_metadata(endpoint_id=state.endpoint.endpoint_id, marker="preserve")
        # The new control chooses its participants. The obsolete preparation
        # is forbidden from releasing a claim after that cutover.
        assert release_browser_participant(state.lab.hass, session,
            endpoint_id=recipient.endpoint_id, cause=TerminalReason.CANCELLED)
        registry.attach_relay(state.call_id, successor)

    with SessionHandoff(registry, session):
        successor.commit(commit_owner=publish_successor)
    successor_control = session.control
    assert successor_control is not previous_control
    assert recipient.endpoint_id not in session.endpoint_claims
    retained_audio = state.owned.audio_leg
    identity = (retained_audio, retained_audio.sender, retained_audio.encoder,
        retained_audio.receiver, retained_audio.attachment, retained_audio.stream.rtp_socket.fileno())
    wire_before = len(state.peer.phone.invites)
    release.set()
    result = await asyncio.wait_for(transfer, 3)
    (tmp_path / "obsolete-gateway-wire.json").write_text(json.dumps({
        "offers": state.peer.events, "result": result, "owner": session.owner,
    }, indent=2, default=str) + "\n")
    assert not result["success"]
    assert len(state.peer.phone.invites) == wire_before
    assert session.live and session.owner == "successor" and session.callee == "Successor"
    assert registry.resource_for(state.call_id, "relay") is successor
    assert registry.resource_for(state.call_id, "softphone_media") is successor_media
    assert session.control is successor_control
    assert session.metadata["endpoint_id"] == state.endpoint.endpoint_id and session.metadata["marker"] == "preserve"
    assert successor.connected
    assert (retained_audio, retained_audio.sender, retained_audio.encoder,
        retained_audio.receiver, retained_audio.attachment, retained_audio.stream.rtp_socket.fileno()) == identity
    assert recipient.endpoint_id not in session.endpoint_claims
    await verify_pcm_only(state)

@pytest.mark.parametrize("source_call", [("UAC", "JPEG")], indirect=True)
async def test_local_gateway_camera_offer_adopts_accepted_audio_endpoint(source_call, monkeypatch, tmp_path):
    """An independent 200 moves audio; browser PCM must reach it before learning."""
    from custom_components import voip_stack
    from custom_components.voip_stack.audio_ws import decode_audio_frame, encode_audio_frame
    from custom_components.voip_stack.core import rtp, sdp, sip
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.store import config_entry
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
    await state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": True, "accept_video": True}, blocking=True)
    await wait_until(lambda: registry.resource_for(state.call_id,
        f"softphone_media_endpoint:{recipient.endpoint_id}") is not None)
    audio, state.boundary = await attach_recipient_audio(state, recipient)
    assert (await transfer)["success"]
    video = video_ws_view._active_video_session(state.lab.hass, recipient.endpoint_id)
    await attach_recipient_video(state, recipient, video)
    await verify_browser_picture(state)
    await verify_remote_picture(state)
    descriptor, relay = registry.resource_for(state.call_id, "softphone_media"), registry.resource_for(state.call_id, "relay")
    _initial_invite, initial_transport, initial_clock = descriptor["invite"], audio.audio_leg.stream.rtp_transport, audio.rtp_source
    initial_lease = audio.audio_leg.stream.lease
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
            assert registry.resource_for(state.call_id, "softphone_media") is descriptor
            assert audio.audio_leg.stream.lease is initial_lease and not initial_lease.released
            assert descriptor["audio_leg"].contract.remote_rtp_port == new_port
            assert descriptor["invite"].remote_rtp_port == new_port
            assert audio.audio_leg.stream.rtp_transport is initial_transport and audio.rtp_source is initial_clock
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
                await state.lab.hass.loop.sock_sendto(new_audio, rtp.build_packet(packet), ("127.0.0.1", relay.audio_leg.local_port))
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
            "relay_audio_port": relay.audio_leg.contract.remote_rtp_port, "old_peer_received_packets": state.peer.phone.audio.qsize(),
            "relay_send_format": str(relay.audio_leg.contract.send_format),
            "dialog_send_format": str(state.client.dialog.send_format) if state.client.dialog is not None else None,
        }, indent=2) + "\n")
        new_audio.close()
        new_rtcp.close()


@pytest.mark.parametrize("source_call", [("UAC", "AUDIO")], indirect=True)
async def test_audio_only_source_transfer_camera_on_keeps_pcm_after_browser_reconnect(source_call, monkeypatch, tmp_path):
    """A standard video addition cannot replace the browser's audio gateway."""
    from custom_components import voip_stack
    from custom_components.voip_stack.audio_ws import decode_audio_frame
    from custom_components.voip_stack.core import rtp, sip
    from custom_components.voip_stack.store import config_entry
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
    await state.lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": recipient.device_id, "call_id": state.call_id,
        "media_client_id": "transfer-video-owner", "send_video": False, "accept_video": True}, blocking=True)
    await wait_until(lambda: registry.resource_for(state.call_id,
        f"softphone_media_endpoint:{recipient.endpoint_id}") is not None)
    _audio, state.boundary = await attach_recipient_audio(state, recipient)
    assert (await transfer)["success"]
    await verify_pcm_only(state)
    descriptor = registry.resource_for(state.call_id, "softphone_media")
    relay = registry.resource_for(state.call_id, "relay")
    original = descriptor["invite"]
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
        wire = state.client.dialog.recv_format
        count = wire.audio_format.nominal_frame_samples
        for _ in range(12):
            sequence = state.media_sequence
            packet = rtp.RtpPacket(wire.payload_type, sequence, sequence * count, 0x1111,
                struct.pack(f"!{count}h", *([3456] * count)))
            await state.lab.hass.loop.sock_sendto(state.peer.phone.rtp_socket, rtp.build_packet(packet),
                ("127.0.0.1", relay.audio_leg.local_port))
            state.media_sequence += 1
            await asyncio.sleep(wire.frame_ms / 1000)
        async with asyncio.timeout(1):
            while True:
                raw = decode_audio_frame(await state.boundary.audio.get())
                samples = struct.unpack(f"<{len(raw)//2}h", raw)
                if samples and abs(sum(samples) / len(samples) - 3456) < 20:
                    break
        assert descriptor["invite"].remote_rtp_port == original.remote_rtp_port
        assert descriptor["invite"].recv_format == original.recv_format
    finally:
        (tmp_path / "audio-only-source-camera-addition.json").write_text(json.dumps({
            "before_audio_port": original.remote_rtp_port, "after_audio_port": descriptor["invite"].remote_rtp_port,
            "sip_leg_local_port": relay.audio_leg.local_port,
            "before_recv_format": str(original.recv_format), "after_recv_format": str(descriptor["invite"].recv_format),
            "reconnected_remote_port": getattr(reconnected, "remote_rtp_port", None),
            "reconnected_recv_format": str(getattr(reconnected, "recv_format", None)),
        }, indent=2) + "\n")
