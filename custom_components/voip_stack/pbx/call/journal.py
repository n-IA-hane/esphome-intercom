# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Ordered immutable occurrences emitted by the committed Call owner.

The registry retains no history: consumers receive records synchronously and
the dispatch queue is drained before the outer publisher returns. Reentrant
commits join that queue in order. A consumer that retains history owns its
own bounded storage; records never carry media frames or mutable authorities.
"""

from dataclasses import dataclass

from .activity import CallActivity
from .causes import TerminalReason
from .snapshots import CallStateSnapshot


@dataclass(frozen=True, slots=True)
class CallCommitRecord:
    sequence: int
    snapshot: CallStateSnapshot
    activities: tuple[CallActivity, ...]

    @property
    def call_id(self) -> str:
        return self.snapshot.call_id

    @property
    def generation(self) -> int:
        return self.snapshot.generation

    @property
    def cause(self) -> TerminalReason | None:
        intent = self.snapshot.termination_intent
        return intent.reason if intent is not None else None
