# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate the two directional SIP descriptions to the bridge answer on its own dialog."""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
from socket import socket as Socket
from typing import TYPE_CHECKING, TypedDict

from ...core import sdp
from ...core.media.rtp_peer import RtpPeer, VideoRtpPeer
from ...core.media.update import MediaUpdateRefusal
from ...core.sdp import RtpVideoFormat
from ...pbx.plan.peer_media_profile import legacy_pcm_compatibility
from .media_address import paired_phone_rtcp
from .sip_client_types import SipDialog
from .sip_server_state import SipInvite


_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ...core.media.bridge_video import VideoBridgeAnswer
    from .relay_codecs import RelayVideoCodecs
    from .sip_video_relay import SipVideoRtpRelay


def project_passthrough_receiver_framerate[Contract: (SipInvite, SipDialog)](
    invite: Contract, receiver: RtpVideoFormat,
) -> Contract:
    """Advertise the downstream decoder budget only on this receive path."""

    answer = invite.answer_video_format
    receive = invite.recv_video_format
    if answer is None or receive is None:
        return invite
    # The downstream decoder alone limits this sender. A prior answer and
    # the offering camera's independent receive budget must not retain an
    # obsolete bound when that decoder raises or removes its current limit.
    limit = receiver.max_framerate
    if answer.max_framerate == receive.max_framerate == limit:
        return invite
    return replace(
        invite,
        video_answer_format=replace(answer, max_framerate=limit),
        local_video_format=replace(receive, max_framerate=limit),
    )


def remote_offer_sdp(contract: SipInvite | SipDialog) -> bytes:
    return (contract.peer_offer_sdp or b"") if isinstance(contract, SipDialog) else contract.remote_sdp


def bridge_answer_contract[Contract: (SipInvite, SipDialog)](
    candidate: Contract, *, audio_direction: str, video_direction: str,
    video_port: int, video_answer: RtpVideoFormat | None = None,
) -> Contract:
    """Publish the same directional contract that the SIP answer advertises."""
    from ...core.sdp import local_direction_for_remote
    if candidate.video_format is not None:
        peer_direction = local_direction_for_remote(video_direction)
        receive = candidate.recv_video_format
        assert receive is not None
        candidate = replace(candidate,
            video_format=replace(candidate.video_format, direction=peer_direction),
            local_video_format=replace(receive, direction=peer_direction),
            video_answer_format=video_answer if video_answer is not None else candidate.video_answer_format)
    if isinstance(candidate, SipDialog):
        return replace(candidate, local_audio_direction=audio_direction,
                       local_video_rtp_port=video_port, local_video_direction=video_direction)
    return replace(candidate, local_audio_direction=audio_direction)


