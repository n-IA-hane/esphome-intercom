"""Real audio persistence, message names, quota ownership and interrupted-recording recovery."""

import asyncio
import importlib
import json
from pathlib import Path
import struct
import sys
import subprocess
from types import ModuleType
import wave

import pytest


@pytest.fixture
def module(monkeypatch):
    name = "_voip_archive_test"
    package = ModuleType(name)
    package.__path__ = [str(Path(__file__).parents[1] / "custom_components/voip_stack")]
    monkeypatch.setitem(sys.modules, name, package)
    return importlib.import_module(f"{name}.core.media_archive")


@pytest.fixture
async def archive(tmp_path, module):
    store = module.MediaArchive(tmp_path / "private", asyncio.to_thread)
    await store.load()
    yield store
    await store.close()


async def test_message_is_one_opus_file_from_the_first_audio(archive, module):
    writer = await archive.begin("kitchen", caller="Delivery", account_name="Kitchen")
    path = archive.root.parent / "VoIP_Stack" / (writer.identity + ".opus")
    assert path.is_file() and path.parent.name == "Kitchen"
    assert writer.offer(struct.pack("<1920h", *([4000] * 1920)), module.AudioFormat(48000, "s16le", 2, 20), offset=0)
    entry = await writer.finish()
    assert entry["id"] == writer.identity and entry["id"].startswith("Kitchen/Delivery-")
    assert archive.segment_path(entry["id"], "kitchen") == path
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(archive.root.parent.rglob("*.wav"))
    assert archive.counts("kitchen") == (1, 0)
    assert archive.list("bedroom") == []
    with pytest.raises(module.ArchiveError, match="belong"):
        archive.segment_path(entry["id"], "bedroom")
    await archive.mark_read(entry["id"], "kitchen")
    await archive.load()
    assert archive.message(entry["id"], "kitchen") == {**entry, "read": True}
    await archive.delete(entry["id"], "kitchen")
    assert not [path for path in archive.root.parent.rglob("*") if path.is_file()]
    assert archive._reserved == archive._used == 0


@pytest.mark.parametrize("channels", [1, 2])
async def test_conversation_directions_mix_without_downsampling_or_voicemail_counts(archive, module, channels):
    import math
    import numpy as np
    writer = await archive.begin("kitchen", kind="recording")
    caller = struct.pack(f"<{960 * channels}h",
        *(int(4000 * math.sin(2 * math.pi * 500 * i / 48000)) for i in range(960) for _ in range(channels)))
    callee = struct.pack("<320h", *(int(4000 * math.sin(2 * math.pi * 1000 * i / 16000)) for i in range(320)))
    assert writer.offer(caller, module.AudioFormat(48000, "s16le", channels, 20), offset=0)
    assert writer.offer(callee, module.AudioFormat(16000, "s16le", 1, 20), channel="callee", offset=0)
    assert writer.offer(caller, module.AudioFormat(48000, "s16le", channels, 20), offset=1)
    entry = await writer.finish()
    assert len(entry["segments"]) == 1
    assert archive.counts("kitchen") == (0, 0)
    assert archive.list("kitchen", kind="recording") == [entry]
    path = archive.segment_path(entry["id"], "kitchen")
    with wave.open(str(path), "rb") as wav:
        assert (wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (2, 48000, 48960)
        assert wav.getnchannels() == channels
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    frames = samples.reshape(-1, channels)
    for channel in range(channels):
        spectrum = np.abs(np.fft.rfft(frames[:960, channel].astype(float)))
        assert spectrum[10] > 1_000_000 and spectrum[20] > 1_000_000
        assert max(spectrum[35:]) < min(spectrum[10], spectrum[20]) / 10
    assert not np.any(frames[960:48000])
    assert frames[48000:].tobytes() == caller
    assert list(archive.root.rglob("*.wav")) == [path]
    assert archive._reserved == 0


async def test_empty_calls_leave_no_message_or_reserved_quota(archive):
    writer = await archive.begin("kitchen")
    assert await writer.finish() is None
    assert not archive.list("kitchen")
    assert not [path for path in archive.root.rglob("*") if path.is_file()]
    assert not archive._active and archive._reserved == 0


async def test_conversation_is_one_wav_after_native_format_changes(archive, module):
    writer = await archive.begin("kitchen", kind="recording")
    assert writer.offer(struct.pack("<320h", *([1000] * 320)), module.AudioFormat(16000, frame_ms=20), offset=0)
    native = struct.pack("<1920i", *([500000, -500000] * 960))
    assert writer.offer(native, module.AudioFormat(48000, "s24le_in_s32", 2, 20), offset=0.04)
    entry = await writer.finish()
    path = archive.segment_path(entry["id"], "kitchen")
    assert path.stat().st_mode & 0o777 == 0o600
    with wave.open(str(path), "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getnframes()) == (48000, 2, 3, 2880)
        data = wav.readframes(2880)
    assert data[960 * 6:1920 * 6] == bytes(960 * 6)
    assert data[1920 * 6:] == b"".join(native[index:index + 3] for index in range(0, len(native), 4))
    assert archive.message(entry["id"], "kitchen") == entry
    assert len(entry["segments"]) == 1
    assert list(archive.root.rglob("*.wav")) == [path]
    assert archive._reserved == 0


async def test_short_conversation_uses_its_original_file_without_another_copy(archive, module):
    writer = await archive.begin("kitchen", kind="recording")
    pcm = b"\x01\x00" * 17
    assert writer.offer(pcm, module.AudioFormat(16000, frame_ms=20), offset=0)
    entry = await writer.finish()
    path = archive.segment_path(entry["id"], "kitchen")
    with wave.open(str(path), "rb") as wav:
        assert wav.readframes(100) == pcm
    assert list(archive.root.rglob("*.wav")) == [path]
    assert path.name.endswith("-000.wav")
    assert archive.list("kitchen", kind="recording") == [entry]


@pytest.mark.parametrize("failure", ["quota", "commit"])
async def test_interrupted_finalization_recovers_one_conversation_without_duplicate_audio(archive, module, monkeypatch, failure):
    writer = await archive.begin("kitchen", kind="recording")
    assert writer.offer(bytes(320), module.AudioFormat(8000, frame_ms=20), offset=0)
    assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20), offset=1)
    original_commit = module._atomic_json
    if failure == "quota":
        archive.quota_bytes = module._METADATA_RESERVE + 960 + 32684 - 1
    else:
        def interrupted(path, data):
            if any(item["file"].endswith("-final.wav") for item in data["segments"]):
                raise OSError("Interrupted before the final manifest commit")
            return original_commit(path, data)
        monkeypatch.setattr(module, "_atomic_json", interrupted)
    with pytest.raises(module.ArchiveError, match="finalized"):
        await writer.finish()
    assert not archive._active and archive._reserved == 0
    assert not archive.list("kitchen", kind="recording")
    monkeypatch.setattr(module, "_atomic_json", original_commit)
    archive.quota_bytes = 1024 ** 2
    await archive.load()
    assert archive.recovery_errors == 0
    entries = archive.list("kitchen", kind="recording")
    assert len(entries) == len(list(archive.root.rglob("*.wav"))) == 1
    assert len(entries[0]["segments"]) == 1
    with wave.open(str(archive.segment_path(entries[0]["id"], "kitchen")), "rb") as audio:
        assert audio.getframerate() == 16000 and audio.getnframes() == 16320


