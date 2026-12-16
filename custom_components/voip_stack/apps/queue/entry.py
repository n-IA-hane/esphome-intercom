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

    @classmethod
    def resolve(cls, coordinator: QueueCoordinator | None, reference: str,
                call_id: str, generation: int) -> "QueueEntry | None":
        if coordinator is None:
            return None
        queue = coordinator.resolve(reference)
        return cls(coordinator, queue, call_id, generation) if queue is not None else None

    def preflight(self, *, retained_queue: str = "") -> QueueExit | None:
        rejection = self.coordinator.admission_rejection(self.queue.queue_id, retained_queue=retained_queue)
        if rejection is not None:
            self.refused(rejection)
        return rejection

    def refused(self, rejection: QueueExit) -> None:
        self.coordinator.record_rejection(self.queue.queue_id, self.call_id, self.generation, rejection)

    def admit(self) -> QueueTicket:
        return self.coordinator.enqueue(self.queue.queue_id, self.call_id, self.generation)