def invite_rtp_peer(
    invite: SipInvite,
) -> RtpPeer:
    """Materialize the inbound media contract chosen by the negotiation engine."""

    dtmf = invite.recv_dtmf_format
    send_dtmf = invite.send_dtmf_format
    updated = RtpPeer(
        rtcp_host=invite.remote_audio_rtcp_host,
        symmetric_rtcp=paired_phone_rtcp(invite),
        rtcp_port=invite.remote_audio_rtcp_port,
        rtcp_minimum_interval=invite.audio_rtcp_min_interval,
        audio_rtcp_allowed=invite.audio_rtcp_allowed,
        host=invite.remote_rtp_host,
        port=invite.remote_rtp_port,
        payload_type=invite.recv_format.payload_type,
        audio_format=invite.recv_format.audio_format,
        rtp_format=invite.recv_format,
        inbound_rtp_formats=tuple(getattr(invite, "recv_formats", ())),
        outbound_rtp_formats=tuple(invite.send_formats),
        match_received_codec=invite.match_received_codec,
        send_payload_type=invite.send_format.payload_type,
        send_audio_format=invite.send_format.audio_format,
        send_rtp_format=invite.send_format,
        inbound_dtmf_formats=invite.recv_dtmf_formats,
        outbound_dtmf_formats=invite.send_dtmf_formats,
        dtmf_payload_type=(dtmf.payload_type if dtmf is not None else None),
        dtmf_clock_rate=(dtmf.sample_rate if dtmf is not None else 8000),
        dtmf_events=(dtmf.events if dtmf is not None else frozenset()),
        send_dtmf_payload_type=send_dtmf.payload_type if send_dtmf is not None else None,
        send_dtmf_clock_rate=send_dtmf.sample_rate if send_dtmf is not None else None,
        send_dtmf_events=send_dtmf.events if send_dtmf is not None else frozenset(),
        can_send=invite.remote_audio_direction in {"sendonly", "sendrecv"},
        can_receive=(
            invite.remote_audio_direction in {"recvonly", "sendrecv"}
            and not invite.remote_audio_connection_held
        ),
        connection_held=invite.remote_audio_connection_held,
        signaling_host=invite.source_host, audio_source_hint=getattr(invite, "audio_source_hint", ""),
    )
    # The negotiation engine already applied established mappings and the
    # new receiver bounds. Reusing the preceding peer here would erase a
    # valid ptime/maxptime change accepted by that same engine.
    return updated


def dialog_rtp_peer(dialog: SipDialog) -> RtpPeer:
    """Build the relay peer represented by one established outbound dialog."""

    return RtpPeer(
        rtcp_host=dialog.remote_audio_rtcp_host,
        rtcp_port=dialog.remote_audio_rtcp_port,
        rtcp_minimum_interval=dialog.audio_rtcp_min_interval,
        audio_rtcp_allowed=dialog.audio_rtcp_allowed,
        host=dialog.remote_rtp_host,
        port=dialog.remote_rtp_port,
        payload_type=dialog.recv_format.payload_type,
        audio_format=dialog.recv_format.audio_format,
        rtp_format=dialog.recv_format,
        inbound_rtp_formats=tuple(getattr(dialog, "recv_formats", ())),
        outbound_rtp_formats=tuple(getattr(dialog, "send_formats", ())),
        match_received_codec=getattr(dialog, "match_received_codec", False),
        send_payload_type=dialog.send_format.payload_type,
        send_audio_format=dialog.send_format.audio_format,
        send_rtp_format=dialog.send_format,
        inbound_dtmf_formats=dialog.recv_dtmf_formats,
        outbound_dtmf_formats=dialog.send_dtmf_formats,
        dtmf_payload_type=dialog.dtmf_payload_type,
        dtmf_clock_rate=dialog.dtmf_clock_rate,
        dtmf_events=dialog.dtmf_events,
        send_dtmf_payload_type=dialog.send_dtmf_payload_type,
        send_dtmf_clock_rate=dialog.send_dtmf_clock_rate,
        send_dtmf_events=dialog.send_dtmf_events,
        can_send=dialog.remote_audio_direction in {"sendonly", "sendrecv"},
        can_receive=(
            dialog.remote_audio_direction in {"recvonly", "sendrecv"}
            and not dialog.remote_audio_connection_held
        ),
        connection_held=dialog.remote_audio_connection_held,
        signaling_host=dialog.signaling_host or dialog.remote_host,
    )


def invite_video_rtp_peer(invite: SipInvite) -> VideoRtpPeer:
    """Build a directional video peer represented by an inbound offer."""

    if invite.video_format is None:
        raise ValueError("cannot build video peer for an audio-only INVITE")
    return VideoRtpPeer(
        host=invite.remote_video_rtp_host,
        port=int(invite.remote_video_rtp_port),
        rtcp_host=invite.remote_video_rtcp_host or invite.remote_video_rtp_host,
        rtcp_port=int(
            invite.remote_video_rtcp_port or invite.remote_video_rtp_port + 1
        ),
        video_format=invite.video_format,
        local_video_format=invite.recv_video_format,
        recv_formats=invite.recv_video_formats, send_formats=invite.send_video_formats,
        signaling_host=getattr(invite, "video_source_hint", "") or invite.source_host,
        connection_held=invite.remote_video_connection_held,
    )


