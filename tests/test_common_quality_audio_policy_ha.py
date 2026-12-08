"""Local common quality and explicit native directions share the media engine."""

from itertools import permutations
from dataclasses import replace

import pytest

from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.core.audio_capabilities import AudioCapabilities, HA_AUDIO_CAPABILITIES
from custom_components.voip_stack.core.audio_format import AudioFormat, HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS
from custom_components.voip_stack.core.codec_capabilities import codec_available
from custom_components.voip_stack.core.codec_policy import BASELINE_AUDIO_CODECS, CodecPolicy
from custom_components.voip_stack.core.media import negotiator
from custom_components.voip_stack.core.media.bridge import plan_bridge_offer
from custom_components.voip_stack.core.media.capability import AnswerOrder, DirectionalAudioPreference, MediaCompatibility
from custom_components.voip_stack.core.rtp_capabilities import PeerEvidence
from custom_components.voip_stack.core.rtp_payload_map import PayloadMap

pytestmark = pytest.mark.ha

AVAILABLE = tuple(codec for codec in BASELINE_AUDIO_CODECS
                  if codec_available(codec) and codec_available(codec, receive=True))
NATIVE = MediaCompatibility(audio_preference=DirectionalAudioPreference(
    send_formats=(AudioFormat(48000, "s16le", 1, 10),),
    receive_formats=(AudioFormat(16000, "s16le", 1, 20),)))


def description(formats, *, ptime=10, maximum=120):
    rows = ["v=0", "o=- 1 1 IN IP4 192.0.2.2", "s=Receiver",
        "c=IN IP4 192.0.2.2", "t=0 0",
        "m=audio 41000 RTP/AVP " + " ".join(str(fmt.payload_type) for fmt in formats)]
    for fmt in formats:
        rows.append(f"a=rtpmap:{fmt.payload_type} {fmt.encoding}/{fmt.sample_rate}/{fmt.channels}")
        if fmt.fmtp:
            rows.append(f"a=fmtp:{fmt.payload_type} {fmt.fmtp}")
    rows.append(f"a=ptime:{ptime}")
    if maximum:
        rows.append(f"a=maxptime:{maximum}")
    return "\r\n".join((*rows, "a=sendrecv", ""))


def render(plan, direction="sendrecv"):
    return negotiator.render_offer(plan, "192.0.2.1", "192.0.2.1", 40000,
        audio_direction=direction, audio_rtcp=False, video_port=0,
        video_formats=(), video_direction="inactive", codec_policy=None)


def select(role, plan, remote, *, policy=None, compatibility=None, established=None):
    options = dict(codec_policy=policy, capabilities=HA_AUDIO_CAPABILITIES,
        compatibility=compatibility or plan.compatibility, evidence=plan.evidence,
        established=established)
    if role == "uac":
        return negotiator.apply_answer(render(plan), remote,
            HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS, **options)
    return negotiator.answer_offer(remote, HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS, **options)


@pytest.mark.parametrize("role", ["uac", "uas"])
@pytest.mark.parametrize("order", list(permutations(AVAILABLE)), ids=lambda order: "-".join(order))
def test_codec_permutations_choose_the_same_best_available_common_mapping(role, order):
    assert AVAILABLE
    plan = negotiator.sip_offer_plan()
    indexed = {fmt.encoding: fmt for fmt in plan.formats}
    agreed = select(role, plan, description([indexed[codec] for codec in order]))
    assert isinstance(agreed, negotiator.LegContract)
    # If only G.711 is installed, both laws have equal quality and the
    # peer's first one wins. Wideband/fullband codecs still take precedence.
    expected = next(codec for codec in order if codec in {"PCMA", "PCMU"}) if AVAILABLE[0] in {
        "PCMA", "PCMU"} else AVAILABLE[0]
    assert agreed.send.encoding == agreed.receive.encoding == expected
    assert (agreed.send.sample_rate, agreed.send.channels) == (
        agreed.receive.sample_rate, agreed.receive.channels)
    assert agreed.send.frame_ms == 10
    assert agreed.receive.frame_ms == 20


@pytest.mark.parametrize("policy", [None, CodecPolicy()])
def test_unknown_outgoing_baseline_has_only_installed_compressed_codecs(policy):
    plan = negotiator.sip_offer_plan(codec_policy=policy)
    assert tuple(dict.fromkeys(fmt.encoding for fmt in plan.formats)) == AVAILABLE
    assert not {fmt.encoding for fmt in plan.formats}.intersection({"L16", "L24", "PCM"})


