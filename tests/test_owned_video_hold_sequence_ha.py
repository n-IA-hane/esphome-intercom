"""Video source acquisition uses owned SIP holds before changing its endpoint."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import asdict
import json
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack.ha.web import audio_ws_view, video_ws_view
from custom_components.voip_stack.ha.services import softphone_originate
from .browser_pcm_probe import verify_pcm_only
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.ha.configuration.store import config_entry
from .test_automation_originate_ha import lab as lab
from .test_browser_pcm_edge_ha import WebSocketBoundary
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


class HeldEndpointPeer:
    """Independent UDP UA: endpoint retarget is admitted only while held."""

    def __init__(self, phone):
        self.phone = phone
        self.video_port = 0
        self.direction = "inactive"
        self.events = []
        self.fail_retarget = False
        self.require_inactive_for_retarget = True
        self.block_retarget = False
        self.retarget_seen = asyncio.Event()
        self.pending = None
        from .sip_peer_sockets import bind_media_pair

        self.video_socket, self.video_rtcp_socket = bind_media_pair()

    def answer(self):
        request, remote = self.phone.last_request, self.phone.remote
        videos = sdp.parse_video_sdp(request.body)
        port = int(videos["media_port"]) if videos else 0
        direction = str(videos["direction"]) if videos else "inactive"
        moved = bool(self.video_port and port != self.video_port)
        status = 488 if moved and ((self.require_inactive_for_retarget and (self.direction != "inactive" or direction != "inactive")) or self.fail_retarget) else 200
        event = {"call_id": request.header("Call-ID"), "cseq": request.header("CSeq"),
            "video_port": port, "direction": direction, "status": status,
            "audio": request.body.split(b"m=video", 1)[0].decode(errors="replace")}
        self.events.append(event)
        if moved and self.direction == "inactive" and self.block_retarget:
            self.pending = lambda: self.finish(request, remote, port, direction, status)
            self.retarget_seen.set()
            return
        self.finish(request, remote, port, direction, status)

    def finish(self, request, remote, port, direction, status):
        if status != 200:
            headers = [(name, request.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
            self.phone.transport.sendto(sip.build_response(status, "Not Acceptable Here", headers), remote)
            return
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000 and fmt.channels == 1)
        peer_direction = sdp.local_direction_for_remote(direction)
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Held endpoint UA\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {self.phone.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
            f"a=rtpmap:{audio.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n"
            f"m=video {self.video_socket.getsockname()[1]} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na={peer_direction}\r\n")
        self.phone.payload_type = audio.payload_type
        self.phone.respond(request, remote, 200, body.encode())
        self.phone.answered.set()
        self.video_port, self.direction = port, direction


class BrowserBoundary(WebSocketBoundary):
    closed = False
    def force_close(self):
        self.closed = True
        self.messages.put_nowait(None)
    async def close(self, **_kwargs):
        self.force_close()

    def send_ready(self):
        self.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT,
            data='{"type":"audio_ready"}'))


async def verify_browser_media(state):
    """Independent signs and real JPEG prove both original browser media paths."""
    await verify_pcm_only(state)
    from .test_bridge_video_framerate_wire_ha import _jpeg_frame
    from custom_components.voip_stack.core.video_rtp import JpegDepacketizer, jpeg_dimensions
    jpeg = await _jpeg_frame((8, 8))
    state.video_boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
        data=struct.pack("!BBI", 1, 1, state.media_sequence * 10000) + jpeg))
    decoder = JpegDepacketizer()
    async with asyncio.timeout(2):
        while True:
            raw = await state.lab.hass.loop.sock_recv(state.peer.video_socket, 65535)
            if len(raw) < 12 or raw[1] & 0x7f != 26:
                continue
            picture = decoder.push(rtp.parse_packet(raw))
            if picture is not None:
                assert jpeg_dimensions(picture.data) == (8, 8)
                break


async def verify_picked_up_pcm(state):
    picker = state.lab.phones[1]
    await wait_until(lambda: state.lab.calls.resource_for(state.call_id, "relay").__class__.__name__ == "SipRtpRelay")
    source_format = state.client.dialog.recv_format
    for phone in (state.peer.phone, picker):
        while not phone.audio.empty():
            phone.audio.get_nowait()
    for outgoing, incoming, destination, payload_type, frames, sample in (
        (state.peer.phone, picker, state.client.dialog.local_rtp_port,
            source_format.payload_type, source_format.audio_format.nominal_frame_samples, 4567),
        (picker, state.peer.phone, int(sdp.parse_sdp(picker.last_request.body)["media_port"]),
            picker.payload_type, 160, -5678),
    ):
        payload = struct.pack(f"!{frames}h", *([sample] * frames))
        for index in range(4):
            sequence = state.media_sequence + index
            outgoing.rtp_socket.sendto(rtp.build_packet(rtp.RtpPacket(payload_type, sequence,
                sequence * frames, 0x1111 if outgoing is state.peer.phone else 0x2222, payload)),
                ("127.0.0.1", destination))
        async with asyncio.timeout(2):
            while True:
                raw, _time = await incoming.audio.get()
                packet = rtp.parse_packet(raw)
                if packet.payload and all(value == sample for value in struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)):
                    break


@pytest.fixture
async def source_call(lab, monkeypatch, tmp_path, request, hass_admin_user):
    from .retained_video_peer import retained_document_call
    async with retained_document_call(lab, monkeypatch, hass_admin_user,
            receive_video=getattr(request, "param", False)) as state:
        try:
            yield state
        finally:
            evidence = {"offers": state.peer.events, "requests": [{"method": request.method,
                "call_id": request.header("Call-ID"), "cseq": request.header("CSeq")}
                for request in state.peer.phone.requests]}
            (tmp_path / "permanent-video-hold-wire.json").write_text(json.dumps(evidence, indent=2) + "\n")



async def test_public_parking_keeps_the_retained_source_wire_and_media_owner(source_call, monkeypatch):
    state = source_call
    from .retained_video_peer import decline_picker_video
    declined_video = decline_picker_video(state.lab.phones[1], monkeypatch)
    await verify_browser_media(state)
    original_port = state.peer.video_port
    original_dialog = state.client.dialog
    owner = state.lab.calls.get_leg_media(state.call_id, original_dialog.call_id)
    original_video = owner.video
    identity = (original_video.rtp_socket, original_video.rtcp_socket,
        original_video.rtp_transport, original_video.rtcp_transport, original_video.lease)
    result = await state.lab.hass.services.async_call("voip_stack", "park",
        {"device_id": state.endpoint.device_id}, blocking=True, return_response=True)
    assert result["slot"] == "701" and result["call_id"] == state.call_id
    assert state.peer.events[1:] == []
    held = state.lab.calls.resource_for(state.call_id, "parking").media.video_hold
    assert held.current and held.stream is original_video
    assert (original_video.rtp_socket, original_video.rtcp_socket,
        original_video.rtp_transport, original_video.rtcp_transport, original_video.lease) == identity
    assert state.client.dialog is original_dialog and state.peer.video_port == original_port
    assert len({event["call_id"] for event in state.peer.events}) == 1
    assert state.client.dialog.call_id == original_dialog.call_id
    assert not any(request.method == "BYE" for request in state.peer.phone.requests)
    expected_ack = {event["cseq"].split()[0] for event in state.peer.events}
    await wait_until(lambda: expected_ack.issubset({request.header("CSeq").split()[0]
        for request in state.peer.phone.requests if request.method == "ACK"}))
    await state.lab.hass.services.async_call("voip_stack", "pickup", {
        "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3}, blocking=True)
    await verify_picked_up_pcm(state)
    relay = state.lab.calls.resource_for(state.call_id, "relay")
    await asyncio.wait_for(relay.video_upgrade.wait(), 3)
    assert state.lab.calls.get_session(state.call_id).live
    assert state.client.dialog is original_dialog, "A target's video refusal must preserve the accepted source JPEG contract"
    assert state.peer.events[1:] == [], "Recovery must only offer video to the unnegotiated target"
    assert len(declined_video) >= 2, "The admitted peer must exercise initial and recovery video refusals"
    assert len({request.header("Call-ID") for request in declined_video}) == 1
    assert state.lab.calls.get_leg_media(state.call_id, original_dialog.call_id) is owner
    assert owner.video is original_video
    assert (original_video.rtp_socket, original_video.rtcp_socket,
        original_video.rtp_transport, original_video.rtcp_transport, original_video.lease) == identity
    assert len({event["call_id"] for event in state.peer.events}) == 1
    await state.lab.hass.services.async_call("voip_stack", "hangup", {
        "device_id": "device-bedroom1"}, blocking=True)
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize('source_call', [False, True], indirect=True)
async def test_parking_publishes_idle_only_after_same_phone_can_retrieve_slot(source_call, monkeypatch):
    from homeassistant.core import callback
    from custom_components.voip_stack.ha.configuration.const import HA_SOFTPHONE_STATE_EVENT
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
    from custom_components.voip_stack.pbx.bridge.membership import MembershipChange

    state = source_call
    registry = state.lab.calls
    session = registry.get_session(state.call_id)
    token = session.token
    owner = registry.get_leg_media(state.call_id, state.client.dialog_ids.call_id)
    audio, video = owner.audio, owner.video
    audio_identity = (audio, audio.stream.rtp_transport, audio.stream.rtcp_transport,
        audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(), audio.stream.lease)
    video_identity = (video, video.rtp_transport, video.rtcp_transport,
        video.rtp_socket.fileno(), video.rtcp_socket.fileno(), video.lease)
    await verify_pcm_only(state)
    entered, release, idle = asyncio.Event(), asyncio.Event(), asyncio.Event()
    native_retire = MembershipChange.retire
    pickups, observations = [], []

    async def pause_retirement(change, media, connected_party, *, connection_retirement=None):
        entered.set()
        await release.wait()
        await native_retire(change, media, connected_party,
            connection_retirement=connection_retirement)

    async def resume_from_idle():
        from .test_retained_browser_video_handoff_ha import attach_recipient_audio
        pending = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'call', {
            'device_id': state.endpoint.device_id, 'destination': '701',
            'media_client_id': 'sequence-browser-owner', 'send_video': True,
        }, blocking=True, context=state.context))
        try:
            state.audio, state.boundary = await attach_recipient_audio(
                state, state.endpoint, client_id=state.document_id, command=pending)
            await pending
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    @callback
    def on_idle(event):
        if (event.data.get('endpoint_id') != state.endpoint.endpoint_id
                or event.data.get('state') != 'idle' or idle.is_set()):
            return
        application = registry.resource_for(state.call_id, 'parking')
        media = registry.resource_for(state.call_id, 'relay')
        observations.append((application, media,
            state.endpoint.endpoint_id in registry.get_session(state.call_id).endpoint_claims,
            _ha_softphone_state(state.lab.hass, state.endpoint.endpoint_id)['state'],
            bool(application and media is application.media and media.video_hold.current)))
        # Start from the native idle event without waiting for the park RPC.
        pickups.append(asyncio.create_task(resume_from_idle()))
        idle.set()

    monkeypatch.setattr(MembershipChange, 'retire', pause_retirement)
    unsubscribe = state.lab.hass.bus.async_listen(HA_SOFTPHONE_STATE_EVENT, on_idle)
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park',
        {'device_id': state.endpoint.device_id}, blocking=True, return_response=True))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not park.done()
        await asyncio.wait_for(idle.wait(), 2)
        application, media, old_claim, visible_state, hold_current = observations[0]
        assert application is not None and media is not None
        assert not old_claim and visible_state == 'idle' and hold_current
        # Idle means the same card can already recover the slot. Complete that
        # public call and prove PCM while the old park RPC is still suspended.
        await asyncio.wait_for(pickups[0], 3)
        assert not park.done() and not release.is_set()
        assert registry.get_session(state.call_id).control.application is None
        assert find_document_participant(registry.get_session(state.call_id), state.endpoint.endpoint_id).driver.current()
        assert not get_parking_lot(state.lab.hass).calls
        assert registry.get_session(state.call_id) is session and session.token == token
        assert state.endpoint.endpoint_id in session.endpoint_claims
        assert (audio, audio.stream.rtp_transport, audio.stream.rtcp_transport,
            audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(), audio.stream.lease) == audio_identity
        assert (video, video.rtp_transport, video.rtcp_transport,
            video.rtp_socket.fileno(), video.rtcp_socket.fileno(), video.lease) == video_identity
        assert not audio.stream.lease.released and not video.lease.released
        await verify_pcm_only(state)
        release.set()
        assert (await park)['slot'] == '701'
        assert registry.get_session(state.call_id) is session and session.token == token
        await verify_pcm_only(state)
        await state.lab.hass.services.async_call('voip_stack', 'hangup',
            {'device_id': state.endpoint.device_id}, blocking=True)
        await wait_until(lambda: not registry.sessions)
        assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        unsubscribe()
        release.set()
        await park
        await asyncio.gather(*pickups, return_exceptions=True)


@pytest.mark.parametrize("failure", ["prepare", "cancel", "cancel_twice", "rollback", "activate", "stale"])
async def test_failed_video_acquisition_restores_source_and_original_media(source_call, failure, monkeypatch):
    from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
    from custom_components.voip_stack.pbx.bridge.media_leg import StaleMediaConnection
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection

    state = source_call
    await verify_browser_media(state)
    owner = state.lab.calls.get_leg_media(state.call_id, state.client.dialog.call_id)
    original_port, original_fd = state.peer.video_port, state.audio_socket.fileno()
    original_dialog = state.client.dialog
    original_audio, original_video = owner.audio.attachment, owner.video.attachment
    original_resources = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    original_identity = (owner.video.rtp_transport, owner.video.rtcp_transport,
        owner.video.rtp_socket.fileno(), owner.video.rtcp_socket.fileno(), owner.video.lease)
    prepared = None

    async def prepare():
        return await state.driver.prepare_application(lambda _reason: None)

    if failure == "prepare":
        native = VideoHoldConnection.prepare
        async def reject(hold):
            await native(hold)
            raise RuntimeError("injected video preparation failure")
        monkeypatch.setattr(VideoHoldConnection, "prepare", reject)
        with pytest.raises(RuntimeError, match="injected video preparation failure"):
            await prepare()
    elif failure in {"cancel", "cancel_twice"}:
        entered, cleanup_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        native_prepare, native_stop = VideoHoldConnection.prepare, LocalCallMedia.stop
        async def blocked_prepare(hold):
            await native_prepare(hold)
            entered.set()
            await asyncio.Event().wait()
        async def blocked_cleanup(media):
            cleanup_entered.set()
            await release.wait()
            await native_stop(media)
        monkeypatch.setattr(VideoHoldConnection, "prepare", blocked_prepare)
        monkeypatch.setattr(LocalCallMedia, "stop", blocked_cleanup)
        pending = asyncio.create_task(prepare())
        await asyncio.wait_for(entered.wait(), 2)
        pending.cancel()
        await asyncio.wait_for(cleanup_entered.wait(), 2)
        if failure == "cancel_twice":
            pending.cancel()
            await asyncio.sleep(0)
        assert not pending.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        prepared = await prepare()
        if failure == "activate":
            activate = VideoHoldConnection.activate
            def fail_activation(hold):
                activate(hold)
                raise RuntimeError("injected video activation failure")
            monkeypatch.setattr(VideoHoldConnection, "activate", fail_activation)
            with pytest.raises(RuntimeError, match="injected video activation failure"):
                prepared.commit()
        elif failure == "stale":
            successor = owner.video.prepare_consumer(object(), lambda *_args: None).commit()
            with pytest.raises(StaleMediaConnection):
                prepared.commit()
            assert owner.audio.attachment is original_audio and original_audio.current
            assert successor.current
            assert successor.restore_previous(original_video)
        else:
            prepared.commit()
            assert prepared.media.video_hold.current
            # Roll back after the new owner has clocked media on the shared port.
            await wait_until(lambda: prepared.media.counters["tx_silence"] >= 4)
        await prepared.rollback()
    assert state.peer.events[1:] == []
    assert state.peer.video_port == original_port and state.peer.direction == "sendonly"
    assert state.client.dialog is original_dialog and state.client.dialog.local_video_rtp_port == original_port
    assert state.audio_socket.fileno() == original_fd
    assert owner.audio.attachment is original_audio and original_audio.current
    assert owner.video.attachment is original_video and original_video.current
    assert (owner.video.rtp_transport, owner.video.rtcp_transport,
        owner.video.rtp_socket.fileno(), owner.video.rtcp_socket.fileno(), owner.video.lease) == original_identity
    assert state.driver.current() and state.source_leg.driver is state.driver
    assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == original_resources
    state.driver.require_current()
    await verify_browser_media(state)


async def test_fake_peer_reserves_advertised_rtcp_ports(source_call):
    import errno

    state = source_call
    for media in (state.peer.video_socket, state.peer.phone.rtp_socket):
        port = media.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as competing_sip:
            with pytest.raises(OSError) as error:
                competing_sip.bind(("127.0.0.1", port + 1))
            assert error.value.errno == errno.EADDRINUSE