def dialog_video_rtp_peer(dialog: SipDialog) -> VideoRtpPeer:
    """Build a directional video peer from an established outbound dialog."""

    if dialog.video_format is None:
        raise ValueError("cannot build video peer for an audio-only dialog")
    return VideoRtpPeer(
        host=dialog.remote_video_rtp_host,
        port=int(dialog.remote_video_rtp_port),
        rtcp_host=dialog.remote_video_rtcp_host or dialog.remote_video_rtp_host,
        rtcp_port=int(
            dialog.remote_video_rtcp_port or dialog.remote_video_rtp_port + 1
        ),
        video_format=dialog.video_format,
        local_video_format=dialog.recv_video_format,
        recv_formats=dialog.recv_video_formats, send_formats=dialog.send_video_formats,
        signaling_host=dialog.signaling_host or dialog.remote_host,
        connection_held=dialog.remote_video_connection_held,
    )


def negotiated_audio_rtp_peer(contract) -> RtpPeer:
    """Project a negotiated UAC dialog or an inbound/application source."""
    return dialog_rtp_peer(contract) if isinstance(contract, SipDialog) else invite_rtp_peer(contract)


def negotiated_video_rtp_peer(contract) -> VideoRtpPeer:
    """Keep signaling-source admission specific to the actual SIP type."""
    return dialog_video_rtp_peer(contract) if isinstance(contract, SipDialog) else invite_video_rtp_peer(contract)


class ReceivedVideoOfferOptions(TypedDict, total=False):
    local_video_rtp_port: int
    video_formats: tuple[RtpVideoFormat, ...]
    video_direction: str
    video_direction_only: bool
    timeout: float


class VideoOfferOptions(ReceivedVideoOfferOptions, total=False):
    media_sockets: dict[str, Socket] | None


def _source_video_offer_kwargs(kwargs: VideoOfferOptions, local_sdp: str) -> VideoOfferOptions:
    """Build JPEG offers from current local SDP, not directional stream contracts."""
    if "video_formats" not in kwargs or not local_sdp:
        return kwargs
    offered = {(fmt.payload_type, fmt.encoding, fmt.clock_rate): fmt
               for fmt in sdp.offered_video_formats(local_sdp)}
    # A missing attribute in an accepted local format is authoritative after
    # optional imageattr fallback, including when a stale snapshot has limits.
    formats = tuple(replace(fmt, image_attributes=local.image_attributes)
        if fmt.encoding == "JPEG" and (local := offered.get(
            (fmt.payload_type, fmt.encoding, fmt.clock_rate))) is not None else fmt
        for fmt in kwargs["video_formats"])
    return {**kwargs, "video_formats": formats}


def bridge_source_audio(invite: SipInvite, destination: SipDialog) -> SipInvite:
    """Adapt SIP values to the pure bridge plan; signaling still owns commit."""
    from ...core.media.bridge import plan_caller_audio

    plan = plan_caller_audio(invite.remote_sdp,
        sdp.RtpPcmDirection(invite.send_format, invite.recv_format, invite.recv_formats, invite.send_formats),
        sdp.RtpPcmDirection(destination.send_format, destination.recv_format),
        frozen=invite.initial_response_sent, codec_policy=invite.codec_policy,
        send_capabilities=invite.local_send_capabilities,
        receive_capabilities=invite.local_recv_capabilities,
        capabilities=invite.local_audio_capabilities,
        compatibility=invite.audio_compatibility or legacy_pcm_compatibility(invite.peer_profile == "dahua"),
        evidence=invite.audio_evidence)
    if (plan.caller.send == invite.send_format and plan.caller.recv == invite.recv_format
            and plan.caller.recv_formats == invite.recv_formats and plan.caller.send_formats == invite.send_formats):
        return invite
    return replace(invite, send_format=plan.caller.send, recv_format=plan.caller.recv,
                   recv_formats=plan.caller.recv_formats, send_formats=plan.caller.send_formats,
                   dtmf_direction=plan.caller.dtmf_direction or invite.dtmf_direction)

