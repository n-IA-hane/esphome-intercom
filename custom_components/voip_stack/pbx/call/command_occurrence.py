# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""An explicit command may address one Call generation and one exact Dial operation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .operations import OperationRevoked

if TYPE_CHECKING:
    from .operations import CallOperation
    from .registry import CallRegistryOperations
    from .session import CallSession


@dataclass(frozen=True, slots=True)
class CallCommandOccurrence:
    registry: CallRegistryOperations
    session: CallSession
    dial: CallOperation | None

    @classmethod
    def resolve(cls, registry: CallRegistryOperations, call_id: str, *, generation: int | None,
                dial_id: int | None) -> CallCommandOccurrence | None:
        if registry.absorbed_into_call_id(call_id):
            return None
        session = registry.control_session(call_id)
        if session is None or not session.live or (generation is not None and session.generation != generation):
            return None
        operation = None
        if dial_id is not None:
            attempt = session.artifacts.dial_attempt
            if attempt is None or attempt.operation.operation_id != dial_id or not attempt.operation.current:
                return None
            operation = attempt.operation
        return cls(registry, session, operation)

    @property
    def current(self) -> bool:
        if not self.session.live or self.registry.get_session(self.session.call_id) is not self.session:
            return False
        if self.dial is None:
            return True
        attempt = self.session.artifacts.dial_attempt
        return bool(attempt is not None and attempt.operation is self.dial and self.dial.current)

    def require_current(self) -> None:
        if not self.current:
            raise OperationRevoked("The selected call or Dial changed during the operation")
