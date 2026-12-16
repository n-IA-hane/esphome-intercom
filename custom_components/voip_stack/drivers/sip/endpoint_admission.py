# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind declared phone transports to actual participants and SIP offers.

Account kind is interpreted at this transport boundary. Call features receive
an admitted identity, a claim or a protocol rejection; they do not choose a
parking/forwarding algorithm from the phone's configured kind.
"""

from ...pbx.account.phone_endpoint import EndpointKind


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


def local_redirect_contacts(outbound, endpoint):
    """Accept real Contact targets only from a local registered account leg."""
    if outbound.trunk_id or endpoint is None or endpoint.kind is not EndpointKind.SIP_ACCOUNT:
        return ()
    from .redirect import redirect_contacts
    return redirect_contacts(getattr(outbound.client, "last_redirect_contacts", ()))
