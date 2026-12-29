"""Independent SDP witnesses: receive budgets stay directional for every codec."""


import importlib

import pytest

from tests.test_video_rtp import _load

sdp = _load("sdp")
sdp_composer = importlib.import_module("custom_components.voip_stack.core.sdp_composer")


def remote_video(fmt, *, framerate=None, imageattr=""):
    lines = ["v=0", "o=- 1 1 IN IP4 127.0.0.2", "s=peer", "c=IN IP4 127.0.0.2", "t=0 0",
             f"m=video 40002 RTP/AVP {fmt.payload_type}",
             f"a=rtpmap:{fmt.payload_type} {fmt.encoding}/90000", "a=sendrecv"]
    if fmt.encoding == "H264":
        lines.append(f"a=fmtp:{fmt.payload_type} profile-level-id={fmt.profile_level_id};packetization-mode=1;level-asymmetry-allowed={int(fmt.level_asymmetry_allowed)}")
    if framerate is not None:
        lines.append(f"a=framerate:{framerate}")
    if imageattr:
        lines.append("a=imageattr:" + imageattr)
    return "\r\n".join(lines) + "\r\n"


@pytest.mark.parametrize("encoding,asymmetric", [("JPEG", False), ("VP8", False), ("H264", False), ("H264", True)])
@pytest.mark.parametrize("local_rx", [2, 15])
@pytest.mark.parametrize("role", ["offerer", "answerer"])
def test_peer_receive_fps_constrains_local_tx_without_lowering_local_rx(encoding, asymmetric, local_rx, role):
    fmt = sdp.RtpVideoFormat(payload_type=26 if encoding == "JPEG" else 96,
        encoding=encoding, profile_level_id="42e01f", packetization_mode=1,
        level_asymmetry_allowed=asymmetric, max_framerate=local_rx)
    remote = remote_video(fmt, framerate=10)
    if role == "offerer":
        contract = sdp.negotiate_video_answer_directional(remote, fmt)
    else:
        contract = sdp.negotiate_video_offer_directional(remote, local_formats=(fmt,))
    assert contract is not None
    assert contract.send.max_framerate == 10
    assert contract.recv.max_framerate == local_rx
    if role == "answerer":
        wire = "\r\n".join(sdp_composer._video_media_lines(40004, contract.answer, direction="sendrecv")) + "\r\n"
        assert f"a=framerate:{local_rx}\r\n" in wire


def test_optional_imageattr_survives_actual_sdp_parser_and_answer_wire():
    fmt = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG")
    remote = remote_video(fmt, imageattr="26 send [x=640,y=480] recv [x=320,y=240]")
    selected, = sdp.offered_video_formats(remote)
    assert getattr(selected, "image_attributes", None) is not None
    contract = sdp.negotiate_video_offer_directional(remote)
    assert contract is not None
    wire = "\r\n".join(sdp_composer._video_media_lines(40004, contract.answer, direction="sendrecv")) + "\r\n"
    assert "a=imageattr:26" in wire
    assert "send [x=320,y=240" in wire
    assert "recv [x=640,y=480" in wire


@pytest.mark.parametrize("pt", [103, 105])
@pytest.mark.parametrize("profile", ["428015", "42e01f", "428020", "42e020", "42e028"])
@pytest.mark.parametrize("with_vp8", [True, False])
def test_first_baseline_family_answer_keeps_its_payload_and_bounds_tx(pt, profile, with_vp8):
    answer = (
        "v=0\r\nc=IN IP4 192.0.2.1\r\nt=0 0\r\n"
        f"m=video 6400 RTP/AVP {pt}{' 116' if with_vp8 else ''} 118\r\n"
        f"a=rtpmap:{pt} H264/90000\r\n"
        f"a=fmtp:{pt} profile-level-id={profile};packetization-mode=1\r\n"
        "a=rtpmap:116 VP8/90000\r\na=rtpmap:118 H264/90000\r\n"
        "a=fmtp:118 profile-level-id=42e020;packetization-mode=0\r\n"
    )
    result = sdp.negotiate_video_answer_directional(answer, sdp.DEFAULT_VIDEO_FORMATS)
    assert result is not None
    assert result.recv.encoding == result.send.encoding == "H264"
    assert result.recv.payload_type == result.send.payload_type == pt
    assert int(result.send.profile_level_id[-2:], 16) == min(int(profile[-2:], 16), 31)
    if (pt == 103) != profile.startswith("4280"):
        assert sdp.h264_subprofile(result.send.profile_level_id) == "constrained-baseline"
    assert [f.payload_type for f in result.recv_accept] == ([pt, 104] if with_vp8 else [pt])
    assert [f.payload_type for f in result.send_accept] == ([pt, 116] if with_vp8 else [pt])


@pytest.mark.parametrize(("source", "sink", "allowed"), [
    ("42e01f", "42801f", True), ("42c01f", "4d001f", True),
    ("42801f", "42e01f", False), ("4d001f", "42801f", False),
    ("42c020", "42801f", False), ("64001f", "42e01f", False),
])
def test_h264_relay_respects_directional_decoder_subset(source, sink, allowed):
    assert sdp.video_formats_passthrough_compatible(
        sdp.RtpVideoFormat(profile_level_id=source), sdp.RtpVideoFormat(profile_level_id=sink)
    ) is allowed


