# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP ingress admission of a caller's logical account."""

from __future__ import annotations

from ...drivers.sip.admission import (
    refuse_invite,
)

from ...drivers.sip.endpoint_admission import native_phone
from ...pbx.account.endpoint_registry import EndpointBusyError
from .endpoint_termination import EndpointTerminationHandler
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationInitiator


async def claim_sip_source(*, hass, registry, invite, source_endpoint, state, route_kind):
    """Claim the admitted SIP source once, before executing the selected Step."""
    source_endpoint = native_phone(source_endpoint)
    if source_endpoint is None:
        return None
    registry.upsert(invite.call_id, state=state, owner="router",
        caller=invite.caller, callee=invite.target, route_kind=route_kind,
        source_endpoint_id=source_endpoint.endpoint_id)
    try:
        registry.claim_endpoint(invite.call_id, source_endpoint.endpoint_id,
            role="source", adopt_transport=True)
    except EndpointBusyError:
        await EndpointTerminationHandler(hass).terminate_reason(invite.call_id,
            TerminalReason.BUSY, TerminationInitiator.ROUTING)
        return refuse_invite(TerminalReason.BUSY, detail=TerminalReason.BUSY.value)
    return None
