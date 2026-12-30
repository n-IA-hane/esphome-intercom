# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Negotiate changed contracts on permanent retained SIP legs.

Routing alone never emits an offer. A source that adds/removes video or cannot
use the retained video contract prepares an ordinary in-dialog offer. Its full
accepted audio revision is always applied: staged with an unpublished connection,
or to the current permanent owner after an audio handoff already committed.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from ...core import sdp
from ...core.task_cleanup import async_wait_for_cleanup
from ...drivers.sip.retained_offer import PreparedLegNegotiation, _destination_invite, _finish_retained_offer
from ..runtime.entry import require_runtime_data
from .source_offer import compensate_source_media
from .sip_bridge import acquire_leg_video
from ...core.media.bridge_video import video_bridge_offer_formats

if TYPE_CHECKING:
    from ...pbx.call.session import CallLeg


def _source_target_direction(source):
    send = sdp.remote_can_send(source.video_format) and not source.remote_video_connection_held
    receive = sdp.remote_can_receive(source.video_format,
        connection_held=source.remote_video_connection_held)
    return "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"


def _video_compatible(source, target):
    return (sdp.video_formats_passthrough_compatible(source.recv_video_format, target.send_video_format)
        and sdp.video_formats_passthrough_compatible(target.recv_video_format, source.send_video_format))


def retained_source_video_formats(hass, media):
    """Read the exact permanent driver's admitted offer capabilities."""
    calls = require_runtime_data(hass).sip
    session = (calls.get_session(calls.resolve_session_id(media.owner_leg_id))
        or calls.get_session(media.session_call_id))
    leg = session.legs.get(media.owner_leg_id) if session is not None else None
    driver = leg.driver if leg is not None else None
    if driver is None:
        return ()
    driver.require_current()
    return tuple(getattr(driver, "admitted_video_formats", ()))


def retained_signaling_guard(hass, wire_id, *, client=None, provisional_candidate=None):
    from ...drivers.sip.bridge_signaling import retained_signaling_guard as capture_guard
    from ..runtime.entry import sip_endpoint_manager

    return capture_guard(require_runtime_data(hass).sip, lambda: sip_endpoint_manager(hass), wire_id,
        client=client, provisional_candidate=provisional_candidate)


def source_video_offer_direction(
    hass,
    invite,
    *,
    call_id: str,
    source_leg: CallLeg | None = None,
) -> str:
    """Plan an outbound offer from the retained peer's current intent.

    An application's inactive answer describes its current consumer. It must
    not erase the peer's last offered direction when a new recipient is dialed.
    This is only an offer plan: the accepted source contract is changed later
    by ``prepare_retained_source`` in the common media transaction.
    """
    from ...drivers.sip.bridge_signaling import source_offer_direction
    from ..runtime.entry import sip_endpoint_manager
    from .sip_bridge import _source_video_leg_id

    leg_id = source_leg.leg_id if source_leg is not None else _source_video_leg_id(hass, call_id, invite)
    return source_offer_direction(require_runtime_data(hass).sip, lambda: sip_endpoint_manager(hass),
        call_id, leg_id, invite, source_leg=source_leg)


