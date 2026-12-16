# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Confirmation and settlement of an external picker competing in the current Dial."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .offers import DialDisposition, DialOutcome, LegCloseMode


@dataclass(slots=True)
class ExternalForkAnswer:
    endpoint_id: str
    selected: asyncio.Future[bool]
    committed: asyncio.Future[bool]
    payload: object | None = None
    adoption: object | None = None
    settled: asyncio.Future[bool] | None = None

    @property
    def accepted(self) -> bool:
        return (self.selected.done() and not self.selected.cancelled() and self.selected.result()
                and self.committed.done() and not self.committed.cancelled() and self.committed.result())

    def finish(self, success: bool) -> None:
        if not success and not self.selected.done():
            self.selected.set_result(False)
        if not self.committed.done():
            self.committed.set_result(success)
        if not success and self.settled is not None and not self.settled.done():
            self.settled.set_result(False)


class ForkAnswerGate:
    """Admit one prepared external answer through the existing fork arbiter."""

    def __init__(self) -> None:
        self.pending: asyncio.Queue[ExternalForkAnswer] = asyncio.Queue()
        self.current: ExternalForkAnswer | None = None
        self.closed = False

    @property
    def endpoint_id(self) -> str:
        return self.current.endpoint_id if self.current is not None else ""

    def submit(self, endpoint_id: str) -> ExternalForkAnswer:
        if self.closed:
            raise RuntimeError("The ringing fork is unavailable for pickup")
        loop = asyncio.get_running_loop()
        answer = ExternalForkAnswer(endpoint_id, loop.create_future(), loop.create_future(),
            settled=loop.create_future())
        self.pending.put_nowait(answer)
        return answer

    async def dial(self) -> DialOutcome:
        self.current = await self.pending.get()
        return DialOutcome(DialDisposition.ANSWERED)

    async def confirm(self) -> bool:
        answer = self.current
        if answer is None:
            return False
        if answer.selected.done() and (answer.selected.cancelled() or not answer.selected.result()):
            return False
        if answer.committed.done() and (answer.committed.cancelled() or not answer.committed.result()):
            return False
        if not answer.selected.done():
            answer.selected.set_result(True)
        if answer.committed.done():
            return bool(answer.committed.result())
        return await asyncio.shield(answer.committed)

    async def reject(self, _mode: LegCloseMode) -> None:
        if self.current is not None:
            self.current.finish(False)

    async def close(self, _reason: str = "") -> None:
        self.closed = True
        await self.reject(LegCloseMode.CLOSE)
        while not self.pending.empty():
            self.pending.get_nowait().finish(False)
