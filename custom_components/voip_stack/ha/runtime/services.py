# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Composition-owned service lifetimes, independent of the Call registry.

Home Assistant composes listeners, registration, applications and projection
sinks here. Call mutation and participant lookup never query this collection.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
import inspect
import logging
from typing import Any

from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task

_LOGGER = logging.getLogger(__name__)


class ServicePhase(Enum):
    BUILDING = "building"
    RUNNING = "running"
    CLOSING = "closing"
    CLOSED = "closed"


@dataclass(slots=True)
class _OwnedService:
    value: Any
    closer: Callable[[], Awaitable[None] | None] | None = None


class RuntimeServices:
    """One exact owner for integration services, including ordered shutdown."""

    _STOP_ORDER = ("trunk", "conference_manager", "registrar", "tcp_listener", "udp_listener")

    def __init__(self):
        self.phase = ServicePhase.BUILDING
        self._services: dict[str, _OwnedService] = {}
        self._shutdown_task: asyncio.Task | None = None
        self._shutdown_calls = None

    def get(self, name: str):
        owned = self._services.get(str(name or "").strip())
        return owned.value if owned is not None else None

    def activate(self):
        if self.phase is not ServicePhase.BUILDING:
            raise RuntimeError("Integration services have already been activated")
        self.phase = ServicePhase.RUNNING

    def attach(self, name, value, *, closer=None):
        if self.phase is not ServicePhase.BUILDING:
            raise RuntimeError("Initial services can only be attached during composition")
        self.adopt(name, value, closer=closer)

    def adopt(self, name, value, *, closer=None):
        if self.phase not in {ServicePhase.BUILDING, ServicePhase.RUNNING}:
            raise RuntimeError("Integration services are stopping")
        name = str(name or "").strip()
        if not name:
            raise ValueError("A service requires an identity")
        current = self._services.get(name)
        if current is not None:
            if current.value is not value:
                raise ValueError(f"duplicate integration service {name!r}")
            if closer is not None:
                current.closer = closer
            return
        self._services[name] = _OwnedService(value, closer)

    def release(self, name, value):
        name = str(name or "").strip()
        current = self._services.get(name)
        if current is None or current.value is not value:
            return False
        self._services.pop(name)
        return True

    async def _run_shutdown(self, calls):
        try:
            if calls is not None:
                await calls.shutdown()
        finally:
            # Capture the exact owners before the first service awaits. A
            # closer can release itself; that cannot redirect later cleanup.
            names = [name for name in self._STOP_ORDER if name in self._services]
            names.extend(name for name in reversed(tuple(self._services)) if name not in names)
            captured = tuple((name, self._services[name]) for name in names)
            for name, service in captured:
                if service.closer is None:
                    continue
                try:
                    value = service.closer()
                    if inspect.isawaitable(value):
                        await value
                except BaseException:
                    _LOGGER.exception("Integration service cleanup failed service=%s", name)
            self.phase = ServicePhase.CLOSED

    async def shutdown(self, calls):
        """Drain Calls before services; cancelled waiters cannot cancel cleanup."""
        if self._shutdown_task is None:
            self.phase = ServicePhase.CLOSING
            self._shutdown_calls = calls
            self._shutdown_task = create_deferred_task(self._run_shutdown(calls),
                name="voip-integration-services-shutdown")
        elif self._shutdown_calls is not calls:
            raise RuntimeError("Shutdown already captured a different Call owner")
        await async_wait_for_cleanup(self._shutdown_task)
