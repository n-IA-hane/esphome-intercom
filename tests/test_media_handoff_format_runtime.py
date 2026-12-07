"""Actual receive handoff and browser concealment retain the PCM contract."""

import asyncio

from custom_components.voip_stack.pbx.call.phases import LegKind
from collections import defaultdict
import socket
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from .voip_phase1_support import _load_audio_ws_runtime_module, _load_intercom_module, audio_format, audio_pcm as audio_pcm, rtp, sdp

frames = _load_intercom_module("drivers.ws.audio_ws_frames")
receiver_module = _load_intercom_module("core.media.rtp_audio_receiver")
audio_module = _load_intercom_module("drivers.sip.audio_media_leg")
from .permanent_media_support import attach_runtime, make_audio_leg  # noqa: E402 - load fixture modules before media helpers
relay_module = _load_intercom_module("drivers.sip.sip_rtp_bridge")


def native_leg(fmt):
    return make_audio_leg(relay_module.RtpPeer("127.0.0.1", 40000, fmt.payload_type,
        fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt,
        inbound_rtp_formats=(fmt,), outbound_rtp_formats=(fmt,)))


@pytest.mark.parametrize("mode", ["deferred-reordered", "no-deferred", "same-quantum", "full-quantum", "normalized"])
async def test_native_pcm_connection_preserves_deferred_receive_state(mode):
    fmt = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10, max_frame_ms=20)
    target = audio_format.AudioFormat(8000, "s16le", 1, 10 if mode == "same-quantum" else 20)
    owner = native_leg(fmt)
    source = np.rint(3277 * np.sin(2 * np.pi * 600 * np.arange(480) / 48000)).astype("<i2")
    previous_frames, output = [], []
    previous_format = audio_format.AudioFormat(16000, "s16le", 1, 20) if mode == "normalized" else fmt.audio_format
    old = owner.connect_pcm("browser", lambda pcm, _fmt: previous_frames.append(pcm), previous_format)
    def packet(sequence):
        return rtp.build_packet(rtp.RtpPacket(96, sequence, (sequence - 1) * 480,
            0x123456, source.astype(">i2").tobytes()))
    try:
        owner.receive_rtp(packet(1), ("127.0.0.1", 40000))
        if mode != "no-deferred":
            owner.receive_rtp(packet(3), ("127.0.0.1", 40000))
        decoder, admission = owner.receiver, owner.receiver.receive_state
        native_decoder = decoder._decoders[96]
        prepared = owner.prepare_consumer("application", on_pcm=lambda pcm, _fmt: output.append(pcm), pcm_format=target)
        assert old.current and owner.receiver is decoder
        prepared.commit()
        assert not old.current and owner.receiver is decoder and decoder.receive_state is admission
        assert decoder._decoders[96] is native_decoder and decoder.output_pcm == fmt.audio_format
        owner.receive_rtp(packet(2), ("127.0.0.1", 40000))
        if mode == "no-deferred":
            owner.receive_rtp(packet(3), ("127.0.0.1", 40000))
        assert decoder.receive_state.highest == 3
        for sequence in range(4, 15):
            owner.receive_rtp(packet(sequence), ("127.0.0.1", 40000))
        assert output and all(len(pcm) == target.nominal_frame_bytes for pcm in output)
        values = np.frombuffer(b"".join(output), dtype="<i2") / 32768
        assert np.max(np.abs(values)) <= 0.105
        stable = values[-target.sample_rate // 25:]
        phase = 2 * np.pi * 600 * np.arange(len(stable)) / target.sample_rate
        amplitude = 2 * abs(np.sum(stable * np.exp(1j * phase))) / len(stable)
        assert abs(amplitude - 0.1) < 0.004
    finally:
        await owner.close()


def _encode_independent(values, pcm_format):
    bits = 16 if pcm_format == "s16le" else 32 if pcm_format == "s32le" else 24
    integer = np.rint(values * (1 << (bits - 1))).astype("<i4")
    if pcm_format == "s16le":
        return integer.astype("<i2").tobytes()
    if pcm_format == "s24le":
        return b"".join(int(value).to_bytes(3, "little", signed=True) for value in integer.reshape(-1))
    return integer.tobytes()


async def test_twenty_ms_packet_reaches_new_consumer_under_ten_ms_receive_preference():
    """maxptime admits 20 ms while the leg retains its native receive format."""
    fmt = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10, max_frame_ms=20)
    owner = native_leg(fmt)
    target = audio_format.AudioFormat(8000, "s16le", 1, 20)
    output = []
    source = np.rint(3277 * np.sin(2 * np.pi * 600 * np.arange(960) / 48000)).astype("<i2")
    try:
        owner.connect_pcm("application", lambda pcm, _fmt: output.append(pcm), target)
        owner.receive_rtp(struct.pack("!BBHII", 0x80, 96, 1, 0, 123)
            + source.astype(">i2").tobytes(), ("127.0.0.1", 40000))
        assert len(output) == 1 and len(output[0]) == target.nominal_frame_bytes
        assert owner.receiver.output_pcm == fmt.audio_format
        assert not owner.receiver.has_pending_pcm
    finally:
        await owner.close()


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_connection_prepare_preserves_partial_pcm_and_filter(monkeypatch, cancel):
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    output = audio_format.AudioFormat(48000, "s16le", 1, 10)
    owner, reference = native_leg(fmt), native_leg(fmt)
    actual, expected = [], []
    current = owner.connect_pcm("browser", lambda pcm, _fmt: actual.append(pcm), output)
    reference.connect_pcm("browser", lambda pcm, _fmt: expected.append(pcm), output)
    raw = np.full(160, 1234, dtype=">i2").tobytes()
    def receive(leg, seq, stamp, payload):
        leg.receive_rtp(rtp.build_packet(rtp.RtpPacket(96, seq, stamp, 123, payload)), ("127.0.0.1", 40000))
    try:
        for item in (owner, reference):
            receive(item, 1, 0, raw * 2)
            receive(item, 2, 320, raw)
        converter, pending = current.converter, bytes(owner.receiver._pending)
        def fail_conversion(*_args, **_kwargs):
            if cancel:
                raise asyncio.CancelledError()
            raise RuntimeError("injected prepared conversion failure")
        fail_conversion.same_pcm_format = audio_module.PcmFrameConverter.same_pcm_format
        with monkeypatch.context() as patcher:
            patcher.setattr(audio_module, "PcmFrameConverter", fail_conversion)
            with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
                owner.prepare_consumer("new", on_pcm=lambda *_: None,
                    pcm_format=audio_format.AudioFormat(8000, "s16le", 1, 20))
        assert current.current and current.converter is converter
        assert bytes(owner.receiver._pending) == pending
        assert owner.receiver.output_pcm == fmt.audio_format
        for item in (owner, reference):
            receive(item, 3, 480, raw)
        assert actual == expected and any(any(frame) for frame in actual)
    finally:
        await owner.close()
        await reference.close()


