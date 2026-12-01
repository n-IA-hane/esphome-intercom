"""Video source acquisition uses owned SIP holds before changing its endpoint."""

import asyncio
from dataclasses import asdict
import json
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack import audio_ws_view, video_ws_view, softphone_originate
from custom_components.voip_stack.audio_ws import encode_audio_frame, decode_audio_frame
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.owned_sip_source import OwnedSipSource
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from custom_components.voip_stack.store import config_entry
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


async def verify_browser_media(state):
    """Independent signs and real JPEG prove both original browser media paths."""
    microphone = state.boundary.json[0]["tx_format"].split(":")
    samples = round(int(microphone[0]) * float(microphone[3]) / 1000)
    source_samples = state.client.dialog.recv_format.audio_format.nominal_frame_samples
    while not state.peer.phone.audio.empty():
        state.peer.phone.audio.get_nowait()
    while not state.boundary.audio.empty():
        state.boundary.audio.get_nowait()
    for index in range(8):
        state.boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=encode_audio_frame(struct.pack(f"<{samples}h", *([-2345] * samples)))))
        payload = struct.pack(f"!{source_samples}h", *([1234] * source_samples))
        state.peer.phone.rtp_socket.sendto(rtp.build_packet(rtp.RtpPacket(state.peer.phone.payload_type,
            state.media_sequence, state.media_sequence * source_samples, 0x1111, payload)),
            (state.client.local_ip, state.client.dialog.local_rtp_port))
        state.media_sequence += 1
        await asyncio.sleep(float(microphone[3]) / 1000)
    async with asyncio.timeout(2):
        while True:
            raw = decode_audio_frame(await state.boundary.audio.get())
            values = struct.unpack(f"<{len(raw)//2}h", raw)
            if values and abs(sum(values)/len(values) - 1234) < 20:
                break
    async with asyncio.timeout(2):
        while True:
            raw, _time = await state.peer.phone.audio.get()
            packet = rtp.parse_packet(raw)
            values = struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)
            if values and abs(sum(values)/len(values) + 2345) < 20:
                break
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
async def source_call(lab, monkeypatch, tmp_path, request):
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    endpoint = PhoneEndpoint(endpoint_id="sequence-browser", name="sequence_browser", username="sequence_browser",
        device_id="sequence-browser-device", kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "dtmf", "video"}))
    lab.runtime.endpoints.register(endpoint)
    lab.roster.append(RosterEntry(endpoint.name, metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id}))
    monkeypatch.setattr(softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(softphone_originate, "_resolve_target_device", AsyncMock(return_value=None))
    peer = HeldEndpointPeer(lab.phones[0])
    monkeypatch.setattr(peer.phone, "answer", peer.answer)
    tasks = []
    try:
        await lab.hass.services.async_call("voip_stack", "call", {"device_id": endpoint.device_id,
            "destination": "bedroom0", "media_client_id": "sequence-browser-owner",
            "send_video": True, "receive_video": getattr(request, "param", False)}, blocking=True)
        await wait_until(lambda: (endpoint := lab.runtime.endpoints.get("sequence-browser"))
            and endpoint.active_call_id and lab.calls.sip_client_for(endpoint.active_call_id).dialog is not None)
        call_id = lab.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
        client = lab.calls.sip_client_for(call_id)
        assert client.dialog.video_format is not None and peer.direction == ("sendrecv" if getattr(request, "param", False) else "sendonly")
        boundary = BrowserBoundary()
        await wait_until(lambda: audio_ws_view._active_softphone_media_session(lab.hass, endpoint.endpoint_id) is not None)
        audio = audio_ws_view._active_softphone_media_session(lab.hass, endpoint.endpoint_id)
        audio_socket = audio.rtp_socket
        client.audio_rtp_socket = None
        tasks.append(asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, boundary, audio,
            endpoint_id=endpoint.endpoint_id)))
        ready = asyncio.create_task(boundary.ready.wait())
        tasks.insert(0, ready)
        done, _pending = await asyncio.wait({ready, tasks[-1]}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
        if tasks[-1] in done:
            tasks[-1].result()
        await asyncio.wait_for(ready, 1)
        await wait_until(lambda: audio.handoff_transport is not None)
        from custom_components.voip_stack.media_ws_session import async_media_websocket_session
        from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
        video_boundary = BrowserBoundary()
        video = video_ws_view._active_video_session(lab.hass, endpoint.endpoint_id)
        assert video is not None
        video_ws_view._detach_video_socket(lab.hass, video)
        async def run_video():
            owner = MediaWebSocketOwner(websocket=video_boundary, client_id="sequence-browser-owner")
            async with async_media_websocket_session(lab.runtime.media, lab.calls, call_id,
                    endpoint.endpoint_id, owner, channel="video", timeout=2, shutdown_event=None,
                    pin_client_identity=True, local_bridge=None, publish_state=lambda: None):
                await video_ws_view._run_video_session(lab.hass, video_boundary, video, endpoint_id=endpoint.endpoint_id)
        tasks.append(asyncio.create_task(run_video()))
        await asyncio.wait_for(video_boundary.ready.wait(), 2)
        owned = OwnedSipSource.capture(lab.hass, lab.calls.get_session(call_id), endpoint.endpoint_id)
        snapshots = []
        refresh = getattr(OwnedSipSource, "_refresh_dialog", None)
        def observe_refresh(source):
            refresh(source)
            dialog = source.dialog
            snapshots.append({"local_port": getattr(dialog, "local_video_rtp_port", None),
                "local_direction": getattr(dialog, "local_video_direction", None),
                "remote_video_rtp_host": dialog.remote_video_rtp_host,
                "remote_video_rtp_port": dialog.remote_video_rtp_port,
                "remote_video_rtcp_host": dialog.remote_video_rtcp_host,
                "remote_video_rtcp_port": dialog.remote_video_rtcp_port,
                "video_format": asdict(dialog.video_format) if dialog.video_format is not None else None,
                "local_video_format": asdict(dialog.local_video_format) if dialog.local_video_format is not None else None})
        if refresh is not None:
            monkeypatch.setattr(OwnedSipSource, "_refresh_dialog", observe_refresh)
        context = SimpleNamespace(lab=lab, endpoint=endpoint, client=client, peer=peer, owned=owned,
            audio=audio, boundary=boundary, video_boundary=video_boundary, call_id=call_id, tasks=tasks,
            audio_socket=audio_socket, media_sequence=100)
        yield context
    finally:
        evidence = {"offers": peer.events, "snapshots": locals().get("snapshots", []), "requests": [{"method": request.method,
            "call_id": request.header("Call-ID"), "cseq": request.header("CSeq")} for request in peer.phone.requests]}
        (tmp_path / "owned-video-hold-wire.json").write_text(json.dumps(evidence, indent=2) + "\n")
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, TerminationIntent("test_cleanup"))
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        peer.video_socket.close()
        peer.video_rtcp_socket.close()