@pytest.mark.parametrize("operation", ["mark_read", "delete"])
async def test_cancelled_mailbox_write_finishes_disk_and_memory_together(archive, module, operation):
    writer = await archive.begin("kitchen")
    assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20))
    entry = await writer.finish()
    written, release = asyncio.Event(), asyncio.Event()
    original_io = archive.run_io

    async def io(function, *args):
        result = await original_io(function, *args)
        if function is module._save_entry or function.__name__ == "remove":
            written.set()
            await release.wait()
        return result

    archive.run_io = io
    task = asyncio.create_task(getattr(archive, operation)(entry["id"], "kitchen"))
    try:
        await asyncio.wait_for(written.wait(), 2)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        counts = archive.counts("kitchen")
        used = archive._used
        await archive.load()
        assert archive.counts("kitchen") == counts == ((0, 1) if operation == "mark_read" else (0, 0))
        # JSON true is one byte shorter than false. A conservative live quota
        # estimate is allowed; losing the deleted file's reservation is not.
        assert 0 <= used - archive._used <= (1 if operation == "mark_read" else 0)
        assert not archive._lock.locked()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_finishing_one_writer_does_not_double_count_another_active_file(archive, module):
    archive.quota_bytes = 350000
    written = asyncio.Event()
    async def io(function, *args):
        result = await asyncio.to_thread(function, *args)
        if getattr(function, "__name__", "") == "write":
            written.set()
        return result
    archive.run_io = io
    first, second = await archive.begin("first", kind="recording"), await archive.begin("second", kind="recording")
    for _ in range(4):
        assert second.offer(b"\x01\x00" * 12500, module.AudioFormat(16000, "s16le", 1, 20))
    await asyncio.wait_for(written.wait(), 2)
    await asyncio.to_thread(lambda: [stream.flush() for _wav, stream in second.disk.open_files.values()])
    assert first.identity != second.identity
    assert sum(path.stat().st_size for path in archive.root.rglob("*.wav")) >= 100000
    assert first.offer(b"\x02\x00" * 320, module.AudioFormat(16000, "s16le", 1, 20))
    assert await first.finish() is not None
    assert not second.task.done() and not second.error
    assert archive._used < 10000, (archive._used, archive._reserved)
    assert second.offer(b"\x03\x00" * 320, module.AudioFormat(16000, "s16le", 1, 20))
    await second.finish()
    assert archive._reserved == 0
    assert len(archive.list("first", kind="recording")) == len(archive.list("second", kind="recording")) == 1


async def test_cancelling_begin_removes_its_created_journal(archive, module):
    created, release = asyncio.Event(), asyncio.Event()
    async def io(function, *args):
        result = await asyncio.to_thread(function, *args)
        if function is module._DiskRecording:
            created.set()
            await release.wait()
        return result
    archive.run_io = io
    task = asyncio.create_task(archive.begin("kitchen"))
    await asyncio.wait_for(created.wait(), 2)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not archive._active and archive._reserved == 0
    assert not [path for path in archive.root.rglob("*") if path.is_file()]