def _decode_independent(data, fmt):
    bits = 16 if fmt.pcm_format == "s16le" else 32 if fmt.pcm_format == "s32le" else 24
    width = fmt.container_bytes_per_sample
    return np.array([int.from_bytes(data[offset:offset + width], "little", signed=True)
                     for offset in range(0, len(data), width)]).reshape(-1, fmt.channels) / (1 << (bits - 1))


@pytest.mark.parametrize("pcm_format", ["s16le", "s24le", "s24le_in_s32", "s32le"])
@pytest.mark.parametrize("channels", [1, 2])
def test_browser_playout_plc_and_recovery_follow_real_sample_format(pcm_format, channels):
    fmt = audio_format.AudioFormat(48000, pcm_format, channels, 10)
    values = np.tile(np.array([0.1, -0.06])[:channels], (fmt.nominal_frame_samples, 1))
    pcm = _encode_independent(values, pcm_format)
    values = _decode_independent(pcm, fmt)
    counters = defaultdict(int)
    from custom_components.voip_stack.core.media.pcm_playout import PcmPlayout
    playout = PcmPlayout(fmt, counters)
    for _ in range(playout.target_frames):
        playout.append(pcm)
    for _ in range(playout.target_frames):
        assert playout.next_frame(fmt.sample_rate) == pcm
    concealed = playout.next_frame(fmt.sample_rate)
    assert len(concealed) == fmt.nominal_frame_bytes
    actual = _decode_independent(concealed, fmt)
    expected = values[-1] * (1 - (np.arange(fmt.nominal_frame_samples) + 1)[:, None] / fmt.nominal_frame_samples)
    np.testing.assert_allclose(actual, expected, atol=1 / 32768)
    assert np.max(np.abs(actual)) <= 0.1 + 1 / 32768
    assert np.max(np.abs(actual[0] - values[-1])) < 0.001
    assert not np.any(actual[-1])
    assert playout.next_frame(fmt.sample_rate) == bytes(fmt.nominal_frame_bytes)
    playout.append(pcm)
    recovered = playout.next_frame(fmt.sample_rate)
    assert len(recovered) == fmt.nominal_frame_bytes
    actual = _decode_independent(recovered, fmt)
    fade = fmt.sample_rate * 2 // 1000
    expected = values.copy()
    expected[:fade] *= (np.arange(fade) + 1)[:, None] / fade
    np.testing.assert_allclose(actual, expected, atol=1 / 32768)
    assert np.max(np.abs(actual[0])) < 0.002
    assert recovered[fade * channels * fmt.container_bytes_per_sample:] == pcm[fade * channels * fmt.container_bytes_per_sample:]
    assert counters["tx_playout_plc"] == 2


