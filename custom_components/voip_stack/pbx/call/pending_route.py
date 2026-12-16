# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""An admitted routing decision, bound to one exact Call until withdrawal."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import Protocol, TYPE_CHECKING

from ...core.transactions import preserve
from .route_selection import RouteChoice

if TYPE_CHECKING:
    from .session import CallSession
    from .termination import TerminationIntent
    from .registry import CallRegistryOperations


class RouteProposalListener(Protocol):
    """The Call retains only its exact externally arbitrated proposal window."""

    @property
    def closed(self) -> bool: ...
    def submit(self, actor: object, choice: RouteChoice, commit: Callable[[], None]) -> None: ...
    def complete(self, actor: object) -> None: ...
    def expire(self) -> None: ...
    def close(self) -> None: ...


class RetiredRoute(Protocol):
    """The owner of a departed route can be joined after its logical withdrawal."""

    async def wait(self) -> None: ...


@dataclass(slots=True, eq=False)
class PendingRoute:
    """Hold only the current decision and its candidate-scoped control rights."""

    future: asyncio.Future[RouteChoice] | None = None
    invite: object | None = None
    ring_group_endpoint_ids: tuple[str, ...] = ()
    declined_endpoint_ids: set[str] = field(default_factory=set)
    outgoing_automation: bool = False
    defer_answer_projection: bool = False
    decision_scope: tuple[str, str] | None = None
    proposals: RouteProposalListener | None = None
    task: asyncio.Task[RouteChoice] | None = None
    forward_handoff: asyncio.Future[RetiredRoute | RouteChoice] | None = None
    _session: CallSession | None = field(default=None, init=False, repr=False)

    def publish(self, registry: CallRegistryOperations, call_id: str) -> None:
        """Register this exact decision on its existing or newly routed call."""
        session = registry.get_session(call_id)
        if session is None:
            session = registry.upsert(call_id, state="connecting", owner="router")
        if self._session is session and session.artifacts.pending_route is self:
            return
        if not session.live or self._session is not None:
            raise RuntimeError("The route belongs to another or ended call")
        preserve(self, "_session")
        preserve(session.artifacts, "pending_route")
        self._session = session
        session.artifacts.pending_route = self
        if registry.capture_source_identity is not None:
            registry.capture_source_identity(call_id, self.invite)

    def withdraw(self) -> bool:
        """Detach this receipt only. Delayed cleanup cannot remove a successor."""
        session = self._session
        if session is None or session.artifacts.pending_route is not self:
            return False
        preserve(session.artifacts, "pending_route")
        session.artifacts.pending_route = None
        return True

    def settle(self, intent: TerminationIntent | None) -> None:
        """Resolve this route's own remaining waiter at termination."""
        future = self.future
        if future is None or future.done():
            return
        if intent is None:
            future.cancel()
        else:
            future.set_result(RouteChoice(
                action="cancel", reason="Request Terminated", decline_reason=intent.reason,
            ))
