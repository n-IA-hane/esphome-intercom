"""Issue 115: all negotiated RTP audio payloads must reach browser playback."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from tests import media_negotiation_inputs as media_inputs

from .socket_document_test_inputs import SocketBrowser, owned_sip_client_runtime


import asyncio
import math
import json
import socket
import struct
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from .voip_phase1_support import (
    _load_audio_ws_runtime_module, _load_intercom_module,
    audio_format, rtp, sdp, sip, sip_client,
)
from custom_components.voip_stack.pbx.plan.peer_media_profile import legacy_pcm_compatibility
from .permanent_media_support import attach_runtime, make_audio_leg


def test_media_view_uses_the_canonical_codec_and_format_types():
    view = _load_audio_ws_runtime_module()
    assert view.RtpPayloadEncoder is sip_client.RtpPayloadEncoder
    selected = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    assert view.RtpPayloadEncoder(selected).encode(b"\x34\x12" * 320) == b"\x12\x34" * 320


def test_dahua_answer_order_yields_to_explicit_policy_and_established_binding():
    from dataclasses import replace
    from importlib import import_module

    codec_policy = import_module(f"{sdp.__package__}.codec_policy")
    preferred = [audio_format.AudioFormat(rate, "s16le", 1, 20) for rate in (16000, 8000)]
    prefix = ("v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\ns=Door\r\n"
              "c=IN IP4 192.0.2.10\r\nt=0 0\r\n")
    attributes = ("a=rtpmap:97 PCM/16000\r\na=rtpmap:0 PCMU/8000\r\n"
                  "a=ptime:20\r\na=maxptime:20\r\na=sendrecv\r\n")
    offer = prefix + "m=audio 40000 RTP/AVP 97 0\r\n" + attributes
    answer = prefix + "m=audio 41000 RTP/AVP 0 97\r\n" + attributes

    def apply(**kwargs):
        return media_inputs.negotiate_answer_directional(answer, preferred, preferred,
            local_offer_sdp=offer, compatibility=legacy_pcm_compatibility(True), **kwargs)

    selected = apply()
    assert selected is not None
    assert selected.send.payload_type == 0
    assert selected.recv.payload_type == 0
    explicit = apply(codec_policy=codec_policy.CodecPolicy(audio=("PCM",)))
    assert explicit is not None and explicit.send.payload_type == 97
    established = apply(established=replace(explicit, send=explicit.recv))
    assert established is not None and established.send.payload_type == 97
    for allowed in (("PCM", "PCMU"), ("PCMU", "PCM")):
        filtered = apply(codec_policy=codec_policy.CodecPolicy(audio=allowed))
        assert filtered is not None
        assert filtered.send.payload_type == 0
        assert filtered.recv.payload_type == 0


def test_browser_codec_follow_keeps_pending_48k_capture_and_six_khz_content():
    from importlib import import_module

    bridge = import_module(f"{sdp.__package__}.media.bridge")
    pcm = import_module(f"{sdp.__package__}.audio_pcm")
    initial = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    following = sdp.RtpPcmFormat(97, "PCM", 16000, 1, 20)
    plan = bridge.plan_browser_audio(initial, following)
    encoder = sip_client.RtpPayloadEncoder(initial, send_formats=(initial, following),
        match_received_codec=True, input_format=plan.encoder_input)
    try:
        assert encoder.input_format == audio_format.AudioFormat(48000, "s16le", 1, 20)
        assert len(encoder.encode(bytes(encoder.input_format.nominal_frame_bytes))) == 160
        converter = pcm.PcmFrameConverter(plan.microphone, encoder.input_format)
        samples = [round(5000 * math.sin(2 * math.pi * 6000 * index / 48000))
                   for index in range(960)]
        assert converter.convert(struct.pack("<480h", *samples[:480])) == []
        assert converter.has_pending_pcm
        assert encoder.follow_received(following)
        frames = converter.convert(struct.pack("<480h", *samples[480:]))
        assert len(frames) == 1
        assert not converter.has_pending_pcm
        decoded = struct.unpack("<320h", encoder.encode(frames[0]))
        stable = decoded[64:]
        sine = [math.sin(2 * math.pi * 6000 * index / 16000) for index in range(len(stable))]
        cosine = [math.cos(2 * math.pi * 6000 * index / 16000) for index in range(len(stable))]
        a = 2 * sum(value * wave for value, wave in zip(stable, sine)) / len(stable)
        b = 2 * sum(value * wave for value, wave in zip(stable, cosine)) / len(stable)
        assert abs(math.hypot(a, b) - 5000) <= 128
        assert encoder.fmt == following
    finally:
        encoder.close()


@pytest.mark.asyncio
async def test_permanent_leg_codec_follow_preserves_unsent_native_six_khz_pcm():
    """An independent RTP codec switch cannot discard or narrow queued capture."""
    initial = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    following = sdp.RtpPcmFormat(97, "PCM", 16000, 1, 20)
    microphone = audio_format.AudioFormat(48000, "s16le", 1, 10)
    remote = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    remote.bind(("127.0.0.1", 0))
    remote.setblocking(False)
    peer = _load_intercom_module("drivers.sip.sip_rtp_bridge").RtpPeer(
        "127.0.0.1", remote.getsockname()[1], 0, initial.audio_format,
        rtp_format=initial, send_rtp_format=initial,
        inbound_rtp_formats=(initial, following), outbound_rtp_formats=(initial, following),
        match_received_codec=True)
    leg = make_audio_leg(peer)
    loop = asyncio.get_running_loop()
    try:
        await leg.start()
        original = leg.encoder, leg.sender, leg.transport, leg.stream.rtcp_transport
        samples = [round(5000 * math.sin(2 * math.pi * 6000 * index / 48000))
                   for index in range(960)]
        leg.queue_pcm(struct.pack("<480h", *samples[:480]), microphone)
        assert leg.queued_pcm_frames == 0
        # This packet independently signals the other already negotiated
        # encoder; its little-endian PCM mapping is the Dahua compatibility.
        packet = struct.pack("!BBHII", 0x80, 97, 1, 0, 123) + bytes(640)
        await loop.sock_sendto(remote, packet, ("127.0.0.1", leg.local_port))
        async with asyncio.timeout(1):
            while leg.encoder.fmt != following:
                await asyncio.sleep(.001)
        leg.queue_pcm(struct.pack("<480h", *samples[480:]), microphone)
        assert leg.queued_pcm_frames == 1, "A codec switch lost the pending 10 ms capture fragment"
        assert leg.send_queued_pcm() == 1
        raw, _ = await asyncio.wait_for(loop.sock_recvfrom(remote, 2048), 1)
        version, payload_type = raw[:2]
        assert version == 0x80 and payload_type & 127 == 97 and len(raw) == 12 + 640
        decoded = struct.unpack("<320h", raw[12:])[64:]
        sine = [math.sin(2 * math.pi * 6000 * index / 16000) for index in range(len(decoded))]
        cosine = [math.cos(2 * math.pi * 6000 * index / 16000) for index in range(len(decoded))]
        a = 2 * sum(value * wave for value, wave in zip(decoded, sine)) / len(decoded)
        b = 2 * sum(value * wave for value, wave in zip(decoded, cosine)) / len(decoded)
        assert abs(math.hypot(a, b) - 5000) <= 128
        assert (leg.encoder, leg.sender, leg.transport, leg.stream.rtcp_transport) == original
        assert leg.queued_pcm_frames == 0
    finally:
        await leg.close()
        remote.close()


@pytest.mark.parametrize("wire,expected_rate", [
    (sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 60), 48000),
    (sdp.RtpPcmFormat(111, "OPUS", 48000, 2, 2.5), 48000),
    (sdp.RtpPcmFormat(96, "L16", 32000, 1, 16.03125), 32000),
])
def test_browser_encoder_input_preserves_long_and_fractional_wire_quanta(wire, expected_rate):
    from importlib import import_module

    bridge = import_module(f"{sdp.__package__}.media.bridge")
    plan = bridge.plan_browser_audio(wire, wire)
    assert plan.microphone.sample_rate == 48000
    assert plan.microphone.frame_ms == 10
    assert plan.encoder_input.sample_rate == expected_rate
    assert plan.encoder_input.frame_ms == wire.audio_format.frame_ms


@pytest.mark.asyncio
@pytest.mark.parametrize(("frame_ms", "late_wakeups"), [
    pytest.param(frame_ms, False, id=str(frame_ms)) for frame_ms in [2.5, 15, 32, 40]
] + [
    pytest.param(frame_ms, True, id=f"{frame_ms}-late-wakeups") for frame_ms in [2.5, 10, 15, 32, 40]
])
async def test_browser_runtime_preserves_negotiated_fractional_playout_clock(monkeypatch, frame_ms, late_wakeups):
    """Exercise the document/peer bridge with real codecs and a controlled scheduler."""
    from .permanent_media_support import make_memory_audio_leg
    from .socket_document_test_inputs import connected_socket_document

    _load_audio_ws_runtime_module()
    bridge = _load_intercom_module("pbx.bridge.pcm_connection")
    registry = _load_intercom_module("pbx.runtime.registry").CallRegistry()
    registry.activate()
    hass = SimpleNamespace(store={"call_id": "generic-quantum"}, data={})
    runtime = attach_runtime(hass, registry, compose_drivers=True)
    runtime.endpoints.register(_load_intercom_module("pbx.account.phone_endpoint").PhoneEndpoint(
        endpoint_id="default", name="Browser", kind="browser"))
    registry.bind_endpoint_registry(runtime.endpoints)
    call = registry.upsert("generic-quantum", state="in_call", owner='browser_phone',
        source_endpoint_id="default")
    registry.claim_endpoint(call.call_id, "default", role="source")
    fmt = sdp.RtpPcmFormat(96, "L16", 8000, 1, frame_ms)
    relay = _load_intercom_module("drivers.sip.sip_rtp_bridge")
    peer = relay.RtpPeer("192.0.2.1", 40000, fmt.payload_type, fmt.audio_format,
        rtp_format=fmt, send_rtp_format=fmt)
    leg = make_memory_audio_leg(relay.peer_audio_contract(peer, call_id="wire-clock"))
    registry.add_leg(call.call_id, "wire-clock", kind=LegKind.SIP, role="callee", state="in_call")
    registry.attach_leg_media(call.call_id, "wire-clock", "audio", leg)
    start, complete, paused = asyncio.Event(), asyncio.Event(), asyncio.Event()
    clock = [0.0]
    packets, sent_at = [], []
    interval = frame_ms / 1000
    ticks = 100 if late_wakeups else 5

    class Timer:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        def get_running_loop(self):
            return SimpleNamespace(time=lambda: clock[0])

        async def sleep(self, delay):
            await start.wait()
            if len(sent_at) >= ticks:
                await paused.wait()
            deadline = clock[0] + delay
            instant = deadline / interval
            if late_wakeups:
                # A periodic independent source occupies the scheduler for
                # 0.1 quantum per 0.2 quantum. At t=10 a single longer
                # stall lasts 0.9 quantum. Both media clocks see this timeline.
                slot = math.floor(round(instant * 5, 11)) / 5
                instant = max(instant, slot + .1,
                    10.9 if 10 - 1e-10 <= instant <= 10.9 else 0)
            # Returning from the installed timer means the requested deadline
            # was reached; division into quanta must not round it backwards.
            clock[0] = math.nextafter(max(deadline, instant * interval), math.inf)
            await asyncio.sleep(0)

    def send(raw, _address):
        packets.append(raw)
        sent_at.append(clock[0])
        if len(packets) == ticks:
            complete.set()

    monkeypatch.setattr(bridge, "asyncio", Timer())
    monkeypatch.setattr(leg.transport, "sendto", send)
    browser = SocketBrowser()
    try:
        async with connected_socket_document(hass, runtime, call, leg, browser,
                endpoint_id="default", document_id="clock-document") as graph:
            assert graph.media.frame_audio is document_audio_port(graph.source.leg)
            assert browser.json[0]["selected_tx_format"] == "48000:s16le:1:10"
            start.set()
            await asyncio.wait_for(complete.wait(), 1)
        assert not leg.closed, "A browser connection cannot close its signaling leg"
    finally:
        await registry.shutdown()

    gaps = [right - left for left, right in zip(sent_at, sent_at[1:])]
    if late_wakeups:
        # The former T/2 spacing clamp carried lateness into the next ticks.
        # After the 0.9T wake, a 0.2T gap is legal: ptime is a media quantum,
        # not minimum datagram spacing. Recover the original absolute grid.
        assert min(gaps) > 0
        assert sent_at[-20:] == pytest.approx([
            (tick + .1) * interval for tick in range(ticks - 20, ticks)
        ])
        assert gaps[-20:] == pytest.approx([interval] * 20)
        assert sent_at[-1] - sent_at[0] <= ticks * interval + 1e-12
    else:
        assert gaps == pytest.approx([interval] * 4)
    assert len(packets) == ticks
    parsed = [rtp.parse_packet(packet) for packet in packets]
    assert all(len(packet.payload) == fmt.audio_format.nominal_frame_bytes for packet in parsed)
    assert [(right.timestamp - left.timestamp) & 0xFFFFFFFF for left, right in
        zip(parsed, parsed[1:])] == [fmt.rtp_timestamp_step] * (ticks - 1)
    assert not runtime.media.owners_for("audio") and not runtime.media.sessions_for("audio")
    assert leg.closed


async def _exercise_dahua_call(monkeypatch, user_agent, *, symmetric=False, pcm_tx_pt=97, delayed_playback=False,
                               dtmf_reconfigure=False, dtmf_interrupt="", answer_prefers_pcm=False):
    """Independent SDP and PCM bytes reproduce the reporter's PT97/0 mismatch."""
    from contextlib import AsyncExitStack
    from .socket_document_test_inputs import connected_socket_document, socket_call_runtime

    _load_audio_ws_runtime_module()
    audio_ws = _load_intercom_module("core.media.audio_ws")
    loop = asyncio.get_running_loop()
    remote = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    remote.bind(("127.0.0.1", 0))
    remote.setblocking(False)
    remote_port = remote.getsockname()[1]
    bus_events = []
    hass = SimpleNamespace(
        data={"voip_stack": {}}, store={"state": "in_call"},
        bus=SimpleNamespace(async_listen=lambda *_args: lambda: None,
            async_fire=lambda event, payload, **_: bus_events.append((event, payload))),
    )
    runtime_state = socket_call_runtime(hass)
    port_range = _load_intercom_module("core.media.ports").RtpPortRange(16000, 30000)
    reservation = runtime_state.rtp_port_pool.reserve(port_range, count=1)
    reservation.bind_audio_sockets()
    local_port, = reservation.ports
    reserved_rtp = reservation.audio_socket(local_port)
    reserved_rtcp = reservation.audio_socket(local_port + 1)
    assert reserved_rtp is not None and reserved_rtcp is not None
    requests = []
    pcm_rx_pt = 97

    class DoorStation(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            nonlocal pcm_rx_pt
            request = sip.parse_message(raw)
            requests.append(request)
            if request.method not in {"INVITE", "BYE"}:
                return
            headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
            to = request.header("To")
            headers.append(("To", to if ";tag=" in to else to + ";tag=door"))
            body = b""
            if request.method == "INVITE":
                if not user_agent:
                    # Keep the manual contact's conflicting PCM answer tied
                    # to its offered L16/8000 mapping, independently of the
                    # automatic catalog's dynamic payload numbering.
                    pcm_rx_pt = next(int(line.split(b":", 1)[1].split()[0])
                        for line in request.body.splitlines()
                        if line.startswith(b"a=rtpmap:") and line.split()[1] == b"L16/8000/1")
                port = self.transport.get_extra_info("sockname")[1]
                headers += [("Contact", f"<sip:door@127.0.0.1:{port}>"), ("Content-Type", "application/sdp")]
                body = (
                    "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Door\r\n"
                    "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                    f"m=audio {remote_port} RTP/AVP "
                    + (f"{pcm_tx_pt} 0 " if answer_prefers_pcm else
                       f"0 {pcm_tx_pt if user_agent else pcm_rx_pt} ")
                    + f"{100 if user_agent else 99}\r\n"
                    + (f"a=rtpmap:{pcm_tx_pt} PCM/16000\r\na=rtpmap:0 PCMU/8000\r\n" if user_agent else
                       f"a=rtpmap:0 PCMU/8000\r\na=rtpmap:{pcm_rx_pt} PCM/16000\r\n")
                    + f"a=rtpmap:{100 if user_agent else 99} telephone-event/8000\r\n"
                    f"a=fmtp:{100 if user_agent else 99} 0-15\r\na=sendrecv\r\n"
                    "m=video 45002 RTP/AVP 105\r\na=framerate:20.000000\r\n"
                    "a=rtpmap:105 H264/90000\r\na=sendrecv\r\n"
                ).encode()
            self.transport.sendto(sip.build_response(200, "OK", headers, body), address)

    transport, _ = await loop.create_datagram_endpoint(DoorStation, local_addr=("127.0.0.1", 0))
    pcmu = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    formats = _load_intercom_module("audio_format").HA_TRUNK_AUDIO_FORMATS
    from custom_components.voip_stack.core.codec_policy import CodecPolicy

    # This Standard negative explicitly preserves its offered L16 alias to
    # verify that an unapproved PCM answer cannot reinterpret that payload.
    standard_policy = None if user_agent else CodecPolicy(audio=("PCMU", "L16"))
    client = sip_client.SipCallClient(
        local_ip="127.0.0.1", local_name="Browser", local_sip_port=0,
        local_rtp_port=local_port, media_reservation=reservation, supported_send_formats=list(formats),
        supported_recv_formats=list(formats), include_common_codecs=True,
        peer_user_agent=user_agent, match_received_codec=symmetric, local_video_rtp_port=41002,
        codec_policy=standard_policy,
        video_formats=(sdp.RtpVideoFormat(
            payload_type=105, profile_level_id="42001f",
            packetization_mode=0, level_asymmetry_allowed=False,
        ),), video_direction="recvonly",
    )
    browser = SocketBrowser()
    documents = AsyncExitStack()
    pending_update = None
    registry = None
    sessions = {}
    try:
        assert await client.invite(
            target="door", remote_host="127.0.0.1",
            remote_sip_port=transport.get_extra_info("sockname")[1], timeout=2,
        ) == "in_call"
        assert client.dialog.local_video_direction == "recvonly"
        assert client.dialog.video_format.packetization_mode == 0
        assert b"a=recvonly" in requests[0].body
        assert (b"a=rtpmap:97 PCM/16000" in requests[0].body) is bool(user_agent)
        if not user_agent:
            assert f"a=rtpmap:{pcm_rx_pt} L16/8000/1".encode() in requests[0].body
        assert b"a=rtpmap:0 PCMU/8000" in requests[0].body
        assert b"b=RS:0\r\nb=RR:0" in requests[0].body
        hass.store["call_id"] = client.dialog.call_id
        owned_sip_client_runtime(hass, client, runtime=runtime_state)
        registry = runtime_state.sip
        sessions = runtime_state.media.sessions_for("audio")
        call_id = client.dialog.call_id
        owner = registry.get_session(call_id)
        driver = owner.legs[call_id].driver
        audio = driver.acquire_audio()
        await audio.start()
        assert audio.stream.rtp_socket is reserved_rtp and audio.stream.rtcp_socket is reserved_rtcp
        native_pcm = asyncio.Queue()
        audio.observe_pcm(lambda pcm, _fmt: native_pcm.put_nowait(pcm))

        async def document_signal():
            async with asyncio.timeout(1):
                while True:
                    frame = audio_ws.decode_audio_frame(await browser.audio.get())
                    if any(frame):
                        return frame

        def clear_native():
            while not native_pcm.empty():
                native_pcm.get_nowait()

        source_sequence = 65520 if delayed_playback else 1
        source_timestamps = {8000: 0, 16000: 0}

        async def send(pt, payload):
            nonlocal source_sequence
            rate = 8000 if pt == 0 else 16000
            timestamp = source_timestamps[rate]
            packet = rtp.build_packet(rtp.RtpPacket(
                payload_type=pt, sequence=source_sequence, timestamp=timestamp,
                ssrc=123, payload=payload,
            ))
            source_sequence = (source_sequence + 1) & 0xFFFF
            if pt != 111:  # Injected unknown payload is not another media quantum.
                source_timestamps[rate] += len(payload) // (1 if pt == 0 else 2)
            await loop.sock_sendto(remote, packet, ("127.0.0.1", local_port))

        async def first_rtp_before_ready():
            # This peer has received its SIP answer before its document's
            # playback acknowledgement. It sends four distinct 20-ms quanta.
            for encoded in (0xCE, 0xBE, 0xAE, 0x9E):
                await send(0, bytes([encoded]) * 160)
                await asyncio.sleep(.02)
            assert browser.audio.empty()

        graph = await documents.enter_async_context(connected_socket_document(hass,
            runtime_state, owner, audio, browser, endpoint_id="default", document_id="door-document",
            peer_driver=driver, before_ready=first_rtp_before_ready if delayed_playback else None))
        lease = graph.source.audio_leg.document
        receipt = graph.receipt
        signaling_call, attachment, strategy = client._media_signaling.current()
        assert signaling_call is owner and receipt.current and lease.current
        assert attachment is audio.attachment and attachment.current and strategy is attachment.signaling
        capture = audio_format.parse_audio_format_token(browser.json[0]["tx_format"])
        receive = audio_format.parse_audio_format_token(browser.json[0]["rx_format"])
        assert (capture.sample_rate, capture.frame_ms) == (48000, 10)
        if delayed_playback:
            for encoded in (0xCE, 0xBE, 0xAE, 0x9E):
                frame = await document_signal()
                value = encoded ^ 0xFF
                expected = (((value & 0x0F) * 8 + 132) << ((value >> 4) & 7)) - 132
                assert len(frame) == receive.nominal_frame_bytes
                assert all(abs(value - expected) <= 2 for value in struct.unpack(f"<{len(frame)//2}h", frame)[-64:])

        clear_native()
        await send(pcm_rx_pt, struct.pack("<320h", *([1000] * 320)))
        expected_bytes = receive.nominal_frame_bytes
        if user_agent:
            first = await document_signal()
            assert len(first) == expected_bytes
            samples = struct.unpack(f"<{len(first) // 2}h", first)
            assert all(abs(sample - 1000) <= 2 for sample in samples[-64:])
        else:
            # The manual contact offers L16/8000. An answer's conflicting
            # PCM mapping must not silently reinterpret that payload as Dahua PCM.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(native_pcm.get(), .05)
            while not browser.audio.empty():
                assert not any(audio_ws.decode_audio_frame(browser.audio.get_nowait()))

        # A payload present in the same answer remains valid even when the
        # peer changes encoder without a new offer. Mu-law 0xff decodes to zero.
        clear_native()
        await send(0, b"\xff" * 160)
        assert not any(await asyncio.wait_for(native_pcm.get(), 1))
        second = audio_ws.decode_audio_frame(await asyncio.wait_for(browser.audio.get(), 1))
        assert len(second) == expected_bytes
        assert all(abs(sample) <= 2 for sample in struct.unpack(f"<{len(second) // 2}h", second)[-64:])

        clear_native()
        dropped = audio.counters["drop_payload"]
        await send(111, b"\xff" * 160)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(native_pcm.get(), .05)
        assert audio.counters["drop_payload"] == dropped + 1
        assert not graph.worker.done() and receipt.current

        from aiohttp import WSMsgType

        # Nonzero, frame-distinct microphone samples cross the real encoder.
        # Both signed PCM and mu-law are decoded independently below.
        pcm_output = bool(user_agent and (symmetric or answer_prefers_pcm))
        expected_rate = 16000 if pcm_output else 8000
        expected_frames = [
            tuple(int(5500 * math.sin(2 * math.pi * (430 + frame * 37) * i / expected_rate))
                  for i in range(expected_rate // 50))
            for frame in range(8)
        ]

        if symmetric:
            expected_frames = [tuple([1200 + frame * 100] * 160) for frame in range(8)]

        if symmetric:
            # Establish the received codec before starting microphone capture;
            # frames transmitted before that observation legitimately use PCMU.
            await send(97, struct.pack("<320h", *([1000] * 320)))
            await document_signal()

        # Queue less than the production 200 ms limit before measuring. This
        # tests the encoder and its pacing, not synthetic microphone scheduler
        # starvation when the test process first loads a receive resampler.
        for frame, expected in enumerate(expected_frames):
            count = capture.sample_rate // 50  # The same independent 20 ms signal.
            samples = ([expected[-1]] * count if symmetric else
                [int(5500 * math.sin(2 * math.pi * (430 + frame * 37) * index / capture.sample_rate))
                 for index in range(count)])
            for offset in range(0, count, capture.nominal_frame_samples):
                chunk = samples[offset:offset + capture.nominal_frame_samples]
                await browser.messages.put(SimpleNamespace(type=WSMsgType.BINARY,
                    data=audio_ws.encode_audio_frame(struct.pack(f"<{len(chunk)}h", *chunk))))

        async def microphone_and_door():
            for _index in range(len(expected_frames)):
                # The peer's active input encoder cannot silently replace
                # the destination contract chosen from its SDP answer.
                await send(
                    97 if user_agent else 0,
                    struct.pack("<320h", *([1000] * 320)) if user_agent else b"\xce" * 160,
                )
                await asyncio.sleep(.02)

        producer = asyncio.create_task(microphone_and_door())
        outgoing_packets = []
        arrival_times = []
        decoded_frames = []
        try:
            for frame_index, expected in enumerate(expected_frames):
                async with asyncio.timeout(1):
                    while True:
                        outgoing, address = await loop.sock_recvfrom(remote, 2048)
                        packet = rtp.parse_packet(outgoing)
                        # Capture starts after negotiation. Initial RTP silence
                        # can precede its first sample, but never replace one.
                        initial_silence = (
                            packet.payload_type == 0 and packet.payload == b"\xff" * 160
                        ) or (
                            packet.payload_type == pcm_tx_pt and packet.payload == bytes(640)
                        )
                        if outgoing_packets or not initial_silence:
                            break
                arrival_times.append(loop.time())
                outgoing_packets.append(packet)
                assert address == ("127.0.0.1", local_port)
                if pcm_output:
                    assert packet.payload_type == pcm_tx_pt  # Answer mapping, not RX97.
                    assert len(packet.payload) == 640
                    decoded = struct.unpack("<320h", packet.payload)
                    assert browser.json[0]["tx_format"] == "48000:s16le:1:10"
                    if symmetric:
                        assert all(abs(value - expected[-1]) <= 3 for value in decoded[64:])
                else:
                    assert packet.payload_type == 0
                    assert len(packet.payload) == 160
                    decoded = []
                    for value in packet.payload:
                        u = value ^ 0xff
                        magnitude = (((u & 15) << 3) + 132) << ((u >> 4) & 7)
                        decoded.append(132 - magnitude if u & 128 else magnitude - 132)
                if not symmetric:
                    # Preserve the frequency/level/error gates and the same
                    # 8ms FIR startup allowance for either independent decoder.
                    frequency = 430 + frame_index * 37
                    stable = decoded[expected_rate * 8 // 1000:]
                    sine = [math.sin(2 * math.pi * frequency * index / expected_rate) for index in range(len(stable))]
                    cosine = [math.cos(2 * math.pi * frequency * index / expected_rate) for index in range(len(stable))]
                    aa, bb = sum(value * value for value in sine), sum(value * value for value in cosine)
                    ab = sum(left * right for left, right in zip(sine, cosine))
                    ay = sum(left * right for left, right in zip(sine, stable))
                    by = sum(left * right for left, right in zip(cosine, stable))
                    a, b = (ay * bb - by * ab) / (aa * bb - ab * ab), (by * aa - ay * ab) / (aa * bb - ab * ab)
                    assert abs(math.hypot(a, b) - 5500) <= 128
                    assert math.sqrt(sum((value - a * left - b * right) ** 2
                        for value, left, right in zip(stable, sine, cosine)) / len(stable)) <= 128
                    assert sum(sample * sample for sample in decoded) / len(decoded) > 10_000_000
                decoded_frames.append(tuple(decoded))
                received = await document_signal()
                assert len(received) == expected_bytes
                assert any(received)
            await producer
        finally:
            if not producer.done():
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
        for before, after in zip(outgoing_packets, outgoing_packets[1:]):
            assert (after.sequence - before.sequence) % 65536 == 1
            assert (after.timestamp - before.timestamp) % (1 << 32) == (320 if pcm_output else 160)
            assert after.ssrc == before.ssrc
        # Prevent an implementation that bursts all frames immediately.
        assert .10 <= arrival_times[-1] - arrival_times[0] < .8
        if answer_prefers_pcm:
            assert (client.dialog.send_format.payload_type, client.dialog.send_format.encoding,
                client.dialog.send_format.sample_rate, client.dialog.send_format.frame_ms) == (
                    pcm_tx_pt, "PCM", 16000, 20)
        else:
            assert client.dialog.send_format == pcmu

        if symmetric:
            # The telephone-event clock stays 8 kHz while audio now uses
            # 16 kHz. It needs its own RTP source, and a key press must not
            # be split by a new incoming codec choice.
            await browser.messages.put(SimpleNamespace(
                type=WSMsgType.TEXT,
                data=json.dumps({"type": "dtmf", "digit": "5", "duration_ms": 40}),
            ))
            events = []
            initial_dtmf_payload = audio.outgoing_dtmf_format().payload_type
            async with asyncio.timeout(2):
                while len([item for item in events if item.payload[1] & 128]) < 3:
                    raw, _address = await loop.sock_recvfrom(remote, 2048)
                    packet = rtp.parse_packet(raw)
                    if packet.payload_type in {initial_dtmf_payload, 110, 126} and len(packet.payload) == 4:
                        events.append(packet)
                        if len(events) == 1:
                            assert [payload["digit"] for _, payload in bus_events
                                    if payload.get("event_type") == "dtmf"] == ["5"]
                            if dtmf_interrupt == "close":
                                await browser.messages.put(None)
                                await asyncio.wait_for(graph.worker, 1)
                                assert not lease.current and not lease.send_dtmf("7")
                                assert receipt.current and audio.attachment is attachment
                            if dtmf_reconfigure == "dialog":
                                # Use the production offer negotiator and the
                                # browser session's actual committed-update API.
                                body = (f"v=0\r\nc=IN IP4 127.0.0.1\r\nm=audio {remote_port} RTP/AVP 110 126\r\n"
                                        "a=rtpmap:110 L16/48000/1\r\na=rtpmap:126 telephone-event/48000\r\n"
                                        "a=fmtp:126 6\r\na=ptime:10\r\na=sendrecv\r\n")
                                reoffer = sip.parse_message(sip.build_request("INVITE", "sip:Browser@127.0.0.1",
                                    [("Content-Type", "application/sdp"), ("Contact",
                                      f"<sip:door@127.0.0.1:{transport.get_extra_info('sockname')[1]}>")], body.encode()))
                                candidate, _ = client._answer_remote_offer(reoffer)
                                assert candidate is not None
                                browser.ready.clear()
                                accepted = await client.on_media_update(client.dialog, candidate, "INVITE")
                                assert accepted is not None
                                async def accept_dialog():
                                    from custom_components.voip_stack.core.sip_dialog import (
                                        AcceptedMediaCommitResult, commit_accepted_media, notify_media_commit,
                                    )

                                    participant = owner.legs[client.dialog.call_id]
                                    previous_receipt = participant.accepted_media_receipt
                                    assert previous_receipt.current
                                    await accepted.commit()
                                    client.dialog = candidate
                                    assert commit_accepted_media(accepted.commit_accepted, candidate) is AcceptedMediaCommitResult.COMMITTED
                                    current = participant.accepted_media_receipt
                                    assert current is not previous_receipt and current.current
                                    notify_media_commit(accepted.on_committed, candidate)
                                pending_update = asyncio.create_task(accept_dialog())
                            elif dtmf_reconfigure:
                                # A stale UI projection cannot change an active
                                # event. The next mapping comes from one accepted
                                # leg contract, serialized after the terminal repeats.
                                # The renderer's stale cached contract is not an
                                # authority for the already-admitted RTP event.
                                browser.json[-1]["dtmf_clock_rate"] = 48000
                                browser.json[-1]["dtmf_payload_type"] = 110
                                browser.json[-1]["dtmf_events"] = [6]
                                next_dtmf = sdp.RtpDtmfFormat(110, 48000, frozenset({6}))
                                revision = audio.prepare_media_update(replace(
                                    audio.contract, send_dtmf_formats=(next_dtmf,),
                                    dtmf_direction=None))
                                pending_update = asyncio.create_task(revision.async_commit())
                            if pending_update is not None:
                                await asyncio.sleep(0)
                                if pending_update.done():
                                    pending_update.result()
                                assert not pending_update.done()
                            await send(0, b"\xff" * 160)
            assert {item.payload_type for item in events} == {initial_dtmf_payload}
            assert len({item.timestamp for item in events}) == 1
            assert len({item.ssrc for item in events}) == 1
            assert events[0].ssrc != outgoing_packets[-1].ssrc
            assert all(struct.unpack("!H", item.payload[2:])[0] == 320 for item in events[-3:])
            if dtmf_interrupt == "close":
                assert all(packet.payload[0] == 5 for packet in events)
                assert sum(bool(packet.payload[1] & 128) for packet in events) == 3
                await registry.shutdown()
                assert not receipt.current and not attachment.current and audio.closed
                while True:
                    try:
                        remote.recv(2048)
                    except BlockingIOError:
                        break
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(loop.sock_recvfrom(remote, 2048), .05)
                return tuple(decoded_frames)
            if dtmf_reconfigure:
                await asyncio.wait_for(pending_update, 1)
                if dtmf_reconfigure == "dialog":
                    assert audio.media_generation == 1 and receipt.current and lease.current
                    assert driver.leg.accepted_media_receipt.current
                    assert len(browser.json) == 1 and browser.json[0]["tx_format"] == capture.wire_token()
                await browser.messages.put(SimpleNamespace(type=WSMsgType.TEXT,
                    data=json.dumps({"type": "dtmf", "digit": "6", "duration_ms": 40})))
                following = []
                async with asyncio.timeout(2):
                    while len([item for item in following if item.payload[1] & 128]) < 3:
                        raw, _address = await loop.sock_recvfrom(remote, 2048)
                        packet = rtp.parse_packet(raw)
                        if packet.payload_type == (126 if dtmf_reconfigure == "dialog" else 110):
                            following.append(packet)
                assert all(struct.unpack("!H", item.payload[2:])[0] == 1920 for item in following[-3:])
                if dtmf_reconfigure == "dialog":
                    return tuple(decoded_frames)
            # Once the key press has finished, the next valid PCMU packet may
            # change TX back. RFC 7160 starts a new source for the new clock.
            await send(0, b"\xff" * 160)
            async with asyncio.timeout(1):
                while True:
                    raw, _address = await loop.sock_recvfrom(remote, 2048)
                    packet = rtp.parse_packet(raw)
                    if packet.payload_type == 0:
                        assert packet.ssrc != outgoing_packets[-1].ssrc
                        break
            for _ in range(2):
                await asyncio.wait_for(browser.audio.get(), 1)

        if user_agent:
            # RFC 3264 overlap accepts in-flight packets under the old mapping,
            # but that overlap must expire rather than keeping stale codecs forever.
            receiver_module = sys.modules[type(audio.receiver).__module__]
            real_monotonic = receiver_module.monotonic
            clock_offset = [0.0]
            # Advance the mapping lease without freezing the reorder deadline.
            monkeypatch.setattr(receiver_module, "monotonic",
                lambda: real_monotonic() + clock_offset[0])
            # Retire the primary PCM mapping as well as its accepted alias.
            accepted_generation = audio.media_generation
            await audio.prepare_media_update(replace(
                audio.contract, recv_format=pcmu, recv_formats=(pcmu,))).async_commit()
            assert audio.media_generation == accepted_generation + 1
            assert audio.rtcp is None and client.audio_rtcp_socket is None
            assert len(browser.json) == 1 and graph.source.audio_leg.document is lease and lease.current
            assert not any(resource.name.startswith("audio_rtcp:") for resource in owner.resources)
            while not browser.audio.empty():
                browser.audio.get_nowait()
            clear_native()
            await send(97, struct.pack("<320h", *([1000] * 320)))
            overlap = await document_signal()
            assert len(overlap) == expected_bytes
            assert any(await asyncio.wait_for(native_pcm.get(), 1))
            clear_native()
            clock_offset[0] += 61
            await send(97, struct.pack("<320h", *([1000] * 320)))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(native_pcm.get(), .05)
            while not browser.audio.empty():
                assert not any(audio_ws.decode_audio_frame(browser.audio.get_nowait()))
            await send(0, b"\xff" * 160)
            assert not any(await asyncio.wait_for(native_pcm.get(), 1))
            current = audio_ws.decode_audio_frame(await asyncio.wait_for(browser.audio.get(), 1))
            assert len(current) == expected_bytes and current == bytes(expected_bytes)
    finally:
        if pending_update is not None and not pending_update.done():
            pending_update.cancel()
            await asyncio.gather(pending_update, return_exceptions=True)
        await documents.aclose()
        if registry is not None:
            await registry.shutdown()
            assert not registry.sessions
        else:
            await client.terminate(timeout=1)
            await client.close()
        transport.close()
        remote.close()
        assert not runtime_state.rtp_port_pool.snapshot().used_ports
        assert reserved_rtp.fileno() == reserved_rtcp.fileno() == -1
        assert client.dialog is None
        assert client.transport is None
        assert not sessions
        assert any(request.method == "BYE" for request in requests)
    return tuple(decoded_frames)


@pytest.mark.asyncio
@pytest.mark.parametrize("user_agent", ["Dahua UAC/V4.511.0.0", ""])
async def test_dahua_pcm_and_pcmu_answer_delivers_actual_rtp_to_browser(monkeypatch, user_agent):
    """Full automatic/manual contact offers, video and two clean call cycles."""
    for _ in range(2):
        with monkeypatch.context() as patcher:
            await _exercise_dahua_call(patcher, user_agent)


@pytest.mark.asyncio
async def test_registered_and_manual_dahua_transmit_identical_nonzero_pcmu(monkeypatch):
    captured = []
    for user_agent in ("Dahua UAC/V4.511.0.0", ""):
        with monkeypatch.context() as patcher:
            captured.append(await _exercise_dahua_call(patcher, user_agent))
    assert captured[0] == captured[1]


@pytest.mark.asyncio
async def test_profiled_pcm_first_receiver_has_independent_nonzero_pcm_in_both_directions(monkeypatch):
    decoded = await _exercise_dahua_call(monkeypatch, "Dahua UAC/V4.511.0.0",
        answer_prefers_pcm=True)
    assert len(decoded) == 8 and all(len(frame) == 320 and any(frame) for frame in decoded)


@pytest.mark.asyncio
@pytest.mark.parametrize("pcm_tx_pt", [97, 112])
async def test_symmetric_dahua_transmits_pcm_using_answer_mapping(monkeypatch, pcm_tx_pt):
    for _ in range(2):
        await _exercise_dahua_call(monkeypatch, "Dahua UAC/V4.511.0.0", symmetric=True, pcm_tx_pt=pcm_tx_pt)


@pytest.mark.asyncio
async def test_browser_digit_keeps_old_mapping_when_attributes_change_mid_event(monkeypatch):
    await _exercise_dahua_call(monkeypatch, "Dahua UAC/V4.511.0.0", symmetric=True, dtmf_reconfigure=True)


@pytest.mark.asyncio
async def test_browser_digit_stops_on_socket_close(monkeypatch):
    await _exercise_dahua_call(monkeypatch, "Dahua UAC/V4.511.0.0", symmetric=True, dtmf_interrupt="close")


@pytest.mark.asyncio
async def test_browser_reinvite_applies_after_digit_then_next_digit_uses_new_clock(monkeypatch):
    await _exercise_dahua_call(monkeypatch, "Dahua UAC/V4.511.0.0", symmetric=True, dtmf_reconfigure="dialog")


async def test_immediate_sip_answer_preserves_audio_until_browser_is_ready(monkeypatch):
    await _exercise_dahua_call(monkeypatch, "", delayed_playback=True)
