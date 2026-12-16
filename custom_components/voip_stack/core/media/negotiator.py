# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Public media negotiation API, independent of calls, sockets and Home Assistant.

The SIP adapters supply local capabilities and the exact descriptions exchanged.
This module owns no registrations, tasks or media resources.
"""

from __future__ import annotations

from dataclasses import replace
from collections.abc import Sequence

from ..sdp_parser import (
    local_direction_for_offer,
    parse_sdp,
    fmtp_parameters,
    format_direction_for_remote,
    normalize_direction,
)
from ..sdp_types import RtpPcmDirection
from ..sdp_types import SdpError
from ..sdp_audio_facts import (
    offered_pcm_formats,
    offered_dtmf_formats,
    answer_audio_projection,
)
from ..codec_policy import AUDIO_CODECS, CodecPolicy, DEFAULT_AUDIO_CODECS, BASELINE_AUDIO_CODECS
from ..audio_capabilities import AudioCapabilities
from ..audio_format import AudioFormat
from ..sdp_composer import SdpOfferDescription, serialize_offer
from ..sdp_types import RtpH264Format, RtpPcmFormat, RtpVideoFormat
from ..sdp_document import SdpDocument
from ..sdp_video import _unique_video_payloads
from ..audio_format import PcmFormat
from . import leg
from ..rtp_capabilities import PeerEvidence
from .capability import MediaCompatibility
from ..rtp_payload_map import PayloadMap, PayloadConflict, TELEPHONE_EVENT
from ..rtp_codecs import CODECS, DEFAULT_OPUS_RECEIVE_FMTP

LegContract = leg.LegContract
Refusal = leg.Refusal
OfferPlan = leg.OfferPlan
negotiate_dtmf = leg.negotiate_dtmf


def validate_answer_contract(
    audio,
    answer_sdp,
    *,
    events=None,
    compatibility=MediaCompatibility(),
    remote_sdp=None,
):
    """Validate serialization of an already chosen answer without selecting again."""
    section = parse_sdp(answer_sdp)
    remote_direction = parse_sdp(remote_sdp)["direction"] if remote_sdp else "sendrecv"
    format_direction = format_direction_for_remote(
        remote_direction, section["direction"]
    )
    expected = (
        (audio.send_formats or (audio.send,))
        if format_direction == "sendonly"
        else (audio.recv_formats or (audio.recv,))
    )
    if section["direction"] == "inactive" and format_direction == "sendrecv":
        expected = tuple(
            dict.fromkeys((*expected, *(audio.send_formats or (audio.send,))))
        )

    def key(fmt):
        return fmt.payload_type, fmt.encoding, fmt.sample_rate, fmt.channels

    actual = offered_pcm_formats(
        answer_sdp,
        optional_mappings=compatibility.optional_mappings,
        include_auxiliary=True,
    )
    projected, packet_ms, maximum = answer_audio_projection(
        audio, direction=section["direction"], remote_sdp=remote_sdp
    )
    if {key(fmt) for fmt in projected} != {key(fmt) for fmt in expected}:
        raise SdpError(
            "answer projection differs from the chosen directional media contract"
        )
    advertised_events = offered_dtmf_formats(answer_sdp)
    if set(section["payload_order"]) != {
        fmt.payload_type for fmt in (*actual, *advertised_events)
    }:
        raise SdpError("answer advertised a mapping absent from the media backend")
    if {key(fmt) for fmt in actual} != {key(fmt) for fmt in expected}:
        raise SdpError(
            "answer changed accepted mappings without the matching media contract"
        )
    receivers = {key(fmt): fmt for fmt in projected}
    for fmt in actual:
        if fmt.encoding == "OPUS" and fmtp_parameters(fmt.fmtp) != fmtp_parameters(
            receivers[key(fmt)].fmtp or DEFAULT_OPUS_RECEIVE_FMTP
        ):
            raise SdpError("answer changed the chosen Opus receiver parameters")
    if (
        format_direction != "sendonly"
        and section["ptime"]
        and section["ptime"] != packet_ms
    ):
        raise SdpError(
            "answer changed receive packet time without the matching media contract"
        )
    expected_events = (
        (events.recv_formats or ((events.recv,) if events.recv is not None else ()))
        if events is not None
        else ()
    )
    if set(advertised_events) != set(expected_events):
        raise SdpError(
            "answer changed telephone-event mappings without the matching media contract"
        )
    if format_direction != "sendonly" and section["maxptime"] != maximum:
        raise SdpError("answer changed the chosen receiver envelope")


def policy_for_leg(
    send_formats: Sequence[AudioFormat],
    receive_formats: Sequence[AudioFormat],
    *,
    codec_policy: CodecPolicy | None = None,
    capabilities: AudioCapabilities | None = None,
    compatibility: MediaCompatibility = MediaCompatibility(),
    evidence: PeerEvidence | None = None,
) -> leg.LegPolicy:
    """Convert explicit preferences and capabilities into the leg engine's input."""
    send = tuple(send_formats)
    receive = tuple(receive_formats)
    enabled = codec_policy.audio if codec_policy is not None else None
    allowed = AUDIO_CODECS if enabled is None else enabled
    widths = {
        PcmFormat.S16LE: 16,
        PcmFormat.S24LE: 24,
        PcmFormat.S24LE_IN_S32: 24,
        PcmFormat.S32LE: 32,
    }
    return leg.LegPolicy(
        send_rank=tuple(
            dict.fromkeys(
                (item.sample_rate, item.channels, widths[item.pcm_format])
                for item in send
            )
        ),
        receive_rank=tuple(
            dict.fromkeys(
                (item.sample_rate, item.channels, widths[item.pcm_format])
                for item in receive
            )
        ),
        budget=capabilities.transmit_payload_bytes
        if capabilities is not None
        else 1200,
        encodings=frozenset(allowed),
        send_capabilities=send if capabilities is None else None,
        receive_capabilities=receive if capabilities is None else None,
        capabilities=capabilities,
        compatibility=compatibility,
        evidence=evidence,
        send_preferred=send,
        receive_preferred=receive,
    )


