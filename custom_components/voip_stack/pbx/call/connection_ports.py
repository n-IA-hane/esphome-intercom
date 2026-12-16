# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Media interfaces installed on the Call runtime and used by its connection owner."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from .leg_driver import LegDriver
    from .session import CallSession


class VideoUpgradePort(Protocol):
    @property
    def task(self) -> asyncio.Task[object] | None: ...
    def start(self, session: CallSession, work: Coroutine[object, object, object]) -> asyncio.Task[object]: ...


class CurrentConnection(Protocol):
    @property
    def current(self) -> bool: ...
    def require_current(self) -> None: ...


class CurrentAttachment(Protocol):
    @property
    def current(self) -> bool: ...
    @property
    def owner(self) -> object: ...
    def detach(self) -> bool: ...


class ConnectionPort(Protocol):
    def flush_pending(self) -> None: ...


class PreparedConnectionPort(Protocol):
    @property
    def stream(self) -> ConnectionPort: ...
    @property
    def attachment(self) -> CurrentAttachment: ...
    @property
    def reversible(self) -> bool: ...
    def validate(self) -> None: ...
    def commit(self, *, flush: bool = True) -> CurrentAttachment: ...
    def finish(self) -> None: ...
    def restore_previous(self) -> bool: ...


class RetirableConnection(Protocol):
    async def stop(self) -> None: ...


class ConversationRelay(RetirableConnection, Protocol):
    @property
    def video_upgrade(self) -> VideoUpgradePort: ...
    @property
    def prepared_attachments(self) -> tuple[PreparedConnectionPort, ...]: ...


class PreparedConnectionBackend(Protocol):
    @property
    def relay(self) -> ConversationRelay: ...
    def validate(self) -> None: ...
    def commit(self, *, commit_owner: Callable[[ConversationRelay], None],
               ownership_sessions: tuple[CallSession, ...]) -> object: ...
    async def rollback(self) -> None: ...


class ConnectionFactory(Protocol):
    async def __call__(self, session: CallSession, source_driver: LegDriver,
                       destination_driver: LegDriver, source: object, destination: object, /,
                       *, provisional: bool = False) -> PreparedConnectionBackend: ...


class OptionalConnectionVideo(Protocol):
    async def __call__(self, session: CallSession, source_driver: LegDriver,
                       destination_driver: LegDriver, connection: ConversationRelay,
                       receipt: CurrentConnection, /) -> object: ...
