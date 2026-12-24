# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Capture exact pending or confirmed SIP authority before a media connection changes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Unpack

from ...core import sdp
from ...pbx.call.phases import LegPhase
from . import calls as sip_calls
from .bridge_contract import ReceivedVideoOfferOptions, VideoOfferOptions, _source_video_offer_kwargs, dialog_video_rtp_peer
from .sip_endpoint import PreparedEndpointVideoReinvite
from .sip_listener import SipUdpEndpoint

if TYPE_CHECKING:
    from ...core.media.application_source import ApplicationCallSource
    from ...core.media.rtp_peer import VideoRtpPeer
    from ...core.sdp_types import RtpVideoFormat
    from ...pbx.call.session import CallLeg, CallSession
    from .sip_server_state import SipInvite
    from ...pbx.runtime.registry import CallRegistry
    from .sip_client import SipCallClient
    from .sip_client_types import SipDialog
    from .sip_endpoint import SipEndpointManager


def _listening_owner(listener: SipEndpointManager | SipUdpEndpoint | None, wire_id: str) -> SipUdpEndpoint | None:
    """Select a unique live dialog from a listener or its managed transport flows."""
    if listener is None:
        return None
    if isinstance(listener, SipUdpEndpoint):
        return listener if wire_id in listener.active_dialogs else None
    matches = tuple(endpoint for endpoint in listener._dialog_endpoints() if wire_id in endpoint.active_dialogs)
    return matches[0] if len(matches) == 1 else None


def retained_signaling_guard(
    calls: CallRegistry, listener: Callable[[], SipEndpointManager | None], wire_id: str, *,
    client: SipCallClient | None = None, provisional_candidate: SipDialog | None = None,
) -> Callable[[], None] | None:
    """Capture a live SIP revision independently of optional negotiation.

    A pending BYE can retain the dialog object and sockets until its response.
    Neither identity alone authorizes a new media connection during that gap.
    Early media instead requires an explicit, still-current candidate owned by
    the exact pending UAC leg and live session; a missing final dialog alone
    never authorizes it.
    Pending incoming offers and local WS participants have no retained SIP
    dialog; their existing answer/session guards remain responsible for them.
    """
    session = calls.get_session(calls.resolve_session_id(wire_id))
    leg = session.legs.get(wire_id) if session is not None else None
    if client is None:
        # A self-call has an incoming leg and a UAC with the same SIP wire
        # Call-ID. An exact incoming leg with no client must stay incoming;
        # a wire-id search would silently borrow its outgoing sibling.
        client = leg.dialog if leg is not None else sip_calls.sip_client_for(calls, wire_id)
    elif leg is not None and leg.dialog is not client:
        raise RuntimeError("The retained SIP client belongs to another participation")
    if client is not None:
        previous = client.dialog
        early_leg = (sip_calls.client_leg_for(calls, client)
            if provisional_candidate is not None else None)
        early_session = (calls.get_session(calls.resolve_session_id(early_leg.leg_id))
            if early_leg is not None else None)
        early_token = early_session.token if early_session is not None else None

        def validate_client() -> None:
            current = previous is not None and client.dialog is previous
            if provisional_candidate is not None:
                current = (previous is None and client.dialog is None
                    and provisional_candidate.call_id == client.dialog_ids.call_id
                    and wire_id in {provisional_candidate.call_id,
                        early_leg.leg_id if early_leg is not None else ""}
                    and client.early_dialogs.get(provisional_candidate.remote_tag) is provisional_candidate
                    and early_leg is not None and early_session is not None and early_token is not None
                    and early_session.owns(early_token)
                    and calls.get_session(early_session.call_id) is early_session
                    and early_session.legs.get(early_leg.leg_id) is early_leg
                    and sip_calls.client_leg_for(calls, client) is early_leg
                    and early_leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED})
            if (not current or getattr(client, "_closing", False) or getattr(client, "_closed", False)
                    or getattr(client, "_dialog_termination_task", None) is not None):
                raise RuntimeError("The retained SIP participant is closing or changed")
        validate_client()
        return validate_client
    if provisional_candidate is not None:
        raise RuntimeError("The provisional SIP participant has no current client")
    wire_id = (leg.sip_call_id or leg.leg_id) if leg is not None else wire_id
    endpoint = _listening_owner(listener(), wire_id)
    if endpoint is None:
        return None
    active = endpoint.active_dialogs[wire_id]
    initial = active.invite

    def validate() -> None:
        if (endpoint.active_dialogs.get(wire_id) is not active or active.invite is not initial
                or active.termination_task is not None):
            raise RuntimeError("The retained SIP participant is closing or changed")
    validate()
    return validate


