"""Standard peer evidence selects codecs; trunk allowlists only exclude choices."""

from itertools import permutations
import time

import pytest

from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES
from custom_components.voip_stack.core.audio_format import HA_SIP_PCM_RX_FORMATS, HA_SIP_PCM_TX_FORMATS
from custom_components.voip_stack.core.codec_capabilities import codec_available
from custom_components.voip_stack.core.codec_policy import BASELINE_AUDIO_CODECS, CodecPolicy, DEFAULT_AUDIO_CODECS
from custom_components.voip_stack.core.media import negotiator
from custom_components.voip_stack.core.media.capability import AnswerOrder, MediaCompatibility
from custom_components.voip_stack.core.rtp_capabilities import PeerEvidence
from custom_components.voip_stack.core.sip_contacts import ContactLease
from custom_components.voip_stack.drivers.sip.peer_capabilities import sip_target_rtp_audio_profile
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

pytestmark = pytest.mark.ha

NATIVE = "\r\n".join((
    "v=0", "o=- 1 1 IN IP4 192.0.2.2", "s=Standard PCM receiver",
    "c=IN IP4 192.0.2.2", "t=0 0", "m=audio 41000 RTP/AVP 96 97 9 101",
    "a=rtpmap:96 L16/48000/1", "a=rtpmap:97 L16/16000/1", "a=rtpmap:9 G722/8000/1",
    "a=rtpmap:101 telephone-event/8000", "a=fmtp:101 0-15",
    "a=ptime:10", "a=maxptime:20", "a=sendrecv", ""))
PROVIDER = "\r\n".join((
    "v=0", "o=- 2 1 IN IP4 192.0.2.3", "s=Standard PBX receiver",
    "c=IN IP4 192.0.2.3", "t=0 0", "m=audio 42000 RTP/AVP 9 8 0 96 97 98 13 101",
    "a=rtpmap:9 G722/8000/1", "a=rtpmap:8 PCMA/8000/1", "a=rtpmap:0 PCMU/8000/1",
    "a=rtpmap:96 L16/48000/1", "a=rtpmap:97 L16/16000/1", "a=rtpmap:98 L16/8000/1",
    "a=rtpmap:13 CN/8000", "a=rtpmap:101 telephone-event/8000", "a=fmtp:101 0-15",
    "a=ptime:20", "a=sendrecv", ""))


def select(body, policy=None):
    return negotiator.answer_offer(body, HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS,
        codec_policy=policy, capabilities=HA_AUDIO_CAPABILITIES)


def current_contact(body=NATIVE, *, fresh=True, matching=True):
    uri = "sip:peer@192.0.2.2:5060"
    observed = time.monotonic() - (1 if fresh else 400)
    fields = {"uri": uri, "user_agent": "Independent SIP peer", "sip_capabilities_known": True,
        **sdp.options_capabilities(body), "sip_options_evidence": {
            "source": "contact_options", "username": "peer", "uri": uri,
            "generation": "binding" if matching else "old-binding", "flow_key": ["UDP", "192.0.2.2", 5060],
            "user_agent": "Independent SIP peer", "observed_at": observed, "valid_until": observed + 300,
            "observation_id": "one-observation"}}
    return RosterEntry("peer", sip_uri=uri, account_username="peer", metadata={
        "registered": True, "sip_contacts": [fields],
        "tx_formats": ["32000:s16le:1:32"], "rx_formats": ["8000:s16le:1:40"]},
        contact_leases=(ContactLease("peer", uri, "binding"),))


@pytest.mark.parametrize("body", [NATIVE, NATIVE.replace("96 97 9 101", "96 97 101").replace("a=rtpmap:9 G722/8000/1\r\n", "")],
    ids=["pcm-and-g722", "pcm-only"])
def test_standard_native_pcm_offer_keeps_independent_transmit_and_receive(body):
    result = select(body)
    assert isinstance(result, negotiator.LegContract)
    assert (result.send.payload_type, result.send.encoding, result.send.sample_rate, result.send.frame_ms) == (96, "L16", 48000, 10)
    assert (result.receive.payload_type, result.receive.encoding, result.receive.sample_rate, result.receive.frame_ms) == (97, "L16", 16000, 20)
    assert result.send.max_frame_ms == 20 and result.receive.max_frame_ms >= 20


@pytest.mark.parametrize("allowed", list(permutations(("L16", "G722"))))
def test_trunk_filter_order_cannot_replace_the_standard_receiver_preference(allowed):
    result = select(NATIVE, CodecPolicy(audio=allowed))
    assert isinstance(result, negotiator.LegContract)
    assert (result.send.encoding, result.send.sample_rate) == ("L16", 48000)
    assert (result.receive.encoding, result.receive.sample_rate) == ("L16", 16000)


