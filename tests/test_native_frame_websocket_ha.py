"""Native WS contracts formerly exercised through the deleted local bridge.

Only the document socket is an in-memory boundary. Call/answer, READY,
permanent ports, PCM/video connection, grants and HA observations are real.
"""

import asyncio
import json
import struct
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType
from homeassistant.core import callback

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.ha.configuration.const import (
    CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, SIP_DTMF_EVENT,
)
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.services.browser_video_intent import async_apply_send_video_intent
from custom_components.voip_stack.drivers.ws.video_ws_frames import _VIDEO_ACCESS_UNIT, _VIDEO_HEADER
from .native_document_test_inputs import (
    DocumentBoundary, answer_call, begin_call, connect_video, drain_tasks,
    register_documents, until,
)
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


@pytest.fixture
async def native_pair(lab, hass_admin_user, request):
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    phones = tuple(PhoneEndpoint(endpoint_id=name, name=name, username=name,
        device_id="device-" + name, kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "video", "dtmf"}))
        for name in ("frame-caller", "frame-callee"))
    documents = ("caller-document", "callee-document")
    context = await register_documents(lab, phones, hass_admin_user, documents)
    tasks, session = [], None
    boundaries = (DocumentBoundary(), DocumentBoundary())
    try:
        session, source, command = await begin_call(lab, phones[0], phones[1].name,
            documents[0], context, tasks, send_video=True, boundary=boundaries[0])
        await until(lambda: lab.runtime.browser_phone_states.get(phones[1].endpoint_id, {}).get("state") == "ringing",
            command=command)
        destination = await answer_call(lab, session, phones[1], documents[1], context, tasks,
            send_video=getattr(request, "param", True), boundary=boundaries[1])
        await command
        yield SimpleNamespace(lab=lab, session=session, phones=phones, documents=documents,
            context=context, tasks=tasks, boundaries=boundaries, media=(source, destination))
    finally:
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phones[0].device_id, "call_id": session.call_id},
                blocking=True, context=context)
        await drain_tasks(tasks)


def input_message(socket, kind, value):
    socket.messages.put_nowait(SimpleNamespace(type=kind, data=value))


