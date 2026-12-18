"""Check the SDP sent to a SIP account after its video codec becomes known."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.core.media.bridge_video import RetainedVideoOffer
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.media import sip_bridge
from custom_components.voip_stack.pbx.plan.directory import DirectoryReference
from tests.test_endpoint_dialing import ContactEntry, _dialer

pytestmark = pytest.mark.ha


def _render_invite(
    monkeypatch,
    target,
    *,
    profile="42801f",
    pt=123,
    mode=1,
    enabled=True,
    direction="sendonly",
    kind="sip_account",
    video=True,
):
    dialer, created, _ = _dialer(monkeypatch)
    dialer.config.update(experimental_sip_video=video, video_transcoding_enabled=enabled)
    source = sdp.RtpVideoFormat(
        payload_type=pt,
        encoding="H264",
        profile_level_id=profile,
        packetization_mode=mode,
        direction=direction,
    )
    capabilities = SimpleNamespace(
        video_direction=direction, video_offer=RetainedVideoOffer(source, source, direction)
    )
    entry = ContactEntry(
        "user", metadata={"sip_video_codec": target}, reference=DirectoryReference(endpoint_kind=kind)
    )
    monkeypatch.setattr(sip_bridge, "acquire_leg_video", lambda *a: SimpleNamespace(local_port=20002))
    leg = dialer.prepare_outbound_leg(
        member="user",
        peers=[],
        roster_entries=[entry],
        roster_entry_override=entry,
        local_name="Test",
        local_rtp_port_index=0,
        invite=SimpleNamespace(
            routing_caller="test",
            max_forwards=None,
            call_id="lab",
            received_via_trunk=True,
            recv_video_format=source,
            video_format=source,
        ),
        uri_override="sip:user@192.0.2.2",
        source_capabilities=capabilities,
        port_reservation=SimpleNamespace(ports=(20000,), release=Mock(), bind_audio_sockets=Mock()),
    )
    assert leg is not None
    client = SipCallClient(**created)
    client._prepare_initial_offer(delayed_offer=False, audio_direction="sendrecv")
    client._pending_request_uri = client._pending_remote_uri = "sip:user@192.0.2.2"
    client._pending_local_uri = client._pending_contact_uri = "sip:caller@192.0.2.1"
    raw = client._build_pending_invite()
    assert raw.startswith(b"INVITE ")
    body = raw.split(b"\r\n\r\n", 1)[1].decode()
    assert "m=audio " in body
    return body, sdp.offered_video_formats(body)


def test_h264_contact_keeps_distinct_payloads_for_each_subprofile(monkeypatch):
    first, _ = _render_invite(monkeypatch, None)
    second, formats = _render_invite(monkeypatch, "h264")
    assert "m=video 20002 RTP/AVP 123 105 26\r\n" in first
    assert "m=video 20002 RTP/AVP 105 123\r\n" in second
    assert first.split("m=audio")[1].split("m=video")[0] == second.split("m=audio")[1].split("m=video")[0]
    assert [(v.profile_level_id, v.packetization_mode, v.direction) for v in formats] == [
        ("42c01f", 1, "sendonly"),
        ("42801f", 1, "sendonly"),
    ]
    for pt, profile, expected in [(105, "42e01f", True), (123, "42e01f", False), (123, "42801f", True)]:
        answer = (
            second.split("m=video")[0]
            + f"m=video 30002 RTP/AVP {pt}\r\n"
            f"a=rtpmap:{pt} H264/90000\r\n"
            f"a=fmtp:{pt} profile-level-id={profile};packetization-mode=1\r\na=recvonly\r\n"
        )
        sdp.validate_sdp_answer(
            second, answer, allow_omitted_trailing_media=True, allow_video_direction_capability=True
        )
        assert bool(sdp.negotiate_video_answer_directional(answer, formats)) == expected


@pytest.mark.parametrize(
    "target,params,pts",
    [
        ("H264", dict(pt=105), [96, 105]),
        ("H264", dict(profile="42c01f"), [123]),
        ("H264", dict(profile="42e01f"), [123]),
        ("H264", dict(mode=0), [123]),
        ("H264", dict(enabled=False), [123]),
        ("H264", dict(kind="esphome"), [123]),
        ("H264", dict(direction="sendrecv"), [123]),
        ("H264", dict(direction="recvonly"), [123]),
        ("H264", dict(video=False), []),
        ("", {}, []),
        ("JPEG", {}, [26]),
    ],
)
def test_sip_account_video_offer_policy(monkeypatch, target, params, pts):
    _, formats = _render_invite(monkeypatch, target, **params)
    assert [v.payload_type for v in formats] == pts


def test_multiple_h264_keeps_existing_plan():
    from custom_components.voip_stack.core.media.bridge_video import (
        prefer_constrained_baseline,
    )

    variants = tuple(
        sdp.RtpVideoFormat(
            payload_type=pt,
            encoding="H264",
            profile_level_id=profile,
            packetization_mode=mode,
            direction="sendonly",
        )
        for pt, profile, mode in [(123, "42801f", 1), (105, "42c01f", 1), (96, "42801f", 0)]
    )
    assert prefer_constrained_baseline(variants) == variants
