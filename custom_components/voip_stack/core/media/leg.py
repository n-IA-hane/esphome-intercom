"""Leg negotiation: the single owner of the media contract of one SIP leg.

Owns directional selection and negotiated receiver contracts on top
of the packet time and payload primitives. Pure functions over a parsed description: no sockets,
no ports, no dialog state. The result uses the wire value types the rest of the integration
already consumes, so switching an entry point to this engine changes nothing downstream.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from ..audio_capabilities import AudioCapabilities, HA_AUDIO_CAPABILITIES
from ..audio_format import AudioFormat, MAX_SAMPLE_RATE, PcmFormat, UDP_SAFE_PAYLOAD_BYTES
from ..codec_capabilities import codec_available
from ..codec_policy import DEFAULT_AUDIO_CODECS
from ..sdp_audio_facts import is_rtp_pcm_mappable, offered_dtmf_formats, offered_pcm_formats
from ..sdp_parser import parse_sdp
from ..sdp_types import RtpDtmfDirection, RtpDtmfFormat, RtpPcmFormat
from ..rtp_codecs import DEFAULT_OPUS_RECEIVE_FMTP
from ..rtp_codecs import CODECS
from .capability import AnswerOrder, DirectionalAudioPreference, MediaCompatibility
from ..packet_time import PacketTimes, ReceiverBounds, choose_transmit_packet_ms
from ..rtp_payload_map import TELEPHONE_EVENT, RtpMapping, PayloadMap
from ..rtp_capabilities import PeerEvidence

# Decoded PCM preferences may include the valid sample width.
Geometry = tuple[int, int] | tuple[int, int, int]

OPUS_FRAMES = PacketTimes(explicit=(2.5, 5, 10, 20, 40, 60))
OPUS_RECEIVE_FRAMES = PacketTimes(explicit=tuple(2.5 * count for count in range(1, 49)))
ANY_DURATION = PacketTimes()


@dataclass(frozen=True, slots=True)
class LegPolicy:
    """What is preferred toward one peer. Geometries are ranked best first; a geometry that is
    not listed ranks after every listed one. Equal rank is decided by the order of the offer."""

    send_rank: tuple[Geometry, ...]
    # Preferred incoming geometry, independent of the outgoing selection.
    receive_rank: tuple[Geometry, ...]
    default_packet_ms: int = 20
    budget: int = 1200
    encodings: frozenset[str] | None = None
    codec_order: tuple[str, ...] = ()
    # None is a dynamic backend; a tuple is an explicit fixed local capability.
    send_capabilities: tuple[AudioFormat, ...] | None = None
    receive_capabilities: tuple[AudioFormat, ...] | None = None
    capabilities: AudioCapabilities | None = HA_AUDIO_CAPABILITIES
    codec_policy_explicit: bool = False
    compatibility: MediaCompatibility = MediaCompatibility()
    evidence: PeerEvidence | None = None
    send_preferred: tuple[AudioFormat, ...] = ()
    receive_preferred: tuple[AudioFormat, ...] = ()
    receive_preference_bytes: int = UDP_SAFE_PAYLOAD_BYTES
    codec_order_explicit: bool = False


PHONE_POLICY = LegPolicy(
    send_rank=((48000, 1), (48000, 2), (32000, 1), (16000, 1), (8000, 1)),
    receive_rank=((16000, 1), (48000, 1), (48000, 2), (32000, 1), (8000, 1)),
)
TRUNK_POLICY = LegPolicy(
    send_rank=((48000, 2), (48000, 1), (16000, 1), (8000, 1)),
    receive_rank=((48000, 2), (48000, 1), (16000, 1), (8000, 1)),
)


@dataclass(frozen=True, slots=True)
class LegContract:
    send: RtpPcmFormat
    receive: RtpPcmFormat
    dtmf: RtpDtmfFormat | None
    trace: tuple[str, ...] = field(default=())
    # Accepted receive mappings use the payload numbers declared locally.
    receive_accept: tuple[RtpPcmFormat, ...] = field(default=())
    # Feasible transmit mappings use the payload numbers declared by the peer.
    send_accept: tuple[RtpPcmFormat, ...] = field(default=())
    dtmf_direction: RtpDtmfDirection | None = None
    payloads: PayloadMap | None = None


@dataclass(frozen=True, slots=True)
class Refusal:
    reason: str
    trace: tuple[str, ...] = field(default=())


def _geometry(fmt: RtpPcmFormat) -> Geometry:
    spec = CODECS[fmt.encoding]
    return (spec.decoded_rate or fmt.sample_rate, spec.decoded_channels or fmt.channels)


def _usable(fmt: RtpPcmFormat, policy: LegPolicy, *, send=True, receive=True) -> bool:
    """Require enabled policy, a working adapter and a supported wire mapping."""
    name = fmt.encoding
    if name not in CODECS or (policy.encodings is not None and name not in policy.encodings):
        return False
    if CODECS[name].auxiliary:
        return False
    if not 1 <= fmt.sample_rate <= MAX_SAMPLE_RATE or fmt.channels not in (1, 2):
        return False
    if not send and not receive:
        return False
    if (send and not codec_available(name)) or (receive and not codec_available(name, receive=True)):
        return False
    if send and name == "G723":
        from ..g723_codec import g723_encoder_supports_fmtp
        if not g723_encoder_supports_fmtp(fmt.fmtp):
            return False
    if name == "OPUS":
        return (fmt.sample_rate, fmt.channels) == (48000, 2)
    if name == "G722":
        return (fmt.sample_rate, fmt.channels) == (8000, 1)
    if name in {"PCMA", "PCMU"}:
        return fmt.sample_rate == 8000
    spec = CODECS[name]
    if spec.requires_opt_in and (name, fmt.sample_rate, fmt.channels) not in policy.compatibility.optional_mappings:
        return False
    if spec.wire_geometries:
        return (fmt.sample_rate, fmt.channels) in spec.wire_geometries
    if CODECS[name].pyav_decoder:
        spec = CODECS[name]
        return (fmt.sample_rate, fmt.channels) == (
            spec.conventional_clock_rate or spec.static_clock_rate or spec.decoded_rate,
            spec.conventional_channels if spec.conventional_clock_rate else 1)
    return fmt.channels in (1, 2)


def _rank(order: tuple[Geometry, ...], fmt: RtpPcmFormat) -> int:
    geometry = _geometry(fmt)
    valid_bits = 24 if CODECS[fmt.encoding].decodes_to_24_bit else 16
    return next((index for index, preferred in enumerate(order)
                 if preferred[:2] == geometry
                 and (len(preferred) == 2 or preferred[2] == valid_bits)), len(order))


def _fixed_times(fmt: RtpPcmFormat, formats: tuple[AudioFormat, ...] | None) -> PacketTimes | None:
    if formats is None:
        return None
    rate, channels = _geometry(fmt)
    pcm = ((PcmFormat.S24LE, PcmFormat.S24LE_IN_S32)
           if CODECS[fmt.encoding].decodes_to_24_bit else (PcmFormat.S16LE,))
    return PacketTimes(explicit=tuple(dict.fromkeys(
        item.frame_ms for item in formats
        if (item.sample_rate, item.channels) == (rate, channels) and item.pcm_format in pcm
    )))


def _choose_local_time(fmt: RtpPcmFormat, policy: LegPolicy, bounds: ReceiverBounds, *,
                       receive: bool = False, default_ms: float = 0):
    formats = policy.receive_capabilities if receive else policy.send_capabilities
    fixed = _fixed_times(fmt, formats)
    if fixed is not None and not fixed.explicit:
        return None
    spec = CODECS[fmt.encoding]
    choice = choose_transmit_packet_ms(
        spec, fmt.sample_rate, fmt.channels,
        producible=(fixed if fixed is not None else
                    OPUS_RECEIVE_FRAMES if fmt.encoding == "OPUS" and receive else
                    OPUS_FRAMES if fmt.encoding == "OPUS" else ANY_DURATION),
        default_ms=default_ms or spec.assumed_packet_ms or policy.default_packet_ms, receiver=bounds,
        budget=(policy.capabilities or HA_AUDIO_CAPABILITIES).receive_payload_bytes if receive else policy.budget,
    )
    if choice is not None and policy.capabilities is not None:
        if not policy.capabilities.supports_rtp(replace(fmt, frame_ms=choice.packet_ms), receive=receive):
            return None
    return choice


def _receivable_as_offered(fmt: RtpPcmFormat, policy: LegPolicy) -> bool:
    """Validate the receiver already advertised without replacing its packet time."""
    fixed = _fixed_times(fmt, policy.receive_capabilities)
    return ((fixed is None or fmt.frame_ms in fixed.explicit)
            and (not fmt.max_frame_ms or fmt.frame_ms <= fmt.max_frame_ms)
            and (policy.capabilities or HA_AUDIO_CAPABILITIES).supports_rtp(fmt, receive=True))


def _codec_rank(policy: LegPolicy, fmt: RtpPcmFormat) -> int:
    order = policy.codec_order or DEFAULT_AUDIO_CODECS
    return order.index(fmt.encoding) if fmt.encoding in order else len(order)


def _native_formats(policy: LegPolicy, *, receive: bool) -> tuple[AudioFormat, ...]:
    preference = policy.compatibility.audio_preference
    if preference is None:
        return ()
    return preference.receive_formats if receive else preference.send_formats


def _native_rank(policy: LegPolicy, fmt: RtpPcmFormat, *, receive: bool) -> int | None:
    if fmt.encoding not in {"L16", "L24", "PCM"}:
        return None
    return next((index for index, pcm in enumerate(_native_formats(policy, receive=receive))
                 if _fixed_times(fmt, (pcm,)).explicit), None)


def audio_preference_rank(policy: LegPolicy, fmt: RtpPcmFormat, *, receive: bool) -> tuple[int, int, int, int]:
    """Rank a feasible mapping with manual policy before explicit native PCM."""
    native = _native_rank(policy, fmt, receive=receive)
    geometry = _rank(policy.receive_rank if receive else policy.send_rank, fmt)
    if policy.codec_order_explicit:
        return 0, _codec_rank(policy, fmt), native if native is not None else 1000, geometry
    return (0, 0, native, geometry) if native is not None else (1, _codec_rank(policy, fmt), 0, geometry)


def _common_selection(policy: LegPolicy, formats, established: LegContract | None) -> bool:
    return (established is None and policy.compatibility.answer_order is AnswerOrder.COMMON
            and not _directionally_disjoint(policy)
            and not any(_native_rank(policy, fmt, receive=receive) is not None
                        for fmt in formats for receive in (False, True)))


def _peer_formats(policy: LegPolicy, formats, *, sending: bool):
    evidence = policy.evidence
    if evidence is None:
        return list(formats)
    known = (evidence.complete or
             (evidence.receive_geometry_complete if sending else evidence.send_geometry_complete))
    if not known:
        return list(formats)
    allowed = {item.mapping for item in (evidence.receives if sending else evidence.sends)}
    return [fmt for fmt in formats if _mapping(fmt) in allowed]


def _directionally_disjoint(policy: LegPolicy) -> bool:
    evidence = policy.evidence
    if evidence is None or not (evidence.complete or
            evidence.send_geometry_complete and evidence.receive_geometry_complete):
        return False
    sends = {item.mapping for item in evidence.sends}
    receives = {item.mapping for item in evidence.receives}
    return bool(sends and receives and not sends.intersection(receives))


def _local_packet_ms(policy: LegPolicy, fmt: RtpPcmFormat, *, receive: bool) -> float:
    native = _native_formats(policy, receive=receive)
    preference = policy.compatibility.audio_preference
    if receive and (not native or fmt.encoding not in {"L16", "L24", "PCM"}
                    and preference is not None and preference.source == "receiver_policy"):
        return policy.receive_preferred[0].frame_ms if policy.receive_preferred else 0
    preferred = native or (policy.receive_preferred if receive else policy.send_preferred)
    times = _fixed_times(fmt, preferred)
    return times.explicit[0] if times is not None and times.explicit else 0


def receiver_preference_policy(policy: LegPolicy, formats) -> LegPolicy:
    """Use a standard native-PCM receiver preference with our own RX policy.

    This never claims a peer microphone format. Its full SDP receive capacity
    remains available; the small payload budget only ranks our requested PCM.
    """
    existing = policy.compatibility.audio_preference
    if existing is not None and existing.source == "local_profile":
        return policy
    # An explicit answer order declares the adapter priorities in both directions.
    if policy.compatibility.answer_order is not AnswerOrder.COMMON:
        preference = DirectionalAudioPreference(
            send_formats=policy.send_preferred,
            receive_formats=policy.receive_preferred)
        return replace(policy, compatibility=replace(
            policy.compatibility, audio_preference=preference))
    policy = replace(policy, compatibility=replace(policy.compatibility, audio_preference=None))
    if not formats:
        return policy
    preferred = formats[0]
    if preferred.encoding not in {"L16", "L24", "PCM"} or not _usable(preferred, policy):
        return policy
    native_send = next((pcm for pcm in policy.send_preferred
                       if pcm.sample_rate >= 16000 and _fixed_times(preferred, (pcm,)).explicit), None)
    if native_send is None:
        return policy
    recommended = []
    backend = policy.capabilities or HA_AUDIO_CAPABILITIES
    for index, pcm in enumerate(policy.receive_preferred):
        encoding = "L16" if pcm.pcm_format is PcmFormat.S16LE else "L24"
        wire = RtpPcmFormat(96, encoding, pcm.sample_rate, pcm.channels, pcm.frame_ms)
        fixed = _fixed_times(wire, policy.receive_capabilities)
        if fixed is not None and not fixed.explicit:
            continue
        choice = choose_transmit_packet_ms(CODECS[encoding], pcm.sample_rate, pcm.channels,
            producible=fixed if fixed is not None else ANY_DURATION,
            default_ms=policy.default_packet_ms, receiver=ReceiverBounds(),
            budget=policy.receive_preference_bytes)
        requested = replace(pcm, frame_ms=choice.packet_ms) if choice is not None else pcm
        if backend.supports_rtp(replace(wire, frame_ms=requested.frame_ms), receive=True):
            recommended.append((requested.frame_ms != policy.default_packet_ms, index, requested))
    # Keep the adapter's declared local geometry priority; the budget only
    # chooses a feasible packet time within each preferred geometry.
    recommended.sort(key=lambda row: row[1])
    preference = DirectionalAudioPreference(send_formats=(native_send,),
        receive_formats=tuple(dict.fromkeys(row[2] for row in recommended)), source="receiver_policy")
    return replace(policy, compatibility=replace(policy.compatibility, audio_preference=preference))


def _prefer_peer_transmit(policy: LegPolicy, established: LegContract | None) -> bool:
    """Use peer preference for a new transmitter, preserving explicit ordering."""
    order = policy.compatibility.answer_order
    return established is None and (order is AnswerOrder.PEER or (
        order is AnswerOrder.PEER_IF_UNCONFIGURED
        and not policy.codec_policy_explicit))


def _same_payload(left: RtpPcmFormat, right: RtpPcmFormat) -> bool:
    return (left.payload_type, left.encoding, left.sample_rate, left.channels) == (
        right.payload_type, right.encoding, right.sample_rate, right.channels)


def _receive_maximum(fmt: RtpPcmFormat, policy: LegPolicy) -> float:
    maximum = (policy.capabilities or HA_AUDIO_CAPABILITIES).advertised_receive_packet_ms(fmt)
    fixed = _fixed_times(fmt, policy.receive_capabilities)
    if fixed is not None:
        fixed_maximum = max(fixed.explicit, default=0)
        return min(maximum, fixed_maximum) if maximum else fixed_maximum
    return maximum


def _local_receiver(fmt: RtpPcmFormat, packet_ms: float, policy: LegPolicy) -> RtpPcmFormat:
    """Describe this side's receiver for one mapping.

    The packet time is the one this side asks for. The maximum is what the receiver really
    holds. Format parameters are this side's own: the peer's are never carried over, because in
    an answer they would tell the peer its own limits as if they were ours.
    """
    asked = replace(fmt, frame_ms=packet_ms, min_frame_ms=0, max_frame_ms=0,
        fmtp=DEFAULT_OPUS_RECEIVE_FMTP if fmt.encoding == "OPUS" else "")
    return replace(asked, max_frame_ms=_receive_maximum(asked, policy))


def negotiate_dtmf(remote_sdp, local_offer_sdp=None, *, audio=None,
                   send_clock_rate=None, receive_clock_rate=None) -> RtpDtmfDirection | None:
    """Own RFC 4733 clock, event intersection and directional payload selection."""
    remote = offered_dtmf_formats(remote_sdp)
    own = offered_dtmf_formats(local_offer_sdp) if local_offer_sdp is not None else remote
    if audio is not None:
        send_clock_rate, receive_clock_rate = audio.send.sample_rate, audio.recv.sample_rate

    def select(clock, *, receive):
        # Prefer the audio clock, then the conventional narrowband clock.
        # RFC 4733 erratum 3489 permits independent clocks with separate SSRCs.
        # Other mutually advertised clocks use the existing independent RTP
        # timestamp/SSRC owner instead of silently losing telephone events.
        clocks = tuple(dict.fromkeys((clock, 8000, *(item.sample_rate for item in remote)))) if clock is not None else tuple(
            dict.fromkeys(item.sample_rate for item in remote))
        for wanted in clocks:
            for peer in remote:
                for local in own:
                    events = peer.events & local.events & frozenset(range(16))
                    if peer.sample_rate == local.sample_rate == wanted and events:
                        return replace(local if receive else peer, events=events)
        return None

    send, receive = select(send_clock_rate, receive=False), select(receive_clock_rate, receive=True)
    sends, receives = [], []
    for peer in remote:
        for local in own:
            events = peer.events & local.events & frozenset(range(16))
            if peer.sample_rate == local.sample_rate and events:
                sends.append(replace(peer, events=events))
                receives.append(replace(local, events=events))
    return RtpDtmfDirection(send, receive, tuple(dict.fromkeys(sends)), tuple(dict.fromkeys(receives))) if send is not None or receive is not None else None


def receive_auxiliary_formats(remote_sdp, primary: RtpPcmFormat, policy: LegPolicy, *,
                              own_description=None) -> tuple[RtpPcmFormat, ...]:
    """Accept CN only from an enabled, compatible offer/answer intersection.

    The receive payload number belongs to this side's description when applying an
    answer. Merely seeing CN in a peer's SDP never enables the optional adapter.
    """
    clock = CODECS["CN"].static_clock_rate
    if (policy.encodings is None or "CN" not in policy.encodings
            or (primary.sample_rate, primary.channels) != (clock, 1)
            or not codec_available("CN", receive=True)
            or parse_sdp(remote_sdp)["direction"] not in {"sendrecv", "sendonly"}):
        return ()
    own = None
    if own_description is not None:
        if parse_sdp(own_description)["direction"] not in {"sendrecv", "recvonly"}:
            return ()
        own = {_mapping(fmt): fmt for fmt in offered_pcm_formats(own_description, include_auxiliary=True)}
    accepted = []
    for fmt in offered_pcm_formats(remote_sdp, include_auxiliary=True):
        if fmt.encoding != "CN" or (fmt.sample_rate, fmt.channels) != (clock, 1):
            continue
        if own is not None:
            fmt = own.get(_mapping(fmt))
            if fmt is None:
                continue
        accepted.append(replace(fmt, frame_ms=primary.frame_ms, min_frame_ms=0, max_frame_ms=0, fmtp=""))
    return tuple(dict.fromkeys(accepted))


def answer_offer(
    remote_sdp, policy: LegPolicy, *, established: LegContract | None = None,
) -> LegContract | Refusal:
    """Answer a remote audio offer.

    With ``established`` this is a re-offer inside a dialog: the mapping in use is kept
    for each direction while the new offer still lists it on the same payload number. Its packet
    time is kept too unless the new offer states another one or no longer allows it, so new
    limits of the peer always reach the sender.
    """
    trace: list[str] = []
    remote_direction = parse_sdp(remote_sdp)["direction"]
    needs_send = remote_direction != "sendonly"
    needs_receive = remote_direction != "recvonly"
    # RFC 3264 permits either endpoint to send any accepted mapping. A private
    # per-payload direction must not narrow the standard capability contract.
    offered = [fmt for fmt in offered_pcm_formats(remote_sdp, optional_mappings=policy.compatibility.optional_mappings)
               if _usable(fmt, policy, send=needs_send, receive=needs_receive)]
    if not offered:
        return Refusal("no offered codec is enabled and available", tuple(trace))
    policy = receiver_preference_policy(policy, offered if needs_send else ())
    peer_receives = _peer_formats(policy, offered, sending=True)
    peer_sends = _peer_formats(policy, offered, sending=False)
    if (needs_send and not peer_receives) or (needs_receive and not peer_sends):
        return Refusal("the offer omits a declared peer audio direction", tuple(trace))
    def kept(fmt: RtpPcmFormat, side: RtpPcmFormat | None) -> bool:
        return side is not None and _same_payload(fmt, side)

    in_use_send = established.send if established else None
    in_use_receive = established.receive if established else None
    candidates = peer_receives if needs_send else peer_sends
    common_selection = needs_send and needs_receive and _common_selection(policy, offered, established)
    if needs_send and _prefer_peer_transmit(policy, established):
        send_candidates = (sorted(candidates, key=lambda fmt: _codec_rank(policy, fmt))
                           if policy.codec_order_explicit else candidates)
        trace.append("P1 prefer the peer's first feasible offered mapping")
    else:
        send_candidates = sorted(candidates, key=lambda fmt: (
            not kept(fmt, in_use_send), *audio_preference_rank(policy, fmt, receive=not needs_send), offered.index(fmt)))
    for candidate in send_candidates:
        retained = kept(candidate, in_use_send)
        transmit = _choose_local_time(candidate, policy, ReceiverBounds(
            ptime=candidate.frame_ms, maxptime=candidate.max_frame_ms, minimum=candidate.min_frame_ms),
            default_ms=in_use_send.frame_ms if retained else _local_packet_ms(policy, candidate, receive=not needs_send),
            receive=not needs_send)
        if transmit is None:
            trace.append(f"S1/T3 {candidate.encoding}/{candidate.sample_rate}: no producible format within the receiver bounds")
            continue
        if retained:
            trace.append("N1 kept the mapping in use to send")
        if needs_receive:
            receive_candidates = sorted(peer_sends, key=lambda fmt: (
                not kept(fmt, in_use_receive), *audio_preference_rank(policy, fmt, receive=True), offered.index(fmt)))
        else:
            receive_candidates = [candidate]
        for receive_from in receive_candidates:
            if common_selection and _mapping(receive_from) != _mapping(candidate):
                continue
            asked = _choose_local_time(receive_from, policy, ReceiverBounds(),
                receive=needs_receive,
                default_ms=(in_use_receive.frame_ms if kept(receive_from, in_use_receive)
                            else _local_packet_ms(policy, receive_from, receive=True)))
            if asked is None:
                trace.append(f"R1 {receive_from.encoding}/{receive_from.sample_rate}: nothing receivable")
                continue
            trace.append(f"S2 {candidate.encoding}/{candidate.sample_rate}/{candidate.channels}")
            trace.append(f"{transmit.rule} send {transmit.packet_ms} ms"
                         + (" below the stated minimum" if transmit.below_minimum else ""))
            trace.append(f"R1 ask {asked.packet_ms} ms")
            receiver = _local_receiver(receive_from, asked.packet_ms, policy)
            auxiliary = receive_auxiliary_formats(remote_sdp, receiver, policy)
            receives = tuple(_local_receiver(fmt, asked.packet_ms, policy)
                for fmt in offered if (received := _choose_local_time(fmt, policy,
                    ReceiverBounds(ptime=asked.packet_ms), receive=True)) is not None
                    and received.packet_ms == asked.packet_ms)
            sends = tuple(replace(fmt, frame_ms=choice.packet_ms)
                for fmt in peer_receives if (choice := _choose_local_time(fmt, policy,
                    ReceiverBounds(ptime=fmt.frame_ms, maxptime=fmt.max_frame_ms,
                                   minimum=fmt.min_frame_ms))) is not None)
            if needs_send and needs_receive:
                common = ({_mapping(fmt) for fmt in receives} if _directionally_disjoint(policy)
                          else {_mapping(fmt) for fmt in sends} & {_mapping(fmt) for fmt in receives})
                if _mapping(candidate) not in common or _mapping(receiver) not in common:
                    continue
                sends = tuple(fmt for fmt in sends if _mapping(fmt) in common)
                receives = tuple(fmt for fmt in receives if _mapping(fmt) in common)
            if receives:
                # maxptime is media scoped. Every admitted mapping must hold
                # that advertised maximum, including non-primary alternatives.
                maximum = min((fmt.max_frame_ms for fmt in receives if fmt.max_frame_ms), default=0)
                receives = tuple(replace(fmt, max_frame_ms=maximum) for fmt in receives)
                receiver = replace(receiver, max_frame_ms=maximum)
            events = negotiate_dtmf(remote_sdp, send_clock_rate=candidate.sample_rate,
                                    receive_clock_rate=receiver.sample_rate)
            return LegContract(
                send=replace(candidate, frame_ms=transmit.packet_ms),
                receive=receiver,
                receive_accept=tuple(dict.fromkeys((receiver, *receives, *auxiliary))),
                send_accept=sends,
                dtmf=events.recv if events is not None else None,
                dtmf_direction=events,
                trace=tuple(trace),
            )
    return Refusal("no offered codec has a feasible packet time", tuple(trace))


def _mapping(fmt: RtpPcmFormat) -> tuple[str, int, int]:
    return (fmt.encoding, fmt.sample_rate, fmt.channels)


def _preferred_packet_ms(fmt: RtpPcmFormat, preferred) -> float:
    times = _fixed_times(fmt, tuple(preferred))
    return times.explicit[0] if times is not None and times.explicit else 0


def _preferred_receiver(fmt: RtpPcmFormat, policy: LegPolicy, preferred):
    """Rank and validate the caller's full receive preference, including PCM width."""
    for index, pcm in enumerate(preferred):
        if not _fixed_times(fmt, (pcm,)).explicit:
            continue
        # Without receiver facts, the compatibility API only declared mappable linear presets.
        if policy.capabilities is None and fmt.encoding in {"L16", "L24"} and not is_rtp_pcm_mappable(pcm):
            continue
        receiver = _local_receiver(fmt, pcm.frame_ms, policy)
        if _receivable_as_offered(receiver, policy):
            return index, receiver
    return len(preferred), None


