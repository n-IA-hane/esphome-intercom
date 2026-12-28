"""Recording pressure, interruption and hangup on process-owned call audio."""

import asyncio
import ctypes
import os
from pathlib import Path
import shutil
import signal
import threading
import time
from types import SimpleNamespace
import wave

import numpy as np
import pytest

from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
from custom_components.voip_stack.ha.composition.integration import _audio_failed
from custom_components.voip_stack.ha.media.mailbox import get_archive
from .native_document_test_inputs import until
from .test_call_recording_ha import (
    test_browser_to_sip_recording_captures_both_existing_media_paths as browser_recording,
)
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import lab as lab, trunks as trunks

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True),
              pytest.mark.skipif(shutil.which("baresip") is None, reason="baresip is not installed")]


@pytest.fixture
async def isolated_audio(trunks):
    runtime = trunks.runtime
    engine = runtime.media_streams.engine = AudioEngine(lambda legs: _audio_failed(runtime, legs))
    try:
        await engine.start()
        yield engine
    finally:
        await engine.close()
        runtime.media_streams.engine = None


@pytest.fixture
async def pair(isolated_audio, registered_phones, trunks, tmp_path):
    directory = tmp_path / "media"
    directory.mkdir()
    trunks.hass.config.media_dirs = {"local": str(directory)}
    trunks.runtime.endpoints.update("transfer_a", device_id="caller-phone")
    await asyncio.to_thread(registered_phones[0].dial, "transfer_b")
    await until(lambda: any(session.state == "in_call" for session in trunks.calls.sessions.values()))
    session = next(iter(trunks.calls.sessions.values()))
    relay = trunks.calls.resource_for(session.call_id, "relay")
    await until(lambda: relay.left_rx_packets > 5 and relay.right_rx_packets > 5)
    archive = await get_archive(trunks.hass)
    events = []
    remove = trunks.hass.bus.async_listen("voip_stack.recording_finished", lambda event: events.append(event.data))

    async def command(action, **options):
        return await trunks.hass.services.async_call("voip_stack", action + "_recording",
            {"device_id": "caller-phone", "call_id": session.call_id, **options},
            blocking=True, return_response=True)

    async def start(**options):
        await command("start", **options)
        recording = trunks.calls.resource_for(session.call_id, "recording")
        assert recording is not None and len(isolated_audio.recordings) == 1
        assert not relay.left_media.receiver.has_pcm_observers
        assert not relay.right_media.receiver.has_pcm_observers
        await until(lambda: len(recording.writer._recording_timeline) == 2)
        return recording

    try:
        yield SimpleNamespace(runtime=trunks, engine=isolated_audio, command=command, start=start,
            peers=registered_phones, session=session, relay=relay, archive=archive, events=events)
    finally:
        if session.live:
            await asyncio.to_thread(registered_phones[0].hangup)
        await until(lambda: not trunks.calls.sessions)
        remove()
        assert not isolated_audio.recordings and not isolated_audio.ports
        assert not archive._active and not archive._reserved
        assert not trunks.runtime.rtp_port_pool.snapshot().used_ports


def _check_tones(path, tones, start=0, duration=None):
    with wave.open(str(path), "rb") as wav:
        rate = wav.getframerate()
        wav.setpos(round(start * rate))
        frames = wav.readframes(wav.getnframes() if duration is None else round(rate * duration))
        pcm = np.frombuffer(frames, dtype="<i2").astype(float)
    if duration is not None:
        assert len(pcm) == round(rate * duration)
    width = rate // 10
    assert len(pcm) >= width
    for pos in range(0, len(pcm) - width + 1, width):
        window = pcm[pos:pos + width]
        spectrum = np.abs(np.fft.rfft(window * np.hanning(width)))
        for tone in tones:
            assert spectrum[round(tone * width / rate)] > 100_000, (tone, pos)


async def test_recording_uses_worker_time_through_a_frozen_parent_and_hold(pair):
    recording = await pair.start()
    route = pair.relay.left_to_right_passthrough, pair.relay.right_to_left_passthrough
    frozen_at = time.monotonic() - recording.writer.started
    assert ctypes.PyDLL(None).usleep(1_000_000) == 0
    await until(lambda: all(end > frozen_at + .9 for _, end in recording.writer._recording_timeline.values()))
    await asyncio.to_thread(pair.peers[0].command, "/hold")
    await until(lambda: not pair.relay.left_media.can_send or not pair.relay.left_media.can_receive)
    await asyncio.sleep(.2)
    assert not recording.task.done() and len(pair.engine.recordings) == 1
    await asyncio.to_thread(pair.peers[0].command, "/resume")
    await until(lambda: pair.relay.left_media.can_send and pair.relay.left_media.can_receive)
    resumed = time.monotonic() - recording.writer.started
    await asyncio.sleep(.6)
    stopped = await pair.command("stop")
    assert stopped["status"] == "complete" and not recording.error
    assert route == (pair.relay.left_to_right_passthrough, pair.relay.right_to_left_passthrough)
    assert not pair.engine.recordings and pair.session.live
    await asyncio.to_thread(_check_tones, stopped["file_path"], (450, 550), frozen_at + .1, .8)
    await asyncio.to_thread(_check_tones, stopped["file_path"], (450, 550), resumed + .2, .2)