def optional_video_peer(contract: SipInvite | SipDialog) -> VideoRtpPeer | None:
    return negotiated_video_rtp_peer(contract) if contract.video_format is not None else None


@dataclass(frozen=True, slots=True)
class BridgeVideoProposal:
    source: RtpVideoFormat | None
    remote_held: bool
    has_relay: bool

    @classmethod
    def capture(cls, updated: SipInvite | SipDialog, relay) -> BridgeVideoProposal:
        return cls(updated.video_format, updated.remote_video_connection_held, relay is not None)

    @property
    def adding(self) -> bool:
        return self.source is not None and not self.has_relay

    @property
    def removing(self) -> bool:
        return self.source is None and self.has_relay

    @property
    def retaining(self) -> bool:
        return self.source is not None and self.has_relay

    def opposite(self, dialog: SipInvite | SipDialog, *, port: int, fallback: tuple[RtpVideoFormat, ...],
                 send: RtpVideoFormat | None, receive: RtpVideoFormat | None, transcode: bool) -> OppositeVideoOffer | None:
        if self.adding:
            from ...core.media.bridge_video import video_bridge_offer_formats
            assert self.source is not None
            formats = video_bridge_offer_formats(send or self.source, source_receive=receive, enable_transcoding=transcode)
            return OppositeVideoOffer(formats, port, self.source.direction)
        if self.has_relay:
            direction = self.source.direction if self.source is not None and not self.remote_held else "inactive"
            return retained_video_offer(dialog, fallback, port=port, direction=direction)
        return None


@dataclass(frozen=True, slots=True)
class OppositeVideoOffer:
    formats: tuple[RtpVideoFormat, ...]
    port: int
    direction: str


def retained_video_offer(dialog: SipDialog | SipInvite, fallback_formats: tuple[RtpVideoFormat, ...], *,
                         port: int, direction: str) -> OppositeVideoOffer | None:
    """Use the accepted payload and our own parameter sets on a retained video line."""
    offered_video_formats = tuple(dict.fromkeys(
        item for item in (
            getattr(dialog, "recv_video_format", None),
            getattr(dialog, "video_format", None),
        ) if item is not None
    ))
    # Re-offer our own SDP parameters, not the remote encoder's SPS/PPS
    # carried by the receive-stream contract.
    local_sdp = getattr(dialog, "local_sdp_body", "")
    if local_sdp and offered_video_formats:
        receive_format = offered_video_formats[0]
        local_formats = tuple(
            item for item in sdp.offered_video_formats(local_sdp)
            if item.payload_type == receive_format.payload_type
            and item.encoding == receive_format.encoding
        )
        if local_formats and receive_format.encoding == "H264":
            offered_video_formats = (replace(
                receive_format,
                sprop_parameter_sets=local_formats[0].sprop_parameter_sets,
                fmtp=";".join(
                    f"{key}={value}" if value else key
                    for key, value in sdp.video_fmtp_parameters(receive_format).items()
                    if key != "sprop-parameter-sets"
                ),
            ),)
    formats = offered_video_formats or fallback_formats
    return OppositeVideoOffer(formats, port, direction) if formats else None


@dataclass(frozen=True, slots=True)
class BridgeSdpAnswer[Contract]:
    contract: Contract
    description: str


@dataclass(frozen=True, slots=True)
class RetainedVideoAnswer[Contract]:
    contract: Contract
    direction: str
    refusal: str = ""
    alternatives: tuple[sdp.RtpVideoDirection, ...] = ()


