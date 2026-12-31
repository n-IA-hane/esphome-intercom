# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""OPTIONS capability discovery for one authenticated registrar binding."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING
import logging
import time
import uuid

from ...core import sdp

_LOGGER = logging.getLogger(__name__)
CONTACT_OPTIONS_TTL = 300.0
CONTACT_OPTIONS_RETRY = 30.0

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
    binding.capability_retry_on_idle = False
    try:
        response = await manager.async_options(binding.contact_uri,
            (binding.source_host, binding.source_port), binding.transport)
    except (OSError, TimeoutError):
        response = None
    except (RuntimeError, ValueError):
        return False
    if not current_owners():
        return False
    current = next((item for item in registrar.registered_contacts(username)
        if item.capability_generation == generation and item.flow_key == flow_key
        and item.user_agent == user_agent), None)
    if current is None:
        return False
    observed = time.monotonic()
    lease = max(0.0, current.reachable_until - time.time())
    duration = min(CONTACT_OPTIONS_TTL, lease)
    if duration <= 0:
        return False
    status = response.status_code if response is not None else None
    if status in (486, 503) or (status is None and current.capability_observation_id):
        # Busy confirms reachability, not codec support. Never extend the SDP
        # lifetime. A still-fresh observation already has an expiry scheduled.
        if not current.capabilities_fresh:
            retry = CONTACT_OPTIONS_RETRY
            if response is not None:
                seconds = response.header("Retry-After").partition(";")[0].strip()
                if seconds.isascii() and seconds.isdigit() and len(seconds) <= 10:
                    retry = max(1.0, float(seconds))
            current.capability_retry_on_idle = status == 486 and not response.header("Retry-After")
            if retry < lease:
                current.capability_refresh_at = observed + retry
                _LOGGER.debug("SIP OPTIONS %s: no current media profile, retry in %.0fs",
                              status or "timeout", retry)
        return False
    if (response is None or status != 200 or not response.body
            or response.header("Content-Type").split(";", 1)[0].strip().lower() != "application/sdp"):
        return False
    try:
        capabilities = sdp.options_capabilities(response.body)
    except (UnicodeError, ValueError, sdp.SdpError):
        return False
    if not (capabilities.get("sip_audio_tx_formats") or capabilities.get("sip_audio_rx_formats")):
        return False
    current.capabilities = capabilities
    current.capability_observed_at = observed
    current.capability_valid_until = observed + duration
    current.capability_probe_due = False
    current.capability_retry_on_idle = False
    current.capability_source_generation = generation
    current.capability_source_flow = flow_key
    current.capability_source_user_agent = user_agent
    current.capability_observation_id = uuid.uuid4().hex
    current.schedule_capability_renewal(observed, lease)
    return True
