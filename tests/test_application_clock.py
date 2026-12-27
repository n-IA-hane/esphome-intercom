"""Mailbox and keypad waits use the exact Call's virtual monotonic clock."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.apps.voicemail import DepositSettings, VoicemailDeposit
from custom_components.voip_stack.apps.voicemail.menu import MenuSettings, VoicemailMenu
from custom_components.voip_stack.core.audio_format import AudioFormat, PcmFormat
from custom_components.voip_stack.core.media_archive import MediaArchive
from custom_components.voip_stack.pbx.call.activity import CallActivityKind
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.dtmf import DigitCompletion, DigitPolicy, DtmfSource
from tests.support.reference_applications import Gate, ReferenceApplicationHost, application_fixture
from tests.support.virtual_clock import VirtualClock


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(('total', 'expires', 'completion'), [
    (10, 7, DigitCompletion.PAUSE), (5, 5, DigitCompletion.TIMEOUT),
])
async def test_acquisition_distinguishes_total_and_interdigit_on_call_clock(total, expires, completion):
    clock = VirtualClock()
    registry, session, _driver, host = application_fixture(clock=clock)
    acquisition = host.call.digits()
    task = session.create_task(acquisition.collect(DigitPolicy(maximum=5,
        first_digit_timeout=30, inter_digit_timeout=4, total_timeout=total,
        complete_on_pause=True)), name='collect-digits')
    try:
        await until(lambda: any(timer.when == total for timer in clock.pending))
        clock.advance(3)
        assert session.dtmf_input.feed('7', source=DtmfSource.CALLER, application=host)
        # Advance only after the first wait has drained and the next one is
        # armed. The absolute total budget never restarts after the first digit.
        first_timer = clock.pending[0]
        await until(lambda: first_timer.cancelled and any(timer.when == expires for timer in clock.pending))
        clock.advance(expires - 3 - .5)
        assert not task.done()
        clock.advance(.5)
        result = await asyncio.wait_for(task, 1)
        assert result.completion is completion and result.digits == '7'
        assert session.live and host.call.current and not clock.pending
    finally:
        acquisition.close()
        await registry.shutdown()
    assert not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("second_at,digits,completion", [
    (2.75, "07", DigitCompletion.LIMIT),
    (3.25, "0", DigitCompletion.PAUSE),
])
async def test_keypad_gap_between_queued_digits_survives_a_slow_consumer(second_at, digits, completion):
    clock = VirtualClock()
    registry, session, _driver, host = application_fixture(clock=clock)
    acquisition = host.call.digits()
    task = session.create_task(acquisition.collect(DigitPolicy(maximum=2, total_timeout=5,
        inter_digit_timeout=2, complete_on_pause=True)), name="collect-digits")
    try:
        await until(lambda: any(t.when == 5 for t in clock.pending))
        # Both keys arrive before the reader runs again. The pause starts
        # at the first key (t=1), even when the reader resumes after t=5.
        clock.advance(1)
        assert session.dtmf_input.feed("0", source=DtmfSource.CALLER, application=host)
        clock.advance(second_at - 1)
        assert session.dtmf_input.feed("7", source=DtmfSource.CALLER, application=host)
        clock.advance(6 - second_at)
        result = await asyncio.wait_for(task, 1)
        assert result.digits == digits and result.completion is completion
        assert not clock.pending
    finally:
        acquisition.close()
        await registry.shutdown()
    assert not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [False, True])
async def test_keypad_prompt_and_following_input_share_one_total_deadline(interrupt):
    from custom_components.voip_stack.apps.automation import Automation, AutomationAction, AutomationSettings
    clock = VirtualClock()
    registry, session, _driver, host = application_fixture(kind="automation", clock=clock)
    services = SimpleNamespace(execution_controls=lambda _controller: True)
    policy = host.policy = Automation(host.call, services, AutomationSettings(10))
    gate = Gate()

    async def prompt():
        yield b"first"
        await gate.wait()
        yield b"last"

    action = AutomationAction("wait_for_dtmf", "controller", session.generation)
    task = session.create_task(policy.collect(action, DigitPolicy(
        maximum=3, total_timeout=5, inter_digit_timeout=3), prompt=prompt), name="menu")
    try:
        await asyncio.wait_for(gate.entered.wait(), 1)
        assert [timer.when for timer in clock.pending] == [5]
        clock.advance(4)
        if interrupt:
            assert session.dtmf_input.feed("0", source=DtmfSource.CALLER, application=host)
        else:
            gate.release.set()
        await until(lambda: host.media.output_playback.active is None)
        assert host.media.transmitted == ([] if interrupt else [b"first", b"last"])
        assert not task.done() and not host.media.output
        assert [timer.when for timer in clock.pending] == [5]
        clock.advance(1)
        assert await asyncio.wait_for(task, 1) == {"status": "timeout", "digits": "0" if interrupt else ""}
        assert session.live and session.dtmf_input.active is None and not clock.pending
    finally:
        gate.release.set()
        await registry.shutdown()
        await asyncio.gather(task, return_exceptions=True)
    assert not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
async def test_replaced_keypad_wait_cancels_only_its_own_clock_timer():
    clock = VirtualClock()
    registry, session, driver, host = application_fixture(clock=clock)
    old = host.call.digits()
    pending = session.create_task(old.collect(DigitPolicy(maximum=2, total_timeout=5)), name='old-input')
    try:
        await until(lambda: bool(clock.pending))
        successor = ReferenceApplicationHost(session, driver, kind='successor')
        next_input = successor.call.digits()
        from custom_components.voip_stack.pbx.call.dtmf import DtmfInputClosed
        with pytest.raises(DtmfInputClosed):
            await asyncio.wait_for(pending, 1)
        after = session.create_task(next_input.collect(DigitPolicy(maximum=1,
            total_timeout=20)), name='new-input')
        await until(lambda: any(timer.when == 20 for timer in clock.pending))
        clock.advance(5)
        assert not after.done() and not host.call.current and successor.call.current
        assert not session.dtmf_input.feed('8', source=DtmfSource.CALLER, application=host)
        assert session.dtmf_input.feed('9', source=DtmfSource.CALLER, application=successor)
        result = await after
        assert result.digits == '9' and result.completion is DigitCompletion.LIMIT
        assert not clock.pending
    finally:
        await registry.shutdown()
    assert not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("can_send", [False, True])
async def test_voicemail_capture_duration_and_archive_offset_share_call_clock(tmp_path, monkeypatch, can_send):
    from custom_components.voip_stack.core.opus_recorder import OpusRecorder

    clock = VirtualClock()
    offsets = []
    write = OpusRecorder.write

    def tap(recorder, pcm, fmt, offset):
        offsets.append(offset)
        write(recorder, pcm, fmt, offset)

    monkeypatch.setattr(OpusRecorder, 'write', tap)
    registry, session, driver, host = application_fixture(kind='voicemail', clock=clock,
        events=(CallActivityKind.VOICEMAIL_RECORDING,))
    archive = MediaArchive(tmp_path, asyncio.to_thread)
    await archive.load()
    received = []
    async def deposited(mailbox, entry):
        received.append((mailbox, entry))

    services = SimpleNamespace(archive=archive, received=deposited)
    publish = host.publish_media
    def publish_media(media):
        media.can_send = can_send
        publish(media)
    host.publish_media = publish_media
    policy = host.policy = VoicemailDeposit(host.call, services, 'kitchen', DepositSettings(47, 19))
    task = session.create_task(policy.run(), name='voicemail-deposit')
    try:
        await until(lambda: policy.detach_capture is not None and any(t.when == 47 for t in clock.pending))
        assert bool(host.media.transmitted) is can_send
        assert session.answer_committed and driver.answers == 1
        clock.advance(11)
        driver.port.dispatch(b'\x01\x00' * 320, AudioFormat(16000, PcmFormat.S16LE, 1, 20))
        clock.advance(35)
        assert session.live and not task.done() and not received
        clock.advance(1)
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert session.termination_intent.reason is TerminalReason.COMPLETED
        assert session.termination_intent.detail == 'voicemail_complete'
        assert len(received) == 1 and received[0][0] == 'kitchen'
        entry = archive.message(received[0][1]['id'], 'kitchen')
        assert entry['status'] == 'complete' and len(entry['segments']) == 1
        assert offsets == [11] and entry['segments'][0]['frames'] == 960
        assert not clock.pending and policy.detach_capture is None
    finally:
        await registry.shutdown()
        await asyncio.gather(task, return_exceptions=True)
        await archive.close()
    assert driver.port.closes == 1 and not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
async def test_voicemail_menu_stalled_answer_expires_on_the_captured_call_clock():
    clock = VirtualClock()
    registry, session, driver, host = application_fixture(kind='voicemail-menu', clock=clock)
    gate = driver.answer_gate = Gate()
    menu = host.policy = VoicemailMenu(host.call, None, 'kitchen', 'caller',
        MenuSettings('en', 23, 7, 13, 3))
    task = session.create_task(menu.run(), name='voicemail-menu')
    try:
        await asyncio.wait_for(gate.entered.wait(), 1)
        clock.advance(22)
        assert not task.done() and not session.answer_committed
        clock.advance(1)
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert session.termination_intent.reason is TerminalReason.TIMEOUT
        assert session.termination_intent.detail == 'voicemail_menu_timeout'
        gate.release.set()
        assert not session.answer_committed and not clock.pending
    finally:
        gate.release.set()
        await registry.shutdown()
        await asyncio.gather(task, return_exceptions=True)
    assert driver.port.closes == 1 and not session.tasks and not session.cleanup_tasks
