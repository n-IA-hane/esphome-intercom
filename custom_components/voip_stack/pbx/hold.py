# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Own accepted hold/resume revisions of permanent Call participants.

Drivers prepare and apply complete media contracts. This owner admits that
work, commits its typed facts once, and supervises only its captured cleanup.
No Call-wide held phase, protocol message or transport decision lives here.
"""

from __future__ import annotations

import asyncio
import inspect
from functools import partial
from collections.abc import Awaitable, Callable, Iterable
from typing import TypeVar
from weakref import ref

from ..core.transactions import after_commit, preserve
from .bridge.conversation_wait import accepted_hold
from .call.leg_driver import LegDriver
from .call.session import SessionHandoff
from .call.operations import CallOperation, OperationRevoked
from .call.media_receipt import HoldMediaRevision, HoldReceipt


T = TypeVar("T")


class PreparedHold:
    """An admitted revision from preparation through publication and drain."""

    def __init__(
        self,
        driver: LegDriver,
        prepare: Callable[[], HoldMediaRevision],
    ) -> None:
        driver.require_current()
        self.driver = driver
        self.session = driver.session
        self.leg = driver.leg
        self.control = self.session.control
        self.resources = driver.capture_resources()
        self.previous = self.leg.accepted_media_receipt
        self.operation: CallOperation = self.session.executor.admit("hold-media")
        self.receipt: HoldReceipt | None = None
        self.applied = False
        self.ready = False
        self.discarded = False
        self._discard_task: asyncio.Task[None] | None = None
        self._discard_error: BaseException | None = None
        self._retire_task: asyncio.Task[None] | None = None
        try:
            self.revision = prepare()
        except BaseException:
            self.operation.finish()
            raise
        try:
            self.validate()
        except BaseException as error:
            try:
                self.withdraw()
            except BaseException as cleanup_error:
                raise BaseExceptionGroup(
                    "Hold preparation and cleanup failed", [error, cleanup_error]
                ) from None
            raise

    def require_owner(self) -> None:
        """Re-admit the exact participation after every technical await."""
        self.operation.require_current()
        if (
            self.discarded
            or self.driver.session is not self.session
            or self.driver.leg is not self.leg
            or self.leg.driver is not self.driver
            or not self.driver.current()
            or not self.resources.current
            or self.leg.accepted_media_receipt is not self.previous
        ):
            raise OperationRevoked("The prepared hold participation changed")

    def validate(self) -> None:
        """Reject an obsolete preparation before any physical application."""
        self.require_owner()
        if self.applied:
            raise OperationRevoked("The hold media revision was already applied")
        self.revision.validate()

    def apply(self, mutation: Callable[[], T]) -> T:
        """Apply the driver's prepared full contract without changing facts."""
        self.validate()
        result = mutation()
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("A physical hold publication must be synchronous")
        if not self.revision.applied_current:
            raise RuntimeError("The driver did not apply its accepted media revision")
        self.applied = True
        return result

    def finish(self) -> None:
        """Mark all technical attachments ready for the accepted commit."""
        if self.receipt is not None:
            # A surrounding connection flush may follow its own membership
            # cutover. This revision already committed before that cutover;
            # repeating its no-op completion cannot renew any commit right.
            return
        self.require_owner()
        if not self.applied or not self.revision.applied_current:
            raise OperationRevoked("The applied hold media revision changed")
        self.ready = True

    def require_accepted(self) -> None:
        """Fence the synchronous commit after signaling installed its answer."""
        self.require_owner()
        if not self.applied or not self.ready or not self.revision.applied_current:
            raise OperationRevoked("The accepted hold media revision changed")

    def withdraw(self) -> None:
        """Revoke and begin this preparation's exact, idempotent cleanup."""
        if self.receipt is not None:
            return
        if self._discard_error is not None:
            raise self._discard_error
        if not self.discarded:
            self.discarded = True
            self.operation.revoke()
            try:
                work = self.revision.discard()
            except BaseException as error:
                self._discard_error = error
                raise
            if work is not None:
                async def finish_discard(pending: Awaitable[None]) -> None:
                    await pending

                self._discard_task = self.session.create_cleanup_task(
                    finish_discard(work),
                    name=f"hold-discard:{self.operation.operation_id}",
                )

    async def discard(self) -> None:
        """Join one exact rollback without recalling committed accepted facts."""
        self.withdraw()
        if self._discard_task is not None:
            await asyncio.shield(self._discard_task)

    def start_retirement(self) -> None:
        """Retain one drain after commit, including reentrant successor commits."""
        if self.receipt is None:
            raise RuntimeError("An uncommitted hold has no retiring predecessor")
        if self._retire_task is None:
            self._retire_task = self.session.create_cleanup_task(
                self.revision.retire(),
                name=f"hold-retirement:{self.operation.operation_id}",
            )

    async def retire(self) -> None:
        """Wait for the same physical drain and propagate its actual error."""
        self.start_retirement()
        assert self._retire_task is not None
        await asyncio.shield(self._retire_task)