def answer_offer(
    remote_sdp: str | bytes | SdpDocument,
    send_formats: Sequence[AudioFormat],
    receive_formats: Sequence[AudioFormat],
    *,
    codec_policy: CodecPolicy | None = None,
    capabilities: AudioCapabilities | None = None,
    compatibility: MediaCompatibility = MediaCompatibility(),
    established: LegContract | None = None,
    receive_capabilities: Sequence[AudioFormat] | None = None,
    previous_payloads: PayloadMap | None = None,
    evidence: PeerEvidence | None = None,
) -> LegContract | Refusal:
    """Choose one local answer from actual local capabilities and a remote offer."""
    remote_sdp = SdpDocument.parse(remote_sdp)
    policy = policy_for_leg(
        send_formats,
        receive_formats,
        codec_policy=codec_policy,
        capabilities=capabilities,
        compatibility=compatibility,
        evidence=evidence,
    )
    if receive_capabilities is not None:
        policy = replace(policy, receive_capabilities=tuple(receive_capabilities))
    result = leg.answer_offer(remote_sdp, policy, established=established)
    if previous_payloads is not None and isinstance(result, LegContract) and result.dtmf_direction:
        result = _retain_event_numbers(result, previous_payloads)
    return _remember_payloads(result, previous_payloads)


def _retain_event_numbers(result: LegContract, previous: PayloadMap) -> LegContract:
    """A peer becoming the offerer still advertises its own receive numbers.

    Preserve the local numbers for previously negotiated telephone events.
    Keep the new event intersections and clock preference. Payload history
    still rejects a peer changing the meaning of its own number.
    """
    events = result.dtmf_direction
    if not events or not previous.receive_history:
        return result

    def local(event):
        if event is None:
            return None
        identity = (TELEPHONE_EVENT, event.sample_rate, 1)
        if previous.send_history.get(event.payload_type) != identity:
            return event
        for mappings in (previous.receive, previous.receive_history):
            for number, mapping in mappings.items():
                if mapping == identity:
                    return replace(event, payload_type=number)
        return event

    receive = local(events.recv)
    updated = replace(events, recv=receive,
                      recv_formats=tuple(dict.fromkeys(local(fmt) for fmt in events.recv_formats)))
    return replace(result, dtmf=receive, dtmf_direction=updated)


