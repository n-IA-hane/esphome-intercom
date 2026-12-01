"""Shared SIP B2BUA bridge primitives."""

from __future__ import annotations

from .peer_media_profile import legacy_pcm_compatibility

from collections.abc import Callable as Callable
from dataclasses import dataclass, replace
import logging
from pathlib import Path as Path
from typing import Any

from .core import sdp
from .core.sdp import remote_can_receive, remote_can_send
from .sip_client import SipCallClient, SipDialog
from .sip_listener import SipInvite
from .sip_rtp_bridge import RtpPeer, SipRtpRelay
from .video_transcoder import jpeg_size_transcode_required
from .sip_video_relay import (
    SipVideoRtpRelay,
    VideoRtpPeer,
)


_LOGGER = logging.getLogger(__name__)


def bridge_source_audio(invite: SipInvite, destination: SipDialog) -> SipInvite:
    """Adapt SIP values to the pure bridge plan; signaling still owns commit."""
    from .core.media.bridge import plan_caller_audio

    plan = plan_caller_audio(invite.remote_sdp,
        sdp.RtpPcmDirection(invite.send_format, invite.recv_format, invite.recv_formats, invite.send_formats),
        sdp.RtpPcmDirection(destination.send_format, destination.recv_format),
        frozen=invite.initial_response_sent, codec_policy=invite.codec_policy,
        send_capabilities=invite.local_send_capabilities,
        receive_capabilities=invite.local_recv_capabilities,
        capabilities=invite.local_audio_capabilities, compatibility=legacy_pcm_compatibility(invite.peer_profile == "dahua"))
    if (plan.caller.send == invite.send_format and plan.caller.recv == invite.recv_format
            and plan.caller.recv_formats == invite.recv_formats and plan.caller.send_formats == invite.send_formats):
        return invite
    return replace(invite, send_format=plan.caller.send, recv_format=plan.caller.recv,
                   recv_formats=plan.caller.recv_formats, send_formats=plan.caller.send_formats,
                   dtmf_direction=plan.caller.dtmf_direction or invite.dtmf_direction)


@dataclass(frozen=True, slots=True)
class VideoBridgeAnswer:
    """Video contract that can be committed to the inbound answer."""

    video_format: sdp.RtpVideoFormat
    direction: str


async def async_start_sip_bridge_media(
    relay: SipRtpRelay,
) -> bool:
    """Start bridge media and report whether H.264 needs a decoder refresh."""

    await relay.start()
    video_relay = relay.video_relay
    if (
        video_relay is None
        or not video_relay.transcodes_from("right")
        or video_relay.right.recv_format.encoding != "H264"
    ):
        return False
    return not video_relay.arm_keyframe_request("right")


async def async_request_sip_bridge_keyframe(
    client: SipCallClient,
) -> None:
    """Request one standards-based decoder refresh after answer commit."""

    if not await client.request_video_keyframe():
        _LOGGER.info(
            "SIP peer did not accept RFC 5168 keyframe request call_id=%s",
            client.dialog_ids.call_id,
        )