async def test_public_parking_holds_before_retargeting_the_retained_source(source_call):
    state = source_call
    await verify_browser_media(state)
    original_port = state.peer.video_port
    original_dialog = state.client.dialog
    result = await state.lab.hass.services.async_call("voip_stack", "park",
        {"device_id": state.endpoint.device_id}, blocking=True, return_response=True)
    assert result["slot"] == "701" and result["call_id"] == state.call_id
    assert [(event["video_port"], event["direction"], event["status"]) for event in state.peer.events[1:]] == [
        (original_port, "inactive", 200), (state.owned.held_video.relay.left_port, "inactive", 200)]
    assert len({event["call_id"] for event in state.peer.events}) == 1
    assert state.client.dialog.call_id == original_dialog.call_id
    assert not any(request.method == "BYE" for request in state.peer.phone.requests)
    expected_ack = {event["cseq"].split()[0] for event in state.peer.events}
    await wait_until(lambda: expected_ack.issubset({request.header("CSeq").split()[0]
        for request in state.peer.phone.requests if request.method == "ACK"}))
    await state.lab.hass.services.async_call("voip_stack", "pickup", {
        "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3}, blocking=True)
    await verify_picked_up_pcm(state)
    assert state.lab.calls.get_session(state.call_id).live
    assert len({event["call_id"] for event in state.peer.events}) == 1
    await state.lab.hass.services.async_call("voip_stack", "hangup", {
        "device_id": "device-bedroom1"}, blocking=True)
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool["used"]


@pytest.mark.parametrize('source_call', [False, True], indirect=True)
async def test_parking_publishes_idle_only_after_same_phone_can_retrieve_slot(source_call, monkeypatch):
    from homeassistant.core import callback
    from custom_components.voip_stack.const import HA_SOFTPHONE_STATE_EVENT
    from custom_components.voip_stack.parking import get_parking_lot
    from custom_components.voip_stack.websocket_api import _ha_softphone_state

    state = source_call
    registry = state.lab.calls
    entered, release, idle = asyncio.Event(), asyncio.Event(), asyncio.Event()
    native_retire = OwnedSipSource._retire_card_video
    pickups, observations = [], []

    async def pause_retirement(source):
        entered.set()
        await release.wait()
        await native_retire(source)

    @callback
    def on_idle(event):
        if (event.data.get('endpoint_id') != state.endpoint.endpoint_id
                or event.data.get('state') != 'idle' or idle.is_set()):
            return
        application = registry.resource_for(state.call_id, 'parking')
        observations.append((application, registry.resource_for(state.call_id, 'relay'),
            state.endpoint.endpoint_id in registry.get_session(state.call_id).endpoint_claims))
        # Start from the native idle event without waiting for the park RPC.
        pickups.append(asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'call', {
            'device_id': state.endpoint.device_id, 'destination': '701',
            'media_client_id': 'sequence-browser-owner', 'send_video': True,
        }, blocking=True)))
        idle.set()

    monkeypatch.setattr(OwnedSipSource, '_retire_card_video', pause_retirement)
    unsubscribe = state.lab.hass.bus.async_listen(HA_SOFTPHONE_STATE_EVENT, on_idle)
    park = asyncio.create_task(state.lab.hass.services.async_call('voip_stack', 'park',
        {'device_id': state.endpoint.device_id}, blocking=True, return_response=True))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not park.done()
        assert _ha_softphone_state(state.lab.hass, state.endpoint.endpoint_id)['state'] == 'in_call'
        assert state.endpoint.endpoint_id in registry.get_session(state.call_id).endpoint_claims
        assert not idle.is_set()
        assert registry.resource_for(state.call_id, 'parking') is None
        release.set()
        await asyncio.wait_for(idle.wait(), 2)
        await asyncio.wait_for(pickups[0], 3)
        assert (await park)['slot'] == '701'
        application, media, old_claim = observations[0]
        assert application is not None and media is not None
        assert not old_claim
        assert registry.get_session(state.call_id).owner == 'ha_softphone'
        assert not get_parking_lot(state.lab.hass).calls
        await state.lab.hass.services.async_call('voip_stack', 'hangup',
            {'device_id': state.endpoint.device_id}, blocking=True)
        await wait_until(lambda: not registry.sessions)
        assert not state.lab.runtime.rtp_port_pool['used']
    finally:
        unsubscribe()
        release.set()
        await park
        await asyncio.gather(*pickups, return_exceptions=True)