async def test_quota_refusal_and_invalid_chunks_leave_the_archive_reusable(archive, module):
    archive.quota_bytes = module._METADATA_RESERVE - 1
    with pytest.raises(module.ArchiveError, match="quota"):
        await archive.begin("kitchen")
    assert not archive.root.exists()
    archive.quota_bytes = module._METADATA_RESERVE + 32
    writer = await archive.begin("kitchen")
    assert not writer.offer(b"\x01\x00" * 320, module.AudioFormat(16000, "s16le", 1, 20))
    assert writer.error == "quota_exceeded"
    assert await writer.finish() is None
    archive.quota_bytes = 1024 ** 2
    writer = await archive.begin("kitchen")
    assert not writer.offer(bytes(module._MAX_PCM_CHUNK + 2), module.AudioFormat())
    assert await writer.finish() is None
    writer = await archive.begin("kitchen")
    assert writer.offer(b"\x01\x00" * 320, module.AudioFormat(16000, "s16le", 1, 20))
    assert await writer.finish() is not None
    assert not archive._active and archive._reserved == 0


async def test_executor_future_interface_is_supported(archive):
    from functools import partial

    loop = asyncio.get_running_loop()
    archive.run_io = lambda function, *args: loop.run_in_executor(None, partial(function, *args))
    writer = await archive.begin("kitchen")
    assert await writer.finish() is None
    assert not archive._active and archive._reserved == 0


@pytest.mark.parametrize("kind", ["voicemail", "recording"])
async def test_process_crash_recovers_recorded_audio_from_the_journal(archive, module, kind):
    identity = "Kitchen/Caller-2026-12-27_12-05-38"
    component = Path(__file__).parents[1] / "custom_components/voip_stack"
    script = r'''
import importlib, os, sys, types
from pathlib import Path
package = types.ModuleType("archive_crash")
package.__path__ = [sys.argv[1]]
sys.modules["archive_crash"] = package
module = importlib.import_module("archive_crash.core.media_archive")
disk = module._DiskRecording(Path(sys.argv[2]), {
    "id": sys.argv[3], "mailbox_id": "kitchen", "kind": sys.argv[4], "caller": "Caller",
    "created_at": 1.0, "read": False, "recovered": False, "status": "recording", "segments": [],
})
fmt = module.AudioFormat(48000, "s16le", 1, 20)
for index in range(100):
    disk.write([("caller", bytes([index + 1, 0]) * 960, fmt, index * .02)])
for wav, stream in disk.open_files.values():
    stream.flush()
os._exit(0)
'''
    result = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", script, str(component), str(archive.root),
                                                      identity, kind],
                                     capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode()
    await archive.load()
    entry = archive.list("kitchen", kind=kind)[0]
    assert entry["id"] == identity
    assert entry["recovered"] and entry["status"] == "partial"
    if kind == "recording":
        with wave.open(str(archive.segment_path(identity, "kitchen")), "rb") as wav:
            assert wav.readframes(9600) == b"".join(bytes([index + 1, 0]) * 960 for index in range(100))[:19200]
    # Opus reaches the disk in pages, so only the last instants can be missing.
    assert entry["segments"][0]["frames"] >= 70000
    heard = b"".join([frame async for frame in archive.pcm_frames(identity, "kitchen")])
    assert len(heard) == entry["segments"][0]["frames"] * 2
    assert not list(archive.root.rglob("*.pending.json"))


async def test_stale_journal_cannot_overwrite_a_committed_read_message(archive, module):
    writer = await archive.begin("kitchen")
    writer.offer(b"\x01\x00" * 320, module.AudioFormat(16000, "s16le", 1, 20))
    entry = await writer.finish()
    await archive.mark_read(entry["id"], "kitchen")
    pending = archive.root / f'{entry["id"]}.pending.json'
    pending.write_text(json.dumps({**entry, "read": False, "status": "recording"}))
    await archive.load()
    assert archive.counts("kitchen") == (0, 1)
    assert not archive.list("kitchen")[0]["recovered"]
    assert not pending.exists()


async def test_slow_writer_is_bounded_and_does_not_block_other_work(archive, module):
    entered, release = asyncio.Event(), asyncio.Event()
    async def io(function, *args):
        if getattr(function, "__name__", "") == "write":
            entered.set()
            await release.wait()
        return await asyncio.to_thread(function, *args)
    archive.run_io = io
    writer = await archive.begin("kitchen")
    fmt = module.AudioFormat(16000, "s16le", 1, 20)
    assert writer.offer(b"\x01\x00" * 320, fmt)
    await asyncio.wait_for(entered.wait(), 2)
    accepted = [writer.offer(b"\x02\x00" * 320, fmt) for _ in range(65)]
    assert sum(accepted) == module._QUEUE_FRAMES
    assert writer.failed.is_set() and writer.error == "writer_overrun"
    assert writer.queue.qsize() <= module._QUEUE_FRAMES
    release.set()
    entry = await writer.finish()
    assert entry["status"] == "partial" and entry["error"] == "writer_overrun"
    assert archive._reserved == 0 and not archive._active


