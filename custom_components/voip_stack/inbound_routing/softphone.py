"""Inbound SIP routing to a Home Assistant browser softphone."""

from __future__ import annotations

from ..core.media.bridge import plan_browser_audio

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Callable

from homeassistant.core import HomeAssistant

from ..call_projection import observe_phone_leg_projection, publish_phone_projection
from ..endpoint_lifecycle import call_registry
from ..runtime_data import endpoint_directory
from ..endpoint_registry import EndpointBusyError
from ..endpoint_termination import EndpointTerminationHandler
from ..endpoint_session import TerminationInitiator
from ..fsm import CallState, TerminalReason
from ..media_ports import (
    allocate_sip_rtp_port,
    reserve_sip_video_media,
    take_delayed_offer_ports,
)
from ..phone_endpoint import (
    EndpointAvailability,
    PhoneEndpoint,
)
from ..router import RouteReason
from ..core.sdp import build_answer_directional, constrained_video_direction
from ..sip_listener import SipInviteResult

if TYPE_CHECKING:
    from ..pbx_runtime import SipEndpointRuntime
    from ..router import RouteDecision
    from ..sip_listener import SipInvite

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BrowserRouteTarget:
    """Resolved browser endpoint identity for one inbound route."""

    endpoint: PhoneEndpoint | None
    endpoint_id: str
    device_id: str


def _resolve_browser_target(
    target_endpoint: PhoneEndpoint | None,
    *,
    require_browser_kind: bool,
) -> BrowserRouteTarget | None:
    endpoint = target_endpoint
    if endpoint is not None and not endpoint.kind.is_softphone:
        from ..phone_endpoint import ha_client_endpoint
        endpoint = ha_client_endpoint(endpoint)
    if require_browser_kind and (
        endpoint is None or not endpoint.kind.is_softphone
    ):
        endpoint = None
    if endpoint is None or not endpoint.kind.is_softphone:
        return None
    return BrowserRouteTarget(endpoint, endpoint.endpoint_id, endpoint.device_id)


def defer_browser_softphone_invite(
    *,
    hass: HomeAssistant,
    registry: SipEndpointRuntime,
    invite: SipInvite,
    decision: RouteDecision,
    resolved_callee: str,
    source_endpoint: PhoneEndpoint | None,
    target_endpoint: PhoneEndpoint | None,
    defer_invite: Callable[..., None],
) -> SipInviteResult:
    """Publish ringing and leave the final answer to the owning browser."""

    target = _resolve_browser_target(
        target_endpoint,
        require_browser_kind=False,
    )
    if target is None:
        return SipInviteResult(
            480,
            "Temporarily Unavailable",
            to_tag="",
            decline_reason=RouteReason.TARGET_UNREACHABLE.value,
        )
    try:
        if (
            source_endpoint is not None
            and not source_endpoint.kind.is_softphone
        ):
            registry.upsert(
                invite.call_id,
                state=CallState.RINGING.value,
                owner="router",
                caller=invite.caller,
                callee=resolved_callee,
                route_kind=decision.action.value,
                source_endpoint_id=source_endpoint.endpoint_id,
            )
            registry.claim_endpoint(
                invite.call_id,
                source_endpoint.endpoint_id,
                role="source",
                adopt_transport=True,
            )
        defer_invite(
            invite,
            route_kind=decision.action.value,
            endpoint_id=target.endpoint_id,
            endpoint_device_id=target.device_id,
            callee=resolved_callee,
            sip_uri=decision.sip_uri,
        )
    except EndpointBusyError:
        EndpointTerminationHandler(hass).request_reason(
            invite.call_id,
            TerminalReason.BUSY.value,
            TerminationInitiator.ROUTING,
        )
        return SipInviteResult(
            486,
            "Busy Here",
            to_tag="",
            decline_reason=TerminalReason.BUSY.value,
        )
    return SipInviteResult(180, "Ringing", to_tag="", defer_final=True)


