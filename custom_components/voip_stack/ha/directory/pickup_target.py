# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve an HA pickup target and select its exact PBX ringing occurrence."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from ...pbx.account.phone_endpoint import PhoneEndpoint
from ...pbx.call.session import CallSession
from ...pbx.dial.pickup_admission import PickupError, ringing_target as select_ringing_target
from ..runtime.entry import VoipStackRuntime, require_runtime_data
from ..configuration.account_references import resolve_service_phone


def ringing_target(
    hass: HomeAssistant,
    target: str,
    *,
    call_id: str = "",
    generation: int | None = None,
    leg_id: str = "",
) -> tuple[VoipStackRuntime, PhoneEndpoint | None, CallSession]:
    """Resolve an account alias, then use the sole PBX occurrence selector."""
    runtime = require_runtime_data(hass)
    endpoint = resolve_service_phone(
        runtime.endpoints, target, allow_internal=True, hass=hass
    )
    try:
        session = select_ringing_target(
            runtime.sip,
            endpoint.endpoint_id if endpoint is not None else "",
            call_id=call_id,
            generation=generation,
            leg_id=leg_id,
        )
    except PickupError as error:
        raise ServiceValidationError(str(error)) from error
    return runtime, endpoint, session
