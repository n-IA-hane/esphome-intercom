# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA/SIP pickup ingress: authenticate and translate to the common PBX owner."""

from __future__ import annotations

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...pbx.account.phone_endpoint import PhoneEndpoint
from ...pbx.call.session import CallSession
from ...pbx.dial.pickup_admission import PickupError
from ...pbx.park import ParkingError, ParkingSelectionError
from ...pbx.pickup import run_parked_pickup, run_pickup
from ..directory.pickup_target import ringing_target
from ..runtime.entry import require_runtime_data
from ..runtime.phone_commands import PhoneOperation, PickupCommandResult
from .parking import get_parking_lot
from .pickup_receiver import pickup_receiver


async def pickup_browser(
    call: ServiceCall, endpoint: PhoneEndpoint, target: str
) -> CallSession:
    """Resolve a directed pickup address from a dial request or native action."""
    _runtime, target_endpoint, session = ringing_target(
        call.hass,
        target,
        call_id=str(call.data.get("call_id") or ""),
        generation=call.data.get("expected_generation"),
        leg_id=str(call.data.get("leg_id") or ""),
    )
    return await pickup_phone(call, endpoint, session, target_endpoint=target_endpoint)


async def pickup_phone(
    call: ServiceCall,
    endpoint: PhoneEndpoint,
    session: CallSession,
    *,
    target_endpoint: PhoneEndpoint | None = None,
) -> CallSession:
    """Bind the receiving adapter and convert the operation's HA error boundary."""
    runtime = require_runtime_data(call.hass)
    receiver = pickup_receiver(call, endpoint)
    try:
        return await run_pickup(
            session,
            receiver,
            routing=runtime.pickup_route,
            target_endpoint_id=target_endpoint.endpoint_id if target_endpoint else "",
        )
    except PickupError as error:
        raise ServiceValidationError(str(error)) from error


async def pickup_phone_call(
    call: ServiceCall,
    endpoint: PhoneEndpoint,
    slot: str,
    *,
    expected_call_id: str = "",
    expected_generation: int | None = None,
) -> CallSession:
    """Authenticate the receiver and claim exactly the selected parked call."""
    receiver = pickup_receiver(call, endpoint)
    runtime = require_runtime_data(call.hass)
    claim = get_parking_lot(call.hass).claim(
        slot,
        f"pickup:{call.context.id}:{receiver.endpoint_id}",
        browser_endpoint_id=receiver.endpoint_id if receiver.document_choice else "",
        expected_call_id=expected_call_id, expected_generation=expected_generation,
    )
    try:
        return await run_parked_pickup(receiver, claim, routing=runtime.pickup_route)
    except (PickupError, ServiceValidationError) as error:
        raise ParkingError(str(error)) from error


async def async_pickup_call(call: ServiceCall) -> dict[str, str | int]:
    """Recover a selected call through the same routing and answer primitives."""
    runtime = require_runtime_data(call.hass)

    phone = await runtime.phones.resolve_source(
        call, PhoneOperation.ORIGINATE if call.data.get("media_client_id") else None
    )
    endpoint = runtime.endpoints.require(phone.endpoint_id)
    if call.data.get("request_id"):
        from ..web.browser_command_boundary import (
            execute_document_request,
        )

        result = await execute_document_request(
            call,
            endpoint.endpoint_id,
            runtime.browser_commands,
            lambda: _async_pickup_selected(call, endpoint),
        )
        if not isinstance(result, PickupCommandResult):
            raise RuntimeError(
                "The document request returned an unrelated command receipt"
            )
    else:
        result = await _async_pickup_selected(call, endpoint)
    return result.as_service_response()


async def _async_pickup_selected(
    call: ServiceCall, endpoint: PhoneEndpoint
) -> PickupCommandResult:
    """Resolve one selected target within the accepted service request."""
    slot = str(call.data.get("slot") or "")
    target = str(call.data.get("target_device_id") or "")
    if bool(slot) == bool(target):
        raise ServiceValidationError("Choose a ringing phone or a parking slot")
    if slot:
        try:
            session = await pickup_phone_call(
                call, endpoint, slot,
                expected_call_id=call.data.get("call_id") or "",
                expected_generation=call.data.get("expected_generation"),
            )
        except ParkingSelectionError as error:
            raise ServiceValidationError(str(error)) from error
    else:
        session = await pickup_browser(call, endpoint, target)
    return PickupCommandResult(
        session.call_id, session.generation, endpoint.endpoint_id, session.state
    )