def _source_proposal(options: VideoOfferOptions, description: str) -> VideoOfferOptions:
    video = sdp.parse_video_sdp(description) if description else None
    target_port = int(options.get("local_video_rtp_port") or 0)
    if video is not None and int(video["media_port"]) > 0 and target_port > 0 and int(video["media_port"]) != target_port:
        raise ValueError("An existing video leg cannot change its local RTP port")
    return _source_video_offer_kwargs(options, description)


async def prepare_retained_video(
    client: SipCallClient | None,
    incoming: Callable[[], tuple[SipEndpointManager | SipUdpEndpoint | None, str, str]],
    **options: Unpack[VideoOfferOptions],
) -> PreparedEndpointVideoReinvite | None:
    """Reserve this owner's complete outgoing offer and its compensation baseline."""
    if client is not None:
        previous = client.dialog
        if previous is None or previous.call_id != client.dialog_ids.call_id:
            return None
        candidate = await client.async_prepare_video_reinvite(expected_dialog=previous,
            **_source_proposal(options, previous.local_sdp_body))
        if candidate is None:
            return None
        prepared = PreparedEndpointVideoReinvite(client, None, previous, candidate)

        def client_description() -> str:
            return client.dialog.local_sdp_body if client.dialog is not None else ""

        local_description = client_description
    else:
        endpoint, wire_id, _uri = incoming()
        if endpoint is None:
            return None
        if isinstance(endpoint, SipUdpEndpoint):
            active = endpoint.active_dialogs.get(wire_id)
            if active is None or active.invite is None:
                return None
            initial = active.invite

            def received_description() -> str:
                dialog = endpoint.active_dialogs.get(wire_id)
                return (dialog.local_sdp_body or dialog.answer_sdp) if dialog is not None else ""

            local_description = received_description
            description = local_description()
            proposed = _source_proposal(options, description)
            if proposed.pop("media_sockets", None):
                raise ValueError("The listener already owns the media sockets for its dialog")
            received_options: ReceivedVideoOfferOptions = proposed
            accepted = await endpoint.async_prepare_video_reinvite(wire_id, **received_options)
            if accepted is None:
                return None
            video = sdp.parse_video_sdp(description) if description else None
            prepared = PreparedEndpointVideoReinvite(endpoint, wire_id, initial, accepted,
                previous_local_sdp=description, previous_video_direction=str(video["direction"]) if video else None)
        else:
            def managed_description() -> str:
                return endpoint.local_sdp_for_call(wire_id)

            local_description = managed_description
            managed = await endpoint.async_prepare_video_reinvite(wire_id, **_source_proposal(options, local_description()))
            if managed is None:
                return None
            prepared = managed
    prepared.video_offer_formats_for_restore = lambda formats: _source_video_offer_kwargs(
        {"video_formats": formats}, local_description())["video_formats"]
    return prepared


def source_offer_direction(
    calls: CallRegistry, listener: Callable[[], SipEndpointManager | None], call_id: str, leg_id: str,
    invite: SipInvite | ApplicationCallSource, *, source_leg: CallLeg | None,
) -> str:
    """Recover the last peer-authored direction on the admitted source after local hold."""
    # A local application may have answered with a zero video port. A
    # retained inbound leg still has the peer's most recent offer, even
    # before the next consumer allocates a video stream.
    if invite.video_format is None and source_leg is None:
        return "inactive"
    direction = invite.video_format.direction if invite.video_format is not None else "inactive"
    if source_leg is not None:
        session = calls.get_session(calls.resolve_session_id(call_id))
        if (
            session is None
            or not session.live
            or session.legs.get(source_leg.leg_id) is not source_leg
            or source_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
            or invite.call_id not in {source_leg.leg_id, source_leg.sip_call_id}
        ):
            raise RuntimeError("The retained video source participation changed")
        wire_id = source_leg.sip_call_id or source_leg.leg_id
        owner = calls.get_leg_media(call_id, source_leg.leg_id)
        client = source_leg.dialog
    else:
        wire_id = leg_id
        if wire_id.startswith(("local:", "browser:")):
            return direction
        owner = calls.get_leg_media(call_id, wire_id)
        client = sip_calls.sip_client_for(calls, wire_id)
    if owner is None or owner.closed or (owner.video is None and invite.video_format is not None):
        return direction
    if client is not None:
        peer_offer = client.dialog.peer_offer_sdp if client.dialog is not None else None
    else:
        manager = listener()
        peer_offer = manager.peer_offer_for_call(wire_id) if manager is not None else None
    if not peer_offer:
        return direction
    offered = sdp.parse_video_sdp(peer_offer)
    if offered is None or not offered["media_port"] or offered["connection_held"]:
        return "inactive"
    return str(offered["direction"])



