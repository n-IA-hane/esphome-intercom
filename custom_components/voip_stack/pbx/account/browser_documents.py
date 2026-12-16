# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Live account/document contacts, independent of call and media permissions.

A document is a contact while its authenticated HA connection owns an unexpired
lease. Views are not contacts: repeated selectors for the same document resolve
to the same record. The connection token is captured by cleanup callbacks, so a
disconnect from a previous connection cannot withdraw its replacement.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from time import monotonic
from types import MappingProxyType
from ...core.clock import Timer

type ScheduleExpiry = Callable[[float, Callable[[], frozenset[str]]], Timer]


DOCUMENT_LEASE_SECONDS = 60.0
DOCUMENT_RENEW_SECONDS = 20.0


@dataclass(frozen=True, slots=True)
class BrowserDocument:
    endpoint_id: str
    document_id: str
    user_id: str
    connection: object
    token: object
    expires_at: float
    connection_epoch: int = 0


@dataclass(frozen=True, slots=True)
class BrowserDocumentSubscription:
    """One selector's cleanup handle on a shared document contact."""

    contact: BrowserDocument
    token: object


class BrowserDocuments:
    """The sole owner of browser presence; reads never grant call authority."""

    def __init__(self, *, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._documents: dict[tuple[str, str], BrowserDocument] = {}
        self._subscriptions: dict[object, dict[object, BrowserDocumentSubscription]] = {}
        self._listeners: list[Callable[[frozenset[str]], None]] = []
        self._schedule: ScheduleExpiry | None = None
        self._timer: Timer | None = None

    def bind(self, schedule: ScheduleExpiry, on_change: Callable[[frozenset[str]], None]) -> None:
        """Attach the entry's event-loop timer and projection sink once."""
        if self._schedule is None:
            self._schedule = schedule
            self._listeners.append(on_change)
            self._reschedule()

    def _changed(self, identities: Iterable[str]) -> None:
        self._reschedule()
        changed = frozenset(identities)
        if changed:
            for listener in tuple(self._listeners):
                listener(changed)

    def _reschedule(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._schedule is not None and self._documents:
            remaining = min(row.expires_at for row in self._documents.values()) - self._clock()
            self._timer = self._schedule(max(0.0, remaining), self.expire)

    def expire(self) -> frozenset[str]:
        now = self._clock()
        expired = [key for key, row in self._documents.items() if row.expires_at <= now]
        identities = {self._documents[key].endpoint_id for key in expired}
        for key in expired:
            self._subscriptions.pop(self._documents[key].token, None)
            del self._documents[key]
        self._changed(identities)
        return frozenset(identities)

    def acquire(self, endpoint_id: str, document_id: str, connection: object,
                user_id: str, *, lease_seconds: float = DOCUMENT_LEASE_SECONDS,
                connection_epoch: int = 0) -> BrowserDocument:
        endpoint_id, document_id, user_id = str(endpoint_id).strip(), str(document_id).strip(), str(user_id).strip()
        if not endpoint_id or not document_id or not user_id or lease_seconds <= 0:
            raise ValueError("A live document requires an account, document, authenticated user and positive lease")
        self.expire()
        key = (endpoint_id, document_id)
        previous = self._documents.get(key)
        if previous is not None and previous.user_id != user_id:
            raise ValueError("The document belongs to another authenticated user")
        if previous is not None and previous.connection is connection and connection_epoch < previous.connection_epoch:
            raise ValueError("The document connection epoch was superseded")
        token = previous.token if previous is not None and previous.connection is connection and previous.connection_epoch == connection_epoch else object()
        if previous is not None and token is not previous.token:
            self._subscriptions.pop(previous.token, None)
        row = BrowserDocument(endpoint_id, document_id, user_id, connection, token,
                              self._clock() + lease_seconds, connection_epoch)
        self._documents[key] = row
        self._changed({endpoint_id} if previous is None or token is not previous.token else ())
        return row

    def subscribe(self, endpoint_id: str, document_id: str, connection: object,
                  user_id: str, *, connection_epoch: int = 0) -> BrowserDocumentSubscription:
        """Aliases retain one contact until their final current handle closes."""
        contact = self.acquire(endpoint_id, document_id, connection, user_id,
            connection_epoch=connection_epoch)
        handle = BrowserDocumentSubscription(contact, object())
        self._subscriptions.setdefault(contact.token, {})[handle.token] = handle
        return handle

    def unsubscribe(self, captured: BrowserDocumentSubscription) -> bool:
        references = self._subscriptions.get(captured.contact.token)
        if references is None or references.get(captured.token) is not captured:
            return False
        references.pop(captured.token)
        if references:
            return False
        self._subscriptions.pop(captured.contact.token, None)
        return self.withdraw(captured.contact)

    def renew(self, document_id: str, connection: object, user_id: str,
              *, lease_seconds: float = DOCUMENT_LEASE_SECONDS,
              connection_epoch: int = 0) -> tuple[str, ...]:
        """Renew only contacts already owned by this exact live connection."""
        if lease_seconds <= 0:
            raise ValueError("A live document requires a positive lease")
        self.expire()
        identities = []
        for key, row in tuple(self._documents.items()):
            if (row.document_id == document_id and row.connection is connection and row.user_id == user_id
                    and row.connection_epoch == connection_epoch):
                self._documents[key] = replace(row, expires_at=self._clock() + lease_seconds)
                identities.append(row.endpoint_id)
        self._reschedule()
        return tuple(sorted(identities))

    def withdraw(self, captured: BrowserDocument) -> bool:
        key = (captured.endpoint_id, captured.document_id)
        current = self._documents.get(key)
        if current is None or current.token is not captured.token:
            # Account migration can rename a live contact without replacing
            # its connection. Its original disconnect callback still owns it.
            found = next(((identity, row) for identity, row in self._documents.items()
                          if row.token is captured.token), None)
            if found is None:
                return False
            key, current = found
        del self._documents[key]
        self._subscriptions.pop(current.token, None)
        self._changed({current.endpoint_id})
        return True

    def is_current(self, captured: BrowserDocument) -> bool:
        current = self._documents.get((captured.endpoint_id, captured.document_id))
        return bool(current is not None and current.token is captured.token and current.expires_at > self._clock())

    def documents_for(self, endpoint_id: str) -> tuple[BrowserDocument, ...]:
        now = self._clock()
        return tuple(row for row in self._documents.values()
                     if row.endpoint_id == endpoint_id and row.expires_at > now)

    def count(self, endpoint_id: str) -> int:
        return len(self.documents_for(endpoint_id))

    @property
    def counts(self) -> Mapping[str, int]:
        now = self._clock()
        counts: dict[str, int] = {}
        for row in self._documents.values():
            if row.expires_at > now:
                counts[row.endpoint_id] = counts.get(row.endpoint_id, 0) + 1
        return MappingProxyType(counts)

    def remove_account(self, endpoint_id: str) -> None:
        keys = [key for key in self._documents if key[0] == endpoint_id]
        for key in keys:
            self._subscriptions.pop(self._documents[key].token, None)
            del self._documents[key]
        self._changed({endpoint_id} if keys else ())

    def snapshot(self) -> tuple[BrowserDocument, ...]:
        """Captured records for the synchronous account-identity transaction."""
        return tuple(self._documents.values())

    def restore(self, records: Iterable[BrowserDocument]) -> None:
        identities = set(self.counts)
        self._documents = {(row.endpoint_id, row.document_id): row for row in records}
        self._changed(identities | set(self.counts))

    def rekey_accounts(self, mapping: Mapping[str, str], *, apply: bool = True) -> None:
        candidate: dict[tuple[str, str], BrowserDocument] = {}
        for row in self._documents.values():
            moved = replace(row, endpoint_id=mapping.get(row.endpoint_id, row.endpoint_id))
            key = (moved.endpoint_id, moved.document_id)
            if key in candidate and candidate[key].token is not moved.token:
                raise ValueError("Account identity change collides with a live document")
            candidate[key] = moved
        if apply:
            previous = set(self.counts)
            self._documents = candidate
            self._changed(previous | set(self.counts))

    def close(self) -> None:
        identities = set(self.counts)
        self._documents.clear()
        self._subscriptions.clear()
        self._changed(identities)
        self._listeners.clear()
        self._schedule = None

