"""Initial unusable SDP is refused on the wire before any PBX branch exists.

RFC 3264 sections 5.1 and 6 forbid using a zero-port stream and preserve rejected
sections in a mixed answer. RFC 3261 section 13.3.1.3 specifies the 488 refusal.
These are signaling contracts; the loopback peers exchange no audio or video.
"""

import asyncio
import socket
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sdp_parser import parse_media_sections
from custom_components.voip_stack.drivers.sip.sip_listener import SipInviteResult, SipUdpEndpoint
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager

from .support.sip_invite_auth import authenticated_invite_retry
from .test_automation_originate_ha import (
    PHONE_PASSWORD,
    assert_call_resources_released,
    lab as lab,
)


pytestmark = pytest.mark.ha

_SESSION = (
    "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Initial media contract\r\n"
    "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
)
_SECURE_AUDIO = (
    "m=audio 35000 RTP/SAVP 8\r\na=rtpmap:8 PCMA/8000\r\n"
    "a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5\r\n"
)
_ZERO_AUDIO = "m=audio 0 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\n"
_ACTIVE_AUDIO = "m=audio 35002 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=ptime:20\r\n"
_ZERO_VIDEO = "m=video 0 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n"
_SECURE_VIDEO = "m=video 35004 RTP/SAVP 26\r\na=rtpmap:26 JPEG/90000\r\n"


def _headers(uri, port, call_id):
    return [
        ("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-{call_id};rport"),
        ("Max-Forwards", "70"), ("From", "<sip:bedroom0@127.0.0.1>;tag=media-peer"),
        ("To", f"<{uri}>"), ("Call-ID", call_id), ("CSeq", "1 INVITE"),
        ("Contact", f"<sip:bedroom0@127.0.0.1:{port}>"),
        ("Content-Type", "application/sdp"),
    ]


async def _final(loop, source, call_id, cseq):
    async with asyncio.timeout(3):
        while True:
            raw, _address = await loop.sock_recvfrom(source, 8192)
            response = sip.parse_message(raw)
            if (response.is_response and response.header("Call-ID") == call_id
                    and response.header("CSeq") == cseq and response.status_code >= 200):
                return response


def _dialog_request(response, uri, method, sequence):
    headers = [(key, response.header(key)) for key in ("Via", "From", "To", "Call-ID")]
    # Only the ACK of a non-2xx INVITE remains in that original transaction.
    if method != "ACK" or response.status_code < 300:
        via = headers[0][1]
        headers[0] = ("Via", via.replace(sip.parse_via(via).branch, sip.make_branch(), 1))
    return sip.build_request(method, uri, [
        *headers, ("CSeq", f"{sequence} {method}"), ("Max-Forwards", "70"),
    ])


@pytest.mark.parametrize("media", [
    pytest.param(_SECURE_AUDIO + _SECURE_VIDEO, id="secure-only"),
    pytest.param(_ZERO_AUDIO, id="zero-audio-only"),
    pytest.param(_ZERO_AUDIO + _ZERO_VIDEO, id="all-media-zero"),
])
async def test_initial_unusable_offer_gets_488_before_call_allocation_or_a_second_branch(lab, monkeypatch, media):
    source = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    source.bind(("127.0.0.1", 0))
    source.setblocking(False)
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    uri = f"sip:bedroom1@127.0.0.1:{listener[1]}"
    call_id = "initial-unusable-offer"
    raw = sip.build_request("INVITE", uri, _headers(uri, source.getsockname()[1], call_id),
                            (_SESSION + media).encode())
    allocate = Mock(wraps=lab.runtime.rtp_port_pool.retain)
    create_call = Mock(wraps=lab.calls.upsert)
    monkeypatch.setattr(lab.runtime.rtp_port_pool, "retain", allocate)
    monkeypatch.setattr(lab.calls, "upsert", create_call)
    try:
        await lab.hass.loop.sock_sendto(source, raw, listener)
        challenge = await _final(lab.hass.loop, source, call_id, "1 INVITE")
        assert challenge.status_code == 401
        ack, retry = authenticated_invite_retry(
            sip.parse_message(raw), challenge, "bedroom0", PHONE_PASSWORD)
        await lab.hass.loop.sock_sendto(source, ack, listener)
        await lab.hass.loop.sock_sendto(source, retry, listener)
        response = await _final(lab.hass.loop, source, call_id, "2 INVITE")
        assert response.status_code == 488 and response.reason == "Not Acceptable Here"
        assert not response.body
        await lab.hass.loop.sock_sendto(source, _dialog_request(response, uri, "ACK", 2), listener)
        await lab.hass.async_block_till_done()
        allocate.assert_not_called()
        create_call.assert_not_called()
        assert not any(phone.invites for phone in lab.phones)
        owner = sip_endpoint_manager(lab.hass).udp_server.endpoint
        assert not owner.pending_invites and not owner.active_dialogs and not owner._invite_tasks
        assert_call_resources_released(lab)
    finally:
        source.close()


