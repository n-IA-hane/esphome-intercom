"""OPTIONS capability discovery for one authenticated registrar binding."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ...core import sdp

if TYPE_CHECKING:
    from .sip_endpoint import SipEndpointManager
    from .sip_registrar import SipRegistrar


async def probe_contact(registrar: SipRegistrar, manager: SipEndpointManager, username: str,
                        generation: str | None, *, current_owners: Callable[[], bool]) -> bool:
    """Commit a reply only to the same registrar, flow and Contact generation."""
    bindings = registrar.registered_contacts(username)
    binding = next((item for item in bindings if generation is None
        or item.capability_generation == generation), None)
    if binding is None or binding.capabilities is not None:
        return False
    generation = binding.capability_generation
    flow_key = binding.flow_key
    try:
        response = await manager.async_options(binding.contact_uri,
            (binding.source_host, binding.source_port), binding.transport)
        if (response is None or response.status_code != 200 or not response.body
                or response.header("Content-Type").split(";", 1)[0].strip().lower() != "application/sdp"):
            return False
        capabilities = sdp.options_capabilities(response.body)
    except (OSError, TimeoutError, UnicodeError, ValueError, sdp.SdpError):
        return False
    if not current_owners():
        return False
    current = next((item for item in registrar.registered_contacts(username)
        if item.capability_generation == generation and item.flow_key == flow_key), None)
    if current is None:
        return False
    current.capabilities = capabilities
    return True