async def prepare_retained_destination(hass, source_invite, target_client, *, session_call_id,
                                      apply_to_current=False):
    """Return a fully staged contract while keeping the existing dialog live."""
    from ..configuration.config import transport_config
    from ..configuration.const import CONF_VIDEO_TRANSCODING

    from ...drivers.sip.bridge_signaling import ConfirmedBridgePeer

    calls = require_runtime_data(hass).sip
    peer = ConfirmedBridgePeer.capture(calls, target_client)
    if peer is None or (previous := peer.current_contract()) is None:
        raise RuntimeError("The retained destination has no established media owner")
    leg, leg_id = peer.leg, peer.leg.leg_id
    owner = calls.get_leg_media(session_call_id, leg_id)
    if owner is None or owner.audio is None or owner.closed:
        raise RuntimeError("The retained destination has no established media owner")
    if previous.video_format is not None and owner.video is None:
        raise RuntimeError("The retained destination video has no permanent owner")
    session = calls.get_session(calls.resolve_session_id(leg_id))
    if session is None or not session.live:
        raise RuntimeError("The retained destination no longer has a live call")
    result = PreparedLegNegotiation(calls, partial(compensate_source_media, hass), target_client, owner, session_call_id,
        previous, previous, _destination_invite(previous, session_call_id), session, driver=leg.driver)
    result.validate()
    source_video = source_invite.video_format is not None
    target_video = previous.video_format is not None
    admitted_formats = target_client.admitted_video_formats
    if source_video and not target_video and not admitted_formats:
        # A different consumer cannot grant video which this destination leg
        # never admitted (for example, its account has video disabled). Initial
        # offer formats can be empty because the preceding peer was audio-only;
        # the leg's separately admitted policy still permits a new local offer.
        return result
    transcoding = bool(transport_config(hass).get(CONF_VIDEO_TRANSCODING, False))
    direction = _source_target_direction(source_invite) if source_video else "inactive"
    wants_send = direction in {"sendonly", "sendrecv"}
    wants_receive = direction in {"recvonly", "sendrecv"}
    current_direction = previous.local_video_direction
    needs_direction = (source_video and target_video and (
        wants_send and current_direction not in {"sendonly", "sendrecv"}
        or wants_receive and current_direction not in {"recvonly", "sendrecv"}))
    needs_codec = source_video and target_video and not transcoding and not _video_compatible(source_invite, previous)
    if source_video == target_video and not needs_direction and not needs_codec:
        return result
    stream = None
    if source_video:
        stream = acquire_leg_video(hass, session_call_id, leg_id)
        formats = video_bridge_offer_formats(source_invite.send_video_format,
            source_receive=source_invite.recv_video_format, enable_transcoding=transcoding)
        allowed = {fmt.encoding for fmt in (*admitted_formats,
            previous.send_video_format, previous.recv_video_format) if fmt is not None}
        formats = tuple(fmt for fmt in formats if fmt.encoding in allowed)
        port = stream.local_port
    else:
        formats = tuple(sdp.offered_video_formats(previous.local_sdp_body)) or tuple(
            value for value in (previous.send_video_format, previous.recv_video_format) if value is not None)
        port = 0
    if not formats:
        raise ValueError("The retained destination has no admissible video offer")

    return await _finish_retained_offer(result, apply_to_current=apply_to_current,
        local_video_rtp_port=port, video_formats=tuple(formats), video_direction=direction,
        media_sockets={"video": stream.rtp_socket, "video_rtcp": stream.rtcp_socket}
            if stream is not None and "video" not in target_client.media_endpoints else None)


async def prepare_retained_audio(hass, media):
    """Undo only a departing document's own hold on this exact SIP participant."""
    from ...drivers.sip.bridge_signaling import RetainedSourceDescription
    from ...drivers.ws.hold import DocumentHold
    from ..runtime.entry import sip_endpoint_manager

    if media.initial_offer:
        return None
    calls = require_runtime_data(hass).sip
    session = calls.get_session(media.session_call_id)
    if session is None:
        return None
    departure = next((leg for leg in session.legs.values()
        if leg.accepted_media is not None and leg.accepted_media.local_hold_requested), None)
    held = getattr(departure.driver, "local_hold", None) if departure is not None else None
    if not isinstance(held, DocumentHold) or held.peer_directions is None:
        return None
    relay = calls.resource_for(session.call_id, "relay")
    if relay is None or not relay.connected or relay.waiting.port_of(departure) is None:
        return None
    capture = RetainedSourceDescription.capture(calls, media.owner_leg_id, lambda: sip_endpoint_manager(hass))
    if (capture is None or capture.session is not session or capture.leg is departure
            or relay.waiting.port_of(capture.leg) is not media.audio_leg):
        return None
    result = PreparedLegNegotiation(calls, partial(compensate_source_media, hass),
        capture.client, capture.leg.media, session.call_id, capture.contract, capture.contract,
        media.invite, session, wire_id=capture.wire_id, source=media,
        endpoint=capture.endpoint, driver=capture.leg.driver)
    return await _finish_retained_offer(result, apply_to_current=False, resume_audio=held.peer_directions[0])


