# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Lifecycle ownership for outbound Home Assistant SIP calls."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from ...drivers.sip.termination import SipTerminationPreparation
from ...pbx.call.observations import CallState
from ..runtime.entry import call_runtime_artifacts as call_registry, endpoint_directory

_LOGGER = logging.getLogger(__name__)

BROWSER_PHONE_ACTIVE_STATES = {
    CallState.CALLING.value,
    CallState.REMOTE_RINGING.value,
    CallState.RINGING.value,
    CallState.CONNECTING.value,
    CallState.IN_CALL.value,
    CallState.TERMINATING.value,
}


async def async_prepare_ha_outbound_call(
    hass: HomeAssistant,
    endpoint_id: str,
) -> None:
    """Drain the selected account's terminated Calls before a new admission."""
    from ..runtime.entry import require_runtime_data
    runtime = require_runtime_data(hass)
    start_lock = runtime.account_start_locks.setdefault(
        endpoint_id, asyncio.Lock()
    )
    async with start_lock:
        registry = call_registry(hass)
        endpoint = endpoint_directory(hass).get(endpoint_id)
        active = registry.control_session(endpoint.active_call_id) if endpoint is not None else None
        if active is not None and active.live and endpoint_id in active.endpoint_claims:
            raise ServiceValidationError("Browser phone already has an active SIP call")

        # Termination revokes protocol indexes before asynchronous cleanup.
        # The captured Call remains the teardown owner even when no SIP client
        # is discoverable, and its generation cannot acquire a successor.
        for session in tuple(registry.sessions.values()):
            if session.participants.endpoint_id != endpoint_id or session.live:
                continue
            prepared = session.termination_preparation
            if isinstance(prepared, SipTerminationPreparation) and prepared.released(endpoint_id):
                continue
            try:
                await registry.terminate_call_wait(session.call_id,
                    intent=session.termination_intent, generation=session.generation)
            except Exception:
                _LOGGER.debug("Ignoring stale account Call cleanup error", exc_info=True)
