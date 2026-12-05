"""The receiver's answered codec and packet time govern a new outgoing leg.

Media sections come from captured offer/answers; identities and addresses use
RFC5737 documentation space. No device kind participates in selection.
"""

from dataclasses import replace

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.core.rtp_capabilities import PeerEvidence
from custom_components.voip_stack.core.media import negotiator
from custom_components.voip_stack.core.media.capability import AnswerOrder, MediaCompatibility
from custom_components.voip_stack.drivers.sip.peer_capabilities import SipAudioCapabilityProfile
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

pytestmark = pytest.mark.ha

OFFER = "\r\n".join((
    "v=0", "o=- 1 1 IN IP4 192.0.2.1", "s=Call", "c=IN IP4 192.0.2.1", "t=0 0",
    "m=audio 40020 RTP/AVP 98 9 8 0 96 97 99 100 102 103 104 105 106 107 101 108 109 110",
    "a=rtpmap:98 OPUS/48000/2", "a=fmtp:98 stereo=0;sprop-stereo=0;maxaveragebitrate=28000",
    "a=rtpmap:9 G722/8000/1", "a=rtpmap:8 PCMA/8000/1", "a=rtpmap:0 PCMU/8000/1",
    "a=rtpmap:96 L16/48000/1", "a=rtpmap:97 L16/16000/1", "a=rtpmap:99 L16/48000/2",
    "a=rtpmap:100 L16/32000/1", "a=rtpmap:102 L16/8000/1",
    "a=rtpmap:103 L24/48000/1", "a=rtpmap:104 L24/48000/2", "a=rtpmap:105 L24/32000/1",
    "a=rtpmap:106 L24/16000/1", "a=rtpmap:107 L24/8000/1",
    "a=rtpmap:101 telephone-event/8000", "a=fmtp:101 0-15",
    "a=rtpmap:108 telephone-event/48000", "a=fmtp:108 0-15",
    "a=rtpmap:109 telephone-event/16000", "a=fmtp:109 0-15",
    "a=rtpmap:110 telephone-event/32000", "a=fmtp:110 0-15",
    "a=ptime:20", "a=maxptime:42", "a=sendrecv", ""))

ANSWER = "\r\n".join((
    "v=0", "o=- 2 1 IN IP4 192.0.2.2", "s=Call", "c=IN IP4 192.0.2.2", "t=0 0",
    "m=audio 40000 RTP/AVP 9 96 97 108 109", "b=RS:0", "b=RR:0",
    "a=rtpmap:96 L16/48000/1", "a=rtpmap:9 G722/8000/1", "a=rtpmap:97 L16/16000/1",
    "a=rtpmap:108 telephone-event/48000", "a=fmtp:108 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15",
    "a=rtpmap:109 telephone-event/16000", "a=fmtp:109 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15",
    "a=ptime:10", "a=maxptime:20", "a=sendrecv", ""))

LINEAR_ANSWER = ANSWER.replace("RTP/AVP 9 96 97 108 109", "RTP/AVP 96 97 108 109").replace(
    "a=rtpmap:9 G722/8000/1\r\n", "")
POLICY = CodecPolicy()
EVIDENCE = replace(PeerEvidence.from_options(sdp.options_capabilities(ANSWER)), complete=True)
PROFILE = SipAudioCapabilityProfile.from_plan(negotiator.sip_offer_plan(EVIDENCE, codec_policy=POLICY))


def applied(answer=ANSWER, *, policy=POLICY, compatibility=MediaCompatibility(), established=None,
            capabilities=HA_AUDIO_CAPABILITIES):
    return negotiator.apply_answer(OFFER, answer, PROFILE.send_formats, PROFILE.recv_formats,
        codec_policy=policy, compatibility=compatibility, established=established, capabilities=capabilities)


