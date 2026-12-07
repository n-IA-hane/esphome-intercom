"""Independent high-frequency PCM proves the browser edge stays at 48 kHz."""

import asyncio
import math
import socket
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType, web
import pytest

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.media.bridge import plan_browser_audio
from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver
from tests.test_automation_originate_ha import lab as lab
from .native_pcm_peer_test_inputs import connected_pcm_peer

pytestmark = pytest.mark.ha


def tone(rate, milliseconds, frequency=10000):
    return tuple(round(12000 * math.sin(2 * math.pi * frequency * index / rate))
                 for index in range(rate * milliseconds // 1000))


@pytest.mark.parametrize("milliseconds", [10, 20, 32])
def test_native_48k_alternative_avoids_selected_16k_intermediate(milliseconds):
    primary = sdp.RtpPcmFormat(97, "L16", 16000, 1, 20, max_frame_ms=32)
    alternate = sdp.RtpPcmFormat(96, "L16", 48000, 1, 20, max_frame_ms=32)
    edge = plan_browser_audio(alternate, primary)
    receiver = RtpAudioReceiver(primary, (primary, alternate), output_pcm=edge.speaker)
    observed = []
    receiver.add_pcm_observer(lambda pcm, fmt: observed.append((pcm, fmt)))
    samples = tone(48000, milliseconds)
    expected = struct.pack(f"<{len(samples)}h", *samples)
    packet = rtp.RtpPacket(96, 1, 0, 55, struct.pack(f"!{len(samples)}h", *samples))
    try:
        assert not receiver.requires_fixed_input(alternate)
        assert receiver.decode_rtp(packet, normalize_frames=receiver.requires_fixed_input(alternate)) == [expected]
        assert observed[0][0] == expected and observed[0][1].sample_rate == 48000
        assert edge.microphone.sample_rate == edge.speaker.sample_rate == 48000
    finally:
        receiver.close()


@pytest.mark.parametrize("milliseconds", [10, 20, 32])
def test_native_16k_source_uses_one_edge_converter_with_matching_input_quantum(milliseconds):
    wire = sdp.RtpPcmFormat(96, "L16", 16000, 1, milliseconds, max_frame_ms=milliseconds)
    edge = plan_browser_audio(wire, wire)
    receiver = RtpAudioReceiver(wire, output_pcm=edge.speaker)
    samples = tone(16000, milliseconds, 1000)
    observed = []
    receiver.add_pcm_observer(lambda pcm, fmt: observed.append((pcm, fmt)))
    try:
        assert receiver.requires_fixed_input(wire)
        frames = receiver.decode_rtp(rtp.RtpPacket(96, 1, 0, 55,
            struct.pack(f"!{len(samples)}h", *samples)), normalize_frames=receiver.requires_fixed_input(wire))
        assert len(frames) == 1 and len(frames[0]) == 48000 * milliseconds // 1000 * 2
        assert observed[0][1].sample_rate == 16000
        assert len(observed[0][0]) == 16000 * milliseconds // 1000 * 2
    finally:
        receiver.close()


class WebSocketBoundary:
    def __init__(self):
        self.json = []
        self.messages = asyncio.Queue()
        self.audio = asyncio.Queue()
        self.ready = asyncio.Event()

    async def send_json(self, value):
        self.json.append(value)
        self.ready.set()

    async def send_bytes(self, value):
        self.audio.put_nowait(value)

    def force_close(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.messages.get()
        if message is None:
            raise StopAsyncIteration
        return message


async def test_ten_ms_browser_capture_preserves_sixty_ms_wire_payload_and_tone(lab, hass_admin_user):
    wire = sdp.RtpPcmFormat(96, "L16", 8000, 1, 60, max_frame_ms=60)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        async with connected_pcm_peer(lab, hass_admin_user, peer, call_id="capture10-wire60",
                send=wire, receive=wire) as graph:
            ws = graph.document.socket
            session = graph.document.media
            assert ws.contracts[0]["tx_format"] == "48000:s16le:1:10"
            assert graph.sip.audio.contract.send_format.frame_ms == 60
            assert audio_ws_view._browser_audio_message_limit(session) <= 4096
            samples = tone(48000, 180, 650)
            for offset in range(0, len(samples), 480):
                capture = struct.pack("<480h", *samples[offset:offset + 480])
                assert len(capture) + 1 <= audio_ws_view._browser_audio_message_limit(session)
                ws.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=audio_ws.encode_audio_frame(capture)))
            received = []
            async with asyncio.timeout(2):
                while len(received) < 2:
                    raw, _address = await lab.hass.loop.sock_recvfrom(peer, 8192)
                    packet = rtp.parse_packet(raw)
                    assert packet.payload_type == 96 and len(packet.payload) == 960
                    if any(packet.payload):
                        received.append(packet)
            assert (received[1].timestamp - received[0].timestamp) & 0xFFFFFFFF == 480
            assert (received[1].sequence - received[0].sequence) & 65535 == 1
            pcm = struct.unpack("!960h", b"".join(value.payload for value in received))
            assert len(pcm) / 8000 == .12
            stable = pcm[160:]
            def power(frequency):
                return abs(sum(value * complex(math.cos(2 * math.pi * frequency * index / 8000),
                    math.sin(2 * math.pi * frequency * index / 8000)) for index, value in enumerate(stable)))
            assert power(650) > 10 * max(power(300), power(1000))
            assert math.sqrt(sum(value * value for value in stable) / len(stable)) > 5000


async def test_actual_ws_microphone_and_speaker_keep_a_10khz_tone_with_selected_16k_rx(lab, hass_admin_user):
    wide = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10, max_frame_ms=32)
    selected = sdp.RtpPcmFormat(97, "L16", 16000, 1, 20, max_frame_ms=32)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        async with connected_pcm_peer(lab, hass_admin_user, peer, call_id="browser-48k-edge",
                send=wide, receive=selected, receive_formats=(selected, wide)) as graph:
            ws = graph.document.socket
            local_port = graph.sip.audio.local_port
            samples = tone(48000, 10)
            microphone = struct.pack(f"<{len(samples)}h", *samples)
            wire = struct.pack(f"!{len(samples)}h", *samples)
            assert ws.contracts[0]["tx_format"] == "48000:s16le:1:10"
            assert ws.contracts[0]["rx_format"] == "48000:s16le:1:20"
            for _ in range(8):
                ws.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                                                       data=audio_ws.encode_audio_frame(microphone)))
            async with asyncio.timeout(2):
                while True:
                    raw, _address = await lab.hass.loop.sock_recvfrom(peer, 8192)
                    packet = rtp.parse_packet(raw)
                    if packet.payload == wire:
                        assert packet.payload_type == 96
                        break
            # The document's advertised speaker quantum is 20 ms. Feed it two
            # consecutive native 10 ms packets; every original sample must survive.
            for index in range(2):
                incoming = rtp.build_packet(rtp.RtpPacket(96, 1 + index, 480 * index, 55, wire))
                await lab.hass.loop.sock_sendto(peer, incoming, ("127.0.0.1", local_port))
            async with asyncio.timeout(1):
                while True:
                    received = audio_ws.decode_audio_frame(await ws.frames.get())
                    if any(received):  # The independent speaker clock also emits silence.
                        assert received == microphone * 2
                        break