async def test_disk_write_failure_releases_resources_and_allows_a_clean_recording(archive, module):
    fail = True
    async def io(function, *args):
        nonlocal fail
        if getattr(function, "__name__", "") == "write" and fail:
            fail = False
            raise OSError("synthetic disk write failure")
        return await asyncio.to_thread(function, *args)
    archive.run_io = io
    fmt = module.AudioFormat(16000, "s16le", 1, 20)
    writer = await archive.begin("kitchen")
    writer.offer(b"\x01\x00" * 320, fmt)
    assert await writer.finish() is None
    assert writer.error == "storage_error"
    assert not archive._active and archive._reserved == 0 and not writer.disk.open_files
    retry = await archive.begin("kitchen")
    assert retry.offer(b"\x02\x00" * 320, fmt)
    assert await retry.finish() is not None
    assert archive.counts("kitchen") == (1, 0)


async def test_metadata_commit_failure_preserves_recoverable_audio(archive, module, monkeypatch):
    original = module._atomic_json
    failed = False
    def save(path, data):
        nonlocal failed
        if not path.name.endswith(".pending.json") and not failed:
            failed = True
            raise OSError("synthetic metadata write failure")
        original(path, data)
    monkeypatch.setattr(module, "_atomic_json", save)
    writer = await archive.begin("kitchen")
    writer.offer(b"\x01\x00" * 320, module.AudioFormat(16000, "s16le", 1, 20))
    with pytest.raises(module.ArchiveError, match="finalized"):
        await writer.finish()
    assert not writer.disk.open_files and not archive._active and archive._reserved == 0
    await archive.load()
    assert archive.list("kitchen")[0]["recovered"]
    assert archive.counts("kitchen") == (1, 0)


async def test_symbolic_segment_cannot_expose_another_file(archive, module, tmp_path):
    writer = await archive.begin("kitchen")
    writer.offer(b"\x01\x00" * 320, module.AudioFormat(16000, "s16le", 1, 20))
    entry = await writer.finish()
    path = archive.segment_path(entry["id"], "kitchen")
    outside = tmp_path / "unrelated.txt"
    outside.write_text("unrelated private data")
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(module.ArchiveError, match="Invalid"):
        archive.segment_path(entry["id"], "kitchen")
    await archive.load()
    assert not archive.list("kitchen") and archive.recovery_errors == 1
    assert outside.read_text() == "unrelated private data"


async def test_removing_mailbox_deletes_only_its_messages_and_is_idempotent(archive, module):
    fmt = module.AudioFormat(16000, frame_ms=20)
    for mailbox, kind in (("deleted", "voicemail"), ("other", "voicemail"), ("deleted", "recording")):
        writer = await archive.begin(mailbox, kind=kind)
        assert writer.offer(bytes(640), fmt)
        await writer.finish()
    await archive.remove_mailbox("deleted")
    await archive.remove_mailbox("deleted")
    assert not archive.list("deleted")
    assert len(archive.list("other")) == 1
    assert len(archive.list("deleted", kind="recording")) == 1
    await archive.load()
    assert not archive.list("deleted")
    assert len(archive.list("other")) == 1


async def test_conversation_quota_keeps_room_for_partial_final_file(archive, module):
    archive.quota_bytes = 72000
    writer = await archive.begin('kitchen', kind='recording')
    fmt = module.AudioFormat(16000, 's16le', 1, 20)
    pcm = struct.pack('<320h', *([1200] * 320))
    assert writer.offer(pcm, fmt, channel='caller', offset=0)
    assert writer.offer(pcm, fmt, channel='callee', offset=0)
    # Let the actual disk writer consume both directions before exhausting quota.
    async with asyncio.timeout(2):
        while not writer.disk.entry['segments'] or len(writer.disk.entry['segments']) < 2:
            await asyncio.sleep(.01)
    for index in range(1, 100):
        if not writer.offer(pcm, fmt, channel='caller', offset=index*.02):
            break
    assert writer.error == 'quota_exceeded'
    entry = await writer.finish()
    assert entry is not None and entry['status'] == 'partial'
    assert len(entry['segments']) == 1
    path = archive.segment_path(entry['id'], 'kitchen')
    with wave.open(str(path), 'rb') as wav:
        assert wav.getnframes() >= 320
    assert list(archive.root.rglob('*.wav')) == [path]
    assert archive._used <= archive.quota_bytes and archive._reserved == 0


async def test_final_size_scan_failure_keeps_committed_audio_and_allows_retry(archive, module):
    archive.quota_bytes = 100000
    original_io = archive.run_io
    fail_scan = True

    async def io(function, *args):
        if function is module._audio_bytes and fail_scan:
            raise OSError("Temporary directory access failure")
        return await original_io(function, *args)

    archive.run_io = io
    writer = await archive.begin("kitchen")
    pcm = struct.pack("<320h", *range(320))
    assert writer.offer(pcm, module.AudioFormat(16000, frame_ms=20), offset=0)
    entry = await writer.finish()
    assert not archive._active
    assert archive._reserved == 0
    assert not writer.disk.open_files
    assert archive.message(entry["id"], "kitchen") == entry
    assert archive.segment_path(entry["id"], "kitchen").is_file()
    with pytest.raises(module.ArchiveError, match="storage"):
        await archive.begin("kitchen")
    assert not archive._active and archive._reserved == 0
    fail_scan = False
    retry = await archive.begin("kitchen")
    assert retry.offer(pcm, module.AudioFormat(16000, frame_ms=20), offset=0)
    assert await retry.finish() is not None
    await archive.load()
    assert archive.counts("kitchen") == (2, 0)
    assert archive._used == module._audio_bytes(archive.root)
    assert archive._reserved == 0