@pytest.mark.parametrize("role", ["uac", "uas"])
@pytest.mark.parametrize(("rate", "requested_ms"), [(32000, 24), (8000, 32)])
def test_linear_pcm_uses_the_peer_timing_within_the_sender_payload_budget(role, rate, requested_ms):
    policy = CodecPolicy(audio=("L16",))
    plan = negotiator.sip_offer_plan(codec_policy=policy)
    wire = next(fmt for fmt in plan.formats if fmt.sample_rate == rate and fmt.channels == 1)
    agreed = select(role, plan, description([wire], ptime=requested_ms), policy=policy)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.encoding == agreed.receive.encoding == "L16"
    assert agreed.send.sample_rate == agreed.receive.sample_rate == rate
    requested_bytes = rate * requested_ms * 2 // 1000
    if requested_bytes <= 1200:
        assert agreed.send.frame_ms == requested_ms
    else:
        assert 0 < agreed.send.frame_ms < requested_ms
        assert agreed.send.audio_format.nominal_frame_bytes <= 1200


@pytest.mark.parametrize("role", ["uac", "uas"])
def test_explicit_native_pcm_directions_precede_a_generic_compressed_alternative(role):
    plan = negotiator.sip_offer_plan(compatibility=NATIVE)
    wide = next(fmt for fmt in plan.formats if (fmt.encoding, fmt.sample_rate) == ("L16", 48000))
    narrow = next(fmt for fmt in plan.formats if (fmt.encoding, fmt.sample_rate) == ("L16", 16000))
    compressed = next(fmt for fmt in plan.formats if fmt.encoding == "G722")
    assert sdp.offered_pcm_formats(render(plan))[0].sample_rate == 16000
    assert sdp.parse_sdp(render(plan))["ptime"] == 20
    agreed = select(role, plan, description([compressed, wide, narrow], maximum=20))
    assert isinstance(agreed, negotiator.LegContract)
    assert (agreed.send.encoding, agreed.send.sample_rate, agreed.send.frame_ms) == ("L16", 48000, 10)
    assert (agreed.receive.encoding, agreed.receive.sample_rate, agreed.receive.frame_ms) == ("L16", 16000, 20)


@pytest.mark.parametrize("role", ["uac", "uas"])
@pytest.mark.parametrize("station", ["p4", "ws3"])
def test_actual_pcm_first_station_sdp_needs_no_invented_directional_profile(role, station):
    formats = [sdp.RtpPcmFormat(96, "L16", 48000, 1, 10),
               sdp.RtpPcmFormat(97, "L16", 16000, 1, 10)]
    if station == "ws3":
        formats.append(sdp.RtpPcmFormat(9, "G722", 8000, 1, 10))
    remote = description(formats, ptime=10, maximum=20)
    evidence = PeerEvidence.from_options(sdp.options_capabilities(remote))
    assert not evidence.complete and not any(item.times.fixed for item in evidence.sends)
    plan = negotiator.sip_offer_plan(evidence)
    assert plan.send_formats[0].encoding == "L16" and plan.send_formats[0].sample_rate == 48000
    assert plan.receive_formats[0].encoding == "L16" and plan.receive_formats[0].sample_rate == 16000
    # The local media input has its own payload map, receiver preference and
    # real capacity. Neither contains a claim that the peer microphone is16k-only.
    local = description(formats, ptime=20, maximum=128)
    if role == "uac":
        agreed = negotiator.apply_answer(local, remote, HA_SIP_PCM_TX_FORMATS,
            HA_SIP_PCM_RX_FORMATS, capabilities=HA_AUDIO_CAPABILITIES)
    else:
        agreed = negotiator.answer_offer(remote, HA_SIP_PCM_TX_FORMATS,
            HA_SIP_PCM_RX_FORMATS, capabilities=HA_AUDIO_CAPABILITIES)
    assert isinstance(agreed, negotiator.LegContract)
    assert (agreed.send.encoding, agreed.send.sample_rate, agreed.send.frame_ms) == ("L16", 48000, 10)
    assert (agreed.receive.encoding, agreed.receive.sample_rate, agreed.receive.frame_ms) == ("L16", 16000, 20)
    assert {fmt.sample_rate for fmt in agreed.receive_accept if fmt.encoding == "L16"} == {16000, 48000}
    assert HA_AUDIO_CAPABILITIES.supports_rtp(
        replace(agreed.receive, sample_rate=48000, frame_ms=20), receive=True)