def video_bridge_offer_formats(
    source_send: sdp.RtpVideoFormat,
    *,
    source_receive: sdp.RtpVideoFormat | None = None,
    enable_transcoding: bool,
    target_codec: str | None = None,
) -> tuple[sdp.RtpVideoFormat, ...]:
    """Offer what the source can receive, with bounded transcoding fallbacks."""

    source = source_receive or source_send
    # This offer's receive recommendation constrains the opposite camera.
    # The original receiver is source_send, independently of local caller RX.
    source = replace(source, max_framerate=source_send.max_framerate)
    if source.encoding == "JPEG" and source.image_attributes is not None:
        attributes = source.image_attributes
        if attributes.send is None and attributes.recv is None:
            source = replace(source, image_attributes=(
                sdp.ANY_IMAGE_ATTRIBUTES if enable_transcoding else None))
    if target_codec == "":
        return ()

    if not enable_transcoding:
        if source_send.encoding != source.encoding:
            return ()
        return (source,)
    normalized_target = str(target_codec or "").strip().upper()
    if normalized_target in {"H264", "JPEG"}:
        target_profile = "RTP/AVP"
        if normalized_target == source.encoding:
            return (
                replace(
                    source,
                    transport_profile=target_profile,
                    rtcp_feedback=(),
                ),
            )
        candidate = sdp.video_offer_formats_for_target_codec(normalized_target)[0]
        return (
            replace(
                candidate,
                direction=source.direction,
                transport_profile=target_profile,
                rtcp_feedback=(),
                max_framerate=source.max_framerate,
            ),
        )

    formats = [source]
    used_payloads = {int(source.payload_type)}
    candidates = (
        sdp.CONSTRAINED_BASELINE_H264_FORMAT,
        sdp.DEFAULT_VIDEO_FORMATS[3],
    )
    for candidate in candidates:
        if candidate.encoding == source.encoding and (
            candidate.encoding != "H264"
            or candidate.profile_level_id == source.profile_level_id
        ):
            continue
        payload_type = int(candidate.payload_type)
        if payload_type in used_payloads:
            payload_type = next(
                item for item in range(96, 128) if item not in used_payloads
            )
        used_payloads.add(payload_type)
        formats.append(
            replace(
                candidate,
                payload_type=payload_type,
                direction=source.direction,
                transport_profile=source.transport_profile,
                rtcp_feedback=(
                    candidate.rtcp_feedback
                    if source.transport_profile == "RTP/AVPF"
                    else ()
                ),
                max_framerate=source.max_framerate,
            )
        )
    return tuple(formats)


def _video_pair_passthrough_compatible(left_recv, right_send, right_recv, left_send):
    """Require compatible wire formats for each direction of the bridge."""
    return (
        sdp.video_formats_passthrough_compatible(left_recv, right_send)
        and sdp.video_formats_passthrough_compatible(right_recv, left_send)
    )


def acquire_leg_video(hass, call_id, leg_id):
    """Reserve video once for the exact leg, including a not-yet-published leg."""
    from .media_ports import acquire_media_stream, attach_leg_media, reserve_sip_video_media
    from .runtime_data import require_runtime_data

    registry = require_runtime_data(hass).sip
    media = registry.get_leg_media(call_id, leg_id)
    if media is not None and media.video is not None:
        if media.closed or media.video.closed:
            raise RuntimeError("The video signaling leg has ended")
        return media.video
    # An initial INVITE can already own a bound pair before the first WS or
    # bridge attaches. Promote that exact pair instead of reserving a new one.
    candidates = []
    client = registry.sip_client_for(leg_id)
    client_leg = registry.client_leg_for(client, call_id=call_id)
    if client_leg is None or client_leg.leg_id != leg_id:
        client = None
    if client is not None:
        port = int(getattr(client, "local_video_rtp_port", 0) or 0)
        # A negotiated m=0 withdraws the stream from SDP, not the pair already
        # owned by this signaling leg. Promote the initial bound allocation.
        if not port and client.video_rtp_socket is not None:
            port = int(client.video_rtp_socket.getsockname()[1])
        candidates.append((client, port, getattr(client, "media_reservation", None),
            getattr(client, "video_rtp_socket", None), getattr(client, "video_rtcp_socket", None)))
    if leg_id == call_id or leg_id.startswith("browser:"):
        for name in ("softphone_media", "preanswered"):
            item = registry.resource_for(call_id, name)
            if not isinstance(item, dict):
                continue
            browser = bool(item.get("gateway_video") or str(item.get("video_leg_id", "")).startswith("browser:"))
            if browser != leg_id.startswith("browser:"):
                continue
            if browser and leg_id != f"browser:{item.get('endpoint_id')}":
                continue
            candidates.append((item, int(item.get("local_video_rtp_port") or 0),
                item.get("video_rtp_reservation") or item.get("rtp_reservation"),
                item.get("video_rtp_socket"), item.get("video_rtcp_socket")))
    for owner, port, reservation, rtp_socket, rtcp_socket in candidates:
        if not port:
            continue
        stream = acquire_media_stream(hass, port, reservation=reservation,
            rtp_socket=rtp_socket, rtcp_socket=rtcp_socket)
        attach_leg_media(hass, call_id, leg_id, "video", stream)
        if isinstance(owner, dict):
            owner["video_stream"] = stream
        else:
            owner.video_stream = stream
        return stream
    reservation, rtp_socket, rtcp_socket = reserve_sip_video_media(hass, video_only=True)
    stream = None
    try:
        stream = acquire_media_stream(hass, reservation.ports[0], reservation=reservation,
            rtp_socket=rtp_socket, rtcp_socket=rtcp_socket)
        attach_leg_media(hass, call_id, leg_id, "video", stream)
        if client is not None:
            client.video_stream = stream
            client.video_rtp_socket, client.video_rtcp_socket = stream.rtp_socket, stream.rtcp_socket
        return stream
    except BaseException:
        if stream is not None:
            stream.discard_unstarted()
        else:
            rtp_socket.close()
            rtcp_socket.close()
        raise
    finally:
        # The stream's independent lease now owns the port for the leg's life.
        reservation.release()


