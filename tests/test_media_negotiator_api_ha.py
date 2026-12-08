"""Production leg API: fixed capabilities, directions and exact offer bounds."""

from dataclasses import replace
from itertools import permutations
import struct

import pytest

from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES
from custom_components.voip_stack.core.audio_format import (
    AudioFormat, HA_SIP_PCM_RX_FORMATS, HA_SIP_PCM_TX_FORMATS, PcmFormat,
)
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.core.media import leg, negotiator
from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver

pytestmark = pytest.mark.ha


def description(lines):
    return "\r\n".join(("v=0", "o=- 1 1 IN IP4 192.0.2.2", "s=Call",
        "c=IN IP4 192.0.2.2", "t=0 0", *lines.splitlines(), ""))


PCM16_20 = AudioFormat(16000, PcmFormat.S16LE, 1, 20)


def peer_contract(role, remote):
    options = dict(capabilities=HA_AUDIO_CAPABILITIES)
    if role == "uas":
        return negotiator.answer_offer(remote, HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS, **options)
    offer = None
    if role == "uac":
        plan = negotiator.sip_offer_plan()
        offer = negotiator.render_offer(plan, "192.0.2.1", "192.0.2.1", 40000,
            audio_direction="sendrecv", audio_rtcp=False, video_port=0,
            video_formats=(), video_direction="inactive", codec_policy=None)
    return negotiator.apply_answer(offer, remote, HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS, **options)


@pytest.mark.parametrize("payload", [2, 110])
def test_explicit_g726_32_legacy_payload_is_negotiated_without_guessing(payload):
    from custom_components.voip_stack.core import sdp

    remote = description(f"m=audio 5000 RTP/AVP {payload}\na=rtpmap:{payload} G726-32/8000\na=ptime:20")
    result = peer_contract("uas", remote)
    assert isinstance(result, negotiator.LegContract), result
    assert (result.send.encoding, result.send.payload_type) == ("G726-32", payload)
    assert (result.receive.encoding, result.receive.payload_type) == ("G726-32", payload)
    answer = sdp.build_answer_directional("192.0.2.1", "192.0.2.1", 40000,
        result.send, result.receive, remote_sdp=remote)
    assert sdp.offered_pcm_formats(answer)[0].encoding == "G726-32"


@pytest.mark.parametrize("mapping", ["", "a=rtpmap:2 AAL2-G726-32/8000", "a=rtpmap:0 G726-32/8000"])
def test_reserved_or_conflicting_payload_does_not_guess_g726_packing(mapping):
    remote = description(f"m=audio 5000 RTP/AVP {0 if mapping.startswith('a=rtpmap:0') else 2}\n{mapping}")
    assert isinstance(peer_contract("uas", remote), negotiator.Refusal)


@pytest.mark.parametrize("role", ["uas", "uac", "answer_without_retained_offer"])
@pytest.mark.parametrize("timing,expected", [("", 20), ("a=ptime:10", 10), ("a=maxptime:10", 10)])
def test_opus_uses_codec_default_unless_peer_declares_another_packet_time(role, timing, expected):
    remote = description(f"m=audio 5000 RTP/AVP 98\na=rtpmap:98 opus/48000/2\n{timing}")
    result = peer_contract(role, remote)
    assert isinstance(result, negotiator.LegContract), result
    assert result.send.encoding == result.receive.encoding == "OPUS"
    assert result.send.frame_ms == expected
    # The compatibility API without a retained offer has no previously
    # advertised receiver envelope to preserve when explicit timing arrives.
    if role != "answer_without_retained_offer":
        assert result.receive.frame_ms == 20


@pytest.mark.parametrize("role", ["uas", "uac"])
@pytest.mark.parametrize("payloads,codec", [("0 8", "PCMU"), ("8 0", "PCMA")])
def test_equal_quality_g711_follows_peer_order_in_both_directions(role, payloads, codec):
    result = peer_contract(role, description(f"m=audio 5000 RTP/AVP {payloads}"))
    assert isinstance(result, negotiator.LegContract), result
    assert result.send.encoding == result.receive.encoding == codec