@dataclass(frozen=True, slots=True)
class RetainedSourceDescription:
    """The actual peer offer and local answer on one confirmed, permanent SIP participant."""

    session: CallSession
    leg: CallLeg
    wire_id: str
    contract: SipInvite | SipDialog
    local_sdp: str
    peer_offer: bytes | None
    client: SipCallClient | None
    endpoint: SipUdpEndpoint | None = None

    @classmethod
    def capture(cls, calls: CallRegistry, leg_id: str, listener: Callable[[], SipEndpointManager | None]
                ) -> RetainedSourceDescription | None:
        session = calls.get_session(calls.resolve_session_id(leg_id))
        leg = session.legs.get(leg_id) if session is not None else None
        if session is None or not session.live or leg is None or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
            return None
        wire_id = leg.sip_call_id or leg.leg_id
        client = leg.dialog
        if client is not None:
            current = client.dialog
            if (current is None or current.call_id != wire_id
                    or sip_calls.client_leg_for(calls, client) is not leg):
                return None
            return cls(session, leg, wire_id, current, current.local_sdp_body, current.peer_offer_sdp, client)
        manager = listener()
        if manager is None or (current := manager.invite_for_call(wire_id)) is None:
            return None
        owner = _listening_owner(manager, wire_id)
        if owner is None or owner.invite_for_call(wire_id) is not current:
            raise RuntimeError("The retained source signaling owner changed")
        active = owner.active_dialogs[wire_id]
        return cls(session, leg, wire_id, current, active.local_sdp_body or active.answer_sdp,
            manager.peer_offer_for_call(wire_id), None, owner)


@dataclass(frozen=True, slots=True)
class ConfirmedBridgePeer:
    """The UAC and permanent participation that may negotiate after audio cutover."""

    registry: CallRegistry
    client: SipCallClient
    leg: CallLeg

    @classmethod
    def capture(cls, registry: CallRegistry, client: SipCallClient | None) -> ConfirmedBridgePeer | None:
        if client is None:
            return None
        leg = sip_calls.client_leg_for(registry, client)
        if leg is None:
            return None
        peer = cls(registry, client, leg)
        return peer if peer.current_contract() is not None else None

    def current_contract(self) -> SipDialog | None:
        dialog = self.client.dialog
        if (dialog is None or dialog.call_id != self.client.dialog_ids.call_id
                or self.leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or getattr(self.client, "_closing", False) or getattr(self.client, "_closed", False)
                or getattr(self.client, "_dialog_termination_task", None) is not None
                or sip_calls.client_leg_for(self.registry, self.client) is not self.leg):
            return None
        return dialog

    def recovery_available(self, *, proposed_video: bool, source_formats: Callable[[], tuple[RtpVideoFormat, ...]]) -> bool:
        return bool(proposed_video or (source_formats() and self.client.admitted_video_formats))

    def active_video_peer(self) -> VideoRtpPeer | None:
        contract = self.current_contract()
        return dialog_video_rtp_peer(contract) if contract is not None and contract.video_format is not None else None

async def exchange_bridge_video_offer(binding, offer, new_video):
    """Offer the selected SDP and any pre-bound destination sockets on its captured leg."""
    sockets = {}
    if new_video is not None and getattr(binding.destination_client, "media_endpoints", None):
        sockets["media_sockets"] = new_video.pending_media_sockets(binding.destination_side)
    return await binding.offer_peer(local_video_rtp_port=offer.port, video_formats=offer.formats,
                                    video_direction=offer.direction, **sockets)