def prefer_direct_video[Contract: (SipInvite, SipDialog)](updated: Contract, peer: VideoRtpPeer) -> Contract:
    """Select the common format before planning converters or validating a refresh."""
    if not isinstance(updated, SipInvite) or not updated.video_offer_alternatives:
        return updated
    from ...core.media.bridge_video import direct_answer_formats

    shared = direct_answer_formats(updated, peer)
    if not shared:
        return replace(updated, video_offer_alternatives=())
    primary = shared[0]
    return replace(updated, video_format=primary.send, local_video_format=primary.recv,
                   video_answer_format=primary.answer_format, video_offer_alternatives=shared[1:])


def retained_receiver_answer[Contract: (SipInvite, SipDialog)](
    previous: Contract, updated: Contract, peer: VideoRtpPeer, *, source_transcodes: bool,
    destination_transcodes: bool, passthrough: bool,
) -> RetainedVideoAnswer[Contract]:
    """Intersect the active directions, codecs and framerate on the retained receiver."""
    from ...core.media.media_offer_answer import validate_bridged_video_reoffer

    allowed = validate_bridged_video_reoffer(previous.video_format, updated.video_format, updated.recv_video_format,
        peer_send=peer.send_format, peer_recv=peer.recv_format, peer_direction=peer.video_format,
        peer_held=peer.connection_held, updated_held=updated.remote_video_connection_held,
        caller_to_peer_transcoding=source_transcodes, peer_to_caller_transcoding=destination_transcodes)
    if not allowed.accepted:
        return RetainedVideoAnswer(updated, "inactive", allowed.reason)
    if passthrough:
        updated = project_passthrough_receiver_framerate(updated, peer.send_format)
    assert updated.video_format is not None
    direction = sdp.constrained_video_direction(updated.video_format.direction,
        allow_send=sdp.remote_can_send(peer.video_format) and not updated.remote_video_connection_held,
        allow_receive=sdp.remote_can_receive(peer.video_format, connection_held=peer.connection_held))
    alternatives = ()
    if (passthrough and not destination_transcodes and direction != "inactive"
            and isinstance(updated, SipInvite) and updated.video_offer_alternatives):
        alternatives = updated.video_offer_alternatives
    return RetainedVideoAnswer(updated, direction, alternatives=alternatives)


def bridge_media_answer[Contract: (SipInvite, SipDialog)](
    updated: Contract, opposite_audio: RtpPeer, *, local_ip: str, audio_port: int,
    video_port: int, video_format: RtpVideoFormat | None, video_direction: str,
    alternatives: tuple[sdp.RtpVideoDirection, ...] = (),
    opposite_on_hold: bool = False,
) -> BridgeSdpAnswer[Contract]:
    """Build the exact directional contract and SDP sent to the offering SIP leg."""
    # The PBX terminates both dialogs. During a peer's hold it can supply
    # local audio and accept a resume without propagating a temporary
    # restriction back into the other leg (RFC 6337 section 5.3).
    audio_direction = sdp.constrained_media_direction(updated.remote_audio_direction,
        allow_send=(opposite_on_hold or opposite_audio.can_send) and not updated.remote_audio_connection_held,
        allow_receive=opposite_on_hold or opposite_audio.can_receive)
    updated = bridge_answer_contract(updated, audio_direction=audio_direction, video_direction=video_direction,
                                     video_port=video_port, video_answer=video_format)
    if alternatives and video_format is not None and video_port and video_direction != "inactive":
        remote_direction = sdp.local_direction_for_remote(video_direction)
        updated = replace(updated,
            recv_video_formats=(updated.recv_video_format,
                *(replace(item.recv, direction=remote_direction) for item in alternatives)),
            send_video_formats=(updated.send_video_format,
                *(replace(item.send, direction=remote_direction) for item in alternatives)))
    else:
        alternatives = ()
    audio = negotiated_audio_rtp_peer(updated)
    description = sdp.build_answer_directional(
        local_ip, local_ip, audio_port, audio.outbound_rtp_format, audio.inbound_rtp_format,
        recv_formats=audio.inbound_rtp_formats, send_formats=audio.outbound_rtp_formats,
        audio_rtcp=updated.audio_rtcp_min_interval > 0, remote_sdp=remote_offer_sdp(updated),
        dtmf_direction=updated.dtmf_direction, audio_direction=audio_direction, video_port=video_port,
        video_format=video_format, video_direction=video_direction,
        video_alternatives=tuple(item.answer_format for item in alternatives),
    )
    return BridgeSdpAnswer(updated, description)


