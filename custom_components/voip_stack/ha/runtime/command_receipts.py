# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bounded HA request receipts; they confer no Call or media authority.

A document supplies a monotonic sequence and opaque nonce. Completed receipts
may be evicted, but their scope's high-water mark survives for this runtime's
lifetime. An expired retry is rejected, never reinterpreted as a new command.
The accepted task belongs to the runtime; cancelling a reply waiter does not
cancel the operation. Ordinary PBX admission still decides every mutation.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
import re


REQUEST_ID_PATTERN = r"[1-9][0-9]{0,15}:[A-Za-z0-9._-]{1,96}"
MAX_REQUEST_SEQUENCE = 2**53 - 1


class CommandReceiptError(ValueError):
    """The request cannot enter the authoritative receipt owner."""


@dataclass(frozen=True, slots=True)
class CommandScope:
    """Authenticated account/document identity, independent of media state."""

    user_id: str
    document_id: str
    endpoint_id: str


@dataclass(frozen=True, slots=True)
class CommandReceipt[Result]:
    """One exact accepted request and its shared result or failure."""

    request_id: str
    fingerprint: str
    task: asyncio.Task[Result]


class CommandReceipts[Result]:
    """Retain accepted tasks and reject stale retries after bounded eviction."""

    def __init__(self, *, capacity: int = 256, scope_capacity: int = 4096) -> None:
        if capacity < 1 or scope_capacity < 1:
            raise ValueError("Receipt capacities must be positive")
        self._capacity = capacity
        self._scope_capacity = scope_capacity
        self._high_water: dict[CommandScope, int] = {}
        self._receipts: OrderedDict[tuple[CommandScope, int], CommandReceipt[Result]] = OrderedDict()

    def admit(
        self,
        scope: CommandScope,
        request_id: str,
        fingerprint: str,
        work: Callable[[], Coroutine[object, object, Result]],
        spawn: Callable[[Coroutine[object, object, Result]], asyncio.Task[Result]],
    ) -> asyncio.Task[Result]:
        """Join an identical request or register its task before work begins."""
        if not all((scope.user_id, scope.document_id, scope.endpoint_id)):
            raise CommandReceiptError("A request requires an authenticated document and account")
        if re.fullmatch(REQUEST_ID_PATTERN, request_id) is None:
            raise CommandReceiptError("Invalid document request identifier")
        sequence = int(request_id.partition(":")[0])
        if sequence > MAX_REQUEST_SEQUENCE:
            raise CommandReceiptError("Document request sequence is out of range")
        key = (scope, sequence)
        previous = self._receipts.get(key)
        if previous is not None:
            if previous.request_id != request_id or previous.fingerprint != fingerprint:
                raise CommandReceiptError("This document request identifier was used for another intention")
            return previous.task
        if sequence <= self._high_water.get(scope, 0):
            raise CommandReceiptError("This document request receipt has expired; refresh the authoritative state")
        if scope not in self._high_water and len(self._high_water) >= self._scope_capacity:
            raise CommandReceiptError("The document request history is full")
        self._make_room()
        if len(self._receipts) >= self._capacity:
            raise CommandReceiptError("Too many accepted document requests are still pending")
        # The supplied runtime spawner defers execution. Register the receipt
        # before eager HA tasks can enter an adapter or emit a projection.
        coroutine = work()
        try:
            task = spawn(coroutine)
        except BaseException:
            coroutine.close()
            raise
        self._high_water[scope] = sequence
        self._receipts[key] = CommandReceipt(request_id, fingerprint, task)
        task.add_done_callback(self._observe)
        return task

    def _make_room(self) -> None:
        for key, receipt in tuple(self._receipts.items()):
            if len(self._receipts) < self._capacity:
                return
            if receipt.task.done():
                del self._receipts[key]

    @staticmethod
    def _observe(task: asyncio.Task[Result]) -> None:
        # Every waiter may have gone away. Observe the failure while keeping
        # the same task available for an explicit retry to receive it.
        if not task.cancelled():
            task.exception()
