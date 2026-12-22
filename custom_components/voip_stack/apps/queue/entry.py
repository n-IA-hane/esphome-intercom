# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve and admit the exact queue ticket selected by the Plan."""

from dataclasses import dataclass

from .coordinator import QueueCoordinator, QueueDefinition, QueueExit, QueueTicket


@dataclass(frozen=True, slots=True)
class QueueEntry:
    coordinator: QueueCoordinator
    queue: QueueDefinition
    call_id: str
    generation: int
    source_endpoint_id: str = ""

    @classmethod
    def resolve(cls, coordinator: QueueCoordinator | None, reference: str,
                call_id: str, generation: int, source_endpoint_id: str = "") -> "QueueEntry | None":
        if coordinator is None:
            return None
        queue = coordinator.resolve(reference)
        return cls(coordinator, queue, call_id, generation, source_endpoint_id) if queue is not None else None

    def rejection(self, *, retained_queue: str = "") -> QueueExit | None:
        return self.coordinator.admission_rejection(self.queue.queue_id, retained_queue=retained_queue,
                                                    source_endpoint_id=self.source_endpoint_id)

    def announces(self, rejection: QueueExit) -> bool:
        """Only explicit audio requires answering a rejected entry."""
        return (not self.coordinator.closed and self.coordinator.policy(self.queue.queue_id).prompt(
            rejection.cause.removeprefix("queue_")) is not None)

    def preflight(self, *, retained_queue: str = "") -> QueueExit | None:
        rejection = self.rejection(retained_queue=retained_queue)
        if rejection is not None:
            if self.announces(rejection):
                return None
            self.refused(rejection)
        return rejection

    def refused(self, rejection: QueueExit) -> None:
        self.coordinator.record_rejection(self.queue.queue_id, self.call_id, self.generation, rejection)

    def admit(self) -> QueueTicket:
        return self.coordinator.enqueue(self.queue.queue_id, self.call_id, self.generation,
                                        source_endpoint_id=self.source_endpoint_id)
