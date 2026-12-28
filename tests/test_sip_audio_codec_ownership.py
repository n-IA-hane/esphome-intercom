"""Verify codec work at the worker's real RTP ingress and egress."""

import asyncio
from contextlib import ExitStack
from dataclasses import replace
import sys

import pytest

from custom_components.voip_stack.core import g711, rtp, rtp_payload
from custom_components.voip_stack.core.audio_format import LOCAL_PCM_FORMAT
from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
from custom_components.voip_stack.core.sdp_types import RtpPcmFormat
from custom_components.voip_stack.drivers.sip import audio_process
from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
from custom_components.voip_stack.drivers.sip.audio_recording import observe_recording
from custom_components.voip_stack.drivers.sip.audio_worker import AudioWorker
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay

from .sip_peer_sockets import bind_media_pair


class _MeasuredWorker(AudioWorker):
    """Count codec calls without replacing any media or socket operation."""

    def __init__(self, emit):
        super().__init__(emit)
        self.calls = [0, 0]

    def counted(self, method, index):
        def call(*args, **kwargs):
            self.calls[index] += 1
            return method(*args, **kwargs)
        return call

    async def handle(self, op, args, data, fds):
        if op == "counts":
            return self.calls
        result = await super().handle(op, args, data, fds)
        if op == "open":
            leg = self.ports[args[0]].leg
            leg.receiver.decode_packet = self.counted(leg.receiver.decode_packet, 0)
            leg.encoder.encode = self.counted(leg.encoder.encode, 1)
        return result


if __name__ == "__main__":
    asyncio.run(audio_process.serve(int(sys.argv[1]), _MeasuredWorker))


G722 = RtpPcmFormat(9, "G722", 8000, 1, 20, max_frame_ms=20)
PCMU = RtpPcmFormat(0, "PCMU", 8000, 1, 20, max_frame_ms=20)
PCMA = RtpPcmFormat(8, "PCMA", 8000, 1, 20, max_frame_ms=20)


def _worker_leg(stack, engine, fmt):
    peer, _control = (stack.enter_context(sock) for sock in bind_media_pair())
    local, rtcp = (stack.enter_context(sock) for sock in bind_media_pair())
    stream = MediaStream(local.getsockname()[1], rtp_socket=local, rtcp_socket=rtcp)
    stream.engine = engine
    contract = LocalAudioContract(call_id=f"leg-{stream.local_port}",
        remote_rtp_host="127.0.0.1", remote_rtp_port=peer.getsockname()[1],
        source_host="127.0.0.1", recv_format=fmt, send_format=fmt,
        recv_formats=(fmt,), send_formats=(fmt,), audio_rtcp_allowed=False)
    return AudioMediaLeg(contract, stream), peer