@pytest.mark.parametrize("role", ["uac", "uas"])
def test_a_48k_only_peer_can_use_ten_ms_without_lowering_the_receiver_capacity(role):
    remote = description([sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)], maximum=20)
    evidence = PeerEvidence.from_options(sdp.options_capabilities(remote))
    # A qualified current Contact may constrain geometry, not invent TX quanta.
    evidence = replace(evidence, send_geometry_complete=True, receive_geometry_complete=True)
    plan = negotiator.sip_offer_plan(evidence)
    assert plan.packet_ms == 10
    agreed = select(role, plan, remote)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.frame_ms == agreed.receive.frame_ms == 10
    assert agreed.receive.max_frame_ms >= 20
    assert HA_AUDIO_CAPABILITIES.supports_rtp(replace(agreed.receive, frame_ms=20), receive=True)


@pytest.mark.parametrize("role", ["uac", "uas"])
def test_complete_disjoint_peer_directions_are_not_forced_into_a_common_mapping(role):
    evidence = PeerEvidence.from_tokens(["L16/16000/1/20"], ["L16/48000/1/10"], complete=True)
    plan = negotiator.sip_offer_plan(evidence)
    agreed = select(role, plan, description(list(plan.formats), maximum=20))
    assert isinstance(agreed, negotiator.LegContract)
    assert (agreed.send.encoding, agreed.send.sample_rate, agreed.send.frame_ms) == ("L16", 48000, 10)
    assert (agreed.receive.encoding, agreed.receive.sample_rate, agreed.receive.frame_ms) == ("L16", 16000, 20)


@pytest.mark.parametrize("role", ["uac", "uas"])
@pytest.mark.parametrize("allowed", [("PCMU", "G722"), ("G722", "PCMU")])
def test_codec_filter_restricts_native_formats_without_ranking_enabled_choices(role, allowed):
    policy = CodecPolicy(audio=allowed)
    plan = negotiator.sip_offer_plan(codec_policy=policy, compatibility=NATIVE)
    indexed = {fmt.encoding: fmt for fmt in plan.formats}
    agreed = select(role, plan, description([indexed["G722"], indexed["PCMU"]]), policy=policy)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.encoding == agreed.receive.encoding == "G722"
    assert {fmt.encoding for fmt in agreed.receive_accept} <= {"PCMU", "G722"}


def test_an_unordered_codec_filter_does_not_invent_a_manual_priority():
    policy = CodecPolicy(audio=("G722", "L16"))
    plan = negotiator.sip_offer_plan(codec_policy=policy, compatibility=NATIVE)
    wide = next(fmt for fmt in plan.formats if (fmt.encoding, fmt.sample_rate) == ("L16", 48000))
    narrow = next(fmt for fmt in plan.formats if (fmt.encoding, fmt.sample_rate) == ("L16", 16000))
    compressed = next(fmt for fmt in plan.formats if fmt.encoding == "G722")
    agreed = select("uas", plan, description([compressed, wide, narrow]), policy=policy)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.encoding == agreed.receive.encoding == "L16"


def test_native_24bit_profile_can_fall_back_to_an_allowed_16bit_mapping():
    preference = MediaCompatibility(audio_preference=DirectionalAudioPreference(
        send_formats=(AudioFormat(32000, "s24le", 1, 20), AudioFormat(16000, "s16le", 1, 20)),
        receive_formats=(AudioFormat(32000, "s24le", 1, 20), AudioFormat(16000, "s16le", 1, 20))))
    policy = CodecPolicy(audio=("L16",))
    plan = negotiator.sip_offer_plan(codec_policy=policy, compatibility=preference)
    wire = next(fmt for fmt in plan.formats if (fmt.encoding, fmt.sample_rate) == ("L16", 16000))
    agreed = select("uas", plan, description([wire], ptime=20), policy=policy)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.encoding == agreed.receive.encoding == "L16"
    assert agreed.send.sample_rate == agreed.receive.sample_rate == 16000