def apply_answer(local_offer_sdp, answer_sdp, policy: LegPolicy, *,
                 format_direction: str | None = None, send_preferred=(), receive_preferred=(),
                 established: LegContract | None = None) -> LegContract | Refusal:
    """Apply an answer to its offer, or to local capabilities when no offer was supplied.

    The compatibility API without an offer preserves answer order and one common mapping.
    It cannot establish an offered payload history or an advertised receiver that is absent.
    """
    trace: list[str] = []
    offered = (offered_pcm_formats(local_offer_sdp, optional_mappings=policy.compatibility.optional_mappings)
               if local_offer_sdp is not None else None)
    local = {_mapping(fmt): fmt for fmt in offered} if offered is not None else None
    local_send = local_receive = {_mapping(fmt): fmt for fmt in offered or ()}
    remote_direction = parse_sdp(answer_sdp)["direction"]
    direction = format_direction or {"sendonly": "recvonly", "recvonly": "sendonly"}.get(remote_direction, "sendrecv")
    needs_send = direction != "recvonly"
    needs_receive = direction != "sendonly"
    def permits(fmt: RtpPcmFormat, *, sending: bool) -> bool:
        own_mappings = local_send if sending else local_receive
        return local is None or _mapping(fmt) in own_mappings

    answered = [fmt for fmt in offered_pcm_formats(answer_sdp, optional_mappings=policy.compatibility.optional_mappings)
                if (local is None or _mapping(fmt) in local) and _usable(fmt, policy,
                    send=needs_send and permits(fmt, sending=True),
                    receive=needs_receive and permits(fmt, sending=False))]
    if not answered:
        return Refusal("the answer lists no enabled and available codec" if local is None
                       else "the answer lists no codec of the offer", tuple(trace))
    policy = receiver_preference_policy(policy, answered if needs_send else ())
    if local is None:
        send_preferred = send_preferred or policy.send_capabilities or ()
        receive_preferred = receive_preferred or policy.receive_capabilities or ()
        send_preferred = tuple(dict.fromkeys((*_native_formats(policy, receive=False), *send_preferred)))
        receive_preferred = tuple(dict.fromkeys((*_native_formats(policy, receive=True), *receive_preferred)))
        if policy.capabilities is not None:
            send_preferred = policy.capabilities.expand(list(send_preferred), answered)
            receive_preferred = policy.capabilities.expand(list(receive_preferred), answered, receive=True)
    peer_receives = _peer_formats(policy,
        [fmt for fmt in answered if permits(fmt, sending=True)], sending=True)
    peer_sends = _peer_formats(policy,
        [fmt for fmt in answered if permits(fmt, sending=False)], sending=False)
    if (needs_send and not peer_receives) or (needs_receive and not peer_sends):
        return Refusal("the answer omits a required audio direction", tuple(trace))
    directional = bool(peer_receives) and bool(peer_sends)
    common_selection = needs_send and needs_receive and _common_selection(policy, answered, established)
    if local is None and not needs_send:
        send_candidates = sorted(answered, key=lambda fmt: (
            _preferred_receiver(fmt, policy, receive_preferred)[0], answered.index(fmt)))
    elif directional and _prefer_peer_transmit(policy, established):
        send_candidates = (sorted(peer_receives, key=lambda fmt: _codec_rank(policy, fmt))
                           if policy.codec_order_explicit else peer_receives)
        trace.append("P1 prefer the peer's first feasible answered mapping")
    elif directional:
        send_candidates = sorted(peer_receives, key=lambda fmt: (
            established is not None and _mapping(fmt) != _mapping(established.send),
            *audio_preference_rank(policy, fmt, receive=False), answered.index(fmt)))
    else:
        # RFC 3264 6.1: the offerer should send with the first format of the answer.
        send_candidates = answered
    receive_mappings = {_mapping(item) for item in (peer_sends if directional else answered)}
    for candidate in send_candidates:
        transmit = _choose_local_time(candidate, policy, ReceiverBounds(
            ptime=candidate.frame_ms, maxptime=candidate.max_frame_ms, minimum=candidate.min_frame_ms),
            receive=not needs_send,
            default_ms=_preferred_packet_ms(candidate, send_preferred) if local is None else 0
        ) if local is not None or needs_send else None
        if transmit is None and (local is not None or needs_send):
            trace.append(f"T3 {candidate.encoding}/{candidate.sample_rate}: no feasible packet time")
            continue
        if directional:
            receive_candidates = sorted(peer_sends, key=lambda fmt: (
                established is not None and _mapping(fmt) != _mapping(established.receive),
                *audio_preference_rank(policy, fmt, receive=True), answered.index(fmt)))
        else:
            receive_candidates = [candidate]
        for receive_from in receive_candidates:
            if common_selection and _mapping(receive_from) != _mapping(candidate):
                continue
            if local is None:
                if needs_receive:
                    _ranked, receiver = _preferred_receiver(receive_from, policy, receive_preferred)
                    if receiver is None:
                        continue
                    if policy.capabilities is None:
                        receiver = replace(receiver, max_frame_ms=0)
                else:
                    receiver = replace(candidate, frame_ms=transmit.packet_ms)
            else:
                own = (local_receive if needs_receive else local)[_mapping(receive_from)]
                # The answer cannot rewrite the receiver already advertised in the offer.
                if needs_receive:
                    if not _receivable_as_offered(own, policy):
                        continue
                    receive_ms = own.frame_ms
                else:
                    asked = _choose_local_time(own, policy, ReceiverBounds(ptime=own.frame_ms))
                    if asked is None:
                        continue
                    receive_ms = asked.packet_ms
                receiver = replace(own, frame_ms=receive_ms,
                    max_frame_ms=own.max_frame_ms or _receive_maximum(own, policy))
            sending = replace(candidate, frame_ms=transmit.packet_ms) if transmit is not None else receiver
            if needs_send and needs_receive and (
                _choose_local_time(candidate, policy, ReceiverBounds(), receive=True) is None
                or _choose_local_time(receive_from, policy, ReceiverBounds(
                    ptime=receive_from.frame_ms, maxptime=receive_from.max_frame_ms,
                    minimum=receive_from.min_frame_ms)) is None
            ):
                continue
            trace.append(f"{'S5' if local is not None else 'S1 capability-only'} "
                         f"{candidate.encoding}/{candidate.sample_rate}/{candidate.channels}")
            if transmit is not None:
                trace.append(f"{transmit.rule} send {sending.frame_ms} ms")
            trace.append(f"R1 {'offered' if local is not None else 'local'} receive {receiver.frame_ms} ms")
            if local is None:
                send_accept = ()
                receive_accept = (receiver,) if needs_receive else ()
            else:
                send_accept = tuple(
                    replace(fmt, frame_ms=sent.packet_ms)
                    for fmt in peer_receives
                    if needs_send and (sent := _choose_local_time(fmt, policy,
                        ReceiverBounds(ptime=fmt.frame_ms, maxptime=fmt.max_frame_ms,
                                       minimum=fmt.min_frame_ms))) is not None)
                receive_accept = tuple(
                    replace(fmt, max_frame_ms=fmt.max_frame_ms or _receive_maximum(fmt, policy))
                    for mapping, fmt in local_receive.items()
                    if mapping in receive_mappings and _receivable_as_offered(fmt, policy)
                ) + receive_auxiliary_formats(answer_sdp, receiver, policy, own_description=local_offer_sdp)
            events = negotiate_dtmf(answer_sdp, local_offer_sdp,
                send_clock_rate=sending.sample_rate, receive_clock_rate=receiver.sample_rate)
            return LegContract(
                send=sending,
                receive=receiver,
                dtmf=events.recv if events is not None else None,
                dtmf_direction=events,
                trace=tuple(trace),
                send_accept=send_accept,
                # Exact answers retain local receive numbers; capability-only calls have no history.
                receive_accept=receive_accept,
            )
    return Refusal("no answered codec has a feasible packet time", tuple(trace))


@dataclass(frozen=True, slots=True)
class OfferPlan:
    """What a local offer lists, before it is written: numbered mappings in order, the packet
    time this side asks for, and why."""

    payloads: tuple[tuple[int, RtpMapping], ...]
    packet_ms: float
    trace: tuple[str, ...] = field(default=())
    formats: tuple[RtpPcmFormat, ...] = ()
    send_formats: tuple[RtpPcmFormat, ...] = ()
    receive_formats: tuple[RtpPcmFormat, ...] = ()
    events: tuple[RtpDtmfFormat, ...] = ()
    maximum_ms: float = 0
    compatibility: MediaCompatibility = MediaCompatibility()
    match_received_codec: bool = False
    evidence: PeerEvidence | None = None

    @property
    def audio(self) -> tuple[RtpMapping, ...]:
        return tuple(mapping for _, mapping in self.payloads if mapping[0] != TELEPHONE_EVENT)
