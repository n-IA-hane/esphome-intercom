# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""OPTIONS capability discovery for one authenticated registrar binding."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING
import time
import uuid

from ...core import sdp

CONTACT_OPTIONS_TTL = 300.0

if TYPE_CHECKING:
    from .sip_endpoint import SipEndpointManager
    from .sip_registrar import SipRegistrar


async def probe_contact(registrar: SipRegistrar, manager: SipEndpointManager, username: str,
                        generation: str | None, *, current_owners: Callable[[], bool]) -> bool:
    """Commit a reply only to the same registrar, flow and Contact generation."""
    bindings = registrar.registered_contacts(username)
    binding = next((item for item in bindings if generation is None
        or item.capability_generation == generation), None)
    if binding is None or (binding.capabilities_fresh and not binding.capability_probe_due):
        return False
    generation = binding.capability_generation
    flow_key = binding.flow_key
    user_agent = binding.user_agent
    binding.capability_probe_due = False
    try:
        response = await manager.async_options(binding.contact_uri,
            (binding.source_host, binding.source_port), binding.transport)
        if (response is None or response.status_code != 200 or not response.body
                or response.header("Content-Type").split(";", 1)[0].strip().lower() != "application/sdp"):
            return False
        capabilities = sdp.options_capabilities(response.body)
        if not (capabilities.get("sip_audio_tx_formats") or capabilities.get("sip_audio_rx_formats")):
            return False
    except (OSError, TimeoutError, RuntimeError, UnicodeError, ValueError, sdp.SdpError):
        return False
    if not current_owners():
        return False
    current = next((item for item in registrar.registered_contacts(username)
        if item.capability_generation == generation and item.flow_key == flow_key
        and item.user_agent == user_agent), None)
    if current is None:
        return False
    observed = time.monotonic()
    lease = max(0.0, current.expires_at - time.time())
    duration = min(CONTACT_OPTIONS_TTL, lease)
    if duration <= 0:
        return False
    current.capabilities = capabilities
    current.capability_observed_at = observed
    current.capability_valid_until = observed + duration
    current.capability_probe_due = False
    current.capability_source_generation = generation
    current.capability_source_flow = flow_key
    current.capability_source_user_agent = user_agent
    current.capability_observation_id = uuid.uuid4().hex
    current.schedule_capability_renewal(observed, lease)
    return True