def answer_inbound_ha_softphone(
    *,
    hass: HomeAssistant,
    local_ip: str,
    registry: SipEndpointRuntime,
    invite: SipInvite,
    decision: RouteDecision,
    resolved_callee: str,
    source_endpoint: PhoneEndpoint | None,
    target_endpoint: PhoneEndpoint | None,
) -> SipInviteResult:
    """Accept an inbound SIP call into the selected browser softphone."""

    target = _resolve_browser_target(
        target_endpoint,
        require_browser_kind=True,
    )
    if target is None:
        return SipInviteResult(
            480,
            "Temporarily Unavailable",
            to_tag="",
            decline_reason=RouteReason.TARGET_UNREACHABLE.value,
        )
    browser_endpoint = target.endpoint
    if browser_endpoint is not None:
        if browser_endpoint.dnd or (
            browser_endpoint.active_call_id
            and browser_endpoint.active_call_id != invite.call_id
        ):
            return SipInviteResult(
                486,
                "Busy Here",
                to_tag="",
                decline_reason=TerminalReason.BUSY.value,
            )
        if browser_endpoint.availability is EndpointAvailability.UNAVAILABLE:
            return SipInviteResult(
                480,
                "Temporarily Unavailable",
                to_tag="",
                decline_reason=RouteReason.TARGET_UNREACHABLE.value,
            )

    session = registry.upsert(
        invite.call_id,
        state=CallState.CONNECTING.value,
        owner="ha_softphone",
        caller=invite.caller,
        callee=resolved_callee,
        route_kind=decision.action.value,
        endpoint_id=target.endpoint_id,
        session_device_id=target.device_id,
        source_endpoint_id=(
            source_endpoint.endpoint_id
            if source_endpoint is not None
            and not source_endpoint.kind.is_softphone
            else ""
        ),
    )
    try:
        if (
            source_endpoint is not None
            and not source_endpoint.kind.is_softphone
        ):
            registry.claim_endpoint(
                invite.call_id,
                source_endpoint.endpoint_id,
                role="source",
                adopt_transport=True,
            )
        registry.claim_endpoint(
            invite.call_id,
            target.endpoint_id,
            role="destination",
        )
    except EndpointBusyError:
        EndpointTerminationHandler(hass).request_reason(
            invite.call_id,
            TerminalReason.BUSY.value,
            TerminationInitiator.ROUTING,
        )
        return SipInviteResult(
            486,
            "Busy Here",
            to_tag="",
            decline_reason=TerminalReason.BUSY.value,
        )

    media_reservation = None
    local_video_rtp_port = 0
    video_rtp_socket = None
    video_rtcp_socket = None
    video_failure_reason = ""
    endpoint_video_enabled = (
        browser_endpoint is None or browser_endpoint.supports("video")
    )
    if invite.video_format is not None and endpoint_video_enabled:
        try:
            (
                media_reservation,
                video_rtp_socket,
                video_rtcp_socket,
            ) = reserve_sip_video_media(hass)
            local_rtp_port, local_video_rtp_port = media_reservation.ports
        except (OSError, RuntimeError) as err:
            _LOGGER.warning(
                "SIP video socket unavailable, answering audio-only: %s", err
            )
            media_reservation = None
            video_failure_reason = "local_video_resources_unavailable"
            local_rtp_port = allocate_sip_rtp_port(hass)
            local_video_rtp_port = 0
    else:
        media_reservation = take_delayed_offer_ports(registry, invite.call_id)
        local_rtp_port = (
            media_reservation.ports[0]
            if media_reservation is not None
            else allocate_sip_rtp_port(hass)
        )

    video_direction = (
        constrained_video_direction(
            invite.video_format.direction,
            # Automation answers have no browser permission or card camera
            # choice. Only explicit answer actions may advertise camera video.
            allow_send=False,
        )
        if invite.video_format is not None and endpoint_video_enabled
        else "inactive"
    )
    answer = build_answer_directional(
        local_ip,
        local_ip,
        local_rtp_port,
        invite.send_format,
        invite.recv_format,
        recv_formats=invite.recv_formats, send_formats=invite.send_formats,
        audio_rtcp=invite.audio_rtcp_min_interval > 0, remote_sdp=invite.remote_sdp, dtmf_direction=getattr(invite, "dtmf_direction", None),
        video_port=local_video_rtp_port,
        video_format=(
            invite.answer_video_format if endpoint_video_enabled else None
        ),
        video_direction=video_direction,
    )
    softphone_media = {
        "invite": invite,
        "local_rtp_port": local_rtp_port,
        "local_video_rtp_port": local_video_rtp_port,
        "video_direction": video_direction,
        "camera_send_authorized": False,
        "video_rtp_socket": video_rtp_socket,
        "video_rtcp_socket": video_rtcp_socket,
        "rtp_reservation": media_reservation,
        "endpoint_id": target.endpoint_id,
        "video_failure_reason": video_failure_reason,
    }
    registry.upsert(
        invite.call_id,
        state=CallState.IN_CALL.value,
        owner="ha_softphone",
        caller=invite.caller,
        callee=resolved_callee,
        route_kind=decision.action.value,
        endpoint_id=target.endpoint_id,
        session_device_id=target.device_id,
    )
    if local_video_rtp_port:
        from ..media_ports import acquire_media_stream, attach_leg_media
        from ..sip_bridge import invite_video_rtp_peer
        from ..sip_server_state import answered_media_contract
        from ..video_media_leg import video_leg
        accepted = answered_media_contract(invite, answer)
        stream = acquire_media_stream(hass, local_video_rtp_port,
            reservation=media_reservation, rtp_socket=video_rtp_socket, rtcp_socket=video_rtcp_socket)
        attach_leg_media(hass, invite.call_id, invite.call_id, "video", stream)
        softphone_media.update(invite=accepted, video_stream=stream, video_leg_id=invite.call_id)
        video_leg(stream, invite_video_rtp_peer(accepted))
    registry.attach_media(invite.call_id, softphone_media)
    video_active = bool(
        invite.video_format is not None
        and local_video_rtp_port
        and video_direction != "inactive"
    )
    publish_phone_projection(
        hass,
        session,
        target.endpoint_id, peer_name=invite.caller, direction="incoming",
        selected_tx_format=plan_browser_audio(invite.send_format, invite.recv_format).microphone.wire_token(),
        selected_rx_format=plan_browser_audio(invite.send_format, invite.recv_format).speaker.wire_token(),
        selected_tx_rtp_format=invite.send_format.wire_token(),
        selected_rx_rtp_format=invite.recv_format.wire_token(),
        audio_direction=invite.local_audio_direction,
        audio_connection_held=invite.remote_audio_connection_held,
        video_active=video_active,
        video_requested=bool(invite.video_format is not None),
        video_negotiated=bool(
            invite.video_format is not None and local_video_rtp_port
        ),
        video_status=(
            "degraded"
            if video_failure_reason
            else "active"
            if video_active
            else "rejected"
            if invite.video_format is not None
            else "inactive"
        ),
        video_failure_reason=video_failure_reason,
        video_format=(
            invite.video_format.wire_token() if invite.video_format else ""
        ),
        video_send_format=(
            invite.send_video_format.wire_token()
            if invite.send_video_format is not None
            else ""
        ),
        video_receive_format=(
            invite.recv_video_format.wire_token()
            if invite.recv_video_format is not None
            else ""
        ),
        video_direction=(
            video_direction
            if invite.video_format is not None and local_video_rtp_port
            else "inactive"
        ),
        audio_mode="full_duplex",
        route_kind=decision.action.value,
        sip_uri=decision.sip_uri,
        sip_status_code=200,
        last_sip_event="SIP_RESPONSE",
    )
    return SipInviteResult(200, "OK", answer_sdp=answer, to_tag="", media_contract=invite)


