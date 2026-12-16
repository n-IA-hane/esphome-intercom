# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""An admitted timer owned and revoked by the exact Call resource."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ...core.clock import Clock, Timer

if TYPE_CHECKING:
    from ..call.session import CallSession
    from ..call.registry import CallRegistryOperations
    from ..call.operations import CallOperation

from ..call.session import CleanupStage
from ..call.operations import OperationRevoked


class CallDeadline:
    """Use the session cleanup owner for timers and their cancellation hooks."""

    def __init__(self, registry: CallRegistryOperations, session: CallSession, name: str, callback: Callable[[], None]) -> None:
        self.registry = registry
        self.session = session
        self.token = session.token
        self.name = name
        self.callback = callback
        self.handle: Timer | None = None
        self.on_close: Callable[[], None] | None = None
        self.closed = False
        self.operation: CallOperation | None = None

    def arm(self, loop: Clock, delay: float) -> None:
        if self.closed or self.operation is not None:
            raise RuntimeError("A deadline instance can be armed only once")
        operation = self.session.executor.admit("deadline", scope=self.name, replace=True)
        self.operation = operation
        try:
            if not self.registry.own_resource(
                self.token.call_id, self.name, self, self.close,
                stage=CleanupStage.OBSERVER, generation=self.token.generation,
            ):
                raise OperationRevoked("The deadline call is no longer current")
            self.handle = loop.call_later(delay, self._expired)
        except BaseException:
            self.cancel()
            raise

    def _expired(self) -> None:
        if self.closed:
            return
        operation = self.operation
        owned = any(resource.name == self.name and resource.value is self
                    for resource in self.session.resources)
        try:
            # Retire only this timer before its callback may install a new one.
            self._retire()
            if operation is not None and operation.current and owned:
                def publish() -> None:
                    self.callback()
                operation.commit(publish)
        except OperationRevoked:
            return
        finally:
            if operation is not None:
                operation.finish()

    def cancel(self) -> None:
        if self.operation is not None:
            self.operation.revoke()
        self._retire()

    def _retire(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.handle is not None:
            self.handle.cancel()
            self.handle = None
        session = self.registry.get_session(self.token.call_id)
        # During teardown the session already owns and closes this resource.
        if session is self.session and session.owns(self.token):
            self.registry.release_resource(
                self.token.call_id,
                self.name,
                value=self,
                generation=self.token.generation,
            )
        if self.on_close is not None:
            self.on_close()

    async def close(self, _reason: str) -> None:
        self.cancel()
