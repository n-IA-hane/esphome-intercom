# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Offer and settle a direction-only hold on an existing SIP participation."""

from ...core import sdp
from .sip_endpoint import PreparedEndpointVideoReinvite, SipEndpointManager


def direction_offer(body, directions):
    """Keep codecs, ports and session attributes, overriding active media directions."""
    streams = dict(zip(("audio", "video"), directions, strict=True))
    lines = []
    direction = None
    for line in body.splitlines():
        if line.startswith("m="):
            if direction:
                lines.append("a=" + direction)
            kind, port, *_ = line[2:].split()
            direction = streams.get(kind) if port != "0" else None
        if direction and line in {"a=inactive", "a=sendrecv", "a=sendonly", "a=recvonly"}:
            continue
        lines.append(line)
    if direction:
        lines.append("a=" + direction)
    return "\r\n".join(lines) + "\r\n"


async def prepare_hold_offer(peer, server, resume):
    """Resolve the current UAC or UAS once, keeping the complete accepted answer."""
    if peer.dialog is not None:
        owner = peer.dialog
        wire_id = None
        previous = owner.dialog
        if previous is None:
            raise RuntimeError("The SIP dialog has ended")
        body = previous.local_sdp_body
    else:
        wire_id = peer.sip_call_id or peer.leg_id
        owner = server.dialog_owner(wire_id) if isinstance(server, SipEndpointManager) else server
        active = owner.active_dialogs.get(wire_id) if owner is not None else None
        if active is None or active.invite is None:
            raise RuntimeError("The SIP dialog has ended")
        previous = active.invite
        body = active.local_sdp_body or active.answer_sdp
    video = sdp.parse_video_sdp(body)
    original = (str(sdp.parse_sdp(body)["direction"]), str(video["direction"]) if video else "inactive")
    directions = resume or ("inactive", "inactive")
    template = direction_offer(body, directions)
    # A mapped SDP port can differ from the permanent local socket.
    video_port = int(video["media_port"]) if video else 0
    if wire_id is None and video_port:
        video_port = previous.local_video_rtp_port
    options = dict(offer_template=template, session_refresh=True,
        local_video_rtp_port=video_port,
        video_direction=directions[1], video_formats=tuple(sdp.offered_video_formats(template)))
    if wire_id is None:
        result = await owner.async_prepare_local_offer(expected_dialog=previous, **options)
    else:
        result = await owner.async_prepare_local_offer(wire_id, expected_invite=previous, **options)
    if result.candidate is None:
        raise RuntimeError(f"SIP media change declined ({result.sip_status or result.status})")
    return PreparedEndpointVideoReinvite(owner, wire_id, previous, result.candidate,
        previous_video_direction=original[1], previous_local_sdp=body), original
