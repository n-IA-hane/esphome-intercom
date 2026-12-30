"""Verify encoded delivery at aiortc's actual sender and receiver boundaries."""

import asyncio
from contextlib import asynccontextmanager
from fractions import Fraction
import struct
from types import SimpleNamespace
from unittest.mock import Mock, patch

import aiortc
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCRtpSender
from aiortc.rtp import RtpPacket
from av import AudioFrame
import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.opus_codec import OpusEncoder
from custom_components.voip_stack.drivers.sip.audio_rtc_codec import RtcAudioCodec, opus_packet

pytestmark = pytest.mark.ha


async def test_late_playback_wakeups_never_accumulate_or_discard_pcm():
    from custom_components.voip_stack.core.audio_format import BROWSER_PLAYBACK_FORMAT as fmt
    from custom_components.voip_stack.drivers.sip import audio_peer

    # Deliver 20 ms frames on time, but wake the 10 ms output timer 8 ms
    # late every thirteenth time. Each half carries its own index.
    now = 1000.0
    sent = []
    peer = audio_peer.Peer(None, None, 0, [], fmt, fmt)
    peer.active = True
    peer.channel = SimpleNamespace(readyState="open", bufferedAmount=0,
        send=lambda packet: sent.append((now, int.from_bytes(packet[4:6], "little"))))
    loop = SimpleNamespace(time=lambda: now, call_at=Mock())
    try:
        with patch.object(audio_peer, "asyncio", SimpleNamespace(get_running_loop=lambda: loop)):
            for step in range(501):
                arrival = 1000 + step * .02
                while peer.timer is not None:
                    deadline, callback = loop.call_at.call_args.args
                    wake = deadline + (.008 if loop.call_at.call_count % 13 == 0 else .00001)
                    if wake > arrival:
                        break
                    now = wake
                    callback()
                if step < 500:
                    now = arrival
                    peer.speaker(b"".join(struct.pack("<H", step * 2 + i) * 480 for i in (0, 1)), fmt)
        assert [index for _, index in sent] == list(range(1000))
        assert all(t - 1000 - index * .01 <= .0081 for t, index in sent)
        assert all(b[0] - a[0] >= .00499 for a, b in zip(sent, sent[1:]))
    finally:
        await peer.close()


class _Track(AudioStreamTrack):
    def __init__(self):
        super().__init__()
        self.frames = asyncio.Queue()

    async def recv(self):
        return await self.frames.get()


