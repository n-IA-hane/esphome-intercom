# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Binary WebSocket sessions, owners and release notifications for an entry."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging

from ...core.media.video_conversion import VideoTranscoderError
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from typing import Any


_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class MediaWebSocketOwner:
    """One browser media owner and its deterministic release notification."""

    websocket: Any | None = None
    transport: asyncio.BaseTransport | None = None
    user_id: str = ""
    client_id: str = ""
    token: object = field(default_factory=object)
    handoff_requested: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)

    def revoke(self) -> None:
        """Wake the previous request so it can release RTP resources."""

        self.handoff_requested.set()
        if self.websocket is not None:
            try:
                self.websocket.force_close()
            except Exception:  # noqa: BLE001 - teardown must continue.
                _LOGGER.debug("Failed to force-close replaced media WebSocket", exc_info=True)
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:  # noqa: BLE001 - teardown must continue.
                _LOGGER.debug("Failed to close replaced media transport", exc_info=True)


@dataclass(slots=True)
class BrowserMediaRuntime:
    """Entry-owned browser transports, separate from authoritative call state."""

    active_sessions: dict[str, dict[tuple[str, str], Any]] = field(
        default_factory=lambda: {"audio": {}, "video": {}}
    )
    owners: dict[str, dict[str, MediaWebSocketOwner]] = field(
        default_factory=lambda: {"audio": {}, "video": {}}
    )
    owner_locks: dict[str, asyncio.Lock] = field(
        default_factory=lambda: {
            "audio": asyncio.Lock(),
            "video": asyncio.Lock(),
        }
    )
    identity_locks: dict[str, Any] = field(default_factory=dict)
    shutdown: asyncio.Event = field(default_factory=asyncio.Event)
    transcoders: dict[int, tuple[Any, Callable[[], Awaitable[None]]]] = field(default_factory=dict)
    debug_capture_tasks: set[asyncio.Future[Any]] = field(default_factory=set)
    debug_capture_dropped_writes: int = 0
    _close_task: asyncio.Task[None] | None = field(default=None, init=False)

    def sessions_for(self, channel: str) -> dict[tuple[str, str], Any]:
        """Return live sessions for one supported media channel."""

        return self.active_sessions[channel]

    def owners_for(self, channel: str) -> dict[str, MediaWebSocketOwner]:
        """Return live owners for one supported media channel."""

        return self.owners[channel]

    def owner_lock_for(self, channel: str) -> asyncio.Lock:
        """Return the serialization lock for one supported media channel."""

        return self.owner_locks[channel]


    async def retire_owner(self, channel: str, key: str, owner: MediaWebSocketOwner, *, timeout: float) -> bool:
        """Wake and join the captured request without revoking a later claimant."""
        return not await async_revoke_media_owners({key: owner}, self.owner_lock_for(channel), timeout=timeout)

    def register_transcoder(self, owner: object, close: Callable[[], Awaitable[None]]) -> None:
        if self.shutdown.is_set():
            raise VideoTranscoderError("VoIP Stack media is shutting down")
        self.transcoders[id(owner)] = (owner, close)

    def unregister_transcoder(self, owner: object) -> None:
        current = self.transcoders.get(id(owner))
        if current is not None and current[0] is owner:
            del self.transcoders[id(owner)]

    async def close_transcoders(self) -> None:
        """Join every remaining converter through its existing lifecycle owner."""
        pending = tuple(self.transcoders.values())
        results = await async_wait_for_cleanup(asyncio.gather(
            *(close() for _owner, close in pending), return_exceptions=True))
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            raise BaseExceptionGroup("Video converter cleanup failed", failures)

    async def async_close(self) -> None:
        """Stop new claims before taking any snapshot and drain the same workers exactly once."""
        if self._close_task is None:
            self.shutdown.set()
            self._close_task = create_deferred_task(self._close(), name="voip-document-media-close")
        await async_wait_for_cleanup(self._close_task)

    async def _close(self) -> None:
        owner_shutdowns = [async_revoke_media_owners(self.owners_for(channel), self.owner_lock_for(channel),
            timeout=5.0) for channel in ("audio", "video")]
        pending_owner_sets = await asyncio.gather(*owner_shutdowns)
        pending_owner_ids = set().union(*pending_owner_sets)
        if pending_owner_ids:
            _LOGGER.warning("Could not confirm Browser phone media owner shutdown call_ids=%s",
                            sorted(pending_owner_ids))
        try:
            await self.close_transcoders()
        finally:
            capture_tasks = {task for task in self.debug_capture_tasks if not task.done()}
            if capture_tasks:
                _done, pending_captures = await asyncio.wait(capture_tasks, timeout=2.0)
                if pending_captures:
                    # An executor writer cannot be cancelled. Keep its original completion tracked.
                    _LOGGER.warning("Browser phone debug capture shutdown timed out; %d atomic write(s) "
                                    "will finish in background", len(pending_captures))


async def async_revoke_media_owners(
    owners: dict[str, MediaWebSocketOwner],
    owner_lock: asyncio.Lock,
    *,
    timeout: float,
) -> set[str]:
    """Request teardown of every owner and report unconfirmed releases."""

    async with owner_lock:
        snapshot = dict(owners)
    for owner in snapshot.values():
        owner.revoke()

    async def _wait(call_id: str, owner: MediaWebSocketOwner) -> str | None:
        try:
            await asyncio.wait_for(owner.released.wait(), timeout=timeout)
        except TimeoutError:
            return call_id
        return None

    results = await asyncio.gather(
        *(_wait(call_id, owner) for call_id, owner in snapshot.items()),
    )
    return {call_id for call_id in results if call_id is not None}