@pytest.mark.parametrize("failure", ["prepare", "cancel", "stale"])
async def test_failed_browser_connection_keeps_live_transport_and_original_owner(monkeypatch, failure):
    from .socket_document_test_inputs import SocketBrowser
    from .socket_document_test_inputs import connected_socket_document

    _load_audio_ws_runtime_module()
    fmt = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)
    owner = native_leg(fmt)
    registry = _load_intercom_module("pbx.runtime.registry").CallRegistry()
    registry.activate()
    hass = SimpleNamespace(store={"call_id": "connection-failure"}, data={})
    runtime = attach_runtime(hass, registry, compose_drivers=True)
    endpoint = _load_intercom_module("pbx.account.phone_endpoint").PhoneEndpoint(
        endpoint_id="default", name="Browser", kind="browser")
    runtime.endpoints.register(endpoint)
    registry.bind_endpoint_registry(runtime.endpoints)
    call = registry.upsert("connection-failure", state="in_call", owner='browser_phone',
        source_endpoint_id="default")
    registry.claim_endpoint(call.call_id, "default", role="source")
    registry.add_leg(call.call_id, "sip-peer", kind=LegKind.SIP, role="callee", state="in_call")
    registry.attach_leg_media(call.call_id, "sip-peer", "audio", owner)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
            peer.bind(("127.0.0.1", 0))
            peer.setblocking(False)
            owner.remote_port = peer.getsockname()[1]
            browser = SocketBrowser()
            async with connected_socket_document(hass, runtime, call, owner, browser,
                    endpoint_id="default", document_id="handoff-document") as graph:
                original = owner.attachment
                assert original.current and graph.connection.right_media is owner
                lease, transport, protocol = graph.source.audio_leg.document, owner.transport, owner.transport.get_protocol()
                if failure == "stale":
                    pending = owner.prepare_consumer("successor", on_pcm=lambda *_: None)
                    owner.prepare_media_update(owner.contract).commit()
                    with pytest.raises(_load_intercom_module("pbx.bridge.media_leg").StaleMediaConnection):
                        pending.commit()
                else:
                    def fail(*_args, **_kwargs):
                        if failure == "cancel":
                            raise asyncio.CancelledError()
                        raise RuntimeError("injected connection preparation failure")
                    fail.same_pcm_format = audio_module.PcmFrameConverter.same_pcm_format
                    with monkeypatch.context() as patcher:
                        patcher.setattr(audio_module, "PcmFrameConverter", fail)
                        with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
                            owner.prepare_consumer("successor", on_pcm=lambda *_: None)
                assert original is owner.attachment and original.current and not transport.is_closing()
                assert graph.source.audio_leg.document is lease and lease.current and graph.connection.connected
                assert owner.transport is transport and transport.get_protocol() is protocol
                # One 20-ms document output contains both 10-ms native RTP
                # packets, in their original order and without concealment.
                for offset, level in enumerate((1234, 2345)):
                    payload = np.full(480, level, dtype=">i2").tobytes()
                    await asyncio.get_running_loop().sock_sendto(peer, rtp.build_packet(
                        rtp.RtpPacket(96, 10 + offset, 4800 + 480 * offset, 0x123456, payload)),
                        ("127.0.0.1", owner.local_port))
                async with asyncio.timeout(2):
                    while not any((delivered := await browser.audio.get())[1:]):
                        pass
                assert delivered[1:] == b"".join(np.full(480, value, dtype="<i2").tobytes()
                    for value in (1234, 2345))
                assert not graph.worker.done()
            assert owner.transport is transport and not transport.is_closing()
    finally:
        await registry.shutdown()
        await owner.close()
    assert owner.closed
