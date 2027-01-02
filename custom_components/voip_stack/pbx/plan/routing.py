# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authority for a single destination selection, independent of call origin.

A session owns origin and authorization subjects; a signaling leg owns its
remote identity. This value owns only the target chosen for one route operation.
It is retained through that operation's proposals and redirects. A configured
forward/fallback is a new selection by the configuration owner, not a keypad
choice and not a change to the caller's identity or account permissions.
"""

from __future__ import annotations

from collections.abc import Callable

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Literal

from .roster import RosterEntry
from .directory import QueueAgentDestination
from ..call.causes import TerminalReason


from ..call.route_selection import DestinationSelection


def check_selection(selection: DestinationSelection, decision: RouteDecision | Callable[[], RouteDecision], *,
          is_external_uri: Callable[[str], bool]) -> None:
    """Check a canonical route, resolving lazily before any owner mutation."""
    if not selection.local_destinations_only:
        return
    from .errors import PlanAdmissionError
    from ..call.causes import TerminalReason

    decision = decision() if callable(decision) else decision
    external = decision.action is RouteAction.TRUNK
    if not external and decision.sip_uri:
        external = is_external_uri(decision.sip_uri)
    if external:
        raise PlanAdmissionError(TerminalReason.FORBIDDEN,
            "Collected keypad input cannot select an outgoing trunk without explicit permission",
            code="collected_external_destination_denied")

def admit_selection(selection: DestinationSelection, decision: RouteDecision, *, is_external_uri: Callable[[str], bool]) -> RouteDecision:
    """Retain the admitted selection on this immutable operation result."""
    check_selection(selection, decision, is_external_uri=is_external_uri)
    return replace(decision, selection=selection)


class RouteAction(StrEnum):
    DIRECT = "direct"
    ANSWER_HA = "answer_ha"
    FORWARD = "forward"
    BRIDGE = "bridge"
    TRUNK = "trunk"
    GROUP = "group"
    ASSIST = "assist"
    AUTOMATION = "automation"
    VOICEMAIL = "voicemail"
    PARKING = "parking"
    QUEUE = "queue"
    QUEUE_AGENT = "queue_agent"
    DIRECT_NUMBER = "direct_number"
    PAGING = "paging"
    MEDIA = "media"
    REJECT = "reject"
    BUSY = "busy"

    @property
    def is_local_application(self) -> bool:
        """PBX applications are destinations regardless of the calling transport."""
        return self in {self.ASSIST, self.AUTOMATION, self.VOICEMAIL, self.PARKING, self.QUEUE, self.QUEUE_AGENT,
                        self.DIRECT_NUMBER, self.PAGING, self.MEDIA}


class RouteReason(StrEnum):
    DEFAULT_HA = "default_ha"
    EXPLICIT_ROUTE = "explicit_route"
    NUMBER_VIA_HA = "number_via_ha"
    NAME_VIA_HA = "name_via_ha"
    DIRECT_URI = "direct_uri"
    TARGET_DISABLED = "target_disabled"
    TARGET_UNREACHABLE = "target_unreachable"
    ROUTE_NOT_FOUND = "route_not_found"
    AMBIGUOUS_EXTENSION = "ambiguous_extension"
    AMBIGUOUS_DESTINATION = "ambiguous_destination"
    MEDIA_INCOMPATIBLE = "media_incompatible"
    TRUNK_UNAVAILABLE = "trunk_unavailable"


class TargetClass(StrEnum):
    SIP_URI = "sip_uri"
    NAME_AT_HOST = "name_at_host"
    TRUNK_SERVICE_CODE = "trunk_service_code"
    NUMERIC = "numeric"
    NAME = "name"


@dataclass(frozen=True, slots=True)
class CallContext:
    call_id: str
    direction: Literal["inbound", "outbound", "internal"]
    origin: Literal["esp", 'browser_phone', "ha_router", "trunk", "softphone"]
    caller: str = ""
    route_hint: str = ""
    source_host: str = ""

    @property
    def has_explicit_route_hint(self) -> bool:
        return bool(self.route_hint.strip())


class ParkingMode(StrEnum):
    """Admitted parking operation, independent of an address spelling."""

    DEPOSIT = "deposit"
    PICKUP = "pickup"
    DIRECTED_PICKUP = "directed_pickup"


@dataclass(frozen=True, slots=True)
class ParkingDestination:
    """Owned Plan input; roster metadata cannot select a parking operation."""

    mode: ParkingMode
    slot: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.mode, ParkingMode) or not isinstance(self.slot, str):
            raise TypeError("A parking destination requires a typed mode and identity")


@dataclass(frozen=True, slots=True)
class AccountCallPlan:
    """One account offered across its live contacts with its own attempt timeout."""

    endpoint_id: str
    step_timeout: float
    route_kind: str = "direct"


@dataclass(frozen=True, slots=True)
class RouteDecision:
    action: RouteAction
    target: str = ""
    sip_uri: str = ""
    refusal: TerminalReason | None = None
    reason: RouteReason = RouteReason.DEFAULT_HA
    source: Literal["builtin", "phonebook", "automation", "trunk"] = "builtin"
    entry: RosterEntry | None = None
    trunk_id: str = ""
    ringing_timeout: float | None = None
    selection: DestinationSelection | None = None
    parking: ParkingDestination | None = None
    queue_agent: QueueAgentDestination | None = None
    account: AccountCallPlan | None = None