@pytest.mark.parametrize("encoding,payload", [("G726-32", 2), ("G726-32", 110), ("OPUS", 98)])
def test_negotiated_packet_is_encoded_and_decoded_at_its_real_duration(encoding, payload):
    import ctypes
    from ctypes.util import find_library

    from custom_components.voip_stack.core.rtp_payload import RtpPayloadEncoder

    mapping = "opus/48000/2" if encoding == "OPUS" else "G726-32/8000"
    agreed = peer_contract("uas", description(f"m=audio 5000 RTP/AVP {payload}\na=rtpmap:{payload} {mapping}"))
    assert isinstance(agreed, negotiator.LegContract), agreed
    encoder, receiver = RtpPayloadEncoder(agreed.send), RtpAudioReceiver(agreed.receive)
    try:
        packet = encoder.encode(bytes(agreed.send.audio_format.nominal_frame_bytes))
        decoded = b"".join(receiver.decode(payload, packet))
        assert len(decoded) == agreed.receive.audio_format.nominal_frame_bytes
        if encoding == "OPUS":
            opus = ctypes.CDLL(find_library("opus"))
            samples = opus.opus_packet_get_nb_samples
            samples.argtypes = [ctypes.c_char_p, ctypes.c_int32, ctypes.c_int32]
            samples.restype = ctypes.c_int
            assert samples(packet, len(packet), 48000) == 960  # An actual 20 ms packet.
        else:
            assert len(packet) == 80  # 32 kbit/s for 20 ms, on either negotiated PT.
    finally:
        encoder.close()
        receiver.close()


def test_a_fixed_sender_never_invents_a_requested_packet_time():
    fixed = replace(PCM16_20, frame_ms=32)
    offer = description("m=audio 5000 RTP/AVP 96\na=rtpmap:96 L16/16000/1\na=ptime:20")
    result = negotiator.answer_offer(offer, [fixed], [fixed])
    assert isinstance(result, negotiator.LegContract)
    assert (result.send.frame_ms, result.receive.frame_ms) == (32, 32)


def test_a_send_only_leg_does_not_require_a_local_receiver():
    offer = description("m=audio 5000 RTP/AVP 96\na=rtpmap:96 L16/16000/1\na=ptime:20\na=recvonly")
    result = negotiator.answer_offer(offer, [PCM16_20], [])
    assert isinstance(result, negotiator.LegContract)
    projected = negotiator.as_direction(result, offer)
    assert projected.send_formats and not projected.recv_formats


def test_a_receive_only_leg_uses_its_receive_budget_not_its_transmit_budget():
    offer = description("m=audio 5000 RTP/AVP 10\na=ptime:10\na=sendonly")
    result = negotiator.answer_offer(offer, [], [], capabilities=HA_AUDIO_CAPABILITIES)
    assert isinstance(result, negotiator.LegContract), result
    projected = negotiator.as_direction(result, offer)
    assert projected.recv_formats and not projected.send_formats
    assert (projected.recv.sample_rate, projected.recv.channels) == (44100, 2)


@pytest.mark.parametrize("allowed", list(permutations(("PCMA", "L16"))))
def test_trunk_codec_filter_does_not_override_automatic_native_quality(allowed):
    """A filter excludes encodings without assigning an order of preference."""
    offer = description("m=audio 5000 RTP/AVP 96 8\na=rtpmap:96 L16/48000/1\na=ptime:10")
    result = negotiator.answer_offer(offer, HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS,
        capabilities=HA_AUDIO_CAPABILITIES, codec_policy=CodecPolicy(audio=allowed))
    assert result.send.encoding == "L16"
    assert result.send.sample_rate == 48000


def test_standard_multiformat_peer_has_independent_receiver_packet_time():
    offer = description("m=audio 5000 RTP/AVP 96 97\na=rtpmap:96 L16/48000/1\n"
        "a=rtpmap:97 L16/16000/1\na=ptime:10\na=maxptime:20")
    result = negotiator.answer_offer(offer, HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS,
        capabilities=HA_AUDIO_CAPABILITIES)
    assert isinstance(result, leg.LegContract)
    assert (result.send.sample_rate, result.receive.sample_rate) == (48000, 16000)
    assert (result.send.frame_ms, result.receive.frame_ms) == (10, 20)
    assert {fmt.sample_rate for fmt in result.receive_accept} == {16000, 48000}