def _source_video_leg_id(hass, call_id, invite):
    """Resolve the actual source endpoint rather than its logical call label."""
    from .runtime_data import require_runtime_data
    registry = require_runtime_data(hass).sip
    browser = registry.resource_for(call_id, "browser_source")
    if browser is not None:
        return f"local:{browser.call.caller_endpoint_id}"
    client = registry.source_sip_client_for(call_id)
    leg = registry.client_leg_for(client, call_id=call_id)
    if client is not None and leg is None:
        raise RuntimeError("The source signaling leg has ended")
    return leg.leg_id if leg is not None else invite.call_id


async def async_prepare_invite_pair_video(hass, left_invite, right_invite, *, enable_transcoding=False,
                                          left_peer: VideoRtpPeer | None = None,
                                          right_peer: VideoRtpPeer | None = None,
                                          call_id=None, left_leg_id=None, right_leg_id=None):
    """Negotiate relay media for two offers using the common video contracts."""
    if left_invite.video_format is None or right_invite.video_format is None:
        return None, None, None
    compatible = _video_pair_passthrough_compatible(
        left_invite.recv_video_format, right_invite.send_video_format,
        right_invite.recv_video_format, left_invite.send_video_format,
    )
    if not compatible and not enable_transcoding:
        return None, None, None
    call_id = call_id or left_invite.call_id
    left_stream = acquire_leg_video(hass, call_id, left_leg_id or _source_video_leg_id(hass, call_id, left_invite))
    right_stream = acquire_leg_video(hass, call_id, right_leg_id or right_invite.call_id)
    relay = None
    try:
        relay = SipVideoRtpRelay(left=left_peer if left_peer is not None else invite_video_rtp_peer(left_invite),
            right=right_peer if right_peer is not None else invite_video_rtp_peer(right_invite),
            left_stream=left_stream, right_stream=right_stream)
        if enable_transcoding:
            relay.configure_transcoding(hass, left_invite.call_id)
        answers = []
        for invite, current, peer in ((left_invite, relay.left, relay.right),
                                      (right_invite, relay.right, relay.left)):
            direction = sdp.constrained_video_direction(current.video_format.direction,
                allow_send=remote_can_send(peer.video_format) and not current.connection_held,
                allow_receive=remote_can_receive(peer.video_format, connection_held=peer.connection_held))
            answers.append(VideoBridgeAnswer(invite.answer_video_format, direction))
        from .video_media_leg import video_leg
        for index, (side, stream) in enumerate((("left", left_stream), ("right", right_stream))):
            peer = getattr(relay, side)
            if (left_peer if index == 0 else right_peer) is not None:
                # An explicit candidate belongs to a staged accepted revision
                # of this leg. Retain its RTP identity, not its old SDP fields.
                setattr(relay, side, video_leg(stream).retained_peer(peer))
                continue
            if video_leg(stream).peer is None:
                peer.video_format = replace(peer.video_format,
                    direction=sdp.local_direction_for_remote(answers[index].direction))
            else:
                # A new consumer cannot narrow the already accepted SDP of
                # its signaling leg. Forwarding intersects the two peers.
                setattr(relay, side, video_leg(stream).retained_peer(video_leg(stream).peer))
        return relay, answers[0], answers[1]
    except BaseException:
        if relay is not None:
            from .session_cleanup import async_wait_for_cleanup
            import asyncio
            await async_wait_for_cleanup(asyncio.create_task(relay.stop(), name="voip-pickup-video-rollback"))
        raise


