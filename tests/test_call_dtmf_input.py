"""One internal keypad owner, with distinct collection and transport policy."""

import asyncio
from dataclasses import dataclass

import pytest
from tests.support.module_loader import load_voip_stack_module

runtime = load_voip_stack_module('pbx.runtime.registry')
keypad = load_voip_stack_module('pbx.call.dtmf')
sessions = load_voip_stack_module('pbx.call.session')


@dataclass
class Application:
    session: object


def acquire():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("keypad", state="ringing")
    application = Application(session)
    session.control.bind_application(application)
    acquisition = session.dtmf_input.acquire(application, source=keypad.DtmfSource.CALLER)
    return registry, session, application, acquisition


@pytest.mark.asyncio
async def test_old_buffer_and_waiter_cannot_consume_input_after_application_replacement():
    _registry, session, old_application, previous = acquire()
    blocked = asyncio.create_task(previous.next_digit())
    await asyncio.sleep(0)
    new_application = Application(session)
    session.control.bind_application(new_application)
    current = session.dtmf_input.acquire(new_application, source=keypad.DtmfSource.CALLER)
    assert not session.dtmf_input.feed("9", source=keypad.DtmfSource.CALLER, application=old_application)
    previous.close()
    assert current.current and session.dtmf_input.active is current
    assert session.dtmf_input.feed("4", source=keypad.DtmfSource.CALLER, application=new_application)
    assert await current.next_digit(.1) == "4"
    with pytest.raises(keypad.DtmfInputClosed):
        await blocked
    current.close()


@pytest.mark.asyncio
async def test_paused_menu_keeps_prefix_until_gap_and_does_not_change_forwarded_digits():
    _registry, session, application, acquisition = acquire()
    waiting = asyncio.create_task(acquisition.collect(keypad.DigitPolicy(maximum=32,
        allowed="0123456789", terminator="", first_digit_timeout=.2,
        inter_digit_timeout=.03, complete_on_pause=True)))
    for digit in "111":
        assert session.dtmf_input.feed(digit, source=keypad.DtmfSource.CALLER, application=application)
        await asyncio.sleep(0)
        assert not waiting.done()
    assert await waiting == keypad.DigitCollection("111", keypad.DigitCompletion.PAUSE)
    acquisition.close()


@pytest.mark.asyncio
async def test_cancelled_collection_has_no_timer_authority_over_its_successor():
    _registry, session, application, old = acquire()
    pending = asyncio.create_task(old.collect(keypad.DigitPolicy(maximum=8,
        inter_digit_timeout=.03, total_timeout=.1)))
    assert session.dtmf_input.feed("9", source=keypad.DtmfSource.CALLER, application=application)
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    old.close()
    current = session.dtmf_input.acquire(application, source=keypad.DtmfSource.CALLER)
    result = asyncio.create_task(current.collect(keypad.DigitPolicy(maximum=1, total_timeout=.3)))
    await asyncio.sleep(.12)
    assert not result.done(), "Neither the old gap nor its old total deadline may finish the new wait"
    assert session.dtmf_input.feed("2", source=keypad.DtmfSource.CALLER, application=application)
    assert await result == keypad.DigitCollection("2", keypad.DigitCompletion.LIMIT)
    current.close()


@pytest.mark.asyncio
async def test_termination_revokes_the_input_before_cleanup_waits():
    _registry, session, _application, acquisition = acquire()
    waiting = asyncio.create_task(acquisition.next_digit())
    await asyncio.sleep(0)
    session.claim_termination(sessions.TerminationIntent(sessions.TerminalReason.LOCAL_HANGUP))
    assert session.dtmf_input.active is None and not acquisition.current
    with pytest.raises(keypad.DtmfInputClosed):
        await waiting
    await session.start_termination(session.termination_intent)
