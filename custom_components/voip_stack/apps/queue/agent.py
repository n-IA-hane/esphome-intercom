# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One authenticated queue key, independent of the host and caller transport."""

from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from typing import Protocol

from .coordinator import QueueCoordinator
from ...pbx.application import ApplicationCall
from ...pbx.plan.directory import QueueAgentControl, QueueAgentDestination
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent


def queue_agent_address(manager: QueueCoordinator | None, target: QueueAgentDestination | None,
                        endpoint_id: str) -> tuple[str, str, QueueAgentControl] | None:
    """Bind the selected queue key only to its authenticated member."""
    if manager is None or target is None:
        return None
    queue = manager.resolve(target.queue)
    if queue is None or endpoint_id not in queue.members:
        return None
    return queue.queue_id, endpoint_id, target.control


class AgentState(Protocol):
    """The authenticated queue member's narrow persistent-intent capability."""

    def read(self) -> str:
        """Read only this authenticated member's current intent."""
        ...

    def write(self, state: str) -> None:
        """Apply a validated intent to the same member and queue."""
        ...


@dataclass(slots=True)
class QueueAgent:
    call: ApplicationCall
    states: AgentState
    control: QueueAgentControl
    confirm: Callable[[str], Awaitable[None]] | None = None

    async def run(self) -> None:
        """Answer, apply the authenticated membership key and complete the Call."""
        try:
            await self.call.answer()
            self.call.require_current()
            previous = self.states.read()
            state = ("available" if previous == "logged_out" else "logged_out") if self.control == QueueAgentControl.LOGIN else (
                "available" if previous == "paused" else "paused")
            self.states.write(state)
            if self.confirm is not None:
                event = ("logout" if state == "logged_out" else "pause" if state == "paused"
                         else "resume" if previous == "paused" else "login")
                await self.confirm(event)
        finally:
            self.call.finish(TerminationIntent(TerminalReason.COMPLETED, detail="queue_agent_complete"))

    def stopping(self, _reason: str) -> None:
        """Leave participation retirement to the common host."""
        pass

    async def close(self) -> None:
        """The membership key owns no additional policy resources."""
        pass
