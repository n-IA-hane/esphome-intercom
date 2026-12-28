# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Shared SIP B2BUA bridge primitives."""

from __future__ import annotations

from .relay_codecs import RelayCodecs

from ...drivers.sip import calls as sip_calls



from dataclasses import replace
import logging

from ...core.trace import call_progress

from ...core import sdp
from ...core.media.bridge_video import VideoBridgeAnswer, video_pair_passthrough_compatible
from ...core.sdp import remote_can_receive, remote_can_send
from ...drivers.sip.sip_client import SipDialog
from ...drivers.sip.sip_listener import SipInvite
from ...core.media.rtp_peer import VideoRtpPeer
from ...drivers.sip.bridge_contract import invite_video_rtp_peer, negotiated_video_rtp_peer
from ...drivers.sip.sip_video_relay import SipVideoRtpRelay


_LOGGER = logging.getLogger(__name__)


def _call_generation(hass, call_id):
    from ..runtime.entry import call_projection

    registry = call_projection(hass)
    session = registry.get_session(call_id) if registry is not None else None
    return session.generation if session is not None else 0


def acquire_leg_video(hass, call_id, leg_id):
    """Reserve video once for the exact leg, including a not-yet-published leg."""
    from .media_ports import acquire_media_stream, attach_leg_media, reserve_sip_video_media
    from ..runtime.entry import require_runtime_data

    registry = require_runtime_data(hass).sip
    media = registry.get_leg_media(call_id, leg_id)
    if media is not None and media.video is not None:
        if media.closed or media.video.closed:
            raise RuntimeError("The video signaling leg has ended")
        return media.video
    inbound_media = media.audio.stream.inbound_media if media and getattr(media.audio, "stream", None) else None
    # An initial INVITE can already own a bound pair before the first WS or
    # bridge attaches. Promote that exact pair instead of reserving a new one.
    candidates = []
    client = sip_calls.sip_client_for(registry, leg_id)
    client_leg = sip_calls.client_leg_for(registry, client, call_id=call_id)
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
            browser = str(item.get("video_leg_id", "")).startswith("browser:")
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
        if inbound_media is not None:
            inbound_media.bind_video(stream)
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
        if inbound_media is not None:
            inbound_media.bind_video(stream)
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
    from ..runtime.entry import require_runtime_data
    registry = require_runtime_data(hass).sip
    browser = registry.resource_for(call_id, "browser_source")
    if browser is not None:
        return f"local:{browser.call.caller_endpoint_id}"
    client = sip_calls.source_sip_client_for(registry, call_id)
    leg = sip_calls.client_leg_for(registry, client, call_id=call_id)
    if client is not None and leg is None:
        raise RuntimeError("The source signaling leg has ended")
    return leg.leg_id if leg is not None else invite.call_id


