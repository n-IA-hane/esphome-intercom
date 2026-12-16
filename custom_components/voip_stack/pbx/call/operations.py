# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admission and re-admission of asynchronous work on authoritative calls.

Only synchronous mutations run inside a commit. Network operations, browser
readiness and application lifetimes run outside it. A capability identifies
the exact call, control and operation which admitted the work; neither a
matching generation nor a reused task name can renew a revoked capability.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass, field
import inspect
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from .session import CallSession, SessionTerminationResult
    from .control import CallControl
    from .termination import TerminationIntent, TerminationPreparation

T = TypeVar("T")


class OperationRevoked(RuntimeError):
    """The result belongs to an operation which no longer has commit rights."""


@dataclass(frozen=True, slots=True, eq=False)
class InitialRouteIdentity:
    """The unique pre-route identity of a Call, with no operation authority."""

    @property
    def current(self) -> bool:
        """An unadmitted route cannot supersede an application attachment."""
        return False


@dataclass(eq=False, slots=True)
class CallOperation:
    """Revocable right to commit one admitted call operation.

    An operation may publish provisional progress more than once. ``finish``
    closes its admission window; an accepted application or bridge keeps its
    own lifetime after that window closes.
    """

    executor: CallExecutor
    operation_id: int
    kind: str
    scope: str
    control: CallControl
    _revoked: bool = field(default=False, init=False, repr=False)
    _pending: set[asyncio.Task[object]] = field(default_factory=set, init=False, repr=False)

    @property
    def session(self) -> CallSession:
        return self.executor.session

    @property
    def current(self) -> bool:
        return self.executor.is_current(self)

    def require_current(self) -> None:
        if not self.current:
            raise OperationRevoked(
                f"Call operation {self.session.call_id}/{self.operation_id} is revoked"
            )

    def commit(self, mutation: Callable[[], T]) -> T:
        """Re-admit a completed I/O result and commit without an await gap."""
        return self.executor.commit(self, mutation)

    def terminate(
        self, intent: TerminationIntent, *, preparation: TerminationPreparation | None = None
    ) -> asyncio.Task[SessionTerminationResult]:
        """Claim preemptive termination before returning its supervised drain.

        Termination cannot roll back with a topology transaction: it revokes
        every pending admission before cancellation or transport I/O starts.
        """
        self.require_current()
        return self.session.start_termination(intent, preparation=preparation)

    def spawn(self, work: Coroutine[object, object, T], *, name: str = "") -> asyncio.Task[T]:
        """Own pending operation I/O under the existing session supervisor."""
        try:
            self.require_current()
        except BaseException:
            if inspect.iscoroutine(work):
                work.close()
            raise
        task = self.session.create_task(
            work, name=f"operation:{self.operation_id}:{name or self.kind}"
        )
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return task

    def adopt_task(self, task: asyncio.Task[object]) -> None:
        """Keep accepted work session-owned after the launching operation ends."""
        self.require_current()
        if task not in self.session.tasks:
            raise ValueError("An adopted task must already belong to this session")
        self._pending.discard(task)

    def revoke(self, *, cancel_pending: bool = False) -> None:
        self.executor.revoke(self, cancel_pending=cancel_pending)

    def finish(self) -> None:
        """Release commit rights without cancelling adopted/independent work."""
        self.revoke()


type ExecutorSnapshot = tuple[dict[int, CallOperation], dict[str, CallOperation], bool]


