# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed Home Assistant phone commands and injected dispatcher contracts.

These values describe the HA service boundary. Transport adapters consume them;
the runtime container does not import or construct those adapters.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from ...pbx.account.phone_endpoint import EndpointKind
from ...pbx.call.route_selection import DestinationSelection

if TYPE_CHECKING:
    from homeassistant.core import Context, ServiceCall


class PhoneOperation(StrEnum):
    """Operations exposed through the common phone service boundary."""

    ORIGINATE = "originate"
    ANSWER = "answer"
    DECLINE = "decline"
    HANGUP = "hangup"


ALL_PHONE_OPERATIONS = frozenset(PhoneOperation)


@dataclass(frozen=True, slots=True)
class PhoneHandle:
    """Resolved local phone and its control surface."""

    endpoint_id: str
    device_id: str
    name: str
    kind: EndpointKind
    capabilities: frozenset[PhoneOperation]
    transport_data: Any = field(default=None, repr=False, compare=False)
    physical_fallback: bool = False

    def supports(self, operation: PhoneOperation) -> bool:
        """Return whether this phone supports one public operation."""

        return operation in self.capabilities


@dataclass(frozen=True, slots=True)
class OriginateRequest:
    """Transport-independent request to originate one call."""

    destination: str
    send_video: bool = False
    force_ha_bridge: bool = False
    context: Context | None = None
    configured_number: DestinationSelection | None = None
    source_endpoint_id: str = ""


@dataclass(frozen=True, slots=True)
class CallControlRequest:
    """Transport-independent request targeting one active call."""

    call_id: str = ""
    reason: str = ""
    context: Context | None = None


@dataclass(frozen=True, slots=True)
class PhoneActionResult:
    """Canonical result returned by every phone adapter."""

    operation: PhoneOperation
    phone: PhoneHandle
    destination: str = ""
    accepted: bool = True
    call_id: str = ""
    state: str = "accepted"
    def as_service_response(self) -> dict[str, object]:
        """Serialize the canonical service response."""

        response: dict[str, object] = {
            "schema_version": 2,
            "success": self.accepted,
            "operation": self.operation.value,
            "phone": {
                "device_id": self.phone.device_id,
                "kind": self.phone.kind.value,
                "name": self.phone.name,
            },
            "call": {
                "call_id": self.call_id,
                "state": self.state,
                "destination": self.destination,
            },
        }
        return response


@dataclass(frozen=True, slots=True)
class PickupCommandResult:
    """Immutable receipt returned by an accepted HA pickup intention."""

    call_id: str
    generation: int
    endpoint_id: str
    state: str

    def as_service_response(self) -> dict[str, str | int]:
        """Render a fresh response without exposing the retained receipt."""
        return {
            "schema_version": 1,
            "call_id": self.call_id,
            "generation": self.generation,
            "endpoint_id": self.endpoint_id,
            "state": self.state,
        }


type DocumentCommandResult = PhoneActionResult | PickupCommandResult


class PhoneAdapter(Protocol):
    """Transport-specific implementation behind the common dispatcher."""

    async def originate(
        self,
        phone: PhoneHandle,
        request: OriginateRequest,
        *,
        call: ServiceCall,
    ) -> PhoneActionResult: ...

    async def forward(self, phone: PhoneHandle, *, call: ServiceCall, selection: DestinationSelection | None = None) -> None: ...

    async def control(
        self,
        phone: PhoneHandle,
        operation: PhoneOperation,
        request: CallControlRequest,
        *,
        call: ServiceCall,
    ) -> PhoneActionResult: ...


class PhoneDispatcher(Protocol):
    """The authorized phone operations retained by one entry runtime."""

    async def originate(self, call: ServiceCall, request: OriginateRequest) -> PhoneActionResult: ...

    async def control(
        self, call: ServiceCall, operation: PhoneOperation, request: CallControlRequest
    ) -> PhoneActionResult: ...

    async def forward(
        self, call: ServiceCall, *, phone: PhoneHandle | None = None,
        selection: DestinationSelection | None = None,
    ) -> None: ...

    async def resolve_source(
        self, call: ServiceCall, operation: PhoneOperation | None = None,
    ) -> PhoneHandle: ...

    def set_preferred_phone_device_id(self, device_id: str) -> None: ...