async def answered_driver(answer, offer=OFFER):
    client = SipCallClient(local_ip="192.0.2.1", local_name="Caller", local_sip_port=5060,
        local_rtp_port=sdp.parse_sdp(offer)["media_port"], call_id="receiver-preference",
        supported_send_formats=list(PROFILE.send_formats), supported_recv_formats=list(PROFILE.recv_formats),
        supported_send_rtp_formats=PROFILE.send_rtp_formats, supported_recv_rtp_formats=PROFILE.recv_rtp_formats,
        codec_policy=POLICY, include_common_codecs=True)
    try:
        client._prepare_initial_offer(delayed_offer=False, audio_direction="sendrecv")
        encodings = [fmt.encoding for fmt in sdp.offered_pcm_formats(client._local_sdp_body)]
        assert encodings.index("G722") < encodings.index("L16")
        # Replay the exact pending media description and original200 answer.
        client._local_sdp_body = offer
        message = sip.parse_message(sip.build_response(200, "OK", [
            ("From", "<sip:caller@192.0.2.1>;tag=caller"),
            ("To", "<sip:receiver@192.0.2.2>;tag=receiver"),
            ("Call-ID", "receiver-preference"), ("CSeq", "1 INVITE"),
            ("Contact", "<sip:receiver@192.0.2.2:5060>"), ("Content-Type", "application/sdp")], answer.encode()))
        route = dict(remote_host="192.0.2.2", remote_sip_port=5060, local_uri="sip:caller@192.0.2.1",
            remote_uri="sip:receiver@192.0.2.2", remote_target_uri="sip:receiver@192.0.2.2:5060",
            remote_tag="receiver", route_set=())
        result = client._initial_answer_dialog(message, "sip:receiver@192.0.2.2", route)
        assert result is not None
        assert client.transport is None and client.audio_rtp_socket is None
        return result
    finally:
        await client.close()


@pytest.mark.parametrize("answer,offer,payload,encoding,rate", [(ANSWER, OFFER, 9, "G722", 8000),
    (LINEAR_ANSWER, OFFER.replace("m=audio 40020", "m=audio 40018"), 96, "L16", 48000)], ids=["mixed", "linear"])
async def test_receiver_first_answer_mapping_wins_with_automatic_selection(answer, offer, payload, encoding, rate):
    result = await answered_driver(answer, offer)
    assert POLICY.audio is None
    assert (result.send_format.payload_type, result.send_format.encoding,
        result.send_format.sample_rate, result.send_format.frame_ms, result.send_format.max_frame_ms) == (
            payload, encoding, rate, 10, 20)
    assert any((fmt.payload_type, fmt.encoding, fmt.sample_rate, fmt.frame_ms) == (97, "L16", 16000, 20)
        for fmt in result.recv_formats)


@pytest.mark.parametrize("enabled,encoding,rate", [(["G722"], "G722", 8000), (["L16"], "L16", 48000)])
def test_answer_preference_keeps_configured_codec_allowlist_and_receiver_bound(enabled, encoding, rate):
    selected = applied(policy=CodecPolicy(audio=tuple(enabled)))
    assert isinstance(selected, negotiator.LegContract)
    assert (selected.send.encoding, selected.send.sample_rate, selected.send.frame_ms,
        selected.send.max_frame_ms) == (encoding, rate, 10, 20)
    assert {fmt.encoding for fmt in selected.send_accept} <= set(enabled)
    assert {fmt.encoding for fmt in selected.receive_accept} <= set(enabled)


async def test_another_receiver_can_prefer_its_16000_mapping_without_forcing_both_directions():
    answer = ANSWER.replace("RTP/AVP 9 96 97 108 109", "RTP/AVP 97 9 96 108 109")
    result = await answered_driver(answer)
    # This receiver declares its preferred PCM geometry on the actual answer.
    assert (result.send_format.payload_type, result.send_format.encoding,
        result.send_format.sample_rate, result.send_format.frame_ms) == (97, "L16", 16000, 10)
    assert any(fmt.sample_rate == 48000 and fmt.frame_ms == 20 for fmt in result.recv_formats)


