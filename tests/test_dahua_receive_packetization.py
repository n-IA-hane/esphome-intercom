"""Issue 161: nominal ptime must not become HA's receive capacity."""

from tests import media_negotiation_inputs as media_inputs

import asyncio
from dataclasses import replace
import logging
import re
import socket
import struct
from types import SimpleNamespace

import pytest

from .sip_peer_sockets import bind_media_pair
from .socket_document_test_inputs import SocketBrowser, owned_sip_client_runtime
from .browser_outbound_test_inputs import browser_outbound as browser_outbound

from .voip_phase1_support import (
    _load_audio_ws_runtime_module, _load_intercom_module,
    audio_format, rtp, sdp, sip, sip_client,
)
from custom_components.voip_stack.pbx.plan.peer_media_profile import legacy_pcm_compatibility


async def _factory_arguments(builder, local_port):
    """Use the production common candidate builder, with no browser SIP source."""
    captured = builder.capture(metadata={"sip_profile": "dahua", "dahua_audio": "pcm"},
        source_video=False, global_video=False, local_port=local_port)
    await asyncio.sleep(0)
    assert captured["supported_recv_rtp_formats"]
    assert captured["supported_send_rtp_formats"]
    assert any(fmt.encoding == "PCM" and fmt.sample_rate == 16000
               for fmt in captured["supported_recv_rtp_formats"])
    assert all(sip_client.HA_AUDIO_CAPABILITIES.supports_rtp(fmt, receive=True)
               for fmt in captured["supported_recv_rtp_formats"])
    assert all(sip_client.HA_AUDIO_CAPABILITIES.supports_rtp(fmt)
               for fmt in captured["supported_send_rtp_formats"])
    assert captured["include_dahua_pcm"] is True
    # The candidate fixture observes constructor options with a reservation
    # double. This wire fixture owns the actual bound UDP socket and lets the
    # production media owner acquire its real lease from that socket.
    captured["media_reservation"] = None
    return captured