@pytest.mark.parametrize("params", ["", "a=fmtp:103 profile-level-id=42801f\r\n"])
def test_receive_only_single_nal_camera_answer_does_not_invent_mode_one(params):
    from dataclasses import replace

    answer = ("v=0\r\nc=IN IP4 192.0.2.1\r\nt=0 0\r\n"
              "m=video 6400 RTP/AVP 103\r\na=rtpmap:103 H264/90000\r\n"
              + params + "a=sendonly\r\n")
    offered = replace(sdp.DEFAULT_H264_FORMAT, direction="recvonly")
    result = sdp.negotiate_video_answer_directional(answer, offered)
    assert result is not None
    assert result.recv.packetization_mode == 0
    assert result.recv.payload_type == 103
    assert result.send.packetization_mode == 0
    assert sdp.negotiate_video_answer_directional(
        answer.replace("sendonly", "sendrecv"), replace(offered, direction="sendrecv")
    ) is None


def test_new_offer_may_switch_baseline_variants_but_cannot_relabel_live_packets():
    from dataclasses import replace

    baseline = sdp.DEFAULT_H264_FORMAT
    constrained = replace(baseline, profile_level_id="42e01f")
    assert sdp.video_formats_renegotiation_compatible(baseline, constrained)
    assert sdp.video_formats_renegotiation_compatible(constrained, baseline)
    assert not sdp.video_formats_passthrough_compatible(baseline, constrained)
    assert not sdp.video_formats_renegotiation_compatible(baseline, replace(constrained, packetization_mode=0))


def test_remote_video_mappings_preserve_independent_limits_and_payload_order():
    answer = ("v=0\r\nc=IN IP4 192.0.2.2\r\nt=0 0\r\n"
              "m=video 6400 RTP/AVP 120 121 116 118\r\na=sendrecv\r\n"
              "a=rtpmap:120 VP8/90000\r\na=fmtp:120 max-fs=800\r\n"
              "a=rtpmap:121 VP8/90000\r\na=fmtp:121 max-fs=500\r\n"
              "a=rtpmap:116 H264/90000\r\na=fmtp:116 profile-level-id=42801f;packetization-mode=1\r\n"
              "a=rtpmap:118 H264/90000\r\na=fmtp:118 profile-level-id=42801f;packetization-mode=0\r\n")
    offered = (sdp.DEFAULT_H264_FORMAT, sdp.RtpVideoFormat(104, encoding="VP8", fmtp="max-fs=400"))
    pair = sdp.negotiate_video_answer_directional(answer, offered)
    assert pair.send_accept[0] == pair.send and pair.recv_accept[0] == pair.recv
    assert [(fmt.payload_type, fmt.encoding) for fmt in pair.send_accept] == [
        (120, "VP8"), (121, "VP8"), (116, "H264")]
    assert [fmt.fmtp for fmt in pair.send_accept[:2]] == ["max-fs=800", "max-fs=500"]
    assert [(fmt.payload_type, fmt.encoding) for fmt in pair.recv_accept] == [(104, "VP8"), (103, "H264")]
    assert pair.recv_accept[0].fmtp == "max-fs=400"
    incoming = sdp.negotiate_video_offer_directional(answer, local_formats=offered)
    assert incoming is not None
    assert not incoming.recv_accept and not incoming.send_accept


def test_receiving_bridge_can_decode_baseline_on_the_constrained_payload():
    from dataclasses import replace

    offer = (sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", direction="recvonly"),
             replace(sdp.CONSTRAINED_BASELINE_H264_FORMAT, payload_type=105,
                     direction="recvonly", max_framerate=10))
    answer = ("v=0\r\nc=IN IP4 192.0.2.2\r\nt=0 0\r\nm=video 10012 RTP/AVP 105\r\n"
              "a=sendonly\r\na=rtpmap:105 H264/90000\r\n"
              "a=fmtp:105 profile-level-id=42800d;packetization-mode=1;level-asymmetry-allowed=1\r\n")
    assert sdp.negotiate_video_answer_directional(answer, offer) is None
    pair = sdp.negotiate_video_answer_directional(answer, offer, decode_baseline_family=True)
    assert pair is not None
    assert pair.recv.profile_level_id == "42800d"
    assert pair.recv.max_framerate == 10
    assert not sdp.video_formats_passthrough_compatible(pair.recv, offer[1])
    for changed in (answer.replace("105", "108"), answer.replace("42800d", "64000d"),
                    answer.replace("packetization-mode=1", "packetization-mode=0")):
        assert sdp.negotiate_video_answer_directional(changed, offer, decode_baseline_family=True) is None


@pytest.mark.parametrize("direction", ["sendrecv", "sendonly"])
def test_door_video_accepts_receive_only_baseline_on_constrained_payload(direction):
    from dataclasses import replace

    offer = (sdp.RtpVideoFormat(payload_type=96, profile_level_id="42000a", packetization_mode=0),
             replace(sdp.CONSTRAINED_BASELINE_H264_FORMAT, payload_type=105, direction=direction),
             sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"))
    answer = ("v=0\r\nc=IN IP4 192.0.2.2\r\nt=0 0\r\nm=video 53812 RTP/AVP 105\r\n"
              "a=rtpmap:105 H264/90000\r\na=fmtp:105 profile-level-id=42801F; packetization-mode=1\r\n"
              "a=recvonly\r\n")
    for level, expected in (("1F", "1f"), ("0D", "0d"), ("28", "1f")):
        pair = sdp.negotiate_video_answer_directional(answer.replace("1F", level), offer)
        assert pair is not None
        assert (pair.send.payload_type, pair.send.packetization_mode) == (105, 1)
        assert pair.send.profile_level_id == "42c0" + expected
        assert pair.send.direction == "recvonly"
    for invalid in (answer.replace("recvonly", "sendrecv"), answer.replace("recvonly", "sendonly"),
                    answer.replace("105", "107"), answer.replace("42801F", "64001F"),
                    answer.replace("packetization-mode=1", "packetization-mode=0")):
        assert sdp.negotiate_video_answer_directional(invalid, offer) is None
    assert sdp.negotiate_video_answer_directional(answer, replace(offer[1], direction="recvonly")) is None