def answer_video_reinvite[Contract: (SipInvite, SipDialog)](
    previous: Contract, updated: Contract, candidate: SipInvite | SipDialog, *, local_ip: str,
    source_audio, video_port: int, retained_video, source_side: str, destination_side: str,
    added_answer: VideoBridgeAnswer | None = None,
) -> BridgeSdpAnswer[Contract] | MediaUpdateRefusal:
    """Answer an opposite re-INVITE with the same receiver limits as a single-leg refresh."""
    video_format = None
    direction = "inactive"
    alternatives = ()
    if added_answer is not None:
        video_format, direction = added_answer.video_format, added_answer.direction
        alternatives = added_answer.alternatives
    elif retained_video is not None and updated.video_format is not None:
        peer = optional_video_peer(candidate)
        if peer is None:
            return MediaUpdateRefusal.PEER_REFUSED
        # Inactive directions have no live converter. Validate the paths
        # negotiated by this exchange, just as the next relay generation will.
        updated = prefer_direct_video(updated, peer)
        source = negotiated_video_rtp_peer(updated)
        left, right = (source, peer) if source_side == "left" else (peer, source)
        try:
            planned = retained_video.transcode_directions_for(left, right)
        except (TypeError, ValueError):
            return MediaUpdateRefusal.UNSUPPORTED_FORMAT
        if planned and not retained_video.transcoding_configured:
            return MediaUpdateRefusal.UNAVAILABLE_TRANSPORT
        answer = retained_receiver_answer(previous, updated, peer,
            source_transcodes=source_side in planned, destination_transcodes=destination_side in planned,
            passthrough=source_side not in planned)
        if answer.refusal:
            return MediaUpdateRefusal.UNSUPPORTED_FORMAT
        updated, direction = answer.contract, answer.direction
        alternatives = answer.alternatives
        video_format = updated.answer_video_format
    return bridge_media_answer(updated, negotiated_audio_rtp_peer(candidate), local_ip=local_ip,
        audio_port=source_audio.local_port, video_port=video_port, video_format=video_format,
        video_direction=direction, alternatives=alternatives)