def prepare_pending_video_connection(
    hass,
    invite: SipInvite | SipDialog,
    *,
    remote_host: str,
    destination_leg_id: str,
    source_leg_id: str | None = None,
    call_id: str | None = None,
    source_side: str = "left",
) -> SipVideoRtpRelay:
    """Build a reserved video branch before its outbound answer arrives."""

    if invite.video_format is None:
        raise ValueError("cannot fork video for an audio-only INVITE")
    call_id = call_id or invite.call_id
    if source_side not in {"left", "right"}:
        raise ValueError("Invalid source video side")
    source_stream = acquire_leg_video(hass, call_id, source_leg_id or _source_video_leg_id(hass, call_id, invite))
    destination_stream = acquire_leg_video(hass, call_id, destination_leg_id)
    source_peer = negotiated_video_rtp_peer(invite)
    pending_peer = VideoRtpPeer(
            host=str(remote_host),
            port=0,
            rtcp_host=str(remote_host),
            rtcp_port=0,
            video_format=invite.video_format,
            local_video_format=invite.video_format,
            signaling_host=str(remote_host),
        )
    return SipVideoRtpRelay(
        left=source_peer if source_side == "left" else pending_peer,
        right=pending_peer if source_side == "left" else source_peer,
        left_stream=source_stream if source_side == "left" else destination_stream,
        right_stream=destination_stream if source_side == "left" else source_stream,
    )


