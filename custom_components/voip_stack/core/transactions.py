# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Synchronous rollback journal shared by facts and media consumer commits.

This module knows no call, driver, application or external framework. Nested
successful journals transfer their undo actions to the enclosing publication;
no transaction is final merely because an inner context body returned.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
import inspect
import logging
from types import TracebackType
from typing import Literal


_CURRENT: ContextVar[MutationJournal | None] = ContextVar("voip_mutation_journal", default=None)
_GUARDS: ContextVar[tuple[Callable[[], bool], ...]] = ContextVar("voip_rollback_guards", default=())
_LOGGER = logging.getLogger(__name__)


def _task() -> asyncio.Task[object] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def current_journal() -> MutationJournal | None:
    """Return the unresolved journal owned by this exact executing task."""
    journal = _CURRENT.get()
    if journal is None or journal.resolved or journal.owner_task is not _task():
        return None
    return journal


def on_rollback(callback: Callable[[], object]) -> bool:
    """Retain one synchronous undo action until the outer publication succeeds."""
    journal = current_journal()
    if journal is None:
        return False
    guards = _GUARDS.get()
    def undo() -> None:
        if all(guard() for guard in guards):
            result = callback()
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("A mutation rollback must not suspend")
    journal.actions.append(undo)
    return True


def preserve(owner: object, *names: str) -> bool:
    """Capture selected identity/flags before mutating an existing owner."""
    if current_journal() is None:
        return False
    saved: tuple[tuple[str, object], ...] = tuple((name, getattr(owner, name)) for name in names)
    def undo() -> None:
        for name, value in saved:
            setattr(owner, name, value)
    return on_rollback(undo)


def _notify(callback: Callable[[], object]) -> None:
    try:
        result = callback()
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("A committed notification must not suspend")
    except Exception:
        # Committed facts cannot be recalled after an observer was notified.
        # Finish the other notifications even when one adapter is defective.
        _LOGGER.exception("Committed mutation notification failed")


def after_commit(callback: Callable[[], object]) -> None:
    """Publish irreversible results only when the outer transaction succeeds."""
    journal = current_journal()
    guards = _GUARDS.get()
    def notify() -> object:
        if all(guard() for guard in guards):
            return callback()
        return None
    if journal is None:
        _notify(notify)
    else:
        journal.notifications.append(notify)


def on_commit(callback: Callable[[], object]) -> None:
    """Record immutable results before external postcommit notifications.

    This hook is for synchronous observation capture, never I/O or callbacks into
    applications. All nested records are prepared after outer success, before any
    notification can reenter a committed owner. Rollback discards both stages.
    """
    journal = current_journal()
    if journal is None:
        _notify(callback)
    else:
        journal.records.append(callback)


@contextmanager
def guard_rollback(condition: Callable[[], bool]) -> Iterator[None]:
    """Exclude irreversible revocation without teaching the journal its type."""
    token = _GUARDS.set((*_GUARDS.get(), condition))
    try:
        yield
    finally:
        _GUARDS.reset(token)


class MutationJournal:
    """Own rollback, record capture and postcommit notifications for one scope."""

    def __init__(self) -> None:
        self.actions: list[Callable[[], None]] = []
        self.notifications: list[Callable[[], object]] = []
        self.records: list[Callable[[], object]] = []
        self.parent: MutationJournal | None = None
        self.owner_task: asyncio.Task[object] | None = None
        self.resolved = False
        self._token: Token[MutationJournal | None] | None = None

    def __enter__(self) -> MutationJournal:
        if self._token is not None or self.resolved:
            raise RuntimeError("A mutation journal cannot be reused")
        self.parent = current_journal()
        self.owner_task = _task()
        self._token = _CURRENT.set(self)
        return self

    def rollback(self) -> None:
        """Run the retained undo actions once, reporting every cleanup error."""
        if self.resolved:
            return
        self.resolved = True
        actions, self.actions = self.actions, []
        self.notifications = []
        self.records = []
        errors = []
        for action in reversed(actions):
            try:
                action()
            except BaseException as error:
                errors.append(error)
        if errors:
            raise BaseExceptionGroup("Mutation rollback failed", errors)

    def commit(self) -> None:
        """Transfer nested work or publish one complete outer transaction."""
        if self.resolved:
            return
        if self.parent is not None and not self.parent.resolved:
            self.parent.actions.extend(self.actions)
            self.parent.records.extend(self.records)
            self.parent.notifications.extend(self.notifications)
            records = []
            notifications = []
        else:
            records = self.records
            notifications = self.notifications
        self.actions = []
        self.records = []
        self.notifications = []
        self.resolved = True
        for callback in records:
            _notify(callback)
        for callback in notifications:
            _notify(callback)

    def __exit__(self, error_type: type[BaseException] | None,
                 error: BaseException | None, traceback: TracebackType | None) -> Literal[False]:
        token = self._token
        if token is None:
            raise RuntimeError("The mutation journal was not entered")
        try:
            if error_type is not None:
                try:
                    self.rollback()
                except BaseException as rollback_error:
                    if error is None:
                        raise
                    raise BaseExceptionGroup("Mutation and rollback failed", [error, rollback_error]) from None
            elif not self.resolved:
                self.commit()
        finally:
            _CURRENT.reset(token)
        return False