def publish_pending_ringing(
    hass: HomeAssistant,
    invite: SipInvite,
    *,
    route_kind: str,
    endpoint_id: str,
    endpoint_device_id: str,
    callee: str,
    sip_uri: str | None = None,
    last_sip_event: str = "INVITE",
) -> None:
    """Project one pending SIP dialog onto its owning browser phone."""
    registry = call_registry(hass)
    endpoint = endpoint_directory(hass).get(endpoint_id)
    video_enabled = bool(
        invite.video_format is not None
        and (endpoint is None or endpoint.supports("video"))
    )
    session = registry.get_session(invite.call_id)
    if session is None:
        return
    observe_phone_leg_projection(
        hass,
        registry,
        session,
        endpoint_id,
        CallState.RINGING.value,
        leg_id=f"browser:{endpoint_id}",
        peer_name=invite.caller, direction="incoming",
        dialed_target=invite.target,
        selected_tx_format=plan_browser_audio(invite.send_format, invite.recv_format).microphone.wire_token(),
        selected_rx_format=plan_browser_audio(invite.send_format, invite.recv_format).speaker.wire_token(),
        selected_tx_rtp_format=invite.send_format.wire_token(),
        selected_rx_rtp_format=invite.recv_format.wire_token(),
        audio_mode="full_duplex",
        route_kind=route_kind,
        sip_uri=sip_uri,
        sip_status_code=180,
        last_sip_event=last_sip_event,
        video_offered=video_enabled,
        video_format=(invite.video_format.wire_token() if video_enabled else ""),
        video_send_format=(
            invite.send_video_format.wire_token()
            if video_enabled and invite.send_video_format is not None
            else ""
        ),
        video_receive_format=(
            invite.recv_video_format.wire_token()
            if video_enabled and invite.recv_video_format is not None
            else ""
        ),
    )


def defer_invite(
    hass: HomeAssistant,
    invite: SipInvite,
    *,
    route_kind: str,
    endpoint_id: str,
    endpoint_device_id: str,
    callee: str | None = None,
    sip_uri: str | None = None,
    last_sip_event: str = "INVITE",
) -> None:
    registry = call_registry(hass)
    session = registry.upsert(
        invite.call_id,
        state=CallState.RINGING.value,
        caller=invite.caller,
        callee=callee or invite.target,
        route_kind=route_kind,
        owner="ha_softphone",
        endpoint_id=endpoint_id,
        session_device_id=endpoint_device_id,
        dialed_target=invite.target,
        ingress="trunk" if invite.received_via_trunk else "extension",
        origin="trunk" if invite.received_via_trunk else "extension",
    )
    registry.set_pending_invite(invite.call_id, invite)
    registry.claim_endpoint(
        invite.call_id,
        endpoint_id,
        role="destination",
    )
    expected_revision = session.revision

    def _publish_ringing_if_current() -> None:
        if not registry.is_current(
            invite.call_id,
            revision=expected_revision,
            owner="ha_softphone",
        ):
            _LOGGER.debug(
                "Ignoring stale HA ringing callback for call %s revision %s",
                invite.call_id,
                expected_revision,
            )
            return
        publish_pending_ringing(
            hass,
            invite,
            route_kind=route_kind,
            endpoint_id=endpoint_id,
            endpoint_device_id=endpoint_device_id,
            callee=callee or invite.target,
            sip_uri=sip_uri,
            last_sip_event=last_sip_event,
        )

    hass.loop.call_soon(_publish_ringing_if_current)
