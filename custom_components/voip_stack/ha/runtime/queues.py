# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Queue operations installed on an HA entry, independent of concrete HA adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol, TYPE_CHECKING

from ...apps.queue.coordinator import QueueCoordinator

if TYPE_CHECKING:
    from homeassistant.helpers.storage import Store
    from ...apps.queue.coordinator import QueueTicket
    from ...pbx.call.session import CallSession
    from ...pbx.call.snapshots import CallPrecondition
    from ...pbx.call.route_receipt import ForwardAdmissionReceipt
    from ...pbx.plan.roster import RosterEntry
    from ...pbx.plan.routing import RouteDecision


class EntryQueue(QueueCoordinator, ABC):
    """The same admission owner supplies stored configuration and observations to HA."""

    store: Store[dict[str, object]] | None

    @abstractmethod
    def refresh(self) -> None: ...

    @abstractmethod
    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]: ...

    @abstractmethod
    def configure(self, ref: str, changes: Mapping[str, object]) -> None: ...

    @abstractmethod
    def _snapshot(self) -> dict[str, object]: ...

    @abstractmethod
    def get_state(self, ref: str, phone: str | None = None) -> dict[str, object]: ...

    @abstractmethod
    def phone_summary(self, endpoint_id: str) -> list[dict[str, object]]: ...

    @abstractmethod
    def roster_entries(self) -> list[RosterEntry]: ...

    @abstractmethod
    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class QueueRouteRequest:
    """One exact ticket's admitted candidates and resolved offer policy."""

    session: CallSession
    manager: QueueCoordinator
    ticket: QueueTicket
    members: tuple[str, ...]
    decision: RouteDecision
    ring_timeout: float | None
    precondition: CallPrecondition


class QueueRouting(Protocol):
    """Submit queue offers to the existing common route admission owner."""

    async def __call__(self, request: QueueRouteRequest) -> ForwardAdmissionReceipt:
        """Return the actual accepted worker, including a fast completed result."""
        ...