def test_fresh_contact_options_never_inherit_private_device_format_metadata():
    entry = current_contact()
    media = entry.sip_contacts.media
    assert media.options is not None and media.options.fresh()
    assert not media.send_preference and not media.receive_preference
    assert all(not item.times.fixed for item in media.audio.sends)
    profile = sip_target_rtp_audio_profile(entry, codec_policy=CodecPolicy())
    assert profile.options is not None and profile.fallback_plan is not None
    assert {(fmt.encoding, fmt.sample_rate, fmt.channels) for fmt in profile.plan.formats} == {
        ("L16", 48000, 1), ("L16", 16000, 1), ("G722", 8000, 1)}
    assert (profile.send_rtp_formats[0].encoding, profile.send_rtp_formats[0].sample_rate) == ("L16", 48000)
    assert (profile.recv_rtp_formats[0].encoding, profile.recv_rtp_formats[0].sample_rate) == ("L16", 16000)


@pytest.mark.parametrize("entry", [None, current_contact(fresh=False), current_contact(matching=False)],
    ids=["unknown", "expired", "different-binding"])
def test_unknown_or_stale_phone_and_default_trunk_start_with_compressed_baseline(entry):
    for profile in (sip_target_rtp_audio_profile(entry, codec_policy=CodecPolicy()),
                    sip_target_rtp_audio_profile(entry, codec_policy=CodecPolicy.from_config({}), trunk=True)):
        assert {fmt.encoding for fmt in profile.plan.formats} == set(BASELINE_AUDIO_CODECS)
        assert not {fmt.encoding for fmt in profile.plan.formats} & {"L16", "L24", "PCM", "G723", "CN"}


def test_restricted_linear_trunk_filter_has_a_real_linear_initial_offer():
    profile = sip_target_rtp_audio_profile(None,
        codec_policy=CodecPolicy.from_config({"trunk_audio_codecs": ["L16"]}), trunk=True)
    assert {fmt.encoding for fmt in profile.plan.formats} == {"L16"}


@pytest.mark.parametrize("body", [PROVIDER, PROVIDER.replace("9 8 0 96 97 98 13 101", "9 8 0 13 101")],
    ids=["pbx-with-linear-alternatives", "g711-g722-only"])
def test_standard_pbx_with_g722_preferred_keeps_g722(body):
    policy = CodecPolicy.from_config({})
    result = select(body, policy)
    assert isinstance(result, negotiator.LegContract)
    assert result.send.encoding == result.receive.encoding == "G722"
    assert result.send.rtp_clock_rate == 8000 and result.send.audio_format.sample_rate == 16000
    initial = negotiator.sip_offer_plan(codec_policy=policy, baseline=True)
    assert {fmt.encoding for fmt in initial.formats} == set(BASELINE_AUDIO_CODECS)


@pytest.mark.parametrize("codec", ["G726-16", "G726-24", "G726-32", "G726-40", "G723"])
def test_known_optional_backend_codec_needs_no_removed_global_enable_switch(codec):
    if not codec_available(codec) or not codec_available(codec, receive=True):
        pytest.skip(f"{codec} backend is not installed")
    duration = 30 if codec == "G723" else 20
    body = ("v=0\r\no=- 1 1 IN IP4 192.0.2.4\r\ns=Optional codec peer\r\nc=IN IP4 192.0.2.4\r\nt=0 0\r\n"
        f"m=audio 43000 RTP/AVP 110\r\na=rtpmap:110 {codec}/8000/1\r\na=ptime:{duration}\r\na=maxptime:{duration}\r\na=sendrecv\r\n")
    result = select(body)
    assert isinstance(result, negotiator.LegContract)
    assert result.send.encoding == result.receive.encoding == codec
    assert {fmt.encoding for fmt in sip_target_rtp_audio_profile(current_contact(body)).plan.formats} == {codec}
    filtered = select(body, CodecPolicy.from_config({"trunk_audio_codecs": list(DEFAULT_AUDIO_CODECS)}))
    assert isinstance(filtered, negotiator.Refusal)


def test_cn_remains_auxiliary_and_default_trunk_filter_keeps_it_disabled():
    body = ("v=0\r\no=- 1 1 IN IP4 192.0.2.5\r\ns=Comfort noise peer\r\nc=IN IP4 192.0.2.5\r\nt=0 0\r\n"
        "m=audio 44000 RTP/AVP 0 13\r\na=rtpmap:0 PCMU/8000/1\r\na=rtpmap:13 CN/8000/1\r\na=ptime:20\r\na=sendrecv\r\n")
    result = select(body)
    assert isinstance(result, negotiator.LegContract) and result.receive.encoding == "PCMU"
    assert any(fmt.encoding == "CN" for fmt in result.receive_accept)
    filtered = select(body, CodecPolicy.from_config({}))
    assert isinstance(filtered, negotiator.LegContract)
    assert not any(fmt.encoding == "CN" for fmt in filtered.receive_accept)