@pytest.mark.parametrize("overrun", [False, True])
async def test_stalled_writer_never_stalls_either_phone(pair, tmp_path, monkeypatch, overrun):
    recording = await pair.start()
    writer = recording.writer
    original = writer.disk.write
    entered, release = threading.Event(), threading.Event()

    def blocked(frames):
        entered.set()
        assert release.wait(10)
        original(frames)

    monkeypatch.setattr(writer.disk, "write", blocked)
    before = pair.relay.left_tx_packets, pair.relay.right_tx_packets
    try:
        await until(entered.is_set)
        if overrun:
            await until(writer.failed.is_set, timeout=6)
            assert writer.error == "writer_overrun" and writer.queue.full()
            # Failure wakes the recording task. Its asynchronous detach must
            # complete even while the simulated disk is still blocked.
            await until(lambda: not pair.engine.recordings, timeout=1)
        else:
            stopping = asyncio.create_task(pair.command("stop"))
            await until(lambda: not pair.engine.recordings)
            stopping.cancel()
            await asyncio.sleep(0)
            stopping.cancel()
            assert not recording.task.done()
        await until(lambda: pair.relay.left_tx_packets >= before[0] + 45
                    and pair.relay.right_tx_packets >= before[1] + 45)
        assert pair.session.live and not pair.engine.recordings
    finally:
        release.set()
    if not overrun:
        with pytest.raises(asyncio.CancelledError):
            await stopping
    await asyncio.wait_for(asyncio.shield(recording.task), 3)
    await until(lambda: len(pair.events) == 1)
    assert pair.events[0]["error"] == ("writer_overrun" if overrun else "")
    assert pair.events[0]["status"] == ("partial" if overrun else "complete")
    assert not pair.archive._active and not pair.archive._reserved
    # A new observer on the same connection must not inherit stale samples or
    # the preceding writer's failure.
    retry = await pair.start()
    assert (await pair.command("stop"))["status"] == "complete" and not retry.error
    await asyncio.to_thread(pair.peers[0].hangup)
    await until(lambda: not pair.runtime.calls.sessions)
    for name, tone in (("transfer_a", 550), ("transfer_b", 450)):
        file, = (tmp_path / name).glob("*-dec.wav")
        await asyncio.to_thread(_check_tones, file, (tone,), .6, .5)


async def test_cancelled_start_after_worker_acceptance_revokes_exact_tap(pair, monkeypatch):
    accepted = asyncio.Event()
    request = pair.engine.process.request

    async def wait_for_cancellation(op, *args, **kwargs):
        result = await request(op, *args, **kwargs)
        if op == "recording" and args[0] == "start":
            accepted.set()
            await asyncio.Future()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(pair.engine.process, "request", wait_for_cancellation)
        task = asyncio.create_task(pair.command("start"))
        await asyncio.wait_for(accepted.wait(), 2)
        await asyncio.sleep(.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not pair.archive._active and not pair.archive._reserved
    assert not pair.events and not pair.engine.recordings and pair.session.live
    assert not list(Path(pair.archive.root).rglob("*.wav"))
    await pair.start()
    assert (await pair.command("stop"))["status"] == "complete"


async def test_recording_is_one_way_without_block_acknowledgements(pair, monkeypatch):
    process = pair.engine.process
    post = process.post
    replies = []

    def spy(op, *args, **kwargs):
        if op == "recording":
            replies.append(args[0])
        return post(op, *args, **kwargs)

    monkeypatch.setattr(process, "post", spy)
    recording = await pair.start()
    await until(lambda: len(recording.writer.disk.current) == 2)
    before = pair.relay.forwarded
    await until(lambda: pair.relay.forwarded > before + 50)
    assert (await pair.command("stop"))["status"] == "complete"
    assert not replies and not pair.engine.recordings and pair.session.live


async def test_worker_loss_finalizes_a_partial_recording_once(pair, caplog):
    caplog.set_level("INFO", logger="custom_components.voip_stack")
    recording = await pair.start()
    await until(lambda: len(recording.writer.disk.current) == 2)
    original = pair.engine.process.pid
    os.kill(original, signal.SIGKILL)
    await until(lambda: not pair.runtime.calls.sessions and len(pair.events) == 1)
    assert pair.events[0]["status"] == "partial" and recording.error == "capture_error"
    assert recording.task.done() and not pair.engine.recordings and not pair.archive._reserved
    await until(lambda: pair.engine.process is not None and pair.engine.process.running)
    replacement = pair.engine.process.pid
    assert replacement and original != replacement
    progress = [record.getMessage() for record in caplog.records if record.name == "voip_stack"]
    assert f"[{pair.session.generation:03d}] Audio engine unavailable -> Ending call" in progress
    assert progress.count("PBX Audio engine lost -> Restarting") == 1
    assert progress.count(f"PBX Audio engine ready | PID {replacement}") == 1
    await asyncio.to_thread(pair.peers[0].dial, "transfer_b")
    await until(lambda: any(call.state == "in_call" for call in pair.runtime.calls.sessions.values()))
    current = next(iter(pair.runtime.calls.sessions.values()))
    relay = pair.runtime.calls.resource_for(current.call_id, "relay")
    await until(lambda: relay.left_rx_packets > 5 and relay.right_rx_packets > 5)
    assert pair.engine.process.pid == replacement
    await asyncio.to_thread(pair.peers[0].hangup)
    await until(lambda: not pair.runtime.calls.sessions)


async def test_shutdown_drains_a_single_recording_before_releasing_ports(pair):
    recording = await pair.start()
    await pair.runtime.calls.shutdown()
    await until(lambda: len(pair.events) == 1)
    assert recording.task.done() and recording.detach is None and not recording.error
    assert pair.events[0]["status"] == "complete"
    assert not pair.engine.recordings and not pair.engine.ports


async def test_document_microphone_and_sip_decoder_share_the_worker_tap(
    isolated_audio, registered_phones, trunks, tmp_path, monkeypatch, hass_admin_user,
):
    await browser_recording(registered_phones, trunks, tmp_path, monkeypatch, hass_admin_user, False)
    assert not isolated_audio.recordings