@pytest.mark.parametrize("codec,payload", [("PCMA", 8), ("PCMU", 0)])
def test_g711_32ms_receiver_preference_does_not_change_our_20ms_receiver(codec, payload):
    wire = sdp.RtpPcmFormat(payload, codec, 8000, 1, 32)
    agreed = negotiator.answer_offer(description([wire], ptime=32),
        HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS, capabilities=HA_AUDIO_CAPABILITIES)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.frame_ms == 32 and agreed.receive.frame_ms == 20
    assert agreed.send.encoding == agreed.receive.encoding == codec


@pytest.mark.parametrize("mode,expected", [(AnswerOrder.COMMON, "G722"),
    (AnswerOrder.LOCAL, "G722"), (AnswerOrder.PEER, "PCMU")])
def test_explicit_peer_and_local_modes_remain_distinct_from_the_common_default(mode, expected):
    plan = negotiator.sip_offer_plan()
    indexed = {fmt.encoding: fmt for fmt in plan.formats}
    compatibility = MediaCompatibility(answer_order=mode)
    agreed = select("uas", plan, description([indexed["PCMU"], indexed["G722"]]),
        compatibility=compatibility)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.encoding == expected


def test_only_the_defensive_thousand_ms_ceiling_is_omitted_from_the_wire():
    wire = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    assert HA_AUDIO_CAPABILITIES.max_receive_packet_ms(wire) == 1000
    assert HA_AUDIO_CAPABILITIES.advertised_receive_packet_ms(wire) == 0
    plan = negotiator.sip_offer_plan(codec_policy=CodecPolicy(audio=("PCMA",)))
    assert plan.maximum_ms == 0 and "a=maxptime:" not in render(plan)
    operational = AudioCapabilities(receive_payload_bytes=8000)
    assert operational.max_receive_packet_ms(wire) == 1000
    assert operational.advertised_receive_packet_ms(wire) == 1000
    pcm = AudioFormat(8000, frame_ms=20)
    limited = negotiator.create_offer([pcm], [pcm], common=True,
        codec_policy=CodecPolicy(audio=("PCMA",)), capabilities=operational)
    assert limited.maximum_ms == 1000
    assert "a=maxptime:1000\r\n" in render(limited)


def test_an_operational_receiver_limit_remains_in_the_plan_and_sdp():
    pcm = AudioFormat(8000, "s16le", 1, 20)
    plan = negotiator.create_offer([pcm], [pcm], common=True,
        codec_policy=CodecPolicy(audio=("PCMA",)),
        capabilities=AudioCapabilities(receive_payload_bytes=256))
    assert plan.maximum_ms == 32
    assert "a=maxptime:32\r\n" in render(plan)


@pytest.mark.parametrize("receive_ms", [2.5, 30, 120])
@pytest.mark.parametrize("stereo", [0, 1])
def test_opus_receiver_aggregation_does_not_restrict_the_transmitter_clock(receive_ms, stereo):
    wire = sdp.RtpPcmFormat(111, "OPUS", 48000, 2, 5,
        fmtp=f"stereo={stereo};sprop-stereo={stereo};maxaveragebitrate=28000")
    agreed = negotiator.answer_offer(description([wire], ptime=5),
        [AudioFormat(48000, "s16le", 1, 20)],
        [AudioFormat(48000, "s16le", 1, receive_ms)], capabilities=HA_AUDIO_CAPABILITIES)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.sample_rate == agreed.receive.sample_rate == 48000
    assert agreed.send.frame_ms == 5
    assert agreed.receive.frame_ms == receive_ms and agreed.receive.max_frame_ms == 120


