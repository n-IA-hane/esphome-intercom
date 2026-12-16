# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish or withdraw application consumers on the exact prepared participant."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, TYPE_CHECKING

from ...core.task_cleanup import async_wait_for_cleanup
from .media_leg import MediaConnection

if TYPE_CHECKING:
    from ..call.media import MediaLeg
    from ..call.session import CallSession
    from ..call.registry import CallRegistryOperations


class ApplicationPortSource(Protocol):
    @property
    def session_call_id(self) -> str: ...
    @property
    def owner_leg_id(self) -> str: ...
    @property
    def audio_leg(self) -> object: ...


class ApplicationComponent(Protocol):
    def activate(self) -> None: ...
    async def stop(self) -> None: ...


@dataclass(slots=True)
class PreparedApplicationConnection[Media]:
    """One staged PCM application and its optional video-hold connection."""

    registry: CallRegistryOperations
    source: ApplicationPortSource
    media: Media
    owner: MediaLeg
    session: CallSession
    components: tuple[ApplicationComponent, ...]
    connection: MediaConnection
    validate_source: Callable[[], object] | None = None
    video_lock: asyncio.Lock | None = None
    committed: bool = False
    retired: bool = False

    def validate(self) -> None:
        registry = self.registry
        session = self.session
        if (self.committed or self.retired or not session.live
                or registry.get_session(session.call_id, generation=session.generation) is not session
                or registry.get_leg_media(self.source.session_call_id, self.source.owner_leg_id) is not self.owner
                or self.owner.audio is not self.source.audio_leg):
            raise RuntimeError("The source signaling leg changed during application preparation")
        if self.video_lock is None or self.video_lock is not session.video_intent_lock or not self.video_lock.locked():
            raise RuntimeError("The source media negotiation guard has been released")
        if self.validate_source is not None:
            self.validate_source()
        self.connection.validate()

    def commit(self, *, publish: Callable[[Media], None] | None = None) -> Media:
        from ...core.transactions import on_rollback, preserve
        self.validate()
        preserve(self, "committed")
        on_rollback(self.rollback_activation)
        try:
            self.connection.commit(flush=False)
            for component in self.components:
                component.activate()
            # Policy may detach the preceding local bridge only after its
            # replacement consumers (including video hold) own their tokens.
            # Publish the application before releasing buffered first media.
            if publish is not None:
                publish(self.media)
            self.connection.flush()
        except BaseException:
            self.rollback_activation()
            raise
        finally:
            self.release_guard()
        self.committed = True
        return self.media

    def rollback_activation(self) -> bool:
        restored = self.connection.rollback()
        if restored:
            self.committed = False
            for component in reversed(self.components):
                restore = getattr(component, "rollback_activation", None)
                if restore is not None:
                    restore()
        return restored

    def release_guard(self) -> None:
        lock, self.video_lock = self.video_lock, None
        if lock is not None:
            lock.release()

    async def rollback(self) -> None:
        if self.retired:
            return
        self.retired = True

        async def discard() -> None:
            try:
                self.rollback_activation()
            finally:
                failures: list[BaseException] = []
                for component in self.components:
                    try:
                        await component.stop()
                    except BaseException as error:
                        failures.append(error)
                if failures:
                    raise BaseExceptionGroup("Application media retirement failed", failures)

        try:
            await async_wait_for_cleanup(self.session.create_cleanup_task(
                discard(), name="voip-discard-application-connection"))
        finally:
            self.release_guard()
