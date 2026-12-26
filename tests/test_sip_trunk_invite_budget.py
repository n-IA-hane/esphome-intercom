"""A real registered UDP flow keeps compact authenticated INVITE bytes and SDP."""

import asyncio
import hashlib
import logging
import re

import pytest

from .sip_peer_sockets import reserve_udp_tcp_sockets
from .voip_phase1_support import audio_format, sdp, sip, sip_client, sip_trunk
from custom_components.voip_stack.core.codec_policy import CodecPolicy, available_audio_codecs
from custom_components.voip_stack.core.media.local_offer import LocalOfferStatus
from custom_components.voip_stack.core.sip_invite_size import InviteSizePolicy
from custom_components.voip_stack.drivers.sip.peer_capabilities import sip_target_rtp_audio_profile
from custom_components.voip_stack.drivers.sip.trunk_signaling import reuse_registered_trunk_flow


def _check_fragmentation_warnings(caplog, expected_sizes, *, private_values=()):
    records = [record for record in caplog.records
               if "IP fragmentation may be needed" in record.getMessage()]
    assert len(records) == len(expected_sizes)
    for record, size in zip(records, expected_sizes, strict=True):
        assert record.levelno == logging.WARNING
        message = record.getMessage()
        assert re.search(rf"\bbytes={size}\b", message)
        assert all(value not in message for value in private_values)


@pytest.mark.parametrize(("transport", "path_mtu", "name_length"), [
    ("UDP", 0, 1550),
    ("TCP", 0, 1550),
    ("UDP", 600, 300),
])
async def test_initial_invite_fragmentation_warning_counts_transactions(transport, path_mtu, name_length, caplog):
    invites = []
    responses = asyncio.Queue()

    def send(raw):
        request = sip.parse_message(raw)
        if request.method == "INVITE":
            invites.append(raw)
            if transport == "TCP" or len(invites) == 2:
                responses.put_nowait(sip.build_uas_response(request, 486, "Busy Here", to_tag="peer"))

    client = sip_client.SipCallClient(
        local_ip="127.0.0.1", local_sip_port=5060, local_rtp_port=41000,
        local_uri_user="caller", local_name="private-caller-" + "x" * name_length,
        signaling_transport=transport,
    )
    client.invite_size_policy = InviteSizePolicy(path_mtu=path_mtu)
    client.use_reused_signaling_flow(send=send, responses=responses, close=lambda: None)
    try:
        result = await client.invite(target="private-callee", remote_host="127.0.0.1",
                                     remote_sip_port=5070, delayed_offer=True, timeout=2)
        assert result == "busy"
        initial = invites[0]
        if path_mtu:
            assert path_mtu - 28 < len(initial) < 1300
        else:
            assert len(initial) > 1470
        if transport == "UDP":
            assert invites == [initial, initial]
        else:
            assert invites == [initial]
        _check_fragmentation_warnings(caplog, [len(initial)] if transport == "UDP" else [],
                                      private_values=("private-caller", "private-callee"))
    finally:
        await client.close()


def _check_digest(request, header, nonce, qop, algorithm):
    values = dict((key, value.strip('"')) for key, value in re.findall(
        r'(\w+)=("[^"]*"|[^, ]+)', request.header(header)))
    def digest(value):
        raw = value if isinstance(value, bytes) else value.encode()
        return hashlib.new("sha256" if algorithm == "SHA-256" else "md5", raw).hexdigest()
    entity = ":" + digest(request.body) if qop == "auth-int" else ""
    expected = digest(
        f'{digest("line:provider.example:fixture-only")}:{nonce}:{values["nc"]}:'
        f'{values["cnonce"]}:{qop}:{digest("INVITE:" + request.uri + entity)}'
    )
    assert values["response"] == expected
    assert values["uri"] == request.uri
    assert values["nc"] == "00000001"
    assert values["qop"] == qop
    assert values["algorithm"] == algorithm