def configure_answered_invite_video_relay(
    invite: SipInvite | SipDialog,
    dialog: SipInvite | SipDialog,
    relay: SipVideoRtpRelay,
    *,
    hass: Any | None = None,
    enable_transcoding: bool = False,
    source_side: str = "left",
) -> VideoBridgeAnswer | None:
    """Select a compatible accepted contract before activating its consumer."""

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
        and _video_pair_passthrough_compatible(
            source_directional.recv, dialog.send_video_format,
            dialog.recv_video_format, source_directional.send,
        )
    )
    if enable_transcoding and remote_video is not None:
        try:
            resize = jpeg_size_transcode_required(invite.recv_video_format, dialog.send_video_format) or (
                jpeg_size_transcode_required(dialog.recv_video_format, invite.send_video_format))
        except (RuntimeError, ValueError):
            return None
        if resize:
            exact_passthrough = False
    if exact_passthrough:
        assert source_video is not None
        assert source_directional is not None
        getattr(relay, source_side).video_format = source_directional.send
        getattr(relay, source_side).local_video_format = source_directional.recv
        candidate = negotiated_video_rtp_peer(dialog)
        if relay.started:
            relay.reconfigure_peer(destination_side, candidate)
        else:
            setattr(relay, destination_side, video_leg(getattr(relay, f"{destination_side}_stream")).retained_peer(candidate))
        if enable_transcoding and hass is not None:
            relay.configure_transcoding(hass, invite.call_id)
    elif (
        enable_transcoding
        and hass is not None
        and remote_video is not None
        and invite.answer_video_format is not None
        and dialog.remote_video_rtp_port > 0
    ):
        source_video = invite.answer_video_format
        getattr(relay, source_side).video_format = invite.send_video_format
        getattr(relay, source_side).local_video_format = invite.recv_video_format
        candidate = negotiated_video_rtp_peer(dialog)
        if relay.started:
            relay.reconfigure_peer(destination_side, candidate)
        else:
            setattr(relay, destination_side, video_leg(getattr(relay, f"{destination_side}_stream")).retained_peer(candidate))
        try:
            relay.configure_transcoding(hass, invite.call_id)
        except (RuntimeError, ValueError):
            return None
        if not relay.transcoding:
            return None
    else:
        return None

    assert source_video is not None
    assert remote_video is not None
    answer_direction = sdp.constrained_video_direction(
        invite.video_format.direction,
        allow_send=(
            remote_can_send(remote_video)
            and not invite.remote_video_connection_held
        ),
        allow_receive=remote_can_receive(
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


def invite_rtp_peer(
    invite: SipInvite,
) -> RtpPeer:
    """Materialize the inbound media contract chosen by the negotiation engine."""

    dtmf = invite.recv_dtmf_format
    send_dtmf = invite.send_dtmf_format
    updated = RtpPeer(
        rtcp_host=invite.remote_audio_rtcp_host,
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
        signaling_host=invite.source_host,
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
        signaling_host=invite.source_host,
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
        signaling_host=dialog.signaling_host or dialog.remote_host,
        connection_held=dialog.remote_video_connection_held,
    )



def negotiated_audio_rtp_peer(contract) -> RtpPeer:
    """Project a negotiated UAC dialog or an inbound/application source."""
    return dialog_rtp_peer(contract) if isinstance(contract, SipDialog) else invite_rtp_peer(contract)


def negotiated_video_rtp_peer(contract) -> VideoRtpPeer:
    """Keep signaling-source admission specific to the actual SIP type."""
    return dialog_video_rtp_peer(contract) if isinstance(contract, SipDialog) else invite_video_rtp_peer(contract)


def acquire_leg_audio(hass, contract, local_port, *, call_id=None, leg_id=None,
                      reservation=None, client=None, sender=None):
    """Resolve one SIP leg at allocation; connections never take its sockets."""
    from .audio_media_leg import acquire_audio_leg, acquire_client_audio
    from .media_ports import attach_leg_media
    from .local_call_media import LocalAudioContract
    from .endpoint_lifecycle import call_registry
    session_id = call_id or contract.call_id
    registry = call_registry(hass)
    if client is not None:
        client_leg = registry.client_leg_for(client, call_id=session_id)
        if client_leg is None:
            raise RuntimeError("The SIP client has no current signaling leg")
        identity = client_leg.leg_id
    else:
        identity = leg_id or contract.call_id
    existing = registry.get_leg_media(session_id, identity)
    if existing is not None and existing.audio is not None and not existing.audio.closed:
        if client is not None:
            client.audio_media = existing.audio
        return existing.audio
    if client is not None:
        return acquire_client_audio(hass, client, call_id=call_id, contract=contract,
            local_port=local_port, reservation=reservation)
    contract = LocalAudioContract.from_dialog(contract) if not hasattr(contract, "source_host") else contract
    owner = acquire_audio_leg(hass, contract, local_port, reservation=reservation, sender=sender)
    attach_leg_media(hass, session_id, identity, "audio", owner)
    return owner


def build_invite_client_relay(*, hass, invite, client, source_relay_port, dest_relay_port,
                              source_reservation=None, destination_reservation=None,
                              debug=False, debug_capture=False, capture_directory=None):
    if client.dialog is None:
        raise ValueError("Cannot connect a SIP client without an accepted dialog")
    relay = SipRtpRelay(left_media=acquire_leg_audio(hass, invite, source_relay_port,
        reservation=source_reservation),
        right_media=acquire_leg_audio(hass, client.dialog, dest_relay_port,
            call_id=invite.call_id, client=client, reservation=destination_reservation),
        debug=debug, debug_capture=debug_capture, capture_directory=capture_directory,
        capture_name=f"{invite.call_id}_{client.dialog_ids.call_id}")
    relay.prepare_signaling(hass, invite.call_id, invite.call_id, client.dialog_ids.call_id)
    return relay
