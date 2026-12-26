"""Authenticated mixed-family SIP calls carry JPEG and RTCP across both legs."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from io import BytesIO
import socket
import struct

from PIL import Image
import pytest

from custom_components.voip_stack.core import rtp, sdp, sip, video_rtp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from .test_automation_originate_ha import PHONE_CAPABILITIES, PHONE_PASSWORD, lab as lab, refresh_shared_phone
from .test_bridge_video_framerate_wire_ha import _jpeg_frame
from .test_ipv6_bridge_ha import dual_lab as dual_lab, ipv6_config as ipv6_config

pytestmark = pytest.mark.ha


def _peer_pair(stack, host):
    """Hold the implicit RTCP port on the same single-family test interface."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    for _ in range(64):
        with ExitStack() as pending:
            data, control = [pending.enter_context(socket.socket(family, socket.SOCK_DGRAM))
                             for _ in range(2)]
            data.bind((host, 0))
            port = data.getsockname()[1]
            if port % 2:
                continue
            try:
                control.bind((host, port + 1))
            except OSError:
                continue
            data.setblocking(False)
            control.setblocking(False)
            stack.enter_context(pending.pop_all())
            return data, control
    raise RuntimeError("Unable to reserve both peer video ports")


async def _receive(sock, source):
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        while True:
            data, peer = await loop.sock_recvfrom(sock, 65535)
            assert peer[:2] == source
            if data[:8] != b"\x00\x11\x00\x00\x21\x12\xa4\x42":
                return data


async def _picture(sender, receiver, ingress, egress, *, ssrc, size):
    jpeg = await _jpeg_frame(size)
    packets = video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=13,
                                       timestamp=90000, ssrc=ssrc)
    decoder = video_rtp.JpegDepacketizer()
    frame = None
    for packet in packets:
        sender[0].sendto(rtp.build_packet(packet), ingress)
    for expected in packets:
        received = rtp.parse_packet(await _receive(receiver[0], egress))
        assert received == expected
        frame = decoder.push(received)
    assert frame is not None
    with Image.open(BytesIO(frame.data)) as image:
        assert image.size == size
        red, green, blue = image.getpixel((0, 0))
        assert red > 230 and max(green, blue) < 20

    report = struct.pack("!BBHI", 0x80, 201, 1, ssrc)
    report += struct.pack("!BBHI", 0x81, 202, 3, ssrc) + b"\x01\x04peer\0\0"
    sender[1].sendto(report, (ingress[0], ingress[1] + 1))
    assert await _receive(receiver[1], (egress[0], egress[1] + 1)) == report


def _answer(phone, host, video):
    request = phone.last_request
    audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
                 if fmt.encoding == "L16" and fmt.sample_rate == 16000)
    family = "IP6" if ":" in host else "IP4"
    body = (f"v=0\r\no=- 1 1 IN {family} {host}\r\ns=JPEG phone\r\n"
            f"c=IN {family} {host}\r\nt=0 0\r\n"
            f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
            f"a=rtpmap:{audio.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n"
            f"m=video {video[0].getsockname()[1]} RTP/AVP 26\r\n"
            "a=rtpmap:26 JPEG/90000\r\na=sendrecv\r\n")
    phone.respond(request, phone.remote, 200, body.encode())
    phone.answered.set()


def _hangup(phone):
    """Send an in-dialog BYE to the Contact from the actual bridge offer."""
    request = phone.last_request
    host, port = phone.transport.get_extra_info("sockname")[:2]
    endpoint = sip.format_host_port(host, port)
    headers = [
        ("Via", f"SIP/2.0/UDP {endpoint};branch=z9hG4bK-video-bye;rport"),
        ("From", request.header("To") + ";tag=bedroom"),
        ("To", request.header("From")), ("Call-ID", request.header("Call-ID")),
        ("CSeq", "2 BYE"),
    ]
    uri = str(sip.parse_sip_uri(request.header("Contact")))
    phone.transport.sendto(sip.build_request("BYE", uri, headers), phone.remote)


@pytest.mark.parametrize("hangup", ["caller", "callee"])
@pytest.mark.parametrize("target", [0, 1], ids=["ipv6-calls-ipv4", "ipv4-calls-ipv6"])
async def test_mixed_family_sip_video_bridge(dual_lab, monkeypatch, target, hangup):
    lab = dual_lab
    hosts = ("127.0.0.1", "::1")
    caller_host, phone_host = hosts[1 - target], hosts[target]
    phone = lab.phones[target]
    capabilities = PHONE_CAPABILITIES.replace(b"a=ptime:20", b"a=ptime:10") + (
        b"m=video 0 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=sendrecv\r\n")
    await refresh_shared_phone(lab, target, capabilities=capabilities)
    with ExitStack() as stack:
        audio = _peer_pair(stack, caller_host)
        left = _peer_pair(stack, caller_host)
        right = _peer_pair(stack, phone_host)
        monkeypatch.setattr(phone, "answer", lambda: _answer(phone, phone_host, right))
        caller = SipCallClient(
            local_ip=hosts[0], local_ipv6=hosts[1], local_name="JPEG caller",
            username=f"bedroom{1 - target}", password=PHONE_PASSWORD, local_sip_port=0,
            local_rtp_port=audio[0].getsockname()[1],
            supported_formats=[AudioFormat(16000, frame_ms=10)],
            local_video_rtp_port=left[0].getsockname()[1],
            video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"),),
        )
        try:
            result = await caller.invite(
                target=f"bedroom{target}", remote_host=caller_host,
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
            if result == "ringing":
                result = await caller.wait_for_final(timeout=3)
            assert result == "in_call"
            call_id = caller.dialog_ids.call_id
            offer = sdp.parse_video_sdp(phone.invites[-1].body)
            assert offer and offer["connection_ip"] == phone_host
            assert caller.dialog.remote_video_rtp_host == caller_host
            ingress = (caller_host, caller.dialog.remote_video_rtp_port)
            egress = (phone_host, offer["media_port"])
            assert ingress[1] and egress[1] and ingress[1] != egress[1]
            await _picture(left, right, ingress, egress, ssrc=0x11223344, size=(320, 240))
            await _picture(right, left, egress, ingress, ssrc=0x55667788, size=(640, 480))

            streams = lab.runtime.media_streams.snapshot()
            assert set(streams) >= {ingress[1], egress[1]}
            session = lab.calls.get_session(call_id)
            if hangup == "callee":
                _hangup(phone)
                assert await caller.wait_for_dialog_termination(timeout=3) == "remote_hangup"
            else:
                assert caller.bye()
                await asyncio.wait_for(phone.bye.wait(), 2)
            await asyncio.wait_for(session.termination_started.wait(), 3)
            barrier = lab.calls.request_termination(call_id, session.termination_intent)
            if barrier is not None:
                await barrier
            assert not lab.calls.sessions and not lab.calls.media_legs
            assert not lab.runtime.media_streams.snapshot()
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            assert not lab.runtime.media.transcoders
            for stream in streams.values():
                assert stream.closed
                assert stream.rtp_socket.fileno() == stream.rtcp_socket.fileno() == -1
        finally:
            await caller.close()