@pytest.mark.parametrize(("status", "qop", "route"), [
    *((status, qop, route) for status in (401, 407) for qop in ("auth", "auth-int")
      for route in ("recvonly-video", "large-challenge")),
    (407, "auth", "automatic-audio"),
    (407, "auth", "configured-audio"),
    (407, "auth", "configured-audio-permuted"),
])
async def test_trunk_authenticated_invite_uses_the_original_udp_flow(status, qop, route, record_property, caplog):
    large_retry = route == "large-challenge"
    configured = {
        "configured-audio": ("G722", "PCMU", "PCMA"),
        "configured-audio-permuted": ("PCMA", "PCMU", "G722"),
    }.get(route)
    audio_only = route == "automatic-audio" or configured is not None
    wire, failures = [], []
    header = "Authorization" if status == 401 else "Proxy-Authorization"
    challenge_name = "WWW-Authenticate" if status == 401 else "Proxy-Authenticate"
    nonce = "fixture-provider-nonce-" + ("n" * (1600 if large_retry else 24))
    algorithm = "SHA-256" if qop == "auth-int" else "MD5"
    challenge = f'Digest realm="provider.example", nonce="{nonce}", opaque="provider-route", algorithm={algorithm}, qop="{qop}"'

    class Provider(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport
            self.dropped_refresh = False

        def datagram_received(self, raw, address):
            try:
                request = sip.parse_message(raw)
                wire.append((request, address, raw))
                if request.method == "ACK":
                    return
                if request.method == "INVITE" and sip.extract_tag(request.header("To")) and not self.dropped_refresh:
                    self.dropped_refresh = True
                    return
                if request.method == "INVITE" and not (request.header(header) or sip.extract_tag(request.header("To"))):
                    response = sip.build_uas_response(
                        request, status, "Unauthorized" if status == 401 else "Proxy Authentication Required",
                        to_tag="provider-challenge", extra_headers=((challenge_name, challenge),),
                    )
                else:
                    body = b""
                    if request.method == "INVITE":
                        if not sip.extract_tag(request.header("To")):
                            _check_digest(request, header, nonce, qop, algorithm)
                        audio = sdp.offered_pcm_formats(request.body)[0]
                        video = sdp.offered_video_formats(request.body)
                        body = sdp.build_answer_directional(
                            "127.0.0.1", "127.0.0.1", 42000, audio, audio,
                            remote_sdp=request.body, video_port=42002 if video else 0,
                            video_format=video[0] if video else None, video_direction="sendonly",
                        ).encode()
                    extra = (("Contact", f"<sip:line@127.0.0.1:{port}>"), ("Expires", "300")) if request.method == "REGISTER" else ()
                    response = sip.build_uas_response(
                        request, 200, "OK", to_tag="provider-dialog",
                        contact_uri=f"sip:callee@127.0.0.1:{port};transport=udp",
                        body=body,
                        extra_headers=extra,
                    )
                self.transport.sendto(response, address)
            except BaseException as error:
                failures.append(error)

    loop = asyncio.get_running_loop()
    udp, tcp = reserve_udp_tcp_sockets()
    peer, _ = await loop.create_datagram_endpoint(Provider, sock=udp)
    port = peer.get_extra_info("sockname")[1]
    trunk = sip_trunk.SipTrunkClient(
        config=sip_trunk.SipTrunkConfig(
            enabled=True, transport="udp", server="127.0.0.1", port=port,
            domain="provider.example", username="line", auth_username="line",
            password="fixture-only", expires=300, options_interval=30,
            audio_codecs=configured,
            media_nat_mode="direct", allow_large_invite_tcp=True,
        ),
        local_ip="127.0.0.1", local_sip_port=5060,
    )
    client = None
    tcp_attempts = []

    async def reject_tcp(_reader, writer):
        tcp_attempts.append(writer.get_extra_info("peername"))
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(reject_tcp, sock=tcp)
    try:
        await trunk._connect_udp()
        trunk._ensure_receive_task()
        assert await trunk.register(timeout=2) == "registered"
        original_transport = trunk.transport
        profile = (sip_target_rtp_audio_profile(None, codec_policy=CodecPolicy(audio=configured), trunk=True)
                   if audio_only else None)
        client = sip_client.SipCallClient(
            local_ip="127.0.0.1", local_name='Reception "North"',
            local_uri_user="original-caller", local_sip_port=trunk._udp_local_port,
            local_rtp_port=41000,
            supported_formats=[audio_format.AudioFormat(16000, frame_ms=20)],
            username="line", password="fixture-only", include_common_codecs=False,
            audio_profile=profile,
            local_video_rtp_port=0 if audio_only else 41002,
            video_formats=() if audio_only else (sdp.DEFAULT_VIDEO_FORMATS[-1],),
            video_direction="inactive" if audio_only else "recvonly",
        )
        assert reuse_registered_trunk_flow(trunk, client)
        user = "+441234567890123" if audio_only else "0044123400"
        target = f"sip:{user}@provider.example;user=phone"
        result = await client.invite(
            target=user, remote_host="provider.example", remote_sip_port=5060,
            request_uri=target, timeout=2,
        )
        assert not failures, failures
        invites = [(message, address, raw) for message, address, raw in wire if message.method == "INVITE"]
        assert result == "in_call"
        assert len(invites) == 2
        assert not tcp_attempts
        registered_address = next(address for message, address, _raw in wire if message.method == "REGISTER")
        assert all(address == registered_address for _message, address, _raw in invites)
        assert client.signaling_transport == "UDP"
        assert trunk.transport is original_transport
        first, final = invites[0][0], invites[1][0]
        for label, (message, _, raw) in zip(("initial", "authenticated"), invites, strict=True):
            headers, _, body = raw.partition(b"\r\n\r\n")
            assert body == message.body
            digest_bytes = sum(len(line) + 2 for line in headers.split(b"\r\n")
                if line.lower().startswith((b"authorization:", b"proxy-authorization:")))
            record_property(f"{label}_sip_bytes", len(raw))
            record_property(f"{label}_request_line_and_header_bytes", len(headers) + 4)
            record_property(f"{label}_digest_header_bytes", digest_bytes)
            lengths = {"session": 0, "audio": 0, "video": 0}
            section = "session"
            for line in body.splitlines(keepends=True):
                if line.startswith(b"m="):
                    section = line[2:].split(None, 1)[0].decode("ascii")
                lengths[section] += len(line)
            for section, length in lengths.items():
                record_property(f"{label}_sdp_{section}_bytes", length)
        if audio_only:
            codecs = configured or ("OPUS", "G722", "PCMA", "PCMU")
            available = set(available_audio_codecs())
            expected = [name for name in codecs if name in available]
            for message, _, raw in invites:
                assert len(raw) < 1300, f"{route} INVITE is {len(raw)} bytes"
                assert b"m=video" not in message.body
                offered = sdp.offered_pcm_formats(message.body)
                assert len(offered) == len(expected)
                assert {fmt.encoding for fmt in offered} == set(expected)
                if configured is not None:
                    assert offered[0].encoding == "G722"
                    assert {fmt.encoding: (fmt.payload_type, fmt.rtp_clock_rate, fmt.audio_format.sample_rate, fmt.channels, fmt.frame_ms)
                            for fmt in offered} == {
                        "G722": (9, 8000, 16000, 1, 20),
                        "PCMA": (8, 8000, 8000, 1, 20),
                        "PCMU": (0, 8000, 8000, 1, 20),
                    }
                    assert all(fmt.encoding not in {"L16", "L24"} for fmt in offered)
                else:
                    assert [fmt.encoding for fmt in offered] == expected
                if "G722" in expected:
                    assert b"a=rtpmap:9 G722/8000" in message.body
            record_property("minimum_margin_to_1300", 1300 - max(len(raw) for _, _, raw in invites))
        else:
            assert len(invites[0][2]) < 1470
            assert (len(invites[1][2]) > 1470) is large_retry
            assert client.dialog.recv_video_format is not None
            assert client.dialog.remote_video_rtp_port == 42002
            assert b"m=video" in final.body and b"a=recvonly" in final.body
        assert first.uri == final.uri == target
        assert "SIP/2.0/UDP" in final.header("Via")
        for identity in ("From", "To", "Call-ID", "Contact"):
            assert final.header(identity) == first.header(identity)
        assert sip.parse_cseq(final.header("CSeq")).number > sip.parse_cseq(first.header("CSeq")).number
        assert final.body == client._pending_invite_body == client._local_sdp_body.encode()
        assert final.header("Content-Length") == str(len(final.body))
        if configured is not None:
            established = client.dialog
            updated = await client.async_prepare_video_reinvite(
                local_video_rtp_port=0, video_formats=(), expected_dialog=established,
                session_refresh=True, extra_headers=(("X-Interop-Note", "x" * 1550),),
            )
            assert updated is not None and client.commit_prepared_reinvite(established, updated)
            refreshes = [(message, address, raw) for message, address, raw in wire
                         if message.method == "INVITE" and sip.extract_tag(message.header("To"))]
            [(refresh, source, raw), (_, retry_source, retry_raw)] = refreshes
            assert (retry_source, retry_raw) == (source, raw)
            assert source == registered_address and len(raw) > 1470
            assert refresh.header("X-Interop-Note") == "x" * 1550
            assert refresh.header("Call-ID") == final.header("Call-ID")
            assert sip.extract_tag(refresh.header("From")) == sip.extract_tag(final.header("From"))
            assert sip.extract_tag(refresh.header("To")) == "provider-dialog"
            assert sip.parse_cseq(refresh.header("CSeq")).number > sip.parse_cseq(final.header("CSeq")).number
            assert updated.send_format == established.send_format and updated.recv_format == established.recv_format
            record_property("reinvite_bytes", len(raw))

            refused = await client.async_prepare_local_offer(
                local_video_rtp_port=0, video_formats=(), expected_dialog=updated,
                session_refresh=True, extra_headers=(("X-Interop-Note", "x" * 65507),),
            )
            assert refused.status is LocalOfferStatus.NOT_SENT
            assert not refused.sent and refused.previous is client.dialog is updated
            assert [message for message, _, _ in wire if message.method == "INVITE"] == [first, final, refresh, refresh]
        assert await client.terminate(timeout=2) == "remote_hangup"
        unique_invites = dict.fromkeys(raw for message, _, raw in wire if message.method == "INVITE")
        _check_fragmentation_warnings(
            caplog, [len(raw) for raw in unique_invites if len(raw) >= 1300],
            private_values=("fixture-provider-nonce", "fixture-only", "provider-route", "Digest ", target,
                            "original-caller", "X-Interop-Note", "v=0"),
        )
        byes = [(message, address) for message, address, _raw in wire if message.method == "BYE"]
        assert len(byes) == 1 and byes[0][1] == registered_address
        assert byes[0][0].header("Call-ID") == final.header("Call-ID")
        assert not tcp_attempts
        await client.close()
        assert not trunk._outbound_dialogs
        assert trunk.transport is original_transport and trunk.ready
        assert not failures, failures
    finally:
        if client is not None:
            await client.close()
        await trunk.stop()
        server.close()
        await server.wait_closed()
        peer.close()


@pytest.mark.parametrize("status", [401, 407])
async def test_registered_digest_budget_selects_tcp_before_video_invite(status, record_property):
    """The first INVITE fits UDP, but the anticipated authenticated one does not."""
    from custom_components.voip_stack.drivers.sip.sip_tcp_io import read_sip_stream_message

    udp_invites, tcp_invites, failures = [], [], []
    nonce = "n" * 36
    challenge = f'Digest realm="provider.example", nonce="{nonce}", algorithm=MD5, qop="auth"'

    class Registrar(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            request = sip.parse_message(raw)
            if request.method == "REGISTER":
                if request.header("Authorization"):
                    response = sip.build_uas_response(request, 200, "OK", to_tag="r",
                        extra_headers=(("Contact", request.header("Contact")), ("Expires", request.header("Expires"))))
                else:
                    response = sip.build_uas_response(request, 401, "Unauthorized", to_tag="r",
                        extra_headers=(("WWW-Authenticate", challenge),))
            elif request.method == "INVITE":
                udp_invites.append(len(raw))
                response = sip.build_uas_response(request, 486, "Busy Here", to_tag="udp")
            else:
                return
            self.transport.sendto(response, address)

    async def provider(reader, writer):
        try:
            while True:
                raw = await read_sip_stream_message(reader)
                if not raw:
                    break
                request = sip.parse_message(raw)
                if request.method == "ACK":
                    if len(tcp_invites) == 2:
                        break
                    continue
                tcp_invites.append(raw)
                if len(tcp_invites) == 1:
                    header = "WWW-Authenticate" if status == 401 else "Proxy-Authenticate"
                    response = sip.build_uas_response(request, status, "Challenge", to_tag="peer",
                        extra_headers=((header, challenge),))
                else:
                    response = sip.build_uas_response(request, 486, "Busy Here", to_tag="peer")
                writer.write(response)
                await writer.drain()
        except Exception as exc:
            failures.append(exc)
        finally:
            writer.close()
            await writer.wait_closed()

    udp, tcp = reserve_udp_tcp_sockets()
    peer, _ = await asyncio.get_running_loop().create_datagram_endpoint(Registrar, sock=udp)
    port = peer.get_extra_info("sockname")[1]
    server = await asyncio.start_server(provider, sock=tcp)
    trunk = sip_trunk.SipTrunkClient(config=sip_trunk.SipTrunkConfig(
        enabled=True, transport="udp", server="127.0.0.1", port=port, domain="provider.example",
        username="line", auth_username="line", password="fixture-only", expires=300,
        options_interval=30, media_nat_mode="direct", allow_large_invite_tcp=True),
        local_ip="127.0.0.1", local_sip_port=5060)
    client = sip_client.SipCallClient(
        local_ip="127.0.0.1", local_name="Reception panel",
        local_uri_user="original-caller", local_sip_port=0, local_rtp_port=41000,
        supported_formats=[audio_format.AudioFormat(16000, frame_ms=20)],
        username="line", password="fixture-only", include_common_codecs=False,
        local_video_rtp_port=41002, video_formats=(sdp.DEFAULT_VIDEO_FORMATS[3], sdp.CONSTRAINED_BASELINE_H264_FORMAT),
        video_direction="recvonly")
    try:
        await trunk._connect_udp()
        trunk._ensure_receive_task()
        assert await trunk.register(timeout=2) == "registered"
        lease = trunk.transport
        assert reuse_registered_trunk_flow(trunk, client)
        result = await client.invite(target="425", remote_host="provider.example", remote_sip_port=5060,
                                     request_uri="sip:425@provider.example", timeout=2)
        assert not failures
        assert not udp_invites
        assert result == "busy"
        assert len(tcp_invites) == 2
        first, retry = map(sip.parse_message, tcp_invites)
        assert len(tcp_invites[0]) < 1300 <= len(tcp_invites[1])
        assert first.body == retry.body
        assert [fmt.encoding for fmt in sdp.offered_video_formats(first.body)] == ["JPEG", "H264"]
        for label, raw in zip(("first", "retry"), tcp_invites, strict=True):
            record_property(label + "_bytes", len(raw))
        record_property("sdp_bytes", len(first.body))
        assert not first.header("Authorization") and not first.header("Proxy-Authorization")
        _check_digest(retry, "Authorization" if status == 401 else "Proxy-Authorization", nonce, "auth", "MD5")
        assert trunk.registered and trunk.transport is lease and not lease.is_closing()
        assert not trunk._outbound_dialogs
    finally:
        await client.close()
        await trunk.stop()
        server.close()
        await server.wait_closed()
        peer.close()
