# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Assist turn selection and completion over a revocable application Call."""

import asyncio
from contextlib import AbstractContextManager
from dataclasses import dataclass
import logging
from typing import Protocol

from ...pbx.application import ApplicationCall
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.operations import OperationRevoked

_LOGGER = logging.getLogger(__name__)


class AssistPipeline(Protocol):
    @property
    def available(self) -> bool: ...
    def open(self) -> AbstractContextManager[None]: ...
    async def opening(self) -> None: ...
    async def listen(self) -> bool: ...
    async def drain(self) -> None: ...


@dataclass(slots=True)
class Assist:
    call: ApplicationCall
    pipeline: AssistPipeline
    speak_first: bool = False
    detached: bool = False

    async def run(self) -> None:
        """Listen and drain each pipeline turn while this attachment remains current."""
        reason = "pipeline_complete"
        try:
            await self.call.wait_current()
            with self.pipeline.open():
                if self.speak_first:
                    await self.pipeline.opening()
                    await self.call.wait_current()
                    await self.pipeline.drain()
                while not self.detached and self.pipeline.available:
                    await self.call.wait_current()
                    if not await self.pipeline.listen():
                        break
                    await self.call.wait_current()
                    await self.pipeline.drain()
        except OperationRevoked:
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            reason = "pipeline_error"
            _LOGGER.exception("Assist pipeline failed call_id=%s", self.call.facts.call_id)
        finally:
            if not self.detached and self.pipeline.available:
                self.call.finish(TerminationIntent(TerminalReason.PROTOCOL_ERROR, detail=reason))

    def stopping(self, _reason: str) -> None:
        """Prevent a detached pipeline from finishing its former Call."""
        self.detached = True

    async def close(self) -> None:
        """Mark this pipeline detached before the host releases its resources."""
        self.detached = True
