"""Parking content and return policy over one revocable application Call."""

import asyncio
from dataclasses import dataclass
import logging
from typing import Protocol

from ...pbx.application import ApplicationCall, ApplicationPlayback
from ...pbx.call.application import AudioStream
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from ...pbx.call.operations import OperationRevoked

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ParkingSettings:
    """Content and return policy accepted at the parking cutover."""

    timeout: float
    hold_media: str = ""
    return_destination: str = ""
    return_timeout: float | None = None


class ParkingServices(Protocol):
    """Restricted media/content and reservation operations required by policy."""

    @property
    def slot(self) -> str:
        """Identify the reservation already accepted for this application."""
        ...

    def audio(self, reference: str) -> AudioStream:
        """Resolve optional application content as a stream of audio frames."""
        ...

    def arm_return(self, timeout: float) -> None:
        """Arm the accepted slot's return deadline through its owner."""
        ...

    def return_target(self) -> tuple[str, float | None]:
        """Resolve destination and timeout from the accepted application settings."""
        ...

    def release(self) -> None:
        """Release only the reservation belonging to this application."""
        ...


class ParkingReturnCall(Protocol):
    """One exact timer's admitted return operation."""

    async def redirect(self, destination: str, timeout: float | None) -> None:
        """Submit the chosen destination through the common return operation."""
        ...


@dataclass(slots=True)
class Parking:
    call: ApplicationCall
    services: ParkingServices
    settings: ParkingSettings
    playback: ApplicationPlayback | None = None

    def start_music(self) -> None:
        """Start one owned playback loop, retaining silence on content failure."""
        if (not self.settings.hold_media or not self.call.has_media
                or self.playback is not None and self.playback.current):
            return
        def unavailable(error: Exception) -> None:
            _LOGGER.warning("Parking hold audio is unavailable; retaining the call in silence: %s", error)
        self.playback = self.call.repeat(lambda: self.services.audio(self.settings.hold_media),
            on_error=unavailable, name="parking-hold-audio")

    async def stop_music(self) -> None:
        """Stop and drain only this application's captured playback lease."""
        playback, self.playback = self.playback, None
        if playback is not None:
            await playback.stop()

    async def run(self) -> None:
        """Answer, provide optional content and arm the accepted return policy."""
        try:
            await self.call.answer()
            self.start_music()
            self.services.arm_return(self.settings.timeout)
            self.call.record(CallActivityKind.PARKED, slot=self.services.slot)
        except OperationRevoked:
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            if self.call.current:
                _LOGGER.exception("Parking setup failed call_id=%s", self.call.facts.call_id)
                self.call.finish(TerminationIntent(TerminalReason.ROUTE_FAILED,
                    initiator=TerminationInitiator.ROUTING, detail="parking_failed"))

    async def resume(self) -> None:
        """Resume the same attachment after an unadopted pickup rolls back."""
        self.call.require_current()
        if not self.call.has_media:
            await self.call.answer()
        self.start_music()

    async def return_call(self, claim: ParkingReturnCall) -> None:
        """Choose the configured destination and submit this timer's claim."""
        if not self.call.current:
            return
        destination, timeout = self.services.return_target()
        if not destination:
            await self.call.terminate(TerminationIntent(TerminalReason.TIMEOUT,
                detail="parking_timeout"))
            return
        await self.stop_music()
        self.call.require_current()
        await claim.redirect(destination, timeout)

    async def close(self) -> None:
        """Release this reservation and drain this policy's playback."""
        self.services.release()
        await self.stop_music()

    def stopping(self, _reason: str) -> None:
        """Leave physical drain to the exact application cleanup owner."""