async def test_delete_scan_failure_keeps_deletion_committed_and_recovers_quota(archive, module):
    writer = await archive.begin("kitchen")
    assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    original_io = archive.run_io

    async def io(function, *args):
        if function is module._audio_bytes:
            raise OSError("Temporary directory access failure")
        return await original_io(function, *args)

    archive.run_io = io
    try:
        await archive.delete(message["id"], "kitchen")
        assert archive.counts("kitchen") == (0, 0)
        assert not [path for path in archive.root.rglob("*") if path.is_file()]
        with pytest.raises(module.ArchiveError, match="storage"):
            await archive.begin("kitchen")
    finally:
        archive.run_io = original_io
    retry = await archive.begin("kitchen")
    assert await retry.finish() is None
    assert archive._used == archive._reserved == 0
    assert not archive._active


async def test_transcription_is_persisted_without_replacing_read_state(archive, module):
    writer = await archive.begin("kitchen")
    assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20), offset=0)
    entry = await writer.finish()
    identity = entry["id"]
    path = archive.segment_path(identity, "kitchen")
    original = path.read_bytes()
    started, release = asyncio.Event(), asyncio.Event()

    async def transcribe():
        started.set()
        await release.wait()
        return "Pacco per te"

    job = await archive.schedule_transcription(identity, "kitchen", language="it", timeout=10,
                                         transcribe=transcribe)
    await started.wait()
    await archive.mark_read(identity, "kitchen")
    release.set()
    await job
    await archive.load()
    assert archive.message(identity, "kitchen")["transcription"] == {
        "status": "complete", "language": "it", "text": "Pacco per te"}
    assert archive.counts("kitchen") == (0, 1)
    assert path.read_bytes() == original
    await archive.delete(identity, "kitchen")
    assert not [path for path in archive.root.rglob("*") if path.is_file()]


async def test_deleted_message_cancels_stt_and_cannot_be_recreated(archive, module):
    writer = await archive.begin("kitchen")
    assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20), offset=0)
    identity = (await writer.finish())["id"]
    started = asyncio.Event()

    async def transcribe():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # A provider may produce a result despite cancellation.
            return "late result"

    job = await archive.schedule_transcription(identity, "kitchen", language="en", timeout=10,
                                         transcribe=transcribe)
    await started.wait()
    await archive.remove_mailbox("kitchen")
    await asyncio.gather(job, return_exceptions=True)
    assert archive.list("kitchen") == []
    assert not [path for path in archive.root.rglob("*") if path.is_file()]


async def test_failed_transcription_keeps_original_audio(archive, module):
    writer = await archive.begin("kitchen")
    assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20), offset=0)
    identity = (await writer.finish())["id"]
    path = archive.segment_path(identity, "kitchen")

    async def transcribe():
        raise RuntimeError("provider failed")

    job = await archive.schedule_transcription(identity, "kitchen", language="en", timeout=10,
                                               transcribe=transcribe)
    await job
    await archive.load()
    assert archive.message(identity, "kitchen")["transcription"] == {
        "status": "failed", "language": "en", "error": "provider_failed"}
    assert archive.counts("kitchen") == (1, 0)
    assert path.exists()


async def test_transcription_capacity_records_the_rejection_and_preserves_audio(archive, module):
    started = 0
    release = asyncio.Event()

    async def transcribe():
        nonlocal started
        started += 1
        await release.wait()
        return "Message"

    jobs = []
    try:
        for index in range(17):
            writer = await archive.begin("kitchen")
            assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20))
            message = await writer.finish()
            job = await archive.schedule_transcription(message["id"], "kitchen",
                language="en", timeout=30, transcribe=transcribe)
            if index < 16:
                assert job is not None
                jobs.append(job)
        assert job is None and len(archive._transcriptions) == 16 and started == 2
        identity = message["id"]
        assert archive.counts("kitchen") == (17, 0)
        assert archive.segment_path(identity, "kitchen").is_file()
    finally:
        release.set()
        await asyncio.gather(*jobs)
    await archive.load()
    assert archive.message(identity, "kitchen")["transcription"] == {
        "status": "failed", "error": "queue_full", "language": "en"}


async def test_readable_media_preserves_identity_audio_and_transcript(archive, module):
    import math
    pcm = struct.pack("<3200h", *(int(8000 * math.sin(i * 0.1728)) for i in range(3200)))
    writer = await archive.begin("stable-id", caller="sip:+3912345@example.org",
                                 account_name="My Kitchen")
    assert writer.offer(pcm, module.AudioFormat(16000, frame_ms=20), offset=0)
    entry = await writer.finish()
    identity = entry["id"]
    path = archive.segment_path(identity, "stable-id")
    assert path.parent == archive.root.parent / "VoIP_Stack" / "My Kitchen"
    assert path.name.startswith("+3912345-2") and path.suffix == ".opus"
    assert path.read_bytes().startswith(b"OggS")
    assert b"OpusHead" in path.read_bytes()[:256]
    decoded = b"".join([frame async for frame in archive.pcm_frames(identity, "stable-id")])
    assert len(decoded) == 19200
    assert any(decoded)
    await archive.store_transcription(identity, "stable-id", {"status": "complete", "text": "Dov'è il pacco?"})
    text = path.parent / "txt" / (path.stem + ".txt")
    assert text.read_text() == "Dov'è il pacco?"
    assert archive._used == module._audio_bytes(archive.root)
    await archive.load()
    assert archive.message(identity, "stable-id")["transcription"]["status"] == "complete"
    await archive.delete(identity, "stable-id")
    assert not text.exists() and not path.exists()
    assert archive._used == archive._reserved == 0