def commit_hold_updates(
    updates: Iterable[PreparedHold],
    *,
    publish: Callable[[], None] | None = None,
) -> tuple[HoldReceipt, ...]:
    """Commit coordinated accepted facts and required projection mutations once.

    This is a required synchronous commit, not an observer notification.
    A failure rolls back facts and receipt identities; a driver whose wire
    answer is already accepted must retire/compensate that exact contract.
    It must not silently reinstall an older SDP description.
    """
    captured = tuple(updates)
    if not captured:
        raise ValueError("A hold commit requires an admitted media revision")
    sessions = tuple(dict.fromkeys(update.session for update in captured))
    registry = sessions[0].state_runtime
    if any(session.state_runtime is not registry for session in sessions):
        raise ValueError("Coordinated media revisions require one PBX runtime")
    if len({id(update.leg) for update in captured}) != len(captured):
        raise ValueError("A hold commit cannot replace one participation twice")
    committed = tuple(update.receipt for update in captured)
    if any(receipt is not None for receipt in committed):
        if not all(receipt is not None and receipt.current for receipt in committed):
            raise OperationRevoked("The accepted hold receipt was superseded")
        return tuple(receipt for receipt in committed if receipt is not None)
    for update in captured:
        update.require_accepted()
    receipts = []
    with SessionHandoff(registry, *sessions):
        for update in captured:
            update.require_accepted()
            receipt = HoldReceipt(
                update.session,
                update.leg,
                update.driver,
                update.control,
                update.resources,
                update.revision.accepted,
                ref(update.previous) if update.previous is not None else None,
                update.revision,
            )
            preserve(update, "receipt")
            update.leg.install_accepted_media(receipt)
            update.receipt = receipt
            receipts.append(receipt)
        if publish is not None:
            result = publish()
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("An accepted hold publication must be synchronous")
        for update in captured:
            update.operation.finish()
            after_commit(update.start_retirement)
            previous, current = update.previous, update.receipt
            if previous is not None and current is not None and (
                    previous.accepted.remotely_held != current.accepted.remotely_held
                    or previous.accepted.local_hold_requested != current.accepted.local_hold_requested):
                after_commit(partial(accepted_hold, current))
    return tuple(receipts)


def adopt_installed_media(driver: LegDriver, revision: HoldMediaRevision) -> HoldReceipt:
    """Commit a driver's initially accepted contract through the same owner.

    Creation of a permanent port may precede its first publication. Its driver
    proves that the described contract is already installed; this entry does
    not negotiate, allocate a replacement, or infer acceptance from Call phase.
    """
    previous = driver.leg.accepted_media_receipt
    driver.require_current()
    revision.validate()
    if (
        previous is not None
        and previous.driver is driver
        and previous.accepted == revision.accepted
        and previous.current
    ):
        return previous
    prepared = PreparedHold(driver, lambda: revision)
    prepared.apply(lambda: None)
    prepared.finish()
    receipt, = commit_hold_updates((prepared,))
    return receipt
