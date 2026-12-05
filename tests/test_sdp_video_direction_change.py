"""Direction-only offers retain the committed codec and parameter provenance."""

from tests import media_negotiation_inputs as media_inputs

from dataclasses import replace

import pytest

from .voip_phase1_support import audio_format, sdp


def local_description(*formats):
    audio = [audio_format.AudioFormat(8000)]
    return media_inputs.build_offer_directional(
        "192.0.2.10", "192.0.2.10", 41000, audio, audio,
        video_port=41002, video_formats=tuple(formats), video_direction="sendrecv",
    )


@pytest.mark.parametrize(
    "accepted_profile,asymmetry,expected_sets",
    [
        ("42c01f", True, "local-sps,local-pps"),
        ("42c01f", False, "local-sps,local-pps"),
        ("42c00d", False, ""),
    ],
)
def test_h264_direction_change_retains_selected_receive_limits_and_local_parameter_sets(
    accepted_profile, asymmetry, expected_sets,
):
    selected = replace(
        sdp.CONSTRAINED_BASELINE_H264_FORMAT,
        payload_type=108, sprop_parameter_sets="local-sps,local-pps",
        fmtp="max-fs=3600;max-mbps=108000", max_framerate=20,
        transport_profile="RTP/AVPF", rtcp_feedback=("nack pli", "ccm fir"),
    )
    original = local_description(
        replace(sdp.DEFAULT_H264_FORMAT, transport_profile="RTP/AVPF"), selected,
    )
    # RX carries the remote encoder's parameter sets. They are decoder
    # initialization data, never this endpoint's advertised sender settings.
    received = replace(
        selected, profile_level_id=accepted_profile,
        level_asymmetry_allowed=asymmetry,
        sprop_parameter_sets="remote-sps,remote-pps",
        fmtp="max-fs=3600;max-mbps=108000;sprop-parameter-sets=remote-sps,remote-pps",
        direction="sendonly",
    )
    formats = sdp.video_direction_change_formats(
        original, received, fallback=sdp.DEFAULT_VIDEO_FORMATS,
    )
    offer = sdp.build_video_reoffer(
        original, video_port=41002, video_formats=formats, video_direction="recvonly",
    )
    actual, = sdp.offered_video_formats(offer)
    assert actual.payload_type == 108
    assert actual.profile_level_id == accepted_profile
    assert actual.packetization_mode == 1
    assert actual.level_asymmetry_allowed is asymmetry
    assert actual.max_framerate == 20
    assert actual.sprop_parameter_sets == expected_sets
    assert "remote-sps" not in offer and "remote-pps" not in offer
    assert sdp.video_fmtp_parameters(actual)["max-fs"] == "3600"
    assert sdp.video_fmtp_parameters(actual)["max-mbps"] == "108000"
    assert actual.direction == "recvonly"
    assert actual.transport_profile == "RTP/AVPF"
    assert actual.rtcp_feedback == ("nack pli", "ccm fir")
    assert "a=rtcp:41003" in offer


def test_direction_change_preserves_complete_local_jpeg_image_attributes():
    attributes = sdp.parse_imageattr("26 send [x=320,y=240] recv [x=640,y=480]")[1]
    local = replace(sdp.DEFAULT_VIDEO_FORMATS[3], image_attributes=attributes)
    original = local_description(local)
    # The runtime receive projection alone cannot recover the local send set.
    received = replace(local, image_attributes=replace(attributes, send=None))
    selected, = sdp.video_direction_change_formats(original, received, fallback=())
    assert selected.image_attributes == attributes


def test_initial_video_addition_keeps_normal_capability_negotiation():
    assert sdp.video_direction_change_formats(
        "", None, fallback=sdp.DEFAULT_VIDEO_FORMATS,
    ) == sdp.DEFAULT_VIDEO_FORMATS


def test_direction_change_cannot_invent_a_missing_committed_payload():
    original = local_description(sdp.DEFAULT_H264_FORMAT)
    absent = replace(sdp.DEFAULT_H264_FORMAT, payload_type=108)
    with pytest.raises(sdp.SdpError, match="absent from the local description"):
        sdp.video_direction_change_formats(original, absent, fallback=sdp.DEFAULT_VIDEO_FORMATS)


def test_explicit_format_change_still_replaces_the_video_contract():
    original = local_description(replace(sdp.CONSTRAINED_BASELINE_H264_FORMAT, payload_type=108))
    offer = sdp.build_video_reoffer(
        original, video_port=41002, video_formats=(sdp.DEFAULT_H264_FORMAT,),
        video_direction="sendrecv",
    )
    selected, = sdp.offered_video_formats(offer)
    assert selected.payload_type == 103
    assert selected.profile_level_id == "42801f"