@pytest.mark.asyncio
@pytest.mark.parametrize("durations", [(20,) * 6, (40,) * 6, (20, 40, 20, 40, 40, 20)])
@pytest.mark.parametrize("remote_max", [None, 20])
async def test_dahua_factory_sip_to_browser_accepts_receive_packetization(
    caplog, browser_outbound, durations, remote_max,
):
    """Independent SIP and PCM exercise the actual factory, dialog and media owner."""
    view = _load_audio_ws_runtime_module()
    audio_ws = _load_intercom_module("core.media.audio_ws")
    from .socket_document_test_inputs import connected_socket_document
    caplog.set_level(logging.DEBUG, logger=view.__name__)
    caplog.set_level(logging.DEBUG, logger=_load_intercom_module("drivers.sip.audio_media_leg").__name__)
    loop = asyncio.get_running_loop()
    remote = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    remote.bind(("127.0.0.1", 0))
    remote.setblocking(False)
    # Reserve both ports before the SIP transport chooses an ephemeral port.
    media, control = bind_media_pair()
    local_port = media.getsockname()[1]
    requests = []

    class Door(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            request = sip.parse_message(raw)
            requests.append(request)
            if request.method not in {"INVITE", "BYE"}:
                return
            headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
            headers.append(("To", request.header("To") + ";tag=door"))
            body = b""
            if request.method == "INVITE":
                port = self.transport.get_extra_info("sockname")[1]
                headers += [("Contact", f"<sip:door@127.0.0.1:{port}>"), ("Content-Type", "application/sdp")]
                body = (
                    "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Door\r\n"
                    "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                    f"m=audio {remote.getsockname()[1]} RTP/AVP 97\r\n"
                    "a=rtpmap:97 PCM/16000/1\r\na=ptime:20\r\n"
                    + (f"a=maxptime:{remote_max}\r\n" if remote_max else "")
                    + "a=sendrecv\r\n"
                ).encode()
            self.transport.sendto(sip.build_response(200, "OK", headers, body), address)

    transport, _ = await loop.create_datagram_endpoint(Door, local_addr=("127.0.0.1", 0))
    client = sip_client.SipCallClient(**await _factory_arguments(browser_outbound, local_port))
    client.audio_rtp_socket, client.audio_rtcp_socket = media, control
    browser, sessions = SocketBrowser(), {}
    registry = None
    hass = SimpleNamespace(
        data={"voip_stack": {}}, store={"state": "in_call"},
        bus=SimpleNamespace(async_listen=lambda *_: lambda: None),
    )
    try:
        assert await client.invite(
            target="door", remote_host="127.0.0.1",
            remote_sip_port=transport.get_extra_info("sockname")[1], timeout=2,
        ) == "in_call"
        offer = requests[0].body.decode()
        assert "a=ptime:20\r\n" in offer
        maximum = float(re.search(r"a=maxptime:([^\r\n]+)", offer)[1])
        assert maximum >= 40
        hass.store["call_id"] = client.dialog.call_id
        runtime_state = owned_sip_client_runtime(hass, client)
        registry = runtime_state.sip
        sessions = runtime_state.media.sessions_for("audio")
        call_id = client.dialog.call_id
        call = registry.get_session(call_id)
        driver = call.legs[call_id].driver
        audio = driver.acquire_audio()
        assert (audio.contract.send_format.encoding, audio.contract.send_format.frame_ms) == ("PCM", 20)
        assert audio.contract.recv_format.frame_ms == 20
        assert audio.contract.recv_format.max_frame_ms == maximum
        if remote_max:
            assert audio.contract.send_format.max_frame_ms == remote_max
        assert client.audio_rtp_socket is None and client.audio_media is audio
        async with connected_socket_document(hass, runtime_state, call, audio, browser,
                endpoint_id="default", document_id="packetization-document", peer_driver=driver) as graph:
            native = []
            graph.connection.observe_audio(lambda side, pcm, _fmt: native.append(pcm) if side == "right" else None)
            assert graph.receipt.current and graph.connection.right_media is audio
            receive = audio_format.parse_audio_format_token(browser.json[0]["rx_format"])
            assert receive.sample_rate == 48000

            # Independent RTP construction also permits an intentionally oversized
            # receive datagram, beyond both negotiated capacity and the 12 KiB cap.
            oversized = struct.pack("!BBHII", 0x80, 97, 65528, 0, 123) + b"\x01\x02" * 6145
            await loop.sock_sendto(remote, oversized, ("127.0.0.1", local_port))
            expected, timestamp = [], 0
            for index, (duration, delay) in enumerate(zip(durations, (.036, .044, .052, .028, .040, .047), strict=True)):
                count = 16 * duration
                payload = struct.pack(f"<{count}h", *(200 + ((timestamp + i) * 7) % 2000 for i in range(count)))
                expected.append(payload)
                packet = struct.pack("!BBHII", 0x80, 97, (65529 + index) & 65535, timestamp, 123) + payload
                await loop.sock_sendto(remote, packet, ("127.0.0.1", local_port))
                timestamp += count
                await asyncio.sleep(delay)
            frames = []
            async with asyncio.timeout(1):
                while len(frames) < sum(durations) // 20:
                    pcm = audio_ws.decode_audio_frame(await browser.audio.get())
                    if any(pcm):
                        frames.append(pcm)
            assert all(len(frame) == receive.nominal_frame_bytes for frame in frames)
            assert sum(len(frame) for frame in frames) == receive.sample_rate * sum(durations) // 1000 * 2
            # Preserve the original independent byte oracle before the browser SRC,
            # then separately prove that all real duration reaches the 48k edge.
            assert b"".join(native) == b"".join(expected)
            assert any(b"".join(frames))
            while not browser.audio.empty():
                assert not any(audio_ws.decode_audio_frame(browser.audio.get_nowait()))
            # Actual sender pacing/geometry remains 20 ms despite 40 ms receive.
            outgoing = [rtp.parse_packet((await asyncio.wait_for(loop.sock_recvfrom(remote, 2048), 1))[0])
                        for _ in range(4)]
            assert all(packet.payload_type == 97 and len(packet.payload) == 640 for packet in outgoing)
            assert [(right.timestamp - left.timestamp) & 0xFFFFFFFF
                    for left, right in zip(outgoing, outgoing[1:])] == [320] * 3
    finally:
        if registry is not None:
            await registry.shutdown()
            assert not registry.sessions
        else:
            await client.terminate(timeout=1)
            await client.close()
        transport.close()
        remote.close()
    assert audio.counters["rtp_rx"] == len(durations)
    expected_wire_bytes = sum(durations) * 32 + 12 * len(durations)
    assert audio.counters["rtp_rx_bytes"] == expected_wire_bytes
    assert audio.counters["drop_payload_size"] == audio.counters["decode_error"] == 1
    # The single oversized datagram is not a generic decoder failure. The SIP
    # owner reports the wire facts; the document reports only its actual frames.
    assert any(f"SIP audio retired call_id={call_id} port={local_port} rtp_rx={len(durations)} "
               f"rtp_rx_bytes={expected_wire_bytes}" in row.message and
               "drop_size=1 drop_error=0" in row.message and row.levelno == logging.DEBUG
               for row in caplog.records)
    ws_count = hass.store["ws_tx"]
    assert ws_count >= len(frames) and not hass.store.get("rtp_rx_packets", 0)
    assert any(f"Document audio detached call_id={call_id} participant={graph.source.leg.leg_id} "
               f"ws_rx=0 ws_tx={ws_count}" in row.message and row.levelno == logging.DEBUG
               for row in caplog.records)
    assert client.dialog is None and client.transport is None and not sessions
    assert any(request.method == "BYE" for request in requests)
    for port in (local_port, local_port + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reopened:
            reopened.bind(("127.0.0.1", port))


@pytest.mark.parametrize("encoding,rate,pt", [("L16", 16000, 96), ("PCMU", 8000, 0), ("PCM", 16000, 97)])
@pytest.mark.parametrize("explicit_max", [None, 20])
def test_local_offer_receive_capacity_and_explicit_limit(encoding, rate, pt, explicit_max):
    capabilities = sip_client.HA_AUDIO_CAPABILITIES
    receiver = _load_intercom_module("core.media.rtp_audio_receiver").RtpAudioReceiver
    fmt = sdp.RtpPcmFormat(pt, encoding, rate, 1, 20)
    options = ({"send_rtp_formats": (fmt,), "recv_rtp_formats": (replace(fmt, max_frame_ms=explicit_max),)}
               if explicit_max else {})
    offer = media_inputs.build_offer_directional(
        "127.0.0.1", "127.0.0.1", 40000, [fmt.audio_format], [fmt.audio_format],
        include_common_codecs=encoding == "PCMU", compatibility=legacy_pcm_compatibility(encoding == "PCM"),
        local_capabilities=capabilities, **options,
    )
    answer = (
        "v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Peer\r\n"
        "c=IN IP4 127.0.0.2\r\nt=0 0\r\n"
        f"m=audio 41000 RTP/AVP {pt}\r\na=rtpmap:{pt} {encoding}/{rate}/1\r\n"
        "a=ptime:20\r\na=maxptime:20\r\na=sendrecv\r\n"
    )
    selected = media_inputs.negotiate_answer_directional(
        answer, [fmt.audio_format], [fmt.audio_format], local_offer_sdp=offer,
        compatibility=legacy_pcm_compatibility(encoding == "PCM"), local_capabilities=capabilities,
    )
    assert selected is not None
    assert selected.send.frame_ms == 20 and selected.send.max_frame_ms == 20
    assert selected.recv.frame_ms == 20
    payload = b"\xce" * (rate * 40 // 1000) if encoding == "PCMU" else b"\x01\x02" * (rate * 40 // 1000)
    decoder = receiver(selected.recv)
    if explicit_max:
        assert selected.recv.max_frame_ms == explicit_max
        with pytest.raises(rtp.RtpError, match="payload too large"):
            decoder.decode(selected.recv.payload_type, payload, normalize_frames=True)
    else:
        assert selected.recv.max_frame_ms > 20
        assert len(decoder.decode(selected.recv.payload_type, payload, normalize_frames=True)) == 2
        with pytest.raises(rtp.RtpError, match="payload too large"):
            decoder.decode(selected.recv.payload_type, b"\x00" * (12 * 1024 + 2))


@pytest.mark.parametrize("frame_ms", [10, 16])
def test_explicit_esp_receiver_contract_is_unchanged(frame_ms):
    send = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)
    recv = sdp.RtpPcmFormat(97, "L16", 16000, 1, frame_ms, max_frame_ms=frame_ms)
    receiver_wide = replace(send, frame_ms=frame_ms, max_frame_ms=frame_ms)
    args = ("127.0.0.1", "127.0.0.1", 40000, [send.audio_format,recv.audio_format], [recv.audio_format,receiver_wide.audio_format])
    options = dict(
        send_rtp_formats=(send,recv), recv_rtp_formats=(recv,receiver_wide),
        )
    previous = media_inputs.build_offer_directional(*args, **options)
    current = media_inputs.build_offer_directional(
        *args, **options, local_capabilities=sip_client.HA_AUDIO_CAPABILITIES,
    )
    assert current == previous
    assert f"a=ptime:{frame_ms}\r\n" in current
    # The active composer serializes the explicit receiver ceiling, including
    # when it equals the recommendation. Neither capability owner may widen it.
    assert sdp.parse_sdp(current)["maxptime"] == frame_ms