@pytest.mark.parametrize("incoming,target", [
    (G722, G722), (G722, replace(G722, frame_ms=10, max_frame_ms=10)),
    (G722, PCMU), (PCMA, PCMU), (PCMU, PCMA),
], ids=["forwarded", "repacketized", "converted", "alaw-to-ulaw", "ulaw-to-alaw"])
async def test_only_the_worker_encodes_and_a_recording_shares_its_decoder(monkeypatch, incoming, target):
    monkeypatch.setattr(audio_process, "_WORKER", __name__)
    failures = []
    engine = AudioEngine(failures.append)
    loop = asyncio.get_running_loop()
    if incoming == G722:
        encoder = rtp_payload.RtpPayloadEncoder(G722)
        payloads = [encoder.encode(bytes([n, 9]) * 320) for n in range(7)]
        encoder.close()
        expected = payloads if target.encoding == G722.encoding else None
    else:
        payloads = [bytes((160*n + i) % 256 for i in range(160)) for n in range(7)]
        decode, encode = ((g711.alaw_to_s16le, g711.s16le_to_ulaw) if incoming == PCMA
                          else (g711.ulaw_to_s16le, g711.s16le_to_alaw))
        expected = [encode(decode(payload)) for payload in payloads]
    encoded = expected is not None

    def unexpected_codec(*_args, **_kwargs):
        raise AssertionError("The host constructed a second G.722 context")

    monkeypatch.setattr(rtp_payload, "G722Encoder", unexpected_codec)
    monkeypatch.setattr(rtp_payload, "G722Decoder", unexpected_codec)
    with ExitStack() as stack:
        left, source = _worker_leg(stack, engine, incoming)
        right, sink = _worker_leg(stack, engine, target)
        relay = SipRtpRelay(left_media=left, right_media=right)

        async def send(n):
            raw = rtp.build_packet(rtp.RtpPacket(incoming.payload_type, 100+n, 160*n, 77, payloads[n]))
            await loop.sock_sendto(source, raw, ("127.0.0.1", left.local_port))
            packets = [rtp.parse_packet(await asyncio.wait_for(loop.sock_recv(sink, 4096), 2))
                       for _ in range(incoming.frame_ms // target.frame_ms)]
            assert all(p.payload_type == target.payload_type and len(p.payload) == target.frame_ms * 8
                       for p in packets)
            if encoded:
                assert b"".join(p.payload for p in packets) == expected[n]
            return await engine.process.request("counts")

        try:
            await relay.start()
            assert left.encoder._codec is None and right.encoder._codec is None
            assert left.encoder.fmt == incoming and right.encoder.fmt == target
            await engine.process.request("counts")
            for n in range(2):
                assert await send(n) == ([0, 0] if encoded else [n + 1, n + 1])
            if incoming != G722:
                assert not relay.left_to_right_passthrough
                assert relay.audio_operations[0] == "codec_converted"

            first, second, recording, finished = [], [], [], []

            def capture(side, data, fmt, *, captured_at):
                recording.append((side, data, fmt, captured_at))

            stop_recording = await observe_recording(relay, capture, finished.append, 3)
            remove = left.observe_pcm(lambda data, fmt: first.append((data, fmt)))
            remove_second = left.observe_pcm(lambda data, fmt: second.append((data, fmt)))
            await engine.process.request("counts")
            assert await send(2) == ([1, 0] if encoded else [3, 3])
            assert first == second and len(first) == 1
            assert len(first[0][0]) == incoming.audio_format.nominal_frame_bytes
            assert first[0][1] == incoming.audio_format
            remove()
            assert await send(3) == ([2, 0] if encoded else [4, 4])
            assert len(first) == 1 and len(second) == 2
            remove_second()
            await stop_recording()
            assert finished == ["stopped"] and not engine.recordings
            assert b"".join(data for _, data, _, _ in recording) == b"".join(data for data, _ in second)
            assert all(side == "left" and fmt == incoming.audio_format and stamp > 0
                       for side, _, fmt, stamp in recording)
            await engine.process.request("counts")
            assert await send(4) == ([2, 0] if encoded else [5, 5])

            def failing_tap(*_):
                raise ValueError("Recorder stopped")

            unsubscribe = left.observe_pcm(failing_tap)
            await engine.process.request("counts")
            assert await send(5) == ([3, 0] if encoded else [6, 6])
            assert not left.receiver.has_pcm_observers
            await engine.process.request("counts")
            assert await send(6) == ([3, 0] if encoded else [7, 7])
            unsubscribe()
            assert left.receiver._decoders == right.receiver._decoders == {}
            assert not failures
        finally:
            await relay.stop()
            await asyncio.gather(left.close(), right.close())
            await engine.close()
        assert not engine.ports
        # A short call can end before the first periodic statistics snapshot.
        assert left.rx_packets == len(payloads)
        assert right.tx_packets == len(payloads) * (incoming.frame_ms // target.frame_ms)


async def test_host_prepares_consumer_and_format_changes_without_local_dsp():
    with ExitStack() as stack:
        leg, _ = _worker_leg(stack, AudioEngine(lambda _: None), PCMU)
        try:
            attached = leg.connect_pcm("listener", lambda *_: None, LOCAL_PCM_FORMAT)
            assert attached.converter is None
            contract = replace(leg.contract, send_formats=(G722, PCMU),
                               send_format=G722, match_received_codec=True)
            proposal = leg.prepare_media_update(contract)
            try:
                assert proposal.converter is None and proposal.encoder._codec is None
                proposal.commit()
            finally:
                proposal.discard()
            assert leg.encoder.fmt == G722
            for fmt in (PCMU, G722):
                assert leg.encoder.follow_received(fmt, native_input=True)
                assert leg.encoder.fmt == fmt and leg.output_format == fmt.audio_format
                assert leg.encoder._codec is None and leg.encoder._converter is None
        finally:
            await leg.close()


@pytest.mark.parametrize("state", ["talk", "held", "receive_only", "replaced", "two_way"])
async def test_worker_starts_only_the_public_leg_and_stops_when_media_flows(state, caplog):
    """Stop startup silence as soon as the path carries RTP or is withdrawn."""
    caplog.set_level("INFO", logger="custom_components.voip_stack")
    failures = []
    engine = AudioEngine(failures.append)
    loop = asyncio.get_running_loop()
    with ExitStack() as stack:
        left, source = _worker_leg(stack, engine, PCMA)
        right, sink = _worker_leg(stack, engine, PCMA)
        right.nat_traversal = True
        if state in {"held", "receive_only"}:
            right.prepare_media_update(replace(right.contract, remote_audio_connection_held=state == "held",
                local_audio_direction="recvonly" if state == "receive_only" else "sendrecv")).commit()
        relay = SipRtpRelay(left_media=left, right_media=right)

        async def receive():
            raw, address = await asyncio.wait_for(loop.sock_recvfrom(sink, 4096), 2)
            assert address[:2] == ("127.0.0.1", right.local_port)
            return rtp.parse_packet(raw)

        try:
            await relay.start()
            if state in {"talk", "replaced", "two_way"}:
                first, second = await receive(), await receive()
                assert first.payload_type == second.payload_type == PCMA.payload_type
                assert first.payload == second.payload == g711.s16le_to_alaw(bytes(320))
                assert (second.sequence - first.sequence) & 65535 == 1
                assert (second.timestamp - first.timestamp) & 0xFFFFFFFF == 160
                if state == "replaced":
                    await relay.stop()
                else:
                    # No codec hop or SSRC change on the first real voice frame.
                    voice = bytes(range(160))
                    await loop.sock_sendto(source, rtp.build_packet(rtp.RtpPacket(8, 201, 1400, 7, voice)),
                        ("127.0.0.1", left.local_port))
                    packet = await receive()
                    assert packet.payload == voice
                    assert packet.ssrc == first.ssrc == second.ssrc
                    assert (packet.sequence - second.sequence) & 65535 == 1
                    assert (packet.timestamp - second.timestamp) & 0xFFFFFFFF == 160
            # Cross the slower retry even if the answering peer never sends audio.
            await asyncio.sleep(.65)
            for sock in (source, sink):
                with pytest.raises(BlockingIOError):
                    sock.recvfrom(4096)
            if state == "two_way":
                # A final packet just before hangup may miss the last statistics report.
                await loop.sock_sendto(sink, rtp.build_packet(rtp.RtpPacket(8, 41, 640, 9, voice)),
                    ("127.0.0.1", right.local_port))
                assert rtp.parse_packet(await asyncio.wait_for(loop.sock_recv(source, 4096), 2)).payload == voice
        finally:
            await relay.stop()
            await asyncio.gather(left.close(), right.close())
            await engine.close()
        assert not engine.ports and not failures
        assert ("Check the advertised media address and NAT port mapping" in caplog.text) == (state == "talk")