async def signal(socket, level):
    async with asyncio.timeout(2):
        while True:
            pcm = audio_ws.decode_audio_frame(await socket.frames.get())
            if any(pcm):
                assert pcm == struct.pack("<h", level) * (len(pcm) // 2)
                return pcm


async def test_local_audio_websocket_relays_pcm_without_rtp_and_isolates_bad_frames(native_pair):
    pair = native_pair
    source, destination = pair.boundaries
    events = []

    @callback
    def observe(event):
        if event.data.get("call_id") == pair.session.call_id:
            events.append(dict(event.data))

    unsubscribe = pair.lab.hass.bus.async_listen(SIP_DTMF_EVENT, observe)
    ports = tuple(item.media.frame_audio for item in pair.media)
    received = []
    remove_tap = ports[0].observe_pcm(lambda pcm, _format: received.append(pcm))
    try:
        for socket in pair.boundaries:
            assert socket.contracts[0]["media_transport"] == "websocket"
            assert socket.contracts[0]["audio_direction"] == "sendrecv"
            assert socket.contracts[0]["selected_tx_rtp_format"] == ""
            assert socket.contracts[0]["selected_rx_rtp_format"] == ""
        input_message(source, WSMsgType.TEXT, json.dumps({"type": "dtmf", "digit": "5", "duration_ms": 240}))
        input_message(source, WSMsgType.TEXT, '{"type":"dtmf","digit":"X"}')
        input_message(source, WSMsgType.TEXT, '[]')
        quantum = parse_audio_format_token(source.contracts[0]["tx_format"]).nominal_frame_bytes
        input_message(source, WSMsgType.BINARY, audio_ws.encode_audio_frame(bytes(quantum + 1)))
        browser_pcm = struct.pack("<h", 4200) * (quantum // 2)
        # Native capture is 10 ms and playback 20 ms: both quanta must survive.
        for _ in range(2):
            input_message(source, WSMsgType.BINARY, audio_ws.encode_audio_frame(browser_pcm))
        await signal(destination, 4200)
        peer_quantum = parse_audio_format_token(destination.contracts[0]["tx_format"]).nominal_frame_bytes
        peer_pcm = struct.pack("<h", -3100) * (peer_quantum // 2)
        for _ in range(2):
            input_message(destination, WSMsgType.BINARY, audio_ws.encode_audio_frame(peer_pcm))
        await signal(source, -3100)
        await until(lambda: len(events) == 1)
        assert [event["digit"] for event in events] == ["5"]
        assert events[0]["side"] == "left" and events[0]["transport"] == "browser"
        assert (events[0]["caller"], events[0]["callee"]) == (pair.session.caller, pair.session.callee)
        assert received == [browser_pcm, browser_pcm]
        assert ports[0].rx_packets == ports[1].rx_packets == 2
        assert not pair.lab.runtime.rtp_port_pool.snapshot().used_ports
        source.force_close()
        await asyncio.wait_for(pair.media[0].worker, 1)
        counters = pair.lab.runtime.browser_phone_states[pair.phones[0].endpoint_id]
        assert counters["tx_error"] == 3 and counters["ws_rx"] == 2
        assert counters["ws_tx"] >= 1
        assert pair.session.live and not ports[0].closed and ports[0].attachment.current
    finally:
        remove_tap()
        unsubscribe()


async def video_pair(pair):
    return tuple([await connect_video(pair.lab, pair.session, phone.endpoint_id, document, pair.tasks)
        for phone, document in zip(pair.phones, pair.documents, strict=True)])


def picture(timestamp, payload):
    return _VIDEO_HEADER.pack(_VIDEO_ACCESS_UNIT, 1, timestamp) + payload


async def test_local_video_websocket_relays_access_units_and_keyframe_control(native_pair):
    pair = native_pair
    ((source_media, source), (destination_media, destination)) = await video_pair(pair)
    source_frame, peer_frame = picture(18000, b"browser-vp8"), picture(9000, b"peer-vp8")
    drops = source_media.port.dropped_frames
    input_message(source, WSMsgType.BINARY, b"bad")
    input_message(source, WSMsgType.BINARY, source_frame)
    input_message(destination, WSMsgType.BINARY, peer_frame)
    assert await asyncio.wait_for(destination.frames.get(), 1) == source_frame
    assert await asyncio.wait_for(source.frames.get(), 1) == peer_frame
    for socket, peer in ((source, destination), (destination, source)):
        before = sum(item.get("type") == "force_key_frame" for item in peer.contracts)
        input_message(socket, WSMsgType.TEXT, '{"type":"request_key_frame"}')
        await until(lambda: sum(item.get("type") == "force_key_frame" for item in peer.contracts) == before + 1)
    assert source.contracts[0]["media_transport"] == "websocket"
    assert source.contracts[0]["direction"] == destination.contracts[0]["direction"] == "sendrecv"
    assert source_media.port.dropped_frames == drops + 1
    assert source_media.port.rx_frames == source_media.port.tx_frames == 1
    assert destination_media.port.rx_frames == destination_media.port.tx_frames == 1
    assert not pair.lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("native_pair", [False], indirect=True)
async def test_local_video_websocket_refreshes_sendonly_without_reconnecting(native_pair):
    pair = native_pair
    ((source_media, source), (destination_media, destination)) = await video_pair(pair)
    assert source.contracts[0]["direction"] == "sendonly"
    assert not source.contracts[0]["can_receive"]
    ports = source_media.port, destination_media.port
    leases = tuple(port.document for port in ports)
    attachments = tuple(port.attachment for port in ports)
    generation = ports[0].media_generation
    input_message(source, WSMsgType.BINARY, b"bad")
    source_frame = picture(18000, b"browser-vp8")
    input_message(source, WSMsgType.BINARY, source_frame)
    assert await asyncio.wait_for(destination.frames.get(), 1) == source_frame
    assert await async_apply_send_video_intent(pair.lab.hass, pair.phones[1].endpoint_id, True)
    await until(lambda: any(item.get("type") == "media_update" and item["can_receive"]
        for item in source.contracts))
    assert ports[0].direction == ports[1].direction == "sendrecv"
    assert ports[0].media_generation > generation
    assert tuple(port.document for port in ports) == leases
    assert tuple(port.attachment for port in ports) == attachments
    peer_frame = picture(9000, b"peer-vp8")
    input_message(destination, WSMsgType.BINARY, peer_frame)
    assert await asyncio.wait_for(source.frames.get(), 1) == peer_frame
    before = sum(item.get("type") == "force_key_frame" for item in destination.contracts)
    input_message(source, WSMsgType.TEXT, '{"type":"request_key_frame"}')
    await until(lambda: sum(item.get("type") == "force_key_frame" for item in destination.contracts) == before + 1)
    assert ports[0].dropped_frames == 1 and ports[0].rx_frames == ports[0].tx_frames == 1
    assert not source.closed and not destination.closed
    assert not pair.lab.runtime.rtp_port_pool.snapshot().used_ports
