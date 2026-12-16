# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve configured parking access and authorize the native park action."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...pbx.call.call_scope import call_belongs_to_endpoint
from ...pbx.call.session import CallSession
from ...pbx.park import ParkingApplication, ParkingError, ParkingLot
from ..configuration.parking_config import parking_settings
from ..runtime.entry import require_runtime_data


class ParkingConfigurationError(ParkingError):
    """A missing or invalid host policy cannot admit a parking application."""


def get_parking_lot(hass: HomeAssistant) -> ParkingLot:
    """Read the composed lot; lookup never creates a runtime or service."""
    runtime = require_runtime_data(hass)
    calls = runtime.sip
    lot = runtime.services.get("parking")
    if (
        calls is None or not calls.active or not parking_settings(hass).get("enabled")
        or not isinstance(lot, ParkingLot)
    ):
        raise ParkingConfigurationError(
            "Configure non-conflicting parking access and slot numbers in VoIP Stack settings"
        )
    return lot


async def async_park_call(
    call: ServiceCall,
    *,
    deposit: Callable[[HomeAssistant, CallSession, str, str], Awaitable[ParkingApplication]],
) -> dict[str, str | int]:
    """Translate the authorized phone and expected occurrence to PBX parking."""
    runtime = require_runtime_data(call.hass)
    phone = await runtime.phones.resolve_source(call)
    endpoint = runtime.endpoints.get(phone.endpoint_id)
    identity = str(
        call.data.get("call_id") or (endpoint.active_call_id if endpoint else "") or ""
    )
    session = runtime.sip.get_session(runtime.sip.resolve_session_id(identity))
    if session is None or not call_belongs_to_endpoint(
        runtime.sip, identity, phone.endpoint_id
    ):
        raise ServiceValidationError("The selected phone does not own this call")
    expected = call.data.get("expected_generation")
    if expected is not None and expected != session.generation:
        raise ServiceValidationError("The selected call generation is no longer current")
    try:
        application = await deposit(
            call.hass, session, phone.endpoint_id, str(call.data.get("slot") or ""),
        )
    except (ValueError, RuntimeError) as error:
        raise ServiceValidationError(str(error)) from error
    return {
        "call_id": application.session.call_id,
        "slot": application.parked.slot,
        "generation": application.session.generation,
    }
