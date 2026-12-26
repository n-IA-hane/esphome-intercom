"""One observed VP8 caller needs time to open its camera before an early answer."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tests.voip_phase1_support import audio_format, sip, sip_listener
from custom_components.voip_stack.drivers.sip import sip_participation_driver as driver, sip_server_invite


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


@pytest.mark.parametrize("agent,direction,delay", [
    ("Zoiper v2.10.20.18", "sendrecv", 1.2), ("Zoiper v2.10.20.18", "sendonly", 1.2),
    ("Zoiper v2.10.20.18", "recvonly", 0), ("Zoiper v2.10.20.18", "", 0),
    ("Zoiper v2.10.20.19", "sendrecv", 0), ("SIP camera", "sendrecv", 0),
])
def test_video_answer_compatibility_is_scoped(monkeypatch, agent, direction, delay):
    monkeypatch.setattr(sip_server_invite, "monotonic", lambda: 10.0)
    assert offer(agent, direction).video_answer_not_before == (10.0 + delay if delay else 0)


async def test_ringing_counts_towards_camera_startup_and_cancel_wins(monkeypatch):
    invite = offer("Zoiper v2.10.20.18")
    ended = asyncio.Event()
    source = SimpleNamespace(invite=invite, audio_leg=SimpleNamespace(start=AsyncMock()))
    leg = SimpleNamespace(client=None, session=SimpleNamespace(answer_committed=False, termination_started=ended),
                          require_current=Mock(), media_source=lambda: source)
    monkeypatch.setattr(driver, "monotonic", lambda: invite.video_answer_not_before + 1)
    await asyncio.wait_for(driver.SipLegDriver.prepare_answer(leg), .2)
    assert leg.require_current.call_count == 2
    monkeypatch.setattr(driver, "monotonic", lambda: invite.video_answer_not_before - 1)
    def require_current():
        if ended.is_set():
            raise RuntimeError("retired")

    leg.require_current.side_effect = require_current
    pending = asyncio.create_task(driver.SipLegDriver.prepare_answer(leg))
    await asyncio.sleep(.01)
    assert not pending.done()
    ended.set()
    with pytest.raises(RuntimeError, match="retired"):
        await asyncio.wait_for(pending, .2)