async def _until(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(.005)


async def test_browser_reports_active_pcm_and_only_one_fallback(hass, socket_enabled, monkeypatch, caplog):
    from custom_components.voip_stack.core.audio_format import BROWSER_CAPTURE_FORMAT, BROWSER_PLAYBACK_FORMAT
    from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
    from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
    from custom_components.voip_stack.ha.companion import rtc

    caplog.set_level("INFO", logger="custom_components.voip_stack")
    engine = AudioEngine(lambda _: None)
    runtime = SimpleNamespace(media_streams=SimpleNamespace(engine=engine))
    monkeypatch.setattr(rtc, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(rtc, "servers_for", lambda _: [])
    monkeypatch.setattr("aioice.ice.get_host_addresses", lambda **_: ["127.0.0.1"])
    owner = SimpleNamespace(client_id="card", handoff_requested=asyncio.Event(), token=object())
    port = FrameAudioPort(input_format=BROWSER_CAPTURE_FORMAT, output_format=BROWSER_PLAYBACK_FORMAT)
    lease = port.acquire_document(owner, is_current=lambda: True)
    sent = asyncio.Queue()
    upgrade = rtc.BrowserUpgrade(hass, lease, SimpleNamespace(closed=False, send_json=sent.put), 42)
    browser = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    channel = browser.createDataChannel("voip-pcm-v1", ordered=False, maxRetransmits=0)
    try:
        await engine.start()
        await browser.setLocalDescription(await browser.createOffer())
        await upgrade.handle({"type": "rtc_offer", "sdp": browser.localDescription.sdp})
        answer = await asyncio.wait_for(sent.get(), 5)
        await browser.setRemoteDescription(aiortc.RTCSessionDescription(answer["sdp"], "answer"))
        await _until(lambda: channel.readyState == "open")
        await upgrade.handle({"type": "rtc_ready"})
        assert await asyncio.wait_for(sent.get(), 3) == {"type": "rtc_active"}
        channel.close()
        assert await asyncio.wait_for(sent.get(), 3) == {"type": "rtc_fallback"}
        await upgrade.handle({"type": "rtc_fallback"})
        assert lease.current and lease.direct is None and sent.empty()
        assert [r.getMessage() for r in caplog.records if r.name == "voip_stack"
                and r.getMessage().startswith("[042]")] == [
            "[042] Audio: WebRTC | PCM 48 kHz",
            "[042] Audio: WebRTC disconnected -> WebSocket | PCM 48 kHz",
        ]
    finally:
        await upgrade.close()
        await browser.close()
        lease.release()
        await engine.close()


def _loopback(sender):
    # The HA runner advertises a fictitious interface via ifaddr. Keep real
    # candidate gathering and constrain only this peer's bind to loopback.
    ice = sender.transport.transport.iceGatherer._connection
    gather = ice.get_component_candidates

    def candidates(*, component, addresses):
        return gather(component=component, addresses=["127.0.0.1"])

    ice.get_component_candidates = candidates


@asynccontextmanager
async def _connection(consume, *, codec="opus", drift=False):
    # No STUN or TURN. The two independent peers exchange ICE, DTLS and
    # SRTP over their own sockets using the installed aiortc implementation.
    config = RTCConfiguration(iceServers=[])
    source, target = RTCPeerConnection(config), RTCPeerConnection(config)
    feed = _Track()
    sender = source.addTrack(feed)
    source.getTransceivers()[0].setCodecPreferences([
        c for c in RTCRtpSender.getCapabilities("audio").codecs if c.mimeType.lower() == f"audio/{codec}"])
    _loopback(sender)
    _loopback(target.addTrack(_Track()))
    transceiver = target.getTransceivers()[0]
    receiver = transceiver.receiver
    original = receiver._RTCRtpReceiver__jitter_buffer
    if drift:
        # An unknown implementation remains operational via ordinary PCM.
        receiver._RTCRtpReceiver__jitter_buffer = SimpleNamespace(add=original.add, capacity=original.capacity)
    adapter = RtcAudioCodec(transceiver, consume)
    try:
        await source.setLocalDescription(await source.createOffer())
        await target.setRemoteDescription(source.localDescription)
        await target.setLocalDescription(await target.createAnswer())
        adapter.negotiated(target.localDescription.sdp, source.localDescription.sdp)
        await source.setRemoteDescription(target.localDescription)
        await _until(lambda: source.connectionState == target.connectionState == "connected")
        yield feed, sender, receiver, adapter
    finally:
        adapter.close()
        if not drift:
            assert receiver._RTCRtpReceiver__jitter_buffer is original
        await asyncio.gather(target.close(), source.close())


def _pcm(index):
    frame = AudioFrame(format="s16", layout="mono", samples=960)
    frame.planes[0].update(struct.pack("<h", 1200) * 960)
    frame.sample_rate = 48000
    frame.time_base = Fraction(1, 48000)
    frame.pts = 960 * index
    return frame


async def test_real_opus_uses_packet_packing_and_skips_decoder_until_pcm_is_needed(socket_enabled):
    assert aiortc.__version__ == "1.17.2"
    copied = []
    accept = True

    def consume(payload, fmt, timestamp):
        if accept:
            copied.append((payload, fmt, timestamp))
        return accept

    encoder = OpusEncoder(48000, 1)
    payloads = [encoder.encode(struct.pack("<h", 1000 + index * 200) * 960) for index in range(16)]
    async with _connection(consume) as (feed, sender, receiver, adapter):
        assert adapter.target is not None and adapter.target.encoding == "OPUS"
        # Counters belong exclusively to these two peer instances. No codec
        # factory, module or class is replaced for the rest of the process.
        decoder_input = receiver._RTCRtpReceiver__decoder_queue
        decoded = receiver.track._queue
        feed.frames.put_nowait(opus_packet(payloads[0], 0))
        await _until(lambda: sender._RTCRtpSender__encoder is not None)
        sender_encoder = sender._RTCRtpSender__encoder
        with (
            patch.object(sender_encoder, "pack", wraps=sender_encoder.pack) as pack,
            patch.object(sender_encoder, "encode", wraps=sender_encoder.encode) as encode,
            patch.object(decoder_input, "put", wraps=decoder_input.put) as decode,
            patch.object(decoded, "put", wraps=decoded.put) as output,
        ):
            for index in range(1, 12):
                feed.frames.put_nowait(opus_packet(payloads[index], index * 960))
                await asyncio.sleep(.01)
            await _until(lambda: len(copied) == 12)
            assert pack.call_count == 11 and encode.call_count == 0
            assert decode.call_count == output.call_count == 0
            assert [payload for payload, _, _ in copied] == payloads[:12]
            assert all(fmt.payload_type == adapter.target.payload_type and fmt.frame_ms == 20
                       and fmt.max_frame_ms == 20 for _, fmt, _ in copied)
            assert [(stamp - copied[0][2]) & 0xFFFFFFFF for _, _, stamp in copied] == [960 * i for i in range(12)]
            stats = (await receiver.getStats()).values()
            assert any(row.type == "inbound-rtp" and row.packetsReceived == 12 for row in stats)
            accept = False
            for index in range(12, 16):
                feed.frames.put_nowait(opus_packet(payloads[index], index * 960))
                await asyncio.sleep(.01)
            frame = await asyncio.wait_for(receiver.track.recv(), 2)
            assert isinstance(frame, AudioFrame) and frame.samples == 960
            await _until(lambda: output.call_count == 4)
            assert decode.call_count == 4 and len(copied) == 12 and encode.call_count == 0


@pytest.mark.parametrize("codec,drift,rate", [("pcmu", False, 8000), ("opus", True, 48000)])
async def test_normal_audio_track_on_another_codec_or_changed_private_contract(socket_enabled, codec, drift, rate):
    consume = Mock(return_value=True)
    async with _connection(consume, codec=codec, drift=drift) as (feed, _sender, receiver, adapter):
        assert adapter.target is adapter.source is None
        for index in range(9):
            feed.frames.put_nowait(_pcm(index))
            await asyncio.sleep(.01)
        frame = await asyncio.wait_for(receiver.track.recv(), 2)
        assert isinstance(frame, AudioFrame) and frame.sample_rate == rate
        consume.assert_not_called()


def _sdp(pt=111, *, fmtp, preferred, maximum):
    return ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Opus\r\nt=0 0\r\n"
            f"m=audio 9 UDP/TLS/RTP/SAVPF {pt} 0\r\na=rtpmap:{pt} opus/48000/2\r\n"
            f"a=fmtp:{pt} {fmtp}\r\na=ptime:{preferred}\r\na=maxptime:{maximum}\r\na=sendrecv\r\n")


async def test_packet_time_limits_and_reorder_keep_each_payloads_original_type(socket_enabled):
    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    transceiver = peer.addTransceiver("audio")
    accepted = []

    def receive(payload, fmt, stamp):
        accepted.append((payload, fmt, stamp))
        return True

    original = transceiver.receiver._RTCRtpReceiver__jitter_buffer
    adapter = RtcAudioCodec(transceiver, receive)
    local = _sdp(fmtp="maxaveragebitrate=28000", preferred=20, maximum=40)
    remote = _sdp(fmtp="minptime=10;useinbandfec=1", preferred=40, maximum=60)
    try:
        adapter.negotiated(local, remote)
        target = adapter.target
        assert (target.payload_type, target.encoding, target.sample_rate, target.channels) == (111, "OPUS", 48000, 2)
        assert (target.frame_ms, target.min_frame_ms, target.max_frame_ms) == (40, 10, 60)
        assert target.fmtp == "minptime=10;useinbandfec=1"
        fallback = []
        # The packet releasing a frame can belong to a different PT.
        stamps = [(0xFFFFFF00 + i * 480) & 0xFFFFFFFF for i in range(12)]
        for index in (0, 2, 1, 3, 5, 6, 4, 7, 8, 9, 10, 11):
            pt = 0 if index in (1, 6) else 111
            payload = bytes((0x18 if index == 3 else 0x90, index))
            packet = RtpPacket(pt, sequence_number=(65532 + index) & 65535,
                timestamp=stamps[index], ssrc=17, payload=payload)
            packet._data = packet.payload
            pli, frames = adapter.add(packet)
            assert not pli
            fallback.extend(frame.timestamp for frame in frames)
        assert [stamp for _, _, stamp in accepted] == [stamps[i] for i in (0, 2, 4, 5, 7, 8, 9, 10, 11)]
        assert fallback == [stamps[i] for i in (1, 3, 6)]
        assert all(fmt.frame_ms == fmt.max_frame_ms == 10 and fmt.fmtp == "maxaveragebitrate=28000"
                   for _, fmt, _ in accepted)
        adapter.negotiated(local, remote.replace("111", "112"))
        assert adapter.target is adapter.source is None
    finally:
        adapter.close()
        adapter.close()
        assert transceiver.receiver._RTCRtpReceiver__jitter_buffer is original
        await peer.close()


@pytest.mark.parametrize(("toc", "duration"), [(0x80, 120), (0x88, 240), (0x90, 480), (0xF8, 960), (0x18, 2880)])
def test_packet_clock_uses_actual_duration(toc, duration):
    payload = bytes((toc, 0xFF, 0xFE))
    packet = opus_packet(payload, 12345)
    assert bytes(packet) == payload
    assert packet.pts == packet.dts == 12345 and packet.time_base == Fraction(1, 48000)
    assert packet.duration == duration
    with pytest.raises(rtp.RtpError):
        opus_packet(b"\xff", 0)


async def test_missing_opus_packet_does_not_hold_good_audio_or_discard_its_predecessor(socket_enabled):
    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    transceiver = peer.addTransceiver("audio")
    delivered = []

    def accept(payload, fmt, timestamp):
        delivered.append((payload, timestamp))
        return True

    adapter = RtcAudioCodec(transceiver, accept)
    description = _sdp(fmtp="minptime=10", preferred=20, maximum=60)
    now = 0.0

    def send(index, *, ssrc=17):
        payload = bytes((0xF8, index))
        packet = RtpPacket(111, sequence_number=(65532 + index) & 65535,
            timestamp=index * 960, ssrc=ssrc, payload=payload)
        packet._data = payload
        with patch("custom_components.voip_stack.drivers.sip.audio_rtc_codec.monotonic", return_value=now):
            assert adapter.add(packet) == (False, [])

    try:
        adapter.negotiated(description, description)
        for index in (0, 1, 2, 3, 5, 6):
            now = index * .02
            send(index)
        assert [ts // 960 for _, ts in delivered] == [0, 1, 2, 3, 5, 6]
        # Neither the expired packet nor a duplicate can shift later speech.
        send(4)
        send(6)
        send(8)
        now += .003
        send(7)
        assert [ts // 960 for _, ts in delivered] == [0, 1, 2, 3, 5, 6, 7, 8]
        send(10)
        send(0, ssrc=21)
        send(1, ssrc=21)
        assert [ts // 960 for _, ts in delivered[-2:]] == [0, 1]
    finally:
        adapter.close()
        await peer.close()