async def test_document_without_its_frame_descriptor_cannot_acquire_the_peer_rtp(
    lab, hass_admin_user, aiohttp_client,
):
    @web.middleware
    async def authenticate(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)

    app = web.Application(middlewares=[authenticate])
    app["hass"] = lab.hass
    app.router.add_get("/audio", audio_ws_view.VoipAudioWebSocketView().get)
    http = await aiohttp_client(app)
    fmt = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        async with connected_pcm_peer(lab, hass_admin_user, peer,
                call_id="frame-descriptor", send=fmt, receive=fmt) as graph:
            frame, sip = graph.source.audio_leg, graph.sip.audio
            grant = graph.session.controllers.document_grant_for(graph.source.leg.leg_id)
            captured = sip.attachment, sip.transport, sip.stream.rtp_socket, sip.stream.rtcp_socket
            lease = frame.document
            graph.document.socket.force_close()
            await asyncio.wait_for(graph.document.worker, 2)
            assert not lease.current and graph.receipt.current
            descriptor = graph.source.media
            assert descriptor["frame_audio"] is frame and "audio_leg" not in descriptor
            assert grant.document_id == lease.owner.client_id
            params = {"call_id": graph.session.call_id, "endpoint_id": graph.source.endpoint_id,
                "client_id": grant.document_id}
            # A technical RTP descriptor can survive at a route boundary. It
            # cannot replace the missing frame capability on this actual grant.
            del descriptor["frame_audio"]
            descriptor["audio_leg"] = sip
            try:
                response = await http.get("/audio", params=params)
                assert (response.status, await response.text()) == (
                    409, "Browser phone has no matching media participation")
                assert frame.document is None and graph.receipt.current
                assert graph.session.controllers.document_grant_for(graph.source.leg.leg_id) is grant
                assert captured == (sip.attachment, sip.transport, sip.stream.rtp_socket, sip.stream.rtcp_socket)
            finally:
                del descriptor["audio_leg"]
                descriptor["frame_audio"] = frame
            # Restoring the original descriptor permits the legitimate READY
            # without another Dial, grant, participation or SIP socket.
            async with http.ws_connect("/audio", params=params) as socket_boundary:
                negotiated = await asyncio.wait_for(socket_boundary.receive_json(), 1)
                assert negotiated["call_id"] == graph.session.call_id
                assert negotiated["tx_format"] == frame.input_format.wire_token()
                await socket_boundary.send_json({"type": "audio_ready"})
                await asyncio.wait_for(graph.source.playback.wait_ready(fail_on_detach=True), 1)
                assert graph.session.controllers.document_grant_for(graph.source.leg.leg_id) is grant
                assert frame.document.current
                assert captured == (sip.attachment, sip.transport, sip.stream.rtp_socket, sip.stream.rtcp_socket)