def apply_answer(
    local_offer_sdp: str | bytes | SdpDocument | None,
    remote_sdp: str | bytes | SdpDocument,
    send_formats: Sequence[AudioFormat],
    receive_formats: Sequence[AudioFormat],
    *,
    codec_policy: CodecPolicy | None = None,
    capabilities: AudioCapabilities | None = None,
    compatibility: MediaCompatibility = MediaCompatibility(),
    format_direction: str | None = None,
    local_offer_direction: str | None = None,
    established: LegContract | None = None,
    previous_payloads: PayloadMap | None = None,
    evidence: PeerEvidence | None = None,
) -> LegContract | Refusal:
    """Apply an answer to its exact offer, or to supplied capabilities for compatibility."""
    remote_sdp = SdpDocument.parse(remote_sdp)
    if local_offer_sdp is not None:
        local_offer_sdp = SdpDocument.parse(local_offer_sdp)
    elif format_direction is None and local_offer_direction is not None:
        parsed = parse_sdp(remote_sdp)
        local_direction = local_direction_for_offer(
            parsed["direction"], remote_connection_held=bool(parsed["connection_held"])
        )
        format_direction = format_direction_for_remote(
            parsed["direction"], local_direction, inactive_default=local_offer_direction
        )
    send_formats, receive_formats = tuple(send_formats), tuple(receive_formats)
    return _remember_payloads(
        leg.apply_answer(
            local_offer_sdp,
            remote_sdp,
            policy_for_leg(
                send_formats,
                receive_formats,
                codec_policy=codec_policy,
                capabilities=capabilities,
                compatibility=compatibility,
                evidence=evidence,
            ),
            format_direction=format_direction,
            send_preferred=send_formats,
            receive_preferred=receive_formats,
            established=established,
        ),
        previous_payloads,
    )


def payload_history(previous, audio, events=None):
    """Retain every negotiated audio/event mapping across dialog generations."""

    def numbers(formats):
        mappings = {}
        for fmt in formats:
            identity = (
                getattr(fmt, "encoding", TELEPHONE_EVENT).upper(),
                fmt.sample_rate,
                getattr(fmt, "channels", 1),
            )
            if mappings.get(fmt.payload_type, identity) != identity:
                raise PayloadConflict(
                    "SDP assigned one payload to different negotiated codecs"
                )
            mappings[fmt.payload_type] = identity
        return mappings

    send, receive = (
        audio.send_formats or (audio.send,),
        audio.recv_formats or (audio.recv,),
    )
    return previous.with_mappings(
        send=numbers((*send, *(events.send_formats if events is not None else ()))),
        receive=numbers(
            (*receive, *(events.recv_formats if events is not None else ()))
        ),
    )


def _remember_payloads(result, previous):
    if previous is None or isinstance(result, Refusal):
        return result
    try:
        audio = RtpPcmDirection(
            result.send, result.receive, result.receive_accept, result.send_accept
        )
        return replace(
            result, payloads=payload_history(previous, audio, result.dtmf_direction)
        )
    except PayloadConflict as error:
        return Refusal(str(error), result.trace)


def renegotiate(
    remote_sdp, previous: LegContract, send_formats, receive_formats, **options
):
    """Prepare a new immutable contract; a refusal leaves the previous contract intact."""
    return answer_offer(
        remote_sdp, send_formats, receive_formats, established=previous, **options
    )


def create_offer(
    send_formats,
    receive_formats,
    evidence: PeerEvidence | None = None,
    *,
    codec_policy=None,
    capabilities=None,
    previous: PayloadMap | None = None,
    compatibility=MediaCompatibility(),
    **options,
) -> OfferPlan:
    """Plan a complete offer, or reduce it from complete binding evidence."""
    policy = policy_for_leg(
        send_formats,
        receive_formats,
        codec_policy=codec_policy,
        capabilities=capabilities,
        compatibility=compatibility,
        evidence=evidence,
    )
    if evidence is not None and evidence.receives:
        peer_receivers = [RtpPcmFormat(96, *item.mapping,
            item.times.explicit[0] if item.times.explicit else policy.default_packet_ms)
            for item in evidence.receives]
        policy = leg.receiver_preference_policy(policy, peer_receivers)
    from .offers import create_complete_offer

    return create_complete_offer(
        policy,
        send_formats,
        receive_formats,
        capabilities=capabilities,
        previous=previous,
        codec_policy=codec_policy,
        evidence=evidence,
        **options,
    )