class CallExecutor:
    """The mutation admission owner for exactly one existing call session."""

    __slots__ = ("session", "_next_id", "_operations", "_scopes", "_closed")

    def __init__(self, session: CallSession) -> None:
        self.session = session
        self._next_id = 0
        self._operations: dict[int, CallOperation] = {}
        self._scopes: dict[str, CallOperation] = {}
        self._closed = False

    def admit(self, kind: str, *, scope: str = "", replace: bool = False) -> CallOperation:
        """Admit synchronously; scoped operations have one current owner."""
        self.session.ensure_live()
        if self._closed:
            raise OperationRevoked("The call executor is closed")
        kind, scope = str(kind).strip(), str(scope).strip()
        if not kind:
            raise ValueError("An operation requires a kind")
        previous = self._scopes.get(scope) if scope else None
        if previous is not None:
            if previous.current and not replace:
                raise RuntimeError(f"Call operation scope {scope!r} is already owned")
            self.revoke(previous)
        self._next_id += 1
        operation = CallOperation(self, self._next_id, kind, scope, self.session.control)
        self._operations[operation.operation_id] = operation
        if scope:
            self._scopes[scope] = operation
        return operation

    def is_current(self, operation: CallOperation) -> bool:
        session = self.session
        registry = session.state_runtime
        return bool(
            not self._closed
            and not operation._revoked
            and operation.executor is self
            and self._operations.get(operation.operation_id) is operation
            and (not operation.scope or self._scopes.get(operation.scope) is operation)
            and session.live
            and not session.absorbed_into_call_id
            and session.control is operation.control
            and (registry is None or registry.get_session(
                session.call_id, generation=session.generation
            ) is session)
        )

    def commit(self, operation: CallOperation, mutation: Callable[[], T]) -> T:
        return commit_operations((operation,), mutation)

    def revoke(self, operation: CallOperation, *, cancel_pending: bool = False) -> None:
        if operation.executor is not self:
            raise ValueError("The operation belongs to another executor")
        operation._revoked = True
        if self._operations.get(operation.operation_id) is operation:
            self._operations.pop(operation.operation_id)
        if operation.scope and self._scopes.get(operation.scope) is operation:
            self._scopes.pop(operation.scope)
        if cancel_pending:
            for task in tuple(operation._pending):
                current = asyncio.current_task(loop=task.get_loop())
                if task is not current and not task.done():
                    task.cancel()

    def revoke_all(self) -> None:
        """Preempt all commits before the session starts cancelling resources."""
        self._closed = True
        for operation in tuple(self._operations.values()):
            self.revoke(operation)

    def snapshot(self) -> ExecutorSnapshot:
        """Capture admission identities for a synchronous handoff rollback."""
        return dict(self._operations), dict(self._scopes), self._closed

    def restore(self, snapshot: ExecutorSnapshot) -> None:
        """Undo only admission changes made inside a failed no-await cutover."""
        operations, scopes, closed = snapshot
        if self._closed and not closed:
            raise OperationRevoked("A terminal executor cannot be restored")
        for operation in tuple(self._operations.values()):
            if operation.operation_id not in operations:
                self.revoke(operation, cancel_pending=True)
        self._operations, self._scopes, self._closed = dict(operations), dict(scopes), closed
        for operation in self._operations.values():
            operation._revoked = False


def commit_operations(operations: Iterable[CallOperation], mutation: Callable[[], T]) -> T:
    """Commit a coordinated C1/C2 mutation after checking every participant.

    No lock is held over I/O. Python's event-loop turn contains the complete
    validation and topology transaction; callbacks can observe only its final
    committed snapshot. Re-entrant publication cannot admit a stale operation.
    """
    admitted = tuple(dict.fromkeys(operations))
    if not admitted:
        raise ValueError("A mutation requires at least one operation")
    if inspect.iscoroutinefunction(mutation):
        raise TypeError("A call commit must be synchronous")
    for operation in admitted:
        operation.require_current()
    sessions = tuple(dict.fromkeys(operation.session for operation in admitted))
    runtime = sessions[0].state_runtime
    if any(session.state_runtime is not runtime for session in sessions):
        raise ValueError("Coordinated operations must belong to one PBX runtime")
    with sessions[0].mutation_transaction(*sessions[1:]):
        for operation in admitted:
            operation.require_current()
        result = mutation()
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("A call commit returned asynchronous work")
        return result