def test_first_answer_mapping_must_fit_the_actual_transmit_envelope():
    answer = ANSWER.replace("a=ptime:10", "a=ptime:5").replace("a=maxptime:20", "a=maxptime:5")
    # This fixed source cannot produce48k below10ms; its16k source can do5ms.
    # maxptime is a hard bound, independently of codec/geometry preference.
    selected = negotiator.apply_answer(OFFER, answer,
        [AudioFormat(48000, frame_ms=10), AudioFormat(16000, frame_ms=5)],
        [AudioFormat(16000, frame_ms=20), AudioFormat(48000, frame_ms=20)],
        codec_policy=POLICY)
    assert isinstance(selected, negotiator.LegContract)
    assert (selected.send.encoding, selected.send.sample_rate, selected.send.frame_ms) == ("G722", 8000, 5)
    assert selected.send.max_frame_ms == 5


def test_new_answer_preference_does_not_replace_an_established_mapping():
    allowed = CodecPolicy(audio=("G722",))
    initial = applied(policy=allowed, compatibility=MediaCompatibility(answer_order=AnswerOrder.LOCAL))
    assert isinstance(initial, negotiator.LegContract) and initial.send.encoding == "G722"
    refreshed = applied(policy=allowed, established=initial)
    assert isinstance(refreshed, negotiator.LegContract)
    assert refreshed.send == initial.send and refreshed.receive == initial.receive


def test_incoming_receiver_preference_uses_the_same_original_media_offer():
    from custom_components.voip_stack.drivers.sip.sip_listener import SipUdpEndpoint

    endpoint = SipUdpEndpoint(local_ip="192.0.2.1", local_sip_port=5060, local_rtp_port=40020,
        supported_formats=list(PROFILE.send_formats), supported_send_formats=list(PROFILE.send_formats), supported_recv_formats=list(PROFILE.recv_formats),
        codec_policy=POLICY, on_invite=None)
    request = sip.parse_message(sip.build_request("INVITE", "sip:receiver@192.0.2.1", [
        ("Via", "SIP/2.0/UDP 192.0.2.2:5060;branch=z9hG4bK-preference"),
        ("From", "<sip:caller@192.0.2.2>;tag=caller"), ("To", "<sip:receiver@192.0.2.1>"),
        ("Call-ID", "incoming-receiver-preference"), ("CSeq", "1 INVITE"),
        ("Contact", "<sip:caller@192.0.2.2:5060>"), ("Content-Type", "application/sdp")], ANSWER.encode()))
    result = endpoint._parse_invite(request, ("192.0.2.2", 5060), codec_policy=POLICY)
    assert result is not None
    assert (result.send_format.payload_type, result.send_format.encoding,
        result.send_format.sample_rate, result.send_format.frame_ms, result.send_format.max_frame_ms) == (
            9, "G722", 8000, 10, 20)
    assert any((fmt.encoding, fmt.sample_rate, fmt.frame_ms) == ("L16", 16000, 20)
        for fmt in result.recv_formats)


def test_explicit_local_order_and_established_incoming_mapping_remain_stable():
    allowed = CodecPolicy(audio=("G722",))
    initial = negotiator.answer_offer(ANSWER, PROFILE.send_formats, PROFILE.recv_formats,
        codec_policy=allowed, capabilities=HA_AUDIO_CAPABILITIES,
        compatibility=MediaCompatibility(answer_order=AnswerOrder.LOCAL))
    assert isinstance(initial, negotiator.LegContract) and initial.send.encoding == "G722"
    refreshed = negotiator.answer_offer(ANSWER, PROFILE.send_formats, PROFILE.recv_formats,
        codec_policy=allowed, capabilities=HA_AUDIO_CAPABILITIES, established=initial)
    assert isinstance(refreshed, negotiator.LegContract)
    assert refreshed.send == initial.send and refreshed.receive == initial.receive