async def async_prepare_invite_pair_video(hass, left_invite, right_invite, *, enable_transcoding=False,
                                          left_peer: VideoRtpPeer | None = None,
                                          right_peer: VideoRtpPeer | None = None,
                                          call_id=None, left_leg_id=None, right_leg_id=None,
                                          source_unanswered=False):
    """Negotiate relay media for two offers using the common video contracts."""
    call_id = call_id or left_invite.call_id
    generation = _call_generation(hass, call_id)
    if left_invite.video_format is None or right_invite.video_format is None:
        if video := left_invite.video_format or right_invite.video_format:
            call_progress(_LOGGER, generation, "Video relay unavailable | %s has no video stream | Other peer uses %s",
                          "Destination" if left_invite.video_format else "Source", video.encoding)
        return None, None, None
    direct = ()
    if (source_unanswered and left_peer is None and isinstance(left_invite, SipInvite)
            and left_invite.video_offer_alternatives):
        from ...core.media.bridge_video import direct_answer_formats

        opposite = right_peer or negotiated_video_rtp_peer(right_invite)
        direct = direct_answer_formats(left_invite, opposite)
        if direct:
            primary = direct[0]
            left_invite = replace(left_invite, video_format=primary.send,
                local_video_format=primary.recv, video_answer_format=primary.answer_format,
                recv_video_formats=tuple(item.recv for item in direct),
                send_video_formats=tuple(item.send for item in direct))
    compatible = bool(direct) or video_pair_passthrough_compatible(
        left_invite.recv_video_format, right_invite.send_video_format,
        right_invite.recv_video_format, left_invite.send_video_format,
    )
    if not compatible and not enable_transcoding:
        call_progress(_LOGGER, generation,
            "Video relay unavailable | Incompatible codecs or profiles, transcoding disabled | Source %s, destination %s",
            left_invite.video_format.encoding, right_invite.video_format.encoding)
        return None, None, None
    left_stream = acquire_leg_video(hass, call_id, left_leg_id or _source_video_leg_id(hass, call_id, left_invite))
    right_stream = acquire_leg_video(hass, call_id, right_leg_id or right_invite.call_id)
    relay = None
    try:
        relay = SipVideoRtpRelay(left=left_peer if left_peer is not None else invite_video_rtp_peer(left_invite),
            right=right_peer if right_peer is not None else invite_video_rtp_peer(right_invite),
            left_stream=left_stream, right_stream=right_stream)
        relay.call_generation = generation
        if enable_transcoding:
            relay.configure_transcoding(RelayCodecs(hass), left_invite.call_id)
        answers = []
        for invite, current, peer in ((left_invite, relay.left, relay.right),
                                      (right_invite, relay.right, relay.left)):
            direction = sdp.constrained_video_direction(current.video_format.direction,
                allow_send=remote_can_send(peer.video_format) and not current.connection_held,
                allow_receive=remote_can_receive(peer.video_format, connection_held=peer.connection_held))
            answer = invite.answer_video_format
            if direct and current is relay.left:
                answers.append(VideoBridgeAnswer(answer, direction, alternatives=direct[1:]))
                continue
            if compatible:
                # The other decoder's receive constraints apply to the encoded
                # stream this endpoint will send us. Its offer describes the reverse path.
                answer = replace(answer, max_framerate=peer.send_format.max_framerate)
            answers.append(VideoBridgeAnswer(answer, direction))
        from ...drivers.sip.video_media_leg import video_leg
        for index, (side, stream) in enumerate((("left", left_stream), ("right", right_stream))):
            peer = getattr(relay, side)
            if (left_peer if index == 0 else right_peer) is not None:
                # An explicit candidate belongs to a staged accepted revision
                # of this leg. Retain its RTP identity, not its old SDP fields.
                setattr(relay, side, video_leg(stream).retained_peer(peer))
                continue
            if video_leg(stream).peer is None:
                remote_direction = sdp.local_direction_for_remote(answers[index].direction)
                peer.video_format = replace(peer.video_format, direction=remote_direction)
                if direct and index == 0:
                    peer.local_video_format = replace(peer.recv_format, direction=remote_direction)
                    peer.recv_formats = tuple(replace(fmt, direction=remote_direction) for fmt in peer.recv_formats)
                    peer.send_formats = tuple(replace(fmt, direction=remote_direction) for fmt in peer.send_formats)
            else:
                # A new consumer cannot narrow the already accepted SDP of
                # its signaling leg. Forwarding intersects the two peers.
                setattr(relay, side, video_leg(stream).retained_peer(video_leg(stream).peer))
        if all(answer.direction == "inactive" for answer in answers):
            call_progress(_LOGGER, generation,
                "Video relay inactive | No compatible direction | Source %s %s, destination %s %s",
                left_invite.video_format.encoding, left_invite.video_format.direction,
                right_invite.video_format.encoding, right_invite.video_format.direction)
        return relay, answers[0], answers[1]
    except BaseException:
        if relay is not None:
            from ...core.task_cleanup import run_cleanup
            await run_cleanup(relay.stop, name="voip-pickup-video-rollback")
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
    relay = SipVideoRtpRelay.for_pending_peer(
        negotiated_video_rtp_peer(invite), remote_host, source_stream=source_stream,
        destination_stream=destination_stream, source_side=source_side,
    )
    relay.call_generation = _call_generation(hass, call_id)
    return relay


def acquire_leg_audio(hass, contract, local_port, *, call_id=None, leg_id=None,
                      reservation=None, client=None, sender=None):
    """Resolve one SIP leg at allocation; connections never take its sockets."""
    from .media_ports import acquire_audio_leg, acquire_client_audio
    from .media_ports import attach_leg_media
    from ...drivers.sip.audio_contract import audio_contract_from_negotiated
    from ..runtime.entry import call_runtime_artifacts as call_registry
    session_id = call_id or contract.call_id
    registry = call_registry(hass)
    if client is not None:
        client_leg = sip_calls.client_leg_for(registry, client, call_id=session_id)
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
    contract = audio_contract_from_negotiated(contract) if not hasattr(contract, "source_host") else contract
    owner = acquire_audio_leg(hass, contract, local_port, reservation=reservation, sender=sender)
    attach_leg_media(hass, session_id, identity, "audio", owner)
    return owner
