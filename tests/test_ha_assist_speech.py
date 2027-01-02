"""Initial speech gate and Core-owned utterance completion on a live call."""

import asyncio
from types import SimpleNamespace

import pytest
import pymicro_vad

from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation, ASSIST_PCM_FORMAT
from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia

pytestmark = pytest.mark.ha


# 0.45 is a quiet but clear answer measured on a real mobile call.
@pytest.mark.parametrize("continuous,probability", [(False, 1.0), (True, 1.0), (False, 0.45)])
async def test_utterance_ends_without_closing_the_call(monkeypatch, continuous, probability):
    class Vad:
        def Process10ms(self, audio):
            return probability if any(audio) else 0.0

    monkeypatch.setattr(pymicro_vad, "MicroVad", Vad)
    size = ASSIST_PCM_FORMAT.nominal_frame_bytes
    silence, speech, second_syllable, last = (bytes([n]) * size for n in range(4))
    initial_speech_frames = 800 if continuous else 50
    pause_frames = [] if continuous else [silence] * 100
    second_frames = [] if continuous else [second_syllable] * 10
    from tests.support.reference_applications import application_fixture
    registry, call, _driver, host = application_fixture(kind="assist")
    port = FrameAudioPort(input_format=ASSIST_PCM_FORMAT, output_format=ASSIST_PCM_FORMAT)
    media = LocalCallMedia(object(), invite=SimpleNamespace(call_id=call.call_id), port=port,
        session_call_id=call.call_id, owner_leg_id="source", reservation=None, on_complete=None,
        prepare_signaling=lambda _: None)
    conversation = AssistConversation(media, "test", "", call=host.call)
    turn = conversation.begin_turn(listen=True)
    assert turn.input is not None
    stream = conversation._audio_stream(turn.input)

    async def supply_frames():
        for frame in [*[silence] * 100, *[speech] * initial_speech_frames,
                      *pause_frames, *second_frames, last]:
            await media.rx_queue.put(frame)

    feeder = asyncio.create_task(supply_frames())
    frames = []
    pending = None
    try:
        while not frames or frames[-1] != last:
            frames.append(await asyncio.wait_for(anext(stream), 2))
        assert media.counters["speech_gate_opens"] == 1
        assert frames.count(speech) == initial_speech_frames
        assert not any(frames[0])
        assert media._accepting_input is True
        if continuous:
            assert len(frames) * ASSIST_PCM_FORMAT.frame_ms / 1000 > 16
        else:
            first_tail = frames.index(speech) + initial_speech_frames
            assert frames[first_tail:first_tail + 100] == pause_frames
            assert frames.count(second_syllable) == 10
        # Neither a pause nor the previous local 15-second bound ends input.
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        assert not pending.done() and not media.closed.is_set()
        conversation._pipeline_event(turn, SimpleNamespace(type="stt-vad-end", data={}))
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 2)
        pending = None
        assert media._accepting_input is False
        assert not media.closed.is_set()
    finally:
        # Core closes its input consumer after its final boundary event; the
        # telephone/media owner remains open for the next conversational turn.
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        feeder.cancel()
        await asyncio.gather(feeder, return_exceptions=True)
        await conversation.stop_turn()
        await stream.aclose()
        await registry.shutdown()
    assert not media.closed.is_set()