def test_a_sendrecv_mapping_list_alone_does_not_declare_a_narrow_microphone():
    offer = description("m=audio 5000 RTP/AVP 96 97\na=rtpmap:96 L16/48000/1\n"
        "a=rtpmap:97 L16/16000/1\na=ptime:10\na=maxptime:20")
    result = leg.answer_offer(offer, leg.PHONE_POLICY)
    assert isinstance(result, leg.LegContract)
    assert (result.send.sample_rate, result.receive.sample_rate) == (48000, 48000)
    assert {fmt.sample_rate for fmt in result.receive_accept} == {16000, 48000}
    # RTP selects an accepted mapping independently of the primary metadata.
    values = tuple(range(-160, 160))
    receiver = RtpAudioReceiver(result.receive, result.receive_accept, output_pcm=PCM16_20)
    try:
        assert receiver.decode(97, struct.pack("!320h", *values)) == [struct.pack("<320h", *values)]
    finally:
        receiver.close()


def test_an_answer_cannot_replace_the_bounds_advertised_in_the_offer():
    offer = description("m=audio 4000 RTP/AVP 96\na=rtpmap:96 L16/16000/1\n"
        "a=ptime:20\na=maxptime:20")
    answer = description("m=audio 5000 RTP/AVP 97\na=rtpmap:97 L16/16000/1\n"
        "a=ptime:10\na=maxptime:10")
    result = negotiator.apply_answer(offer, answer, [PCM16_20], [PCM16_20],
        capabilities=HA_AUDIO_CAPABILITIES)
    assert (result.send.payload_type, result.send.frame_ms) == (97, 10)
    assert (result.receive.payload_type, result.receive.frame_ms, result.receive.max_frame_ms) == (96, 20, 20)


def test_declared_peer_plan_is_consumed_by_the_production_offer_writer():
    """Binding evidence must produce the same complete plan as an ordinary call."""
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.core.audio_format import HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS
    from custom_components.voip_stack.core.rtp_capabilities import PeerEvidence
    from custom_components.voip_stack.core.media.negotiator import render_offer

    evidence = PeerEvidence.from_tokens(
        ["L16/16000/1/20", "L16/16000/1/10", "L16/48000/1/10"],
        ["L16/48000/1/10", "L16/48000/1/20", "L16/16000/1/20", "L16/16000/1/10"], complete=True)
    plan = negotiator.create_offer(
        HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS, evidence,
        capabilities=HA_AUDIO_CAPABILITIES, common=True)
    body = render_offer(
        plan, "192.0.2.1", "192.0.2.1", 40000,
        audio_direction="sendrecv", audio_rtcp=False, video_port=0, video_formats=(),
        video_direction="inactive", codec_policy=None)

    assert {(fmt.encoding, fmt.sample_rate, fmt.channels)
            for fmt in sdp.offered_pcm_formats(body)} == {
                ("L16", 48000, 1), ("L16", 16000, 1)}
    assert sdp.offered_dtmf_formats(body)
    assert sdp.parse_sdp(body)["ptime"] == 20


@pytest.mark.parametrize("peer_ptime,send_time,receive_time", [(10, 10, 20), (20, 20, 20), (30, 30, 20)])
def test_public_api_applies_independent_standard_receiver_preferences(peer_ptime, send_time, receive_time):
    peer = description(f"m=audio 5000 RTP/AVP 96\na=rtpmap:96 L16/16000/1\na=ptime:{peer_ptime}")
    result = negotiator.answer_offer(peer, [PCM16_20], [PCM16_20], capabilities=HA_AUDIO_CAPABILITIES)
    assert isinstance(result, negotiator.LegContract)
    assert (result.send.sample_rate, result.send.frame_ms) == (16000, send_time)
    assert (result.receive.sample_rate, result.receive.frame_ms) == (16000, receive_time)
