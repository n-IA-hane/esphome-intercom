"""Cross the worker's actual ICE/SRTP and SIP/RTP boundaries with known Opus."""

import asyncio
from contextlib import ExitStack
from dataclasses import asdict
import struct

import aiortc
import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.audio_format import BROWSER_CAPTURE_FORMAT, BROWSER_PLAYBACK_FORMAT
from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
from custom_components.voip_stack.core.opus_codec import OpusEncoder
from custom_components.voip_stack.core.sdp_types import RtpPcmFormat
from custom_components.voip_stack.drivers.sip.audio_process import AudioProcess
from custom_components.voip_stack.drivers.sip.audio_rtc_codec import RtcAudioCodec, opus_packet
from custom_components.voip_stack.drivers.sip.audio_wire import describe, pcm_fields
from .sip_peer_sockets import bind_media_pair

pytestmark = pytest.mark.ha


class EncodedMicrophone(aiortc.AudioStreamTrack):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.codec = OpusEncoder(48000, 1)
        self.ready = asyncio.Event()

    async def recv(self):
        await self.ready.wait()
        await asyncio.sleep(.02)
        n = len(self.sent)
        samples = struct.pack("<960h", *((i * 13 + n * 341) % 31000 for i in range(960)))
        payload = self.codec.encode(samples)
        self.sent.append(payload)
        return opus_packet(payload, n * 960)


@pytest.mark.parametrize("record", [False, True])
async def test_opus_payloads_are_bit_exact_across_the_worker_in_both_directions(socket_enabled, monkeypatch, record):
    monkeypatch.setattr("aioice.ice.get_host_addresses", lambda **_kwargs: ["127.0.0.1"])
    events = asyncio.Queue()
    recording = {"left": bytearray(), "right": bytearray()}

    def event(op, args, data):
        if op == "recording" and args[1] == "pcm":
            recording[args[2]].extend(data)
        else:
            events.put_nowait((op, args))

    process = AudioProcess(event, pytest.fail)
    pc = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
    mic = EncodedMicrophone()
    pc.addTrack(mic)
    received = []
    adapter = RtcAudioCodec(pc.getTransceivers()[0], lambda data, fmt, timestamp:
        received.append(data) is None)
    fmt = RtpPcmFormat(111, "OPUS", 48000, 2, 20, max_frame_ms=20)
    loop = asyncio.get_running_loop()
    with ExitStack() as stack:
        wire, control = [stack.enter_context(sock) for sock in bind_media_pair()]
        peer, _ = [stack.enter_context(sock) for sock in bind_media_pair()]
        contract = LocalAudioContract("opus-rtc", "127.0.0.1", peer.getsockname()[1],
            fmt, fmt, recv_formats=(fmt,), send_formats=(fmt,), audio_rtcp_allowed=False)
        source, target = pcm_fields(BROWSER_CAPTURE_FORMAT), pcm_fields(BROWSER_PLAYBACK_FORMAT)
        address = "127.0.0.1", wire.getsockname()[1]
        try:
            await process.start()
            await process.request("open", 1, describe(contract), asdict(rtp.AudioRtpSenderState.create()),
                                  None, False, fds=(wire.fileno(), control.fileno()))
            await process.request("connect", "document", [[1, 1, None]],
                dict(document=2, send=source, receive=target, committed=True, direction="sendrecv"))
            await pc.setLocalDescription(await pc.createOffer())
            process.post("rtc", "open", 2, 3, [], source, target, pc.localDescription.sdp)
            async with asyncio.timeout(6):
                while True:
                    op, args = await events.get()
                    if op != "rtc":
                        continue
                    assert args[1] != "failed"
                    if args[1] == "answer":
                        await pc.setRemoteDescription(aiortc.RTCSessionDescription(sdp=args[2], type="answer"))
                        adapter.negotiated(pc.localDescription.sdp, args[2])
                    if args[1] == "connected":
                        break
            assert await process.request("rtc", "activate", 2, 3)
            if record:
                await process.request("recording", "start", 4, [["left", 1, 1]], None)
            mic.ready.set()
            codec = OpusEncoder(48000, 1)
            sent, echoed = [], []
            for n in range(45):
                payload = codec.encode(bytes((n + 1, 35)) * 960)
                sent.append(payload)
                await loop.sock_sendto(peer, rtp.build_packet(rtp.RtpPacket(
                    111, n, 960*n, 123, payload)), address)
                await asyncio.sleep(.02)
                while True:
                    try:
                        packet = rtp.parse_packet(peer.recv(4096))
                    except BlockingIOError:
                        break
                    if packet.payload in mic.sent:
                        echoed.append(packet.payload)
            if record:
                await process.request("recording", "stop", 4)
                for data in recording.values():
                    assert len(data) >= 25 * 960 * 2 and any(data)
            else:
                assert not any(recording.values())
            assert len(received) >= 30
            assert received == sent[:len(received)]
            assert len(echoed) >= 25
            assert echoed == mic.sent[:len(echoed)]
        finally:
            adapter.close()
            await pc.close()
            await process.close()


async def test_track_keeps_one_clock_from_direct_audio_to_prompt_and_back():
    from custom_components.voip_stack.drivers.sip.audio_peer import Playback

    voice = Playback()
    voice.target = RtpPcmFormat(111, "OPUS", 48000, 2, 20)
    encoder = OpusEncoder(48000, 1)
    payload = encoder.encode(bytes([1, 5]) * 960)
    try:
        voice.write((payload,))
        first = await voice.recv()
        voice.write(bytes(960))
        voice.write(bytes(960))
        middle = await voice.recv()
        voice.write((payload,))
        last = await voice.recv()
        assert bytes(first) == bytes(last) == payload
        assert bytes(middle) != payload
        assert (first.pts, middle.pts, last.pts) == (0, 960, 1920)
    finally:
        voice.stop()
