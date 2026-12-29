# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""A destination authority retained by an admitted call and its exact route choice."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum

from .termination import TerminationIntent


class DestinationSource(StrEnum):
    ACTION = "action"
    QUEUE_AUTOMATION = "queue_automation"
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
    queue_id: str = ""
    queue_exit_reason: str = ""
    follow_account_forwarding: bool = True
    configured_mobile: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "destination", str(self.destination or "").strip())
        if not isinstance(self.source, DestinationSource) or not isinstance(self.scope, DestinationScope):
            raise TypeError("Destination selection requires a source and scope")

    @property
    def history_destination(self) -> str:
        """Keep linked mobile numbers out of public route history."""
        return "mobile" if self.configured_mobile else self.destination

    @property
    def from_keypad(self) -> bool:
        return self.source is DestinationSource.KEYPAD

    @property
    def local_destinations_only(self) -> bool:
        return self.scope is DestinationScope.LOCAL_DESTINATIONS

    @classmethod
    def collected(cls, digits: str, *, allow_external_numbers: bool = False,
                  follow_account_forwarding: bool = True) -> DestinationSelection:
        """Authorize this keypad choice; never upgrade the session's origin."""
        return cls(digits, DestinationSource.KEYPAD,
                   DestinationScope.EXTERNAL_DESTINATIONS if allow_external_numbers
                   else DestinationScope.LOCAL_DESTINATIONS,
                   follow_account_forwarding=follow_account_forwarding)

    @classmethod
    def configured(cls, destination: str, *, queue_id: str = "", queue_exit_reason: str = "",
                   mobile: bool = False) -> DestinationSelection:
        return cls(destination, DestinationSource.CONFIGURATION, queue_id=queue_id,
                   queue_exit_reason=queue_exit_reason, configured_mobile=mobile)

    def redirected(self, destination: str) -> DestinationSelection:
        """A remote redirect retains the authority of the original selection."""
        return replace(self, destination=destination,
                       configured_mobile=self.configured_mobile and destination == self.destination)

    def require_destination(self, destination: str) -> DestinationSelection:
        if self.destination != str(destination or "").strip():
            raise ValueError("Destination selection belongs to another target")
        return self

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
    termination_intent: TerminationIntent | None = None
    fallback_to_original: bool = False
    fallback_destination: str = ""

    def __post_init__(self) -> None:
        if self.termination_intent is not None and not isinstance(self.termination_intent, TerminationIntent):
            raise TypeError("A terminal route choice requires TerminationIntent")

    @property
    def destination(self) -> str:
        return self.selection.destination

    @classmethod
    def from_payload(cls, payload: object, *, selection: DestinationSelection | None = None) -> RouteChoice:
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
            termination_intent=payload.get("termination_intent"),
            fallback_to_original=bool(payload.get("fallback_to_original", False)),
            fallback_destination=str(payload.get("fallback_destination") or "").strip(),
        )
