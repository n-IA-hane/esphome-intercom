"""Codec preference must not replace the declared local receive packet time."""

from dataclasses import replace

import pytest

from .voip_phase1_support import sdp
from custom_components.voip_stack.core.audio_capabilities import AudioCapabilities, HA_AUDIO_CAPABILITIES
from custom_components.voip_stack.core.audio_format import AudioFormat, BROWSER_CAPTURE_FORMAT, HA_SIP_PCM_RX_FORMATS, HA_SIP_PCM_TX_FORMATS
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.core.rtp_capabilities import PeerEvidence
from custom_components.voip_stack.core.media import negotiator
from custom_components.voip_stack.core.media.negotiator import render_offer
from custom_components.voip_stack.core.media.bridge import plan_browser_audio
from custom_components.voip_stack.core.sdp_types import RtpPcmFormat


def home_policy():
    # Native saved HOME policy, preserving its codec order and disabled rows.
    return CodecPolicy.from_config({"audio_codecs": [
        {"codec": codec, "enabled": codec not in {"G723", "CN"}}
        for codec in ("OPUS", "G722", "PCMA", "PCMU", "L16", "L24", "PCM", "G723", "CN")
    ]}, prefix="")


def write_offer(plan):
    return render_offer(plan, "192.0.2.1", "192.0.2.1", 40000,
        audio_direction="sendrecv", audio_rtcp=False, video_port=0, video_formats=(),
        video_direction="inactive", codec_policy=None)


def test_saved_codec_order_preserves_declared_receive_packet_preference():
    plan = negotiator.sip_offer_plan(codec_policy=home_policy())
    offer = write_offer(plan)
    assert plan.audio[0] == ("OPUS", 48000, 2)
    assert sdp.offered_pcm_formats(offer)[0].encoding == "OPUS"
    # HA declares 16 kHz/20 ms RX first, independently of codec quality order.
    assert sdp.parse_sdp(offer)["ptime"] == 20


@pytest.mark.parametrize("duration", [10, 20, 40])
def test_declared_duration_is_independent_of_compressed_codec_rank(duration):
    receive = [replace(HA_SIP_PCM_RX_FORMATS[0], frame_ms=duration), *HA_SIP_PCM_RX_FORMATS[1:]]
    plan = negotiator.create_offer(HA_SIP_PCM_TX_FORMATS, receive,
        codec_policy=CodecPolicy(audio=("OPUS", "L16")),
        capabilities=HA_AUDIO_CAPABILITIES, common=True)
    assert plan.audio[0] == ("OPUS", 48000, 2)
    assert plan.packet_ms == duration


def test_explicit_receive_rtp_catalogue_overrides_pcm_duration_preference():
    pcm = AudioFormat(16000, frame_ms=20)
    explicit = RtpPcmFormat(96, "L16", 16000, 1, 10, max_frame_ms=10)
    plan = negotiator.create_offer([pcm], [pcm],
        codec_policy=CodecPolicy(audio=("L16",)), capabilities=HA_AUDIO_CAPABILITIES,
        recv_rtp_formats=[explicit])
    assert plan.packet_ms == plan.maximum_ms == 10
    assert {fmt.frame_ms for fmt in plan.receive_formats} == {10}


def test_receive_payload_limit_rejects_twenty_ms_and_selects_legal_ten_ms():
    pcm = AudioFormat(16000, frame_ms=20)
    limited = AudioCapabilities(receive_payload_bytes=320)
    plan = negotiator.create_offer([pcm], [pcm, replace(pcm, frame_ms=10)],
        codec_policy=CodecPolicy(audio=("L16",)), capabilities=limited)
    assert plan.packet_ms == plan.maximum_ms == 10
    assert all(limited.supports_rtp(fmt, receive=True) for fmt in plan.receive_formats)


def test_browser_internal_receive_profile_keeps_ten_ms():
    wire = RtpPcmFormat(96, "L16", 16000, 1, 10)
    contract = plan_browser_audio(wire, wire)
    assert contract.microphone == BROWSER_CAPTURE_FORMAT
    assert contract.microphone.sample_rate == contract.speaker.sample_rate == 48000
    assert contract.microphone.frame_ms == contract.speaker.frame_ms == 10


def test_send_only_offer_does_not_depend_on_receive_preference():
    pcm = AudioFormat(16000, frame_ms=10)
    options = dict(codec_policy=home_policy(), capabilities=HA_AUDIO_CAPABILITIES,
        common=True, direction="sendonly")
    first = negotiator.create_offer([pcm], [replace(pcm, frame_ms=20)], **options)
    second = negotiator.create_offer([pcm], [replace(pcm, frame_ms=40)], **options)
    assert first == second
    assert first.packet_ms == first.send_formats[0].frame_ms


def test_peer_receiver_duration_constrains_our_send_not_local_receive():
    pcm = AudioFormat(16000, frame_ms=20)
    evidence = PeerEvidence.from_tokens(["L16/16000/1/20", "L16/16000/1/10"],
        ["L16/16000/1/10"], complete=True)
    plan = negotiator.create_offer([pcm], [pcm], evidence,
        codec_policy=CodecPolicy(audio=("L16",)), capabilities=HA_AUDIO_CAPABILITIES)
    assert {fmt.frame_ms for fmt in plan.send_formats} == {10}
    assert plan.packet_ms == 20