def sip_offer_plan(
    evidence=None,
    *,
    codec_policy=None,
    compatibility=MediaCompatibility(),
    symmetric_preferences=False,
    match_received_codec=False,
    baseline: bool = False,
):
    """Plan a SIP offer from peer evidence and unordered allowed-codec filters."""
    from ..audio_capabilities import HA_AUDIO_CAPABILITIES
    from ..audio_format import (
        HA_SIP_PCM_TX_FORMATS,
        HA_SIP_PCM_RX_FORMATS,
        HA_TRUNK_AUDIO_FORMATS,
    )

    unknown_peer = evidence is None or not (
        evidence.sends or evidence.receives or evidence.complete
        or evidence.send_geometry_complete or evidence.receive_geometry_complete)
    restricted = (codec_policy is not None and codec_policy.audio is not None
                  and frozenset(codec_policy.audio) != frozenset(DEFAULT_AUDIO_CODECS))
    profile_codecs = tuple(dict.fromkeys(mapping[0] for mapping in compatibility.optional_mappings))
    if unknown_peer and not restricted and (codec_policy is None or codec_policy.audio is None):
        codec_policy = replace(codec_policy or CodecPolicy(), audio=DEFAULT_AUDIO_CODECS)
    if profile_codecs and not restricted and codec_policy is not None and codec_policy.audio is not None:
        codec_policy = replace(codec_policy,
            audio=tuple(dict.fromkeys((*codec_policy.audio, *profile_codecs))))
    if not restricted and (baseline or unknown_peer and compatibility.audio_preference is None):
        allowed = (codec_policy.audio if codec_policy is not None and codec_policy.audio is not None
                   else DEFAULT_AUDIO_CODECS)
        # An authorized little-endian PCM mapping also keeps its standard L16
        # alternative; it does not authorize another sample width or codec.
        initial_codecs = dict.fromkeys((*BASELINE_AUDIO_CODECS, *profile_codecs,
                                       *(("L16",) if "PCM" in profile_codecs else ())))
        codec_policy = replace(codec_policy or CodecPolicy(),
            audio=tuple(codec for codec in initial_codecs if codec in allowed))
        if baseline:
            evidence = None
    send = HA_TRUNK_AUDIO_FORMATS if symmetric_preferences else HA_SIP_PCM_TX_FORMATS
    receive = HA_TRUNK_AUDIO_FORMATS if symmetric_preferences else HA_SIP_PCM_RX_FORMATS
    plan = create_offer(
        send,
        receive,
        evidence,
        codec_policy=codec_policy,
        capabilities=HA_AUDIO_CAPABILITIES,
        common=True,
        compatibility=compatibility,
    )
    return replace(plan, match_received_codec=match_received_codec)


def as_direction(
    result: LegContract | Refusal,
    remote_sdp: str | bytes | SdpDocument,
) -> RtpPcmDirection | None:
    """Project the contract into the existing media consumer's directional value."""
    if isinstance(result, Refusal):
        return None
    parsed = parse_sdp(remote_sdp)
    direction = local_direction_for_offer(
        parsed["direction"], remote_connection_held=bool(parsed["connection_held"])
    )
    receives = result.receive_accept or (result.receive,)
    return RtpPcmDirection(
        result.send,
        result.receive,
        recv_formats=receives if direction in {"recvonly", "sendrecv"} else (),
        send_formats=(result.send_accept or (result.send,))
        if direction in {"sendonly", "sendrecv"}
        else (),
        payloads=result.payloads,
        dtmf_direction=result.dtmf_direction,
    )