@pytest.mark.parametrize("failure", ["reject", "cancel", "cancel_twice", "rollback", "cutover", "accepted_but_busy"])
async def test_failed_video_acquisition_restores_source_and_original_media(source_call, failure, monkeypatch):
    state = source_call
    await verify_browser_media(state)
    original_port, original_fd = state.peer.video_port, state.audio_socket.fileno()
    original_resources = set(state.lab.runtime.rtp_port_pool["used"])
    if failure == "accepted_but_busy":
        original_validate = state.audio.validate_handoff
        def busy_after_acceptance():
            if len(state.peer.events) == 2 and state.peer.direction == "inactive":
                raise RuntimeError("source media is busy after accepting hold")
            original_validate()
        monkeypatch.setattr(state.audio, "validate_handoff", busy_after_acceptance)
        with pytest.raises(RuntimeError, match="busy after accepting hold"):
            await state.owned.prepare_video_hold()
        expected = [(original_port, "inactive", 200), (original_port, "sendonly", 200)]
    elif failure == "reject":
        state.peer.fail_retarget = True
        with pytest.raises(RuntimeError, match="rejected video hold"):
            await state.owned.prepare_video_hold()
        expected = [(original_port, "inactive", 200), (None, "inactive", 488), (original_port, "sendonly", 200)]
    elif failure in {"cancel", "cancel_twice"}:
        state.peer.block_retarget = True
        pending = asyncio.create_task(state.owned.prepare_video_hold())
        await asyncio.wait_for(state.peer.retarget_seen.wait(), 2)
        pending.cancel()
        await asyncio.sleep(0)
        if failure == "cancel_twice":
            pending.cancel()
            await asyncio.sleep(0)
        assert not pending.done()
        state.peer.block_retarget = False
        state.peer.pending()
        with pytest.raises(asyncio.CancelledError):
            await pending
        expected = [(original_port, "inactive", 200), (None, "inactive", 200),
            (original_port, "inactive", 200), (original_port, "sendonly", 200)]
    elif failure == "rollback":
        hold = await state.owned.prepare_video_hold()
        assert hold.update.commit() and hold.update.commit()
        await state.owned.rollback_video()
        expected = [(original_port, "inactive", 200), (None, "inactive", 200),
            (original_port, "inactive", 200), (original_port, "sendonly", 200)]
    else:
        from custom_components.voip_stack.local_call_media import LocalCallMedia
        def fail_cutover(_media, _audio_state):
            raise RuntimeError("injected source acquisition failure")
        monkeypatch.setattr(LocalCallMedia, "prepare_audio_state", fail_cutover)
        with pytest.raises(Exception, match="injected source acquisition failure"):
            await state.lab.hass.services.async_call("voip_stack", "park", {
                "device_id": state.endpoint.device_id}, blocking=True)
        expected = [(original_port, "inactive", 200), (None, "inactive", 200),
            (original_port, "inactive", 200), (original_port, "sendonly", 200)]
    actual = [(event["video_port"], event["direction"], event["status"]) for event in state.peer.events[1:]]
    assert len(actual) == len(expected)
    for observed, wanted in zip(actual, expected, strict=True):
        assert observed[1:] == wanted[1:] and (wanted[0] is None or observed[0] == wanted[0])
    assert state.peer.video_port == original_port and state.peer.direction == "sendonly"
    assert state.client.dialog.local_video_rtp_port == original_port
    assert state.client.dialog.local_video_direction == "sendonly"
    assert state.audio_socket.fileno() == original_fd
    assert state.owned.held_video is None and not state.owned.adopted
    assert set(state.lab.runtime.rtp_port_pool["used"]) == original_resources
    state.owned.validate()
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
