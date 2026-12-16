# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Discover the signaling endpoints owned by the active integration entry."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...drivers.sip.sip_endpoint import SipEndpointManager
    from ...drivers.sip.sip_listener import SipUdpEndpoint
    from ..runtime.services import RuntimeServices


def inbound_signaling_endpoints(
    services: RuntimeServices, trunk_ids: Collection[str],
) -> list[SipEndpointManager | SipUdpEndpoint]:
    """Return the listener and configured trunks that can own incoming dialogs."""
    servers: list[SipEndpointManager | SipUdpEndpoint] = []
    listener = services.get("udp_listener")
    if listener is not None:
        servers.append(listener)
    trunk_names = (tuple(f"trunk:{identity}" for identity in trunk_ids)
                   if trunk_ids else ("trunk",))
    for name in trunk_names:
        endpoint = getattr(services.get(name), "inbound_endpoint", None)
        if endpoint is not None:
            servers.append(endpoint)
    return servers