async def test_publication_handles_collisions_rename_and_unsafe_names(archive, module, monkeypatch):
    monkeypatch.setattr(module, "time", type("Clock", (), {
        "time": staticmethod(lambda: 1777708800.0), "monotonic": staticmethod(module.time.monotonic)}))
    paths = []
    for _ in range(2):
        writer = await archive.begin("stable-id", caller="sip:+39123:secret@example.test",
                                     account_name="../My / Kitchen")
        assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20))
        entry = await writer.finish()
        paths.append(archive.segment_path(entry["id"], "stable-id"))
    assert paths[0].parent == archive.root.parent / "VoIP_Stack" / "My _ Kitchen"
    assert paths[0].name.startswith("+39123-2")
    assert paths[1].stem == paths[0].stem + "-2"
    assert all(path.exists() for path in paths)
    rebind = await archive.prepare_account_rebind({"stable-id": "new-identity"})
    await rebind.commit()
    await archive.load()
    assert archive.segment_path(entry["id"], "new-identity") == paths[1]
    await archive.remove_mailbox("new-identity")
    assert not any(path.exists() for path in paths)


async def test_account_folder_may_be_a_link_and_foreign_paths_are_refused(archive, module, tmp_path):
    base = archive.root.parent / "VoIP_Stack"
    storage = tmp_path / "network-share"
    storage.mkdir()
    base.mkdir()
    (base / "Kitchen").symlink_to(storage, target_is_directory=True)
    writer = await archive.begin("stable-id", caller="", account_name="Kitchen")
    assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20))
    entry = await writer.finish()
    assert [path.stem for path in storage.iterdir()] == [entry["id"].partition("/")[2]]
    for name in ("../outside.wav", "/tmp/file.wav", "Kitchen/Caller-2026-01-01_00-00-00.wav"):
        with pytest.raises(module.ArchiveError):
            module._segment_path(archive.root, entry["id"], name)


@pytest.mark.parametrize("reason", ["timeout", "empty_transcript", "transcript_too_large", "interrupted", "storage_error"])
async def test_unavailable_transcript_keeps_playable_audio_and_unread_count(archive, module, reason):
    writer = await archive.begin("id", caller="", account_name="Kitchen")
    assert writer.offer(bytes(640), module.AudioFormat(16000, frame_ms=20))
    entry = await writer.finish()
    path = archive.segment_path(entry["id"], "id")
    assert path.name.startswith("Unknown-2")
    original = path.read_bytes()
    started = asyncio.Event()
    release = asyncio.Event()

    async def transcribe():
        started.set()
        if reason in {"interrupted", "timeout"}:
            await release.wait()
        if reason == "storage_error":
            archive.quota_bytes = archive._used + 2048
            return "a" * 8000
        return "a" * 33000 if reason == "transcript_too_large" else "   "

    job = await archive.schedule_transcription(entry["id"], "id", language="it",
        timeout=0.05 if reason == "timeout" else 10, transcribe=transcribe)
    if reason == "interrupted":
        await started.wait()
        await archive.close()
        assert job.done() and not archive._transcriptions
    else:
        await job
    restored = module.MediaArchive(archive.root, asyncio.to_thread)
    await restored.load()
    assert restored.message(entry["id"], "id")["transcription"]["error"] == reason
    assert path.read_bytes() == original and restored.counts("id") == (1, 0)
    assert not list(path.parent.glob("txt/*"))
    await restored.close()


async def test_removing_mailbox_preserves_shared_media_folder_and_user_files(archive, module):
    """Two distinct account labels may sanitize to the same HA Media folder."""
    fmt = module.AudioFormat(16000, frame_ms=20)
    audio = {}
    for identity, label in (("deleted", "Reception"), ("other", "Reception.")):
        writer = await archive.begin(identity, account_name=label, caller="Customer")
        assert writer.offer(bytes(640), fmt)
        message = await writer.finish()
        audio[identity] = archive.segment_path(message["id"], identity)
    folder = audio["deleted"].parent
    assert folder == audio["other"].parent
    unrelated = folder / "personal.txt"
    unrelated.write_text("Personal note", encoding="utf-8")
    await archive.remove_mailbox("deleted")
    assert not audio["deleted"].exists() and audio["other"].is_file()
    await archive.remove_mailbox("other")
    assert unrelated.read_text(encoding="utf-8") == "Personal note"


async def test_messages_of_one_second_keep_their_names_when_the_first_is_deleted(archive, module, monkeypatch):
    from custom_components.voip_stack.pbx.plan.mailbox_address import message_address, parse_mailbox_address

    monkeypatch.setattr(module.time, "time", lambda: 1700000000.2)
    fmt = module.AudioFormat(16000, frame_ms=20)
    names = []
    for caller in ("Anna", "Marco"):
        writer = await archive.begin("test", caller=caller, account_name="Test")
        assert writer.offer(bytes(640), fmt)
        names.append((await writer.finish())["id"])
    date = names[0].removeprefix("Test/Anna-")
    assert names == [f"Test/Anna-{date}", f"Test/Marco-{date}-2"]
    digits = date.replace("-", "").replace("_", "")
    assert len(digits) == 14 and digits.isdigit()
    assert [message_address(name) for name in names] == [f"mailbox*{digits}", f"mailbox*{digits}2"]
    assert parse_mailbox_address(message_address(names[1])) == ("own", f"{digits}2")
    await archive.delete(names[0], "test")
    await archive.load()
    assert [entry["id"] for entry in archive.list("test")] == [names[1]]
    assert archive.segment_path(names[1], "test").stem == f"Marco-{date}-2"