@pytest.mark.parametrize("partial", [False, True], ids=["unknown", "partial-linear-evidence"])
def test_automatic_offer_never_adds_undeclared_optional_encodings(partial):
    evidence = (PeerEvidence.from_tokens(["L16/16000/1"],
        ["L16/48000/1", "L16/16000/1"], complete=False) if partial else None)
    plan = negotiator.create_offer(HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS,
        evidence, capabilities=HA_AUDIO_CAPABILITIES, common=True)
    assert {fmt.encoding for fmt in plan.formats} <= set(DEFAULT_AUDIO_CODECS)
    assert {("L16", 48000, 1), ("L16", 16000, 1)} <= set(plan.audio)
    assert plan.packet_ms == 20


@pytest.mark.parametrize("complete", [False, True], ids=["partial", "complete"])
@pytest.mark.parametrize("codec", ["G726-16", "G726-24", "G726-32", "G726-40", "G723"])
def test_declared_optional_encoding_can_expand_the_automatic_offer(codec, complete):
    if not codec_available(codec) or not codec_available(codec, receive=True):
        pytest.skip(f"{codec} backend is not installed")
    duration = 30 if codec == "G723" else 20
    tokens = [f"{codec}/8000/1/{duration}"]
    plan = negotiator.create_offer(HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS,
        PeerEvidence.from_tokens(tokens, tokens, complete=complete),
        capabilities=HA_AUDIO_CAPABILITIES, common=True)
    encodings = {fmt.encoding for fmt in plan.formats}
    assert encodings - set(DEFAULT_AUDIO_CODECS) == {codec}
    assert plan.packet_ms == duration


def test_explicit_optional_trunk_filter_keeps_its_real_initial_catalog():
    if not codec_available("G723") or not codec_available("G723", receive=True):
        pytest.skip("G723 backend is not installed")
    policy = CodecPolicy.from_config({"trunk_audio_codecs": ["G723"]})
    plan = negotiator.sip_offer_plan(codec_policy=policy, baseline=True)
    assert {fmt.encoding for fmt in plan.formats} == {"G723"}
    assert plan.packet_ms == 30


def test_explicit_trunk_filter_can_add_optional_common_codec_to_supplied_rtp_rows():
    if not codec_available("G723") or not codec_available("G723", receive=True):
        pytest.skip("G723 backend is not installed")
    pcmu = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    policy = CodecPolicy.from_config({"trunk_audio_codecs": ["PCMU", "G723"]})
    plan = negotiator.create_offer(HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS,
        codec_policy=policy, capabilities=HA_AUDIO_CAPABILITIES, common=True,
        send_rtp_formats=(pcmu,), recv_rtp_formats=(pcmu,))
    assert {fmt.encoding for fmt in plan.formats} == {"PCMU", "G723"}
    assert plan.packet_ms == 30


@pytest.mark.parametrize("default_filter", [False, True], ids=["automatic", "default-trunk-filter"])
@pytest.mark.parametrize("baseline", [False, True], ids=["initial", "fallback"])
def test_unknown_pcm_compatibility_adds_only_its_codec_and_standard_equivalent(default_filter, baseline):
    compatibility = MediaCompatibility(optional_mappings=(("PCM", 16000, 1),),
        payload_preferences=((("PCM", 16000, 1), 97),),
        answer_order=AnswerOrder.PEER_IF_UNCONFIGURED)
    policy = CodecPolicy.from_config({}) if default_filter else None
    plan = negotiator.sip_offer_plan(codec_policy=policy, compatibility=compatibility,
        symmetric_preferences=True, baseline=baseline)
    assert {fmt.encoding for fmt in plan.formats} == set(BASELINE_AUDIO_CODECS) | {"PCM", "L16"}
    assert plan.packet_ms == 20
    pcm = [fmt for fmt in plan.formats if fmt.encoding == "PCM"]
    assert [(fmt.payload_type, fmt.sample_rate, fmt.channels) for fmt in pcm] == [(97, 16000, 1)]


def test_complete_standard_l24_declaration_remains_available_to_automatic_offers():
    evidence = PeerEvidence.from_tokens(["L24/16000/1/20"], ["L24/16000/1/20"], complete=True)
    plan = negotiator.sip_offer_plan(evidence)
    assert plan.audio == (("L24", 16000, 1),)
    assert plan.packet_ms == 20