def configure_answered_video_relay(
    invite: SipInvite | SipDialog,
    dialog: SipInvite | SipDialog,
    relay: SipVideoRtpRelay,
    *,
    codecs: RelayVideoCodecs | None,
    enable_transcoding: bool = False,
    source_side: str = "left",
) -> VideoBridgeAnswer | None:
    """Select the relay's directional SDP and codec workers from the peer's accepted answer."""
    from ...core.media.bridge_video import VideoBridgeAnswer, video_pair_passthrough_compatible
    from ...core.media.video_conversion import jpeg_size_transcode_required
    from .video_media_leg import video_leg
    if source_side not in {"left", "right"}:
        raise ValueError("Invalid source video side")
    destination_side = "right" if source_side == "left" else "left"
    source_state = video_leg(getattr(relay, f"{source_side}_stream"))
    accepted_source = source_state.peer
    remote_video = dialog.video_format
    source_video = (
        sdp.video_answer_contract(invite.video_format, remote_video)
        if invite.video_format is not None and remote_video is not None
        else None
    )
    if (source_video is not None and source_video.encoding == "JPEG"
            and source_video.image_attributes is None
            and invite.answer_video_format is not None):
        # A legacy answer on the other dialog cannot erase this receiver's
        # independently negotiated image limits.
        source_video = replace(source_video,
                               image_attributes=invite.answer_video_format.image_attributes)
    source_directional = (
        sdp.video_offer_answer_directional(invite.video_format, source_video)
        if invite.video_format is not None and source_video is not None
        else None
    )
    exact_passthrough = bool(
        remote_video is not None
        and source_video is not None
        and source_directional is not None
        and dialog.remote_video_rtp_port > 0
        and video_pair_passthrough_compatible(
            source_directional.recv, dialog.send_video_format,
            dialog.recv_video_format, source_directional.send,
        )
    )
    if enable_transcoding and remote_video is not None:
        try:
            resize = jpeg_size_transcode_required(invite.recv_video_format, dialog.send_video_format) or (
                jpeg_size_transcode_required(dialog.recv_video_format, invite.send_video_format))
        except (RuntimeError, ValueError) as error:
            _LOGGER.debug("SIP video size negotiation refused call_id=%s: %s", invite.call_id, error)
            return None
        if resize:
            exact_passthrough = False
    if exact_passthrough:
        assert source_video is not None
        assert source_directional is not None
        getattr(relay, source_side).video_format = source_directional.send
        getattr(relay, source_side).local_video_format = source_directional.recv
        getattr(relay, source_side).recv_formats = source_directional.recv_accept
        getattr(relay, source_side).send_formats = source_directional.send_accept
        candidate = negotiated_video_rtp_peer(dialog)
        if relay.started:
            relay.reconfigure_peer(destination_side, candidate)
        else:
            setattr(relay, destination_side, video_leg(getattr(relay, f"{destination_side}_stream")).retained_peer(candidate))
        if enable_transcoding and codecs is not None:
            relay.configure_transcoding(codecs, invite.call_id)
    elif (
        enable_transcoding
        and codecs is not None
        and remote_video is not None
        and invite.answer_video_format is not None
        and dialog.remote_video_rtp_port > 0
    ):
        source_video = invite.answer_video_format
        getattr(relay, source_side).video_format = invite.send_video_format
        getattr(relay, source_side).local_video_format = invite.recv_video_format
        getattr(relay, source_side).recv_formats = invite.recv_video_formats
        getattr(relay, source_side).send_formats = invite.send_video_formats
        candidate = negotiated_video_rtp_peer(dialog)
        if relay.started:
            relay.reconfigure_peer(destination_side, candidate)
        else:
            setattr(relay, destination_side, video_leg(getattr(relay, f"{destination_side}_stream")).retained_peer(candidate))
        try:
            relay.configure_transcoding(codecs, invite.call_id)
        except (RuntimeError, ValueError) as error:
            _LOGGER.debug("SIP video conversion unavailable call_id=%s: %s", invite.call_id, error)
            return None
        if not relay.transcoding:
            return None
    else:
        return None

    assert invite.video_format is not None and source_video is not None and remote_video is not None
    answer_direction = sdp.constrained_video_direction(
        invite.video_format.direction,
        allow_send=(
            sdp.remote_can_send(remote_video)
            and not invite.remote_video_connection_held
        ),
        allow_receive=sdp.remote_can_receive(
            remote_video,
            connection_held=dialog.remote_video_connection_held,
        ),
    )
    # VideoRtpPeer describes the remote endpoint. Once the source answer is
    # selected, retain the inverse of that answer direction in the relay so a
    # later offer can determine whether the source dialog already satisfies
    # the requested paths or really needs a re-INVITE.
    if accepted_source is None:
        getattr(relay, source_side).video_format = replace(
            getattr(relay, source_side).video_format,
            direction=sdp.local_direction_for_remote(answer_direction),
        )
    else:
        setattr(relay, source_side, source_state.retained_peer(accepted_source))
    return VideoBridgeAnswer(
        video_format=source_video,
        direction=answer_direction,
    )
