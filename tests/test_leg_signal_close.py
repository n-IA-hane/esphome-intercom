"""A session-owned signal endpoint participates in the exact Leg close task."""

import asyncio

import pytest

from custom_components.voip_stack.pbx.call.media import MediaLeg
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase
from custom_components.voip_stack.pbx.call.session import CallLeg
from tests.support.reference_driver import ReferencePort


@pytest.mark.asyncio
async def test_external_signal_wait_is_already_closing_and_quiesced():
    port = ReferencePort()
    leg = CallLeg("uas-leg", LegKind.SIP, phase=LegPhase.ANSWERED, media_ports=(port,))
    entered, release = asyncio.Event(), asyncio.Event()
    signals = []
    closers = []

    async def signal(reason):
        signals.append(reason)
        entered.set()
        await release.wait()

    async def ordinary(reason):
        closers.append(reason)

    leg.closer = ordinary
    first = asyncio.create_task(leg.close("forwarded", before_signaling=signal))
    try:
        await entered.wait()
        assert leg.phase is LegPhase.CLOSING and port.quiesced and not port.closed
        first.cancel()
        await asyncio.sleep(0)
        assert signals == ["forwarded"] and not closers
        second = asyncio.create_task(leg.close("late cleanup", before_signaling=signal))
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        assert signals == closers == ["forwarded"]
        assert leg.phase is LegPhase.CLOSED and port.closed and port.closes == 1
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_external_signal_failure_still_drains_closer_and_port_once():
    port = ReferencePort()
    leg = CallLeg("uas-failed", LegKind.SIP, phase=LegPhase.ANSWERED, media_ports=(port,))
    failure = OSError("captured BYE transport failed")
    closers = []

    async def signal(_reason):
        raise failure

    async def ordinary(reason):
        closers.append(reason)

    leg.closer = ordinary
    for _ in range(2):
        with pytest.raises(OSError, match="captured BYE") as raised:
            await leg.close("forwarded", before_signaling=signal)
        assert raised.value is failure
    assert closers == ["forwarded"]
    assert port.closes == 1 and leg.phase is LegPhase.CLOSED


@pytest.mark.asyncio
async def test_all_owned_ports_quiesce_before_signaling_and_close_once_in_order():
    events = []

    class ObservedPort(ReferencePort):
        def __init__(self, name):
            super().__init__()
            self.name = name

        def quiesce(self):
            if not self.quiesced:
                events.append(("quiesce", self.name))
            super().quiesce()

        async def close(self):
            events.append(("close", self.name))
            await super().close()

    audio, monitor, video = (ObservedPort(name) for name in ("audio", "monitor", "video"))
    media = MediaLeg("leg")
    media.attach_stream("audio", audio)
    leg = CallLeg("leg", LegKind.SIP, phase=LegPhase.ANSWERED, media=media,
        media_ports=(audio, monitor, video))

    async def external_signal(reason):
        events.append(("signal", reason))

    async def signal(reason):
        events.append(("closer", reason))

    leg.closer = signal
    await leg.close("forwarded", before_signaling=external_signal)
    await leg.close("late")

    assert events == [
        ("quiesce", "audio"), ("quiesce", "monitor"), ("quiesce", "video"),
        ("signal", "forwarded"), ("closer", "forwarded"),
        ("close", "audio"), ("close", "monitor"), ("close", "video"),
    ]
    assert media.closed and leg.phase is LegPhase.CLOSED
