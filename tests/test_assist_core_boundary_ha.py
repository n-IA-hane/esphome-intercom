"""The telephone ingress gate precedes Core timing; HA alone owns phrase end."""
from collections import defaultdict
import asyncio
from datetime import timedelta
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed_exact

from .test_managed_phones_ha import custom_integration_path as custom_integration_path

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("debug,seconds,feed,cancel", [
    (True, 2.0, False, False),
    (True, 3.0, True, True),
    (True, 1.99, True, False),
    (False, 3.0, True, True),
])
async def test_closed_gate_reports_only_aggregate_debug_measurements(
    hass, monkeypatch, caplog, debug, seconds, feed, cancel,
):
    from custom_components.voip_stack.core.media.pcm_input import PcmInput
    from custom_components.voip_stack.ha.assist import assist_pipeline

    caplog.set_level(logging.DEBUG if debug else logging.INFO, logger=assist_pipeline.__name__)
    now = 0.0
    monkeypatch.setattr(assist_pipeline, "monotonic", lambda: now)
    if not debug:
        def unexpected(*_args):
            pytest.fail("A non-debug call must not collect PCM or probability statistics")
        monkeypatch.setattr(assist_pipeline, "_SpeechGateDiagnostics", unexpected)
    queue = asyncio.Queue()
    reader = PcmInput(queue, lambda: None)
    media = SimpleNamespace(hass=hass, closed=asyncio.Event(), invite=SimpleNamespace(call_id="private-id"))
    conversation = assist_pipeline.AssistConversation(media, "private-pipeline", "", call=None)
    stream = conversation._audio_stream(reader)
    if feed:
        # A single full negative sample must be measured without int16 overflow.
        queue.put_nowait(b"\x00\x80" + bytes(638))
    waiting = asyncio.create_task(anext(stream))
    try:
        await asyncio.sleep(0)
        assert queue.empty() and not waiting.done()
        now = seconds
        if cancel:
            waiting.cancel()
        else:
            reader.close()
        with pytest.raises(asyncio.CancelledError if cancel else StopAsyncIteration):
            await waiting
    finally:
        reader.close()
        await asyncio.gather(waiting, return_exceptions=True)
        await stream.aclose()
    messages = [row for row in caplog.messages if "Assist speech gate closed without opening" in row]
    if not debug or seconds < 2:
        assert not messages
        return
    summary, = messages
    assert "private-id" not in summary and "private-pipeline" not in summary
    assert "threshold=0.50" in summary and "required_ms=200" in summary
    if feed:
        assert "pcm_ms=20 pcm_peak=32768" in summary
    else:
        assert "pcm_ms=0 pcm_peak=0 vad_max=unscored" in summary


@pytest.mark.parametrize("quiet_start_ms", [0, 1080])
async def test_long_initial_silence_precedes_Core_run_and_preroll_survives_pause(hass, monkeypatch, quiet_start_ms):
    import pymicro_vad
    from homeassistant.components import assist_pipeline
    from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation, ASSIST_PCM_FORMAT

    class ControlledSpeechProbability:
        def Process10ms(self, chunk):  # noqa: N802 - native API
            return 0.99 if chunk[0] > quiet_frames else 0.0

    # Only probability classification and the Core entrypoint are controlled.
    # The telephone gate and HA VoiceCommandSegmenter are the actual implementations.
    monkeypatch.setattr(pymicro_vad, "MicroVad", ControlledSpeechProbability)
    from custom_components.voip_stack.core.media.pcm_input import PcmInput

    media = SimpleNamespace(hass=hass, closed=asyncio.Event(), rx_queue=asyncio.Queue(),
        counters=defaultdict(int), accepting_input=False, invite=SimpleNamespace(call_id="core-boundary-fixture"))

    def acquire_input():
        media.accepting_input = True
        return PcmInput(media.rx_queue, lambda: setattr(media, "accepting_input", False))

    media.acquire_input = acquire_input
    from custom_components.voip_stack.ha.assist.assist_pipeline import AssistServices
    from custom_components.voip_stack.apps.assist import Assist
    from tests.support.reference_applications import application_fixture
    registry, _call, _driver, host = application_fixture(kind="assist")
    conversation = AssistConversation(media, "preferred", "", call=host.call)
    policy = host.policy = Assist(host.call, AssistServices(conversation, host.call))
    received = []
    entered = asyncio.Event()
    size = ASSIST_PCM_FORMAT.nominal_frame_bytes
    quiet_frames = quiet_start_ms // ASSIST_PCM_FORMAT.frame_ms
    second_syllable = bytes([200]) * size

    async def observed_Core_entrypoint(_hass, **kwargs):
        entered.set()
        assert kwargs["audio_settings"].is_vad_enabled is True
        async for frame in kwargs["stt_stream"]:
            received.append(frame)
            if frame == second_syllable:
                break
        assert received[-1] == second_syllable
        kwargs["event_callback"](SimpleNamespace(type=SimpleNamespace(value="stt-vad-end"), data={}))
        assert media.accepting_input is False
        media.closed.set()

    runner = AsyncMock(side_effect=observed_Core_entrypoint)
    monkeypatch.setattr(assist_pipeline, "async_pipeline_from_audio_stream", runner)
    task = asyncio.create_task(policy.run())
    try:
        for _ in range(round(20_000 / ASSIST_PCM_FORMAT.frame_ms)):
            media.rx_queue.put_nowait(bytes(size))
        async with asyncio.timeout(2):
            while not media.rx_queue.empty():
                await asyncio.sleep(0)
        # Advance beyond Core's normal command timeout. No Core run exists yet,
        # so there is no per-run no-speech clock to expire before the caller.
        async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=31))
        await hass.async_block_till_done()
        runner.assert_not_awaited()
        # A soft onset can precede the gate opening by 1.28 s on a SIP call.
        first_syllables = [bytes([index]) * size for index in range(1, quiet_frames + 16)]
        for frame in first_syllables:
            media.rx_queue.put_nowait(frame)
        for _ in range(round(1200 / ASSIST_PCM_FORMAT.frame_ms)):
            media.rx_queue.put_nowait(bytes(size))
        media.rx_queue.put_nowait(second_syllable)
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(task, 2)
        assert runner.await_count == 1
        assert [frame for frame in received if any(frame)] == [*first_syllables, second_syllable]
        assert media.counters["speech_gate_opens"] == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.shutdown()
