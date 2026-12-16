# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Conference admission and independent membership completion policy."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol
from dataclasses import dataclass

from ...pbx.application import ApplicationCall
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent


@dataclass(frozen=True, slots=True)
class ConferenceMemberFacts:
    call_id: str
    generation: int
    caller: str


class ConferenceMembership(Protocol):
    """An exact existing member, with its own physical retirement."""

    @property
    def facts(self) -> ConferenceMemberFacts: ...
    async def dispose(self, reason: TerminalReason) -> None: ...


class ConferenceServices(Protocol):
    """The room's mixer and membership operations supplied by composition."""

    @property
    def closed(self) -> bool: ...
    @property
    def count(self) -> int: ...
    def contains(self, call_id: str) -> bool: ...
    def left(self, member: ConferenceMembership, reason: TerminalReason) -> None: ...
    def take_members(self) -> tuple[ConferenceMembership, ...]: ...
    def ended(self, reason: TerminalReason) -> None: ...


class ConferenceMemberServices(Protocol):
    """Post-answer membership settlement and observations for this member."""

    async def connected(self) -> None: ...
    def started(self) -> None: ...
    def joined(self) -> None: ...


@dataclass(slots=True)
class Conference:
    services: ConferenceServices
    capacity: int

    @staticmethod
    def can_create(role: str) -> bool:
        """Permit room creation by an initiator, never by a late auto-invite."""
        return role != "auto_invited"

    def admission(self, call_id: str) -> tuple[TerminalReason, str] | None:
        """Check room lifetime, duplicate membership, and capacity before joining."""
        if self.services.closed:
            return TerminalReason.UNAVAILABLE, "conference_ended"
        if self.services.count >= self.capacity or self.services.contains(call_id):
            return TerminalReason.BUSY, ""
        return None

    async def member_left(self, member: ConferenceMembership, reason: TerminalReason,
                          close_empty: Callable[[], Awaitable[None]]) -> None:
        """Retire the exact membership before closing a now-empty room."""
        await member.dispose(reason)
        self.services.left(member, reason)
        if not self.services.count:
            await close_empty()

    async def close(self, reason: TerminalReason, stop_mixer: Callable[[], Awaitable[None]]) -> None:
        """Drain every member and the mixer, retaining any teardown failures."""
        members = self.services.take_members()
        try:
            results = await asyncio.gather(*(member.dispose(reason) for member in members),
                                           return_exceptions=True)
            errors = [result for result in results if isinstance(result, BaseException)]
            if errors:
                raise BaseExceptionGroup("Conference membership retirement failed", errors)
        finally:
            await stop_mixer()
            self.services.ended(reason)


@dataclass(slots=True)
class ConferenceMember:
    call: ApplicationCall
    services: ConferenceMemberServices
    first: bool

    async def run(self) -> None:
        """Answer this member and publish its join only after connection succeeds."""
        try:
            await self.call.answer()
            await self.services.connected()
            self.call.require_current()
            if self.first:
                self.services.started()
            self.services.joined()
        except asyncio.CancelledError:
            raise
        except Exception:
            self.call.finish(TerminationIntent(TerminalReason.MEDIA_ERROR,
                detail="conference_answer_failed"))
            raise
