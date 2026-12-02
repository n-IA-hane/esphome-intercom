"""Authority for a single destination selection, independent of call origin.

A session owns origin and authorization subjects; a signaling leg owns its
remote identity. This value owns only the target chosen for one route operation.
It is retained through that operation's proposals and redirects. A configured
forward/fallback is a new selection by the configuration owner, not a keypad
choice and not a change to the caller's identity or account permissions.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .router import RouteDecision


class DestinationSource(StrEnum):
    ACTION = "action"
    CONFIGURATION = "configuration"
    KEYPAD = "keypad"


class DestinationScope(StrEnum):
    LOCAL_DESTINATIONS = "local_destinations"
    EXTERNAL_DESTINATIONS = "external_destinations"


@dataclass(frozen=True, slots=True)
class DestinationSelection:
    destination: str
    source: DestinationSource = DestinationSource.ACTION
    scope: DestinationScope = DestinationScope.EXTERNAL_DESTINATIONS

    def __post_init__(self):
        object.__setattr__(self, "destination", str(self.destination or "").strip())
        if not isinstance(self.source, DestinationSource) or not isinstance(self.scope, DestinationScope):
            raise TypeError("Destination selection requires a source and scope")

    @classmethod
    def collected(cls, digits: str, *, allow_external_numbers: bool = False):
        """Authorize this keypad choice; never upgrade the session's origin."""
        return cls(digits, DestinationSource.KEYPAD,
                   DestinationScope.EXTERNAL_DESTINATIONS if allow_external_numbers
                   else DestinationScope.LOCAL_DESTINATIONS)

    @classmethod
    def configured(cls, destination: str):
        return cls(destination, DestinationSource.CONFIGURATION)

    def redirected(self, destination: str):
        """A remote redirect retains the authority of the original selection."""
        return replace(self, destination=destination)

    def require_destination(self, destination: str):
        if self.destination != str(destination or "").strip():
            raise ValueError("Destination selection belongs to another target")
        return self

    def check(self, hass, decision) -> None:
        """Check a canonical route, resolving lazily before any owner mutation."""
        if self.scope is not DestinationScope.LOCAL_DESTINATIONS:
            return
        from .router import RouteAction
        from .service_errors import service_error

        decision = decision() if callable(decision) else decision
        external = decision.action is RouteAction.TRUNK
        if not external and decision.sip_uri:
            from .runtime_data import require_runtime_data
            from .trunk_policy import is_any_trunk_uri

            external = is_any_trunk_uri(require_runtime_data(hass), decision.sip_uri)
        if external:
            raise service_error(
                "Collected keypad input cannot select an outgoing trunk without explicit permission",
                "collected_external_destination_denied",
            )

    def admit(self, hass, decision: RouteDecision) -> RouteDecision:
        """Retain the admitted selection on this immutable operation result."""
        self.check(hass, decision)
        return replace(decision, selection=self)


@dataclass(frozen=True, slots=True)
class RouteChoice:
    """Accepted operation result; the selection is retained by identity."""

    action: str = "default"
    selection: DestinationSelection = field(default_factory=lambda: DestinationSelection(""))
    status: int = 0
    reason: str = ""
    decline_reason: str = ""
    endpoint_id: str = ""
    media_client_id: str = ""
    send_video: bool = False
    accept_video: bool = True
    on_failure: str = ""
    trunk_id: str = ""
    ringing_timeout: float | None = None

    @property
    def destination(self):
        return self.selection.destination

    @classmethod
    def from_payload(cls, payload: object, *, selection: DestinationSelection | None = None):
        """Normalize the HA/legacy decision boundary, never serialize context."""
        if isinstance(payload, cls):
            if selection is not None and selection != payload.selection:
                raise ValueError("A route choice already owns its destination selection")
            return payload
        if not isinstance(payload, dict):
            return cls()
        destination = str(payload.get("destination") or "").strip()
        selected = (selection.require_destination(destination) if selection is not None
                    else DestinationSelection(destination))
        return cls(
            action=str(payload.get("action") or "default").strip().lower(),
            selection=selected,
            status=int(payload.get("status") or 0),
            reason=str(payload.get("reason") or "").strip(),
            decline_reason=str(payload.get("decline_reason") or "").strip(),
            endpoint_id=str(payload.get("endpoint_id") or "").strip(),
            media_client_id=str(payload.get("media_client_id") or "").strip(),
            send_video=bool(payload.get("send_video", False)),
            accept_video=bool(payload.get("accept_video", True)),
            on_failure=str(payload.get("on_failure") or ""),
            trunk_id=str(payload.get("trunk_id") or "").strip(),
            ringing_timeout=payload.get("ringing_timeout"),
        )