@pytest.mark.parametrize("media,rejected", [
    pytest.param(_ZERO_AUDIO + _ACTIVE_AUDIO + _ZERO_VIDEO, (0, 2), id="zero-sections-with-usable-audio"),
    pytest.param(_SECURE_AUDIO + _ACTIVE_AUDIO + _SECURE_VIDEO, (0, 2), id="secure-sections-with-plain-audio"),
])
async def test_initial_mixed_offer_keeps_rejected_sections_at_zero_in_the_real_sip_answer(hass, socket_enabled, media, rejected):
    accepted = []

    async def answer(invite):
        accepted.append(invite)
        body = sdp.build_answer_directional(
            "127.0.0.1", "127.0.0.1", 44000, invite.send_format,
            invite.recv_format, remote_sdp=invite.remote_sdp,
        )
        return SipInviteResult(200, "OK", answer_sdp=body)

    owner = SipUdpEndpoint(
        local_ip="127.0.0.1", local_rtp_port=44000,
        supported_formats=[AudioFormat(8000, frame_ms=20)], on_invite=answer,
    )
    server, _protocol = await hass.loop.create_datagram_endpoint(
        lambda: owner, local_addr=("127.0.0.1", 0))
    source = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    source.bind(("127.0.0.1", 0))
    source.setblocking(False)
    listener = server.get_extra_info("sockname")
    uri = f"sip:ha@127.0.0.1:{listener[1]}"
    call_id = "initial-mixed-offer"
    offer = (_SESSION + media).encode()
    try:
        await hass.loop.sock_sendto(source,
            sip.build_request("INVITE", uri, _headers(uri, source.getsockname()[1], call_id), offer), listener)
        response = await _final(hass.loop, source, call_id, "1 INVITE")
        assert response.status_code == 200 and len(accepted) == 1
        _connection, _direction, offered = parse_media_sections(offer)
        _connection, _direction, answered = parse_media_sections(response.body)
        assert len(answered) == len(offered) == 3
        assert [(part["media"], part["transport"]) for part in answered] == [
            (part["media"], part["transport"]) for part in offered]
        assert all(answered[index]["port"] == 0 for index in rejected)
        assert answered[1]["port"] == 44000
        assert answered[1]["formats"] == ["8"]
        assert b"a=crypto:" not in response.body
        await hass.loop.sock_sendto(source, _dialog_request(response, uri, "ACK", 1), listener)
        await hass.loop.sock_sendto(source, _dialog_request(response, uri, "BYE", 2), listener)
        bye = await _final(hass.loop, source, call_id, "2 BYE")
        assert bye.status_code == 200
        await hass.async_block_till_done()
        assert not owner.active_dialogs and not owner.pending_invites
    finally:
        source.close()
        server.close()
        await owner.wait_closed()
