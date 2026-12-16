# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Call-owned readiness of the browser receiving a local announcement."""

from __future__ import annotations

import asyncio


BROWSER_MEDIA_START_TIMEOUT = 5.0


class BrowserPlayback:
    """Only the currently attached media connection can acknowledge readiness."""

    def __init__(self) -> None:
        self._connection: object | None = None
        self._ready = False
        self._closed = False
        self._detaches = 0
        self._changed = asyncio.Event()

    def attach(self, connection: object) -> None:
        if self._closed:
            raise ConnectionError("The announcement call has ended")
        self._connection = connection
        self._ready = False
        self._changed.set()

    def ready(self, connection: object) -> None:
        if not self._closed and self._connection is connection:
            self._ready = True
            self._changed.set()

    def ready_for(self, connection: object) -> bool:
        """Only a live, admitted socket may supply audio to its own call."""
        return self._ready and self._connection is connection

    def detach(self, connection: object) -> None:
        if self._connection is connection:
            self._connection = None
            self._ready = False
            self._detaches += 1
            self._changed.set()

    async def wait_ready(self, *, fail_on_detach: bool = False) -> None:
        """Wait for the attached owner; the caller owns the operation deadline."""
        detached = self._detaches
        while not self._closed:
            if fail_on_detach and self._detaches != detached:
                raise ConnectionError("The prepared browser media connection ended")
            if self._ready:
                return
            self._changed.clear()
            await self._changed.wait()
        raise ConnectionError("The announcement call has ended")

    def quiesce(self) -> None:
        """Revoke READY synchronously before an owned resource is drained."""
        self._closed = True
        self._connection = None
        self._ready = False
        self._changed.set()

    async def close(self, _reason: str) -> None:
        self.quiesce()