@pytest.mark.parametrize("published", [True, False])
async def test_earlier_messages_take_their_file_name_once(archive, module, published):
    """Records of 2026.12 had a random identifier and repeated the account in the file name."""
    created = 1700000000.2
    archive.root.mkdir()
    folder = archive.root.parent / "VoIP_Stack" / "Test"
    (folder / "txt").mkdir(parents=True)
    names = []
    for index, caller in enumerate(("Casa", "Marco")):
        identity = f"{index:032x}"
        date = next(module.mailbox_media.message_names("Test", caller, created)).removeprefix(f"Test/{caller}-")
        file = f"Test/{caller}-Test-{date}.wav" if published else f"{identity}-000.wav"
        path = folder.parent / file if published else archive.root / file
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\x01\x00" * 320)
        if published:
            (folder / "txt" / f"{caller}-Test-{date}.txt").write_text(caller)
        module._atomic_json(archive.root / f"{identity}.json", {
            "id": identity, "mailbox_id": "test", "kind": "voicemail", "caller": caller, "account_name": "Test",
            "created_at": created, "read": bool(index), "recovered": False, "status": "complete", "error": "",
            "segments": [{"file": file, "channel": "caller", "sample_rate": 16000, "sample_width": 2,
                          "channels": 1, "frames": 320, "start": 0.0}],
            **({"transcription": {"status": "complete", "text": caller}} if published else {})})
        names.append(f"Test/{caller}-{date}" + ("-2" if index else ""))
    for _ in range(2):
        await archive.load()
        assert sorted(entry["id"] for entry in archive.list("test")) == sorted(names)
        assert archive.recovery_errors == 0 and archive.counts("test") == (1, 1)
    for name in names:
        assert [frame async for frame in archive.pcm_frames(name, "test")] == [b"\x01\x00" * 320]
        text = folder / "txt" / (name.partition("/")[2] + ".txt")
        assert text.exists() is published
        await archive.delete(name, "test")
    assert not [path for path in archive.root.parent.rglob("*") if path.is_file()]


