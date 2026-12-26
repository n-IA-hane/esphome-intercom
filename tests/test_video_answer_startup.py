"""Answer as soon as the permanent media leg is ready, independent of client identity."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tests.voip_phase1_support import audio_format, sip, sip_listener
from custom_components.voip_stack.drivers.sip import sip_participation_driver as driver


def offer(agent, direction="sendrecv"):
    body = (b"v=0\r\no=- 1 1 IN IP4 192.0.2.1\r\ns=Phone\r\nc=IN IP4 192.0.2.1\r\nt=0 0\r\n"
            b"m=audio 32000 RTP/AVP 0 8\r\na=sendrecv\r\n")
    if direction:
        body += (b"m=video 32002 RTP/AVP 116\r\na=rtpmap:116 VP8/90000\r\na="
                 + direction.encode() + b"\r\n")
    request = sip.parse_message(sip.build_request("INVITE", "sip:desk@192.0.2.2", [
        ("Via", "SIP/2.0/TCP 192.0.2.1:5060;branch=z9hG4bK-rapid"),
        ("From", "<sip:phone@example.org>;tag=a"), ("To", "<sip:desk@example.org>"),
        ("Call-ID", "camera-start"), ("CSeq", "1 INVITE"), ("Contact", "<sip:phone@192.0.2.1>"),
        ("User-Agent", agent), ("Content-Type", "application/sdp")], body))
    endpoint = sip_listener.SipUdpEndpoint(local_ip="192.0.2.2", local_sip_port=5060,
        local_rtp_port=41000, supported_formats=[audio_format.AudioFormat(8000)], enable_video=True,
        on_invite=None)
    invite = endpoint._parse_invite(request, ("192.0.2.1", 5060))
    assert invite is not None
    return invite


@pytest.mark.parametrize("agent", ["Zoiper v2.10.20.18", "SIP camera", ""])
@pytest.mark.parametrize("direction", ["sendrecv", "sendonly", "recvonly", ""])
async def test_media_ready_is_sufficient_to_answer(agent, direction):
    invite = offer(agent, direction)
    if direction:
        assert invite.video_format.encoding == "VP8"
        assert invite.video_format.direction == direction
    else:
        assert invite.video_format is None
    source = SimpleNamespace(invite=invite, audio_leg=SimpleNamespace(start=AsyncMock()))
    leg = SimpleNamespace(client=None, session=SimpleNamespace(answer_committed=False, termination_started=asyncio.Event()),
                          require_current=Mock(), media_source=lambda: source)
    await asyncio.wait_for(driver.SipLegDriver.prepare_answer(leg), .2)
    source.audio_leg.start.assert_awaited_once()
    assert leg.require_current.call_count == 2


async def test_cancel_during_media_start_wins():
    started = asyncio.Event()
    ready = asyncio.Event()
    ended = asyncio.Event()

    async def start():
        started.set()
        await ready.wait()

    def require_current():
        if ended.is_set():
            raise RuntimeError("retired")

    source = SimpleNamespace(invite=offer("SIP camera"), audio_leg=SimpleNamespace(start=start))
    leg = SimpleNamespace(client=None, session=SimpleNamespace(answer_committed=False, termination_started=ended),
                          require_current=require_current, media_source=lambda: source)
    pending = asyncio.create_task(driver.SipLegDriver.prepare_answer(leg))
    await asyncio.wait_for(started.wait(), 1)
    ended.set()
    ready.set()
    with pytest.raises(RuntimeError, match="retired"):
        await asyncio.wait_for(pending, 1)