async def prepare_retained_source(hass, media, destination, *, apply_to_current=False,
                                  destination_formats=(), startup=None):
    """Recover a peer's admitted capability when a new consumer needs it.

    A browser's camera OFF can have limited the previous local answer. An
    accepted peer-authored sendonly/inactive offer remains authoritative;
    moving to a different recipient cannot expand that peer's intent.
    """
    from ..configuration.config import transport_config
    from ..configuration.const import CONF_VIDEO_TRANSCODING
    from ..runtime.entry import sip_endpoint_manager

    source = media.invite
    if getattr(media, "initial_offer", False) or media.owner_leg_id.startswith(("local:", "browser:")):
        return None
    admitted = retained_source_video_formats(hass, media)
    if source.video_format is None and not admitted:
        return None
    destination_send = destination.send_video_format
    destination_receive = destination.recv_video_format
    if destination.video_format is None:
        if source.video_format is not None:
            # Keep the accepted source format while the destination is being
            # recovered. Bootstrap capabilities are needed only when neither
            # leg has video; a declined target must not change a working peer.
            return None
        # A prospective peer's policy may permit video without a negotiated
        # stream yet. Use those capabilities only to make a real local offer;
        # no proposed format becomes a media contract before its SIP answer.
        permitted = {fmt.encoding for fmt in destination_formats}
        candidate = next((fmt for fmt in admitted if fmt.encoding in permitted), None)
        if candidate is None:
            return None
        destination_send = destination_receive = candidate
    calls = require_runtime_data(hass).sip
    wire_id, session_id = media.owner_leg_id, media.session_call_id
    owner = calls.get_leg_media(session_id, wire_id)
    from ...drivers.sip.bridge_signaling import RetainedSourceDescription
    capture = RetainedSourceDescription.capture(calls, wire_id, lambda: sip_endpoint_manager(hass))
    if capture is None:
        return None
    previous, peer_offer, client = capture.contract, capture.peer_offer, capture.client
    explicit = sdp.parse_video_sdp(peer_offer) if peer_offer else None
    if peer_offer and (explicit is None or not explicit["media_port"]):
        return None
    peer_direction = ("inactive" if explicit is not None and explicit["connection_held"]
        else str(explicit["direction"]) if explicit is not None else "sendrecv")
    destination_held = bool(destination.video_format is not None and destination.remote_video_connection_held)
    send = (peer_direction in {"recvonly", "sendrecv"}
        and sdp.remote_can_send(destination_send) and not destination_held)
    receive = (peer_direction in {"sendonly", "sendrecv"}
        and sdp.remote_can_receive(destination_receive,
            connection_held=destination_held))
    local_video = sdp.parse_video_sdp(capture.local_sdp)
    current_direction = str(local_video["direction"]) if local_video is not None else "inactive"
    needs_direction = (send and current_direction not in {"sendonly", "sendrecv"}
        or receive and current_direction not in {"recvonly", "sendrecv"})
    transcoding = bool(transport_config(hass).get(CONF_VIDEO_TRANSCODING, False))
    if (source.video_format is not None and not needs_direction
            and (transcoding or _video_compatible(source, destination))):
        return None
    if owner is None or owner.audio is not media.audio_leg:
        raise RuntimeError("The retained source has no complete permanent media owner")
    if source.video_format is not None and owner.video is None:
        raise RuntimeError("The retained source has no complete permanent media owner")
    session = capture.session
    result = PreparedLegNegotiation(calls, partial(compensate_source_media, hass), client, owner, session_id,
        previous, previous, source, session, wire_id=capture.wire_id, source=media,
        endpoint=capture.endpoint, driver=capture.leg.driver)
    result.validate()
    direction = "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"
    formats = video_bridge_offer_formats(destination_send,
        source_receive=destination_receive, enable_transcoding=transcoding)
    if source.video_format is None:
        allowed = {fmt.encoding for fmt in admitted}
        formats = tuple(fmt for fmt in formats if fmt.encoding in allowed)
    if not formats or direction == "inactive":
        return None
    created = owner.video is None
    stream = acquire_leg_video(hass, session_id, wire_id)

    try:
        if created and receive and startup is not None:
            startup.bind(stream)
        return await _finish_retained_offer(result, apply_to_current=apply_to_current,
            local_video_rtp_port=stream.local_port, video_formats=tuple(formats), video_direction=direction,
            **({"media_sockets": {"video": stream.rtp_socket, "video_rtcp": stream.rtcp_socket}}
                if client is not None and "video" not in client.media_endpoints else {}))
    finally:
        if created and result.prepared_sip is None:
            from ...drivers.sip.streams import discard_provisional_video
            await async_wait_for_cleanup(session.create_cleanup_task(
                discard_provisional_video(calls, session_id, wire_id, owner, stream),
                name="retained-source-video-discard"))
