"""Bind declared phone transports to actual participants and SIP offers.

Account kind is interpreted at this transport boundary. Call features receive
an admitted identity, a claim or a protocol rejection; they do not choose a
parking/forwarding algorithm from the phone's configured kind.
"""

from .phone_endpoint import EndpointAvailability, EndpointKind


def native_phone(endpoint):
    """Return the configured identity that can own a native SIP participant."""
    if endpoint is None or endpoint.kind is EndpointKind.BROWSER:
        return None
    return endpoint


def claim_outbound_phone(registry, call_id, endpoint, *, endpoint_id="", role="destination"):
    """Acquire the logical claim, adopting only the ESP transport reservation."""
    identity = endpoint_id or getattr(endpoint, "endpoint_id", "")
    if not identity:
        return False
    return registry.claim_endpoint(call_id, identity, role=role,
        adopt_transport=endpoint is not None and endpoint.kind is EndpointKind.ESPHOME)


def inbound_phone_rejection(endpoint, call_id):
    """Admit an offered identity without confusing browser presence with SIP reachability."""
    from .sip_listener import SipInviteResult
    from .fsm import TerminalReason
    from .router import RouteReason

    if endpoint is None:
        return None
    if endpoint.dnd:
        return SipInviteResult(486, "Busy Here", to_tag="", decline_reason="dnd")
    if endpoint.active_call_id and endpoint.active_call_id != call_id:
        return SipInviteResult(486, "Busy Here", to_tag="", decline_reason=TerminalReason.BUSY.value)
    if endpoint.availability is EndpointAvailability.UNAVAILABLE:
        return SipInviteResult(480, "Temporarily Unavailable", to_tag="",
            decline_reason=RouteReason.TARGET_DISABLED.value)
    if endpoint.availability is EndpointAvailability.OFFLINE and endpoint.kind is not EndpointKind.BROWSER:
        return SipInviteResult(480, "Temporarily Unavailable", to_tag="",
            decline_reason=RouteReason.TARGET_UNREACHABLE.value)
    return None


def local_redirect_contacts(outbound, endpoint):
    """Accept real Contact targets only from a local registered account leg."""
    if outbound.trunk_id or endpoint is None or endpoint.kind is not EndpointKind.SIP_ACCOUNT:
        return ()
    from .local_redirect import redirect_contacts
    return redirect_contacts(getattr(outbound.client, "last_redirect_contacts", ()))
