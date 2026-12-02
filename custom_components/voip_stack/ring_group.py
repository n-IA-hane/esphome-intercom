"""Shared ring-group preflight and browser-leg settlement."""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant

from .fsm import TerminalReason
from .dial_fork import DialDisposition
from .fsm import CallState
from .outbound_attempts import BrowserLeg
from .phone_endpoint import EndpointAvailability


_LOGGER = logging.getLogger(__name__)


def endpoint_preflight_disposition(
    endpoint,
    *,
    call_id: str,
    browser: bool,
) -> DialDisposition | None:
    """Classify a logical endpoint before creating or claiming a dial leg."""

    if endpoint is None:
        return None
    if endpoint.dnd:
        return DialDisposition.DND
    if browser:
        if endpoint.availability is EndpointAvailability.UNAVAILABLE:
            return DialDisposition.UNAVAILABLE
    elif endpoint.availability is not EndpointAvailability.AVAILABLE:
        return DialDisposition.UNAVAILABLE
    if endpoint.active_call_id and endpoint.active_call_id != call_id:
        return DialDisposition.BUSY
    return None


def settle_browser_candidates(
    hass: HomeAssistant,
    registry,
    browser_legs: list[BrowserLeg],
    *,
    call_id: str,
    caller: str,
    callee: str,
    state: str,
    reason: str,
    route_kind: str,
    keep_endpoint_id: str = "",
    retain_claim_endpoint_id: str = "",
) -> None:
    """Release and publish every browser candidate except one committed winner."""

    session = registry.get_session(call_id)
    for leg in browser_legs:
        if leg.endpoint_id == keep_endpoint_id:
            continue
        if leg.endpoint_id == retain_claim_endpoint_id:
            # A different transport of this same account won. Retire only the
            # HA branch; its shared account claim and conversation survive.
            if session is not None:
                registry.observe_leg(
                    call_id, f"browser:{leg.endpoint_id}", role="ha_softphone",
                    endpoint_id=leg.endpoint_id, state=state,
                    generation=session.generation,
                )
            continue
        try:
            with registry.state_operation():
                registry.release_endpoint_claim(call_id, leg.endpoint_id)
                if session is not None:
                    registry.observe_leg(session.call_id, f"browser:{leg.endpoint_id}",
                        role='ha_softphone', endpoint_id=leg.endpoint_id, state=state,
                        generation=session.generation, cause=TerminalReason(reason))
        except Exception:  # noqa: BLE001 - observer failure must not leak claims.
            _LOGGER.exception(
                "SIP ring group candidate cleanup publication failed "
                "call_id=%s endpoint_id=%s",
                call_id,
                leg.endpoint_id,
            )


def publish_browser_candidates_ringing(
    hass: HomeAssistant,
    registry,
    browser_legs: list[BrowserLeg],
    *,
    invite,
    callee: str,
    route_kind: str,
    origin_endpoint_id: str,
    source_endpoint_id: str,
    origin_media_client_id: str,
    ring_endpoint_ids: tuple[str, ...] | None = None,
) -> None:
    """Publish one ringing projection for every browser candidate."""

    if not browser_legs:
        return
    session = registry.upsert(
        invite.call_id,
        state=CallState.RINGING.value,
        caller=invite.caller,
        callee=callee,
        route_kind=route_kind,
        endpoint_id=origin_endpoint_id,
        source_endpoint_id=source_endpoint_id,
        ring_endpoint_ids=(tuple(leg.endpoint_id for leg in browser_legs)
            if ring_endpoint_ids is None else ring_endpoint_ids),
        media_client_id=origin_media_client_id,
    )
    for leg in browser_legs:
        registry.observe_leg(session.call_id, f'browser:{leg.endpoint_id}', role='ha_softphone', endpoint_id=leg.endpoint_id, state=CallState.RINGING.value, generation=session.generation, selection=leg.selection)