def test_established_mapping_and_payload_history_survive_a_better_new_codec():
    plan = negotiator.sip_offer_plan()
    # Each receiver has its own payload numbers. The SIP dialog supplies its
    # initial empty history and passes the accepted map to the next offer.
    first_formats = [replace(fmt, payload_type=110) if fmt.encoding == "G722" else fmt
                     for fmt in plan.formats if fmt.encoding != "OPUS"]
    def apply(formats, history, established=None):
        return negotiator.apply_answer(render(plan), description(formats),
            HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS, capabilities=HA_AUDIO_CAPABILITIES,
            established=established, previous_payloads=history)

    first = apply(first_formats, PayloadMap())
    assert isinstance(first, negotiator.LegContract)
    assert first.payloads.send_history[110] == first.payloads.receive_history[9] == ("G722", 8000, 1)
    opus = next(fmt for fmt in plan.formats if fmt.encoding == "OPUS")
    refreshed = apply([opus, *first_formats], first.payloads, first)
    assert isinstance(refreshed, negotiator.LegContract)
    assert refreshed.send == first.send and refreshed.receive == first.receive
    assert refreshed.payloads.receive_history.items() >= first.payloads.receive_history.items()
    assert refreshed.payloads.send_history.items() >= first.payloads.send_history.items()
    conflicting = [replace(fmt, payload_type=110) if fmt.encoding == "OPUS" else fmt for fmt in plan.formats]
    rejected = apply(conflicting, refreshed.payloads, refreshed)
    assert isinstance(rejected, negotiator.Refusal) and "payload 110" in rejected.reason


def test_fallback_baseline_honors_allowed_and_authorized_optional_codecs():
    evidence = PeerEvidence.from_tokens(["L16/16000/1/20"], ["L16/48000/1/10"], complete=True)
    fallback = negotiator.sip_offer_plan(evidence, compatibility=NATIVE, baseline=True)
    assert tuple(dict.fromkeys(fmt.encoding for fmt in fallback.formats)) == AVAILABLE
    assert fallback.evidence is None
    known = MediaCompatibility(optional_mappings=(("PCM", 16000, 1),))
    permitted = negotiator.sip_offer_plan(compatibility=known, baseline=True)
    assert "PCM" in {fmt.encoding for fmt in permitted.formats}
    filtered = negotiator.sip_offer_plan(codec_policy=CodecPolicy(audio=("PCMU",)),
        compatibility=known, baseline=True)
    assert {fmt.encoding for fmt in filtered.formats} == {"PCMU"}


@pytest.mark.parametrize("role", ["uac", "uas"])
def test_authorized_pcm_first_door_profile_keeps_pcm_common_without_options(role):
    compatibility = MediaCompatibility(optional_mappings=(("PCM", 16000, 1),),
        payload_preferences=((("PCM", 16000, 1), 97),), answer_order=AnswerOrder.PEER)
    plan = negotiator.sip_offer_plan(compatibility=compatibility)
    indexed = {fmt.encoding: fmt for fmt in plan.formats}
    remote = description([indexed["PCM"], indexed["PCMU"]], ptime=20, maximum=20)
    agreed = select(role, plan, remote)
    assert isinstance(agreed, negotiator.LegContract)
    assert agreed.send.encoding == agreed.receive.encoding == "PCM"
    assert agreed.send.sample_rate == agreed.receive.sample_rate == 16000
    assert "PCM" not in {fmt.encoding for fmt in negotiator.sip_offer_plan().formats}


@pytest.mark.parametrize("direction", ["sendonly", "recvonly", "inactive"])
def test_one_way_projection_retains_only_its_admitted_direction_and_payload_numbers(direction):
    evidence = PeerEvidence.from_tokens(["L16/16000/1/20"], ["L16/48000/1/10"], complete=True)
    plan = negotiator.sip_offer_plan(evidence)
    projected = negotiator.offer_for_direction(plan, direction)
    if direction == "inactive":
        assert projected == plan
    else:
        expected = plan.send_formats if direction == "sendonly" else plan.receive_formats
        assert {(fmt.encoding, fmt.sample_rate) for fmt in projected.formats} == {
            (fmt.encoding, fmt.sample_rate) for fmt in expected}
        assert set(projected.payloads) <= set(plan.payloads)
        assert (projected.packet_ms, projected.maximum_ms) == (
            (10, 0) if direction == "sendonly" else (20, plan.maximum_ms))
    assert projected.compatibility == plan.compatibility and projected.evidence == plan.evidence


def test_retained_bridge_plan_never_rebuilds_an_offer_or_loses_its_envelope(monkeypatch):
    plan = negotiator.sip_offer_plan(compatibility=NATIVE)

    def unexpected_offer(*_args, **_kwargs):
        pytest.fail("The bridge must reuse the admitted offer plan")

    monkeypatch.setattr(negotiator, "create_offer", unexpected_offer)
    result = plan_bridge_offer((), (), plan.send_formats[0], plan=plan)
    assert result == plan
