"""One UAS video m-line can retain explicitly admitted secondary mappings."""

from dataclasses import replace

import pytest

from .voip_phase1_support import sdp


AUDIO = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)


def offer(direction="sendrecv", profile="RTP/AVPF"):
    return (
        "v=0\r\no=- 1 1 IN IP4 192.0.2.1\r\ns=Camera\r\nc=IN IP4 192.0.2.1\r\nt=0 0\r\n"
        f"m=video 40002 {profile} 116 105 26\r\n"
        "a=rtpmap:116 VP8/90000\r\na=fmtp:116 max-fr=20;max-fs=3600\r\n"
        "a=rtpmap:105 H264/90000\r\na=fmtp:105 profile-level-id=42c01f;packetization-mode=1\r\n"
        "a=rtcp-fb:105 nack pli\r\na=rtpmap:26 JPEG/90000\r\na=imageattr:26 send * recv *\r\n"
        f"a={direction}\r\nm=audio 40000 RTP/AVP 8\r\na=sendrecv\r\n"
        "m=video 40004 RTP/AVP 108\r\na=rtpmap:108 VP8/90000\r\n"
    )


def answer(remote, primary, **options):
    return sdp.build_answer_directional("192.0.2.2", "192.0.2.2", 41000, AUDIO, AUDIO,
        remote_sdp=remote, video_format=primary, **options)


@pytest.mark.parametrize("profile", ["RTP/AVP", "RTP/AVPF"])
@pytest.mark.parametrize(("remote", "local"), [
    ("sendrecv", "sendrecv"), ("sendrecv", "recvonly"), ("sendrecv", "sendonly"),
    ("sendonly", "recvonly"), ("recvonly", "sendonly"),
])
def test_answer_keeps_selected_video_order_and_only_negotiated_feedback(profile, remote, local):
    body = offer(remote, profile)
    vp8, h264, jpeg = sdp.offered_video_formats(body)
    vp8 = replace(vp8, fmtp="max-fr=15;max-fs=1200", max_framerate=15)
    result = answer(body, replace(h264, max_framerate=25), video_port=41002,
                    video_alternatives=(vp8, jpeg), video_direction=local)
    sdp.validate_sdp_answer(body, result)
    assert [line for line in result.splitlines() if line.startswith("m=")] == [
        f"m=video 41002 {profile} 105 116 26", "m=audio 41000 RTP/AVP 8", "m=video 0 RTP/AVP 108"]
    video = sdp.parse_video_sdp(result)
    assert video["direction"] == local
    assert video["fmtp"][116] == "max-fr=15;max-fs=1200"
    assert video["fmtp"][105] == "profile-level-id=42c01f;packetization-mode=1"
    assert video["rtcp_feedback"] == {105: ["nack pli"]}
    assert video["image_attributes"] == {26: jpeg.image_attributes}
    assert video["framerate"] == 15
    assert result.count("a=framerate:") == result.count("a=rtcp:41003") == 1


@pytest.mark.parametrize("change", [
    {"payload_type": 108, "encoding": "VP8"}, {"encoding": "VP8"},
    {"packetization_mode": 0}, {"transport_profile": "RTP/AVP"}, {"clock_rate": 8000},
    {"rtcp_feedback": ("ccm fir",)}, {"direction": "recvonly"}, {"max_framerate": float("nan")},
])
def test_answer_rejects_mismatched_secondary_video_contract(change):
    body = offer("sendonly")
    vp8, h264, _ = sdp.offered_video_formats(body)
    with pytest.raises(sdp.SdpError):
        answer(body, vp8, video_port=41002, video_alternatives=(replace(h264, **change),))


def test_video_answers_do_not_expand_negotiated_attributes_or_repeat_a_mapping():
    body = offer().replace("a=imageattr:26 send * recv *\r\n", "")
    vp8, h264, jpeg = sdp.offered_video_formats(body)
    with pytest.raises(sdp.SdpError):
        answer(body, vp8, video_port=41002, video_alternatives=(h264, vp8))
    with pytest.raises(sdp.SdpError):
        answer(body, vp8, video_port=41002,
               video_alternatives=(replace(jpeg, image_attributes=sdp.ANY_IMAGE_ATTRIBUTES),))
    with pytest.raises(sdp.SdpError):
        answer(body, vp8, video_port=65535, video_alternatives=(h264,))
    wire = answer(body, vp8, video_port=41002, video_alternatives=(replace(h264, rtcp_feedback=()),))
    assert "a=rtcp-fb:" not in wire and "a=imageattr:" not in wire
    assert sdp.parse_video_sdp(wire)["payload_order"] == [116, 105]


def test_answer_does_not_invent_payloads_or_change_a_rejected_section():
    body = offer("sendonly")
    vp8, h264, _ = sdp.offered_video_formats(body)
    single = answer(body, vp8, video_port=41002)
    assert single == answer(body, vp8, video_port=41002, video_alternatives=())
    assert sdp.parse_video_sdp(single)["payload_order"] == [116]
    with pytest.raises(sdp.SdpError):
        answer(body, vp8, video_port=41002, video_alternatives=(h264,), video_direction="sendonly")
    for port, direction in ((0, "inactive"), (41002, "inactive")):
        options = dict(video_port=port, video_direction=direction)
        assert answer(body, vp8, **options) == answer(body, vp8, video_alternatives=(h264,), **options)


def test_negotiated_alternatives_keep_receiver_limits_and_connection_hold():
    body = offer().replace("c=IN IP4 192.0.2.1", "c=IN IP4 0.0.0.0")
    selected = sdp.negotiate_video_offer_directional(body)
    alternatives = tuple(item.answer_format for item in selected.offer_alternatives)
    assert alternatives
    wire = answer(body, selected.answer_format, video_port=41002,
                  video_direction="sendrecv", video_alternatives=alternatives)
    sdp.validate_sdp_answer(body, wire)
    video = sdp.parse_video_sdp(wire)
    assert video["direction"] == "recvonly"
    assert video["payload_order"] == [selected.answer_format.payload_type, *(fmt.payload_type for fmt in alternatives)]
    assert set(video["payload_order"]) == {105, 116, 26}
    assert video["rtcp_feedback"] == {105: ["nack pli"]}