def build_offer_directional(
    origin_ip: str,
    media_ip: str,
    media_port: int,
    send_formats: list[AudioFormat],
    recv_formats: list[AudioFormat],
    *,
    include_common_codecs: bool = False,
    audio_rtcp: bool = False,
    compatibility: MediaCompatibility = MediaCompatibility(),
    video_port: int = 0,
    video_format: RtpH264Format | None = None,
    video_formats: tuple[RtpVideoFormat, ...] | list[RtpVideoFormat] | None = None,
    audio_direction: str = "sendrecv",
    video_direction: str = "sendrecv",
    audio_rtp_formats: tuple[RtpPcmFormat, ...] | None = None,
    send_rtp_formats: tuple[RtpPcmFormat, ...] | None = None,
    recv_rtp_formats: tuple[RtpPcmFormat, ...] | None = None,
    codec_policy: CodecPolicy | None = None,
    local_capabilities: AudioCapabilities | None = None,
    previous_payloads: PayloadMap | None = None,
) -> str:
    """Select one complete media offer, then serialize its explicit wire facts."""
    audio_direction = normalize_direction(audio_direction)
    video_direction = normalize_direction(video_direction)
    try:
        plan = create_offer(
            send_formats,
            recv_formats,
            codec_policy=codec_policy,
            capabilities=local_capabilities,
            audio_rtp_formats=audio_rtp_formats,
            send_rtp_formats=send_rtp_formats,
            recv_rtp_formats=recv_rtp_formats,
            common=include_common_codecs,
            compatibility=compatibility,
            direction=audio_direction,
            previous=previous_payloads,
        )
    except ValueError as error:
        raise SdpError(str(error)) from error
    return render_offer(
        plan,
        origin_ip,
        media_ip,
        media_port,
        audio_direction=audio_direction,
        audio_rtcp=audio_rtcp,
        video_port=video_port,
        video_formats=video_formats
        or (() if video_format is None else (video_format,)),
        video_direction=video_direction,
        codec_policy=codec_policy,
    )


def offer_for_direction(plan: OfferPlan, direction: str) -> OfferPlan:
    """Project an admitted plan without rebuilding codecs or payload numbers."""
    if direction in {"sendrecv", "inactive"}:
        return plan
    if direction not in {"sendonly", "recvonly"}:
        raise ValueError("Invalid offered audio direction")
    formats = plan.send_formats if direction == "sendonly" else plan.receive_formats
    if not formats:
        raise ValueError("The admitted offer has no formats for the requested direction")
    clocks = {8000, *(fmt.sample_rate for fmt in formats)}
    primary: dict[tuple[str, int, int], RtpPcmFormat] = {}
    for fmt in formats:
        primary.setdefault((fmt.encoding, fmt.sample_rate, fmt.channels), fmt)
    auxiliary = tuple(fmt for fmt in plan.formats if fmt.sample_rate in clocks
                      and (spec := CODECS.get(fmt.encoding)) is not None and spec.auxiliary)
    formats = (*primary.values(), *auxiliary)
    mappings = {(fmt.encoding, fmt.sample_rate, fmt.channels) for fmt in formats}
    events = tuple(event for event in plan.events if event.sample_rate in clocks)
    mappings.update((TELEPHONE_EVENT, event.sample_rate, 1) for event in events)
    return replace(plan,
        payloads=tuple((number, mapping) for number, mapping in plan.payloads if mapping in mappings),
        formats=formats, events=events,
        send_formats=plan.send_formats if direction == "sendonly" else (),
        receive_formats=plan.receive_formats if direction == "recvonly" else (),
        packet_ms=formats[0].frame_ms if direction == "sendonly" else plan.packet_ms,
        maximum_ms=0 if direction == "sendonly" else plan.maximum_ms)


def render_offer(
    plan: OfferPlan,
    origin_ip: str,
    media_ip: str,
    media_port: int,
    *,
    audio_direction: str,
    audio_rtcp: bool,
    video_port: int,
    video_formats: tuple[RtpVideoFormat, ...] | list[RtpVideoFormat],
    video_direction: str,
    codec_policy: CodecPolicy | None,
) -> str:
    """Apply the remaining video policy and render one selected offer plan."""
    plan = offer_for_direction(plan, audio_direction)
    video = _unique_video_payloads(video_formats)
    if codec_policy is not None:
        video = codec_policy.video_formats(video)
    description = SdpOfferDescription(
        audio_payloads=tuple(number for number, _mapping in plan.payloads),
        audio_formats=plan.formats,
        dtmf_formats=plan.events,
        packet_ms=plan.packet_ms,
        maximum_ms=plan.maximum_ms,
        audio_direction=audio_direction,
        audio_rtcp=audio_rtcp,
        video_formats=tuple(video),
        video_direction=video_direction,
    )
    return serialize_offer(
        description, origin_ip, media_ip, media_port, video_port=video_port
    )
