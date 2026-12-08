"""Characterize the real RFC4733 sender under controlled scheduler lateness."""

import asyncio

import pytest

from tests.support.module_loader import load_voip_stack_module
from tests.support.virtual_clock import VirtualClock
from tests.test_virtual_call_deadlines import drain_until

dtmf = load_voip_stack_module("core.dtmf")


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", (False, True), ids=("on-time", "late-resume"))
async def test_relative_report_spacing_preserves_all_end_reports_after_delayed_resume(delayed):
    clock, reports = VirtualClock(), []

    async def emit(duration, marker, end, offset):
        reports.append((clock.time(), duration, marker, end, offset))
        return True

    sending = asyncio.create_task(dtmf.send_rtp_dtmf_event("5", clock_rate=8000,
        duration_ms=40, emit=emit, clock=clock))
    await drain_until(lambda: len(reports) == 1)
    try:
        clock.advance(0.07 if delayed else 0.04)
        await drain_until(lambda: len(reports) == 2)
        clock.advance(0.08 if delayed else 0.05)
        await drain_until(lambda: len(reports) == 3)
        if delayed:
            clock.advance(0.01)
            await asyncio.sleep(0)
            assert clock.time() == pytest.approx(0.16)
            assert len(reports) == 3 and not sending.done()
            clock.advance(0.07)
        else:
            clock.advance(0.05)
        await drain_until(sending.done)
        assert await sending
        assert len(reports) == 4
        assert [row[1:] for row in reports] == [
            (1, True, False, 0), (320, False, True, 0),
            (320, False, True, 0), (320, False, True, 0)]
        assert [row[0] for row in reports] == pytest.approx(
            [0, .07, .15, .23] if delayed else [0, .04, .09, .14])
        assert not clock.pending
    finally:
        if not sending.done():
            sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