async def test_earlier_message_stays_playable_when_its_new_record_cannot_be_saved(archive, module, monkeypatch):
    identity = "a" * 32
    archive.root.mkdir()
    folder = archive.root.parent / "VoIP_Stack" / "Test"
    (folder / "txt").mkdir(parents=True)
    old = folder / "Casa-Test-2026-12-27_12-05-38.wav"
    with wave.open(str(old), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x01\x00" * 320)
    text = folder / "txt" / "Casa-Test-2026-12-27_12-05-38.txt"
    text.write_text("Hello")
    module._atomic_json(archive.root / f"{identity}.json", {
        "id": identity, "mailbox_id": "test", "kind": "voicemail", "caller": "Casa", "account_name": "Test",
        "created_at": 1700000000.2, "read": False, "recovered": False, "status": "complete", "error": "",
        "segments": [{"file": "Test/" + old.name, "channel": "caller", "sample_rate": 16000, "sample_width": 2,
                      "channels": 1, "frames": 320, "start": 0.0}]})
    save = module._atomic_json

    def full(*_args):
        raise OSError("No space left on device")

    monkeypatch.setattr(module, "_atomic_json", full)
    await archive.load()
    assert old.exists() and text.exists()
    assert archive.message(identity, "test")["segments"][0]["file"] == "Test/" + old.name
    monkeypatch.setattr(module, "_atomic_json", save)
    await archive.load()
    message, = archive.list("test")
    assert message["id"].startswith("Test/Casa-20") and not old.exists() and not text.exists()
    assert archive.segment_path(message["id"], "test").is_file()


@pytest.mark.parametrize("folder", ["private", "VoIP_Stack"])
def test_quota_skips_links_unrelated_files_and_active_private_segments(tmp_path, module, folder):
    private = tmp_path / folder
    public = module.mailbox_media.media_root(private)
    folder = private / "Desk"
    folder.mkdir(parents=True)
    (private / ("a" * 32 + ".json")).write_bytes(b"12")
    (private / "personal.wav").write_bytes(b"ignored")
    name = "Caller-2026-12-27_09-30-45"
    (folder / f"{name}.json").write_bytes(b"123")
    (folder / f"{name}-000.wav").write_bytes(b"1234")
    (folder / "diagnostics.json").write_bytes(b"ignored")
    (folder / f"{name}-001.wav").symlink_to(private / "personal.wav")
    (private / "Alias").symlink_to(folder)
    audio = public / "Desk"
    (audio / "txt").mkdir(parents=True)
    message = "Visitor-2026-12-27_09-30-46"
    (audio / f"{message}.opus").write_bytes(b"12345")
    (audio / "txt" / f"{message}.txt").write_bytes(b"123456")
    (audio / "message.opus").write_bytes(b"ignored")
    (audio / "txt" / "note.txt").write_bytes(b"ignored")
    (audio / f"{message}.wav").symlink_to(private / "personal.wav")
    (public / "PublicAlias").symlink_to(audio)
    (public / "Other").mkdir()
    (public / "Other" / "txt").symlink_to(audio / "txt")
    assert module._audio_bytes(private) == 20
    assert module._audio_bytes(private, (f"Desk/{name}",)) == 13
    assert module._audio_bytes(private, (f"Desk/{message}",)) == 9


async def test_unified_archive_keeps_private_files_local_for_network_mailbox(tmp_path, module):
    root = tmp_path / "VoIP_Stack"
    share = tmp_path / "network"
    root.mkdir()
    share.mkdir()
    (root / "Desk").symlink_to(share, target_is_directory=True)
    private = root / ".archive" / "Desk"
    archive = module.MediaArchive(root, asyncio.to_thread)
    await archive.load()
    try:
        fmt = module.AudioFormat(16000, frame_ms=20)
        writer = await archive.begin("desk", account_name="Desk", caller="Caller")
        assert writer.disk.pending.parent == private
        assert writer.offer(bytes(640), fmt)
        message = await writer.finish()
        identity = message["id"]
        await archive.store_transcription(identity, "desk", {"status": "complete", "text": "Good morning"})
        media = share / (Path(identity).name + ".opus")
        assert media.is_file()
        assert (share / "txt" / (media.stem + ".txt")).read_text() == "Good morning"
        assert archive._used == sum(path.stat().st_size for path in private.iterdir())
        recording = await archive.begin("desk", kind="recording", account_name="Desk", caller="Other")
        assert recording.offer(bytes(640), fmt, offset=0)
        assert recording.offer(bytes(640), fmt, channel="callee", offset=0)
        call = await recording.finish()
        assert archive.segment_path(call["id"], "desk").parent == private
        assert not list(share.rglob("*.json")) and not list(share.rglob("*.wav"))
        await archive.mark_read(identity, "desk")
        await archive.load()
        assert archive.counts("desk") == (0, 1)
        assert archive.list("desk", kind="recording") == [call]
        assert archive._used == sum(path.stat().st_size for path in private.iterdir())
        archive.quota_bytes = archive._used + module._METADATA_RESERVE - 1
        with pytest.raises(module.ArchiveError, match="quota"):
            await archive.begin("desk")
        change = await archive.prepare_account_rebind({"desk": "new-desk"}, load_from_storage=True)
        await change.commit()
        await archive.load()
        await archive.remove_mailbox("new-desk")
        await archive.delete(call["id"], "new-desk")
        assert not media.exists() and (root / "Desk").is_symlink()
        assert archive._used == 0
    finally:
        await archive.close()


@pytest.mark.parametrize("linked", [".archive", ".archive/Desk"])
async def test_network_mailbox_refuses_links_in_local_journal_path(tmp_path, module, linked):
    root = tmp_path / "VoIP_Stack"
    share = tmp_path / "network"
    share.mkdir()
    (root / linked).parent.mkdir(parents=True)
    (root / linked).symlink_to(share, target_is_directory=True)
    (root / "Desk").symlink_to(share, target_is_directory=True)
    archive = module.MediaArchive(root, asyncio.to_thread)
    await archive.load()
    try:
        with pytest.raises(module.ArchiveError, match="symbolic links"):
            await archive.begin("desk", account_name="Desk")
        assert not any(share.iterdir())
        assert archive._used == archive._reserved == 0
    finally:
        await archive.close()


async def test_archive_views_follow_ownership_order_and_read_changes(archive, module, monkeypatch):
    now = 1700000000
    monkeypatch.setattr(module.time, "time", lambda: now)
    fmt = module.AudioFormat(16000, frame_ms=20)
    for owner, kind in (("desk", "voicemail"), ("desk", "recording"), ("other", "voicemail"), ("desk", "voicemail")):
        writer = await archive.begin(owner, kind=kind)
        assert writer.offer(bytes(640), fmt)
        await writer.finish()
        now += 1
    ids = archive.message_ids("desk")
    assert ids == tuple(entry["id"] for entry in archive.list("desk"))
    assert len(ids) == 2 and ids[0] == writer.identity
    before = archive.mailbox_counts()
    await archive.mark_read(ids[0], "desk")
    assert before == {"desk": (2, 0), "other": (1, 0)}
    assert archive.mailbox_counts() == {"desk": (1, 1), "other": (1, 0)}
    await archive.delete(ids[1], "desk")
    assert archive.message_ids("desk") == ids[:1]
    assert archive.mailbox_counts()["desk"] == archive.counts("desk") == (0, 1)


async def test_active_call_uses_same_second_slot_only_in_its_folder(archive, module, monkeypatch):
    monkeypatch.setattr(module.time, "time", lambda: 1700000000.2)
    first = await archive.begin("one", caller="First", account_name="Desk")
    other = await archive.begin("two", caller="Second", account_name="Other")
    third = await archive.begin("three", caller="Third", account_name="Desk")
    try:
        date = first.identity.removeprefix("Desk/First-")
        assert other.identity == f"Other/Second-{date}"
        assert third.identity == f"Desk/Third-{date}-2"
    finally:
        await asyncio.gather(first.finish(), other.finish(), third.finish())
