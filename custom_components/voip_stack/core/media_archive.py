# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bounded media storage shared by mailboxes and call recordings.

SIP sessions own their recording handles. This module only owns queued disk
writes, quota reservations and persisted media, with no signaling or audio
decoder of its own. Filesystem operations run through the supplied executor.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from itertools import chain
from typing import BinaryIO, NotRequired, Protocol, TypeGuard, TypedDict, TypeVar
import json
import logging
import math
import os
from pathlib import Path
import re
import struct
import time
from uuid import uuid4
import wave

from .audio_format import AudioFormat, PcmFormat
from . import mailbox_media
from .opus_recorder import OpusRecorder
from .task_cleanup import async_wait_for_cleanup, async_wait_for_owned_task
from .task_runtime import create_deferred_task

_T = TypeVar("_T")

# Releases before 2027.1 named private records with a random identifier.
_LEGACY = re.compile(r"[0-9a-f]{32}")
_PRIVATE_FILE = re.compile(r"(.+?)(?:-(?:\d{3}|final)\.wav|(?:\.pending)?\.json)")
_METADATA_RESERVE = 65536
_MAX_SEGMENTS = 128
_QUEUE_FRAMES = 64
_MAX_PCM_CHUNK = 32768
_LOGGER = logging.getLogger(__name__)


type RecordingFrame = tuple[str, bytes, AudioFormat, float]


class ArchiveIO(Protocol):
    """Run a filesystem operation with its arguments and return its actual result."""
    def __call__[Result, *Args](self, operation: Callable[[*Args], Result], /, *args: *Args) -> Awaitable[Result]: ...


class ArchiveSegment(TypedDict):
    """The native PCM segment metadata persisted by this archive."""

    file: str
    channel: str
    sample_rate: int
    sample_width: int
    channels: int
    frames: int
    start: float


class ArchiveEntry(TypedDict):
    """The existing on-disk message schema exposed to application policy."""

    id: str
    mailbox_id: str
    kind: str
    caller: NotRequired[str]
    caller_number: NotRequired[str]
    caller_name: NotRequired[str]
    caller_origin: NotRequired[str]
    email_claimed: NotRequired[bool]
    created_at: NotRequired[float]
    read: bool
    recovered: NotRequired[bool]
    status: NotRequired[str]
    error: NotRequired[str]
    segments: list[ArchiveSegment]
    transcription: NotRequired[dict[str, str]]
    account_name: NotRequired[str]


class ArchiveError(RuntimeError):
    """A recording cannot be created, finalized or accessed."""


def _atomic_json(path: Path, data: Mapping[str, object]) -> None:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > _METADATA_RESERVE - 8192:
        raise ArchiveError("Recording metadata exceeds its bound")
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def is_record(identity: str) -> bool:
    """Accept a message name, or the identifier of a record not renamed yet."""
    return bool(_LEGACY.fullmatch(identity) or mailbox_media.message_date(identity))


def _records(root: Path, suffix: str) -> Iterator[tuple[Path, str]]:
    """List record files by the identity in their path."""
    for path in sorted((*root.glob("*" + suffix), *root.glob("*/*" + suffix))):
        identity = path.relative_to(root).as_posix().removesuffix(suffix)
        if is_record(identity) and not path.parent.is_symlink():
            yield path, identity


def _is_published(identity: str, name: str) -> bool:
    """Private WAV fragments add a part number to the message name."""
    return not name.startswith(identity + "-")


def _segment_path(root: Path, identity: str, name: str) -> Path:
    if not is_record(identity):
        raise ArchiveError("Invalid recording segment")
    if _is_published(identity, name):
        if not _LEGACY.fullmatch(identity) and name not in (identity + ".wav", identity + ".opus"):
            raise ArchiveError("Invalid published media path")
        try:
            return mailbox_media.media_path(root, name)
        except ValueError as exc:
            raise ArchiveError("Invalid published media path") from exc
    if not re.fullmatch(re.escape(identity) + r"-(?:\d{3}|final)\.wav", name):
        raise ArchiveError("Invalid recording segment")
    path = root / name
    if path.is_symlink() or path.parent.is_symlink():
        raise ArchiveError("Recording segments cannot be symbolic links")
    return path


def transcript(message: ArchiveEntry) -> str:
    result = message.get("transcription") or {}
    return result.get("text", "").strip() if result.get("status") == "complete" else ""


def published_audio_path(root: Path, entry: ArchiveEntry) -> Path:
    """Resolve a single completed recording without exposing drafts or metadata."""
    if len(entry["segments"]) != 1:
        raise ArchiveError("Recording is not available")
    return checked_audio_path(root, entry["id"], entry["segments"][0]["file"])


def checked_audio_path(root: Path, identity: str, filename: str) -> Path:
    if root.is_symlink():
        raise ArchiveError("Recording is not available")
    path = _segment_path(root, identity, filename)
    if not path.is_file():
        raise ArchiveError("Recording is not available")
    return path


def _validate_entry(data: object, identity: str) -> TypeGuard[ArchiveEntry]:
    if (not isinstance(data, dict) or not is_record(identity) or data.get("id") != identity
            or data.get("kind") not in {"voicemail", "recording"}
            or not isinstance(data.get("mailbox_id"), str)
            or not 1 <= len(data["mailbox_id"]) <= 255
            or not isinstance(data.get("segments"), list)
            or len(data["segments"]) > _MAX_SEGMENTS):
        raise ArchiveError("Invalid recording metadata")
    if (not isinstance(data.get("read"), bool) or not isinstance(data.get("caller", ""), str)
            or any(not isinstance(data.get(key, ""), str)
                   for key in ("caller_number", "caller_name", "caller_origin"))
            or not isinstance(data.get("status", ""), str) or not isinstance(data.get("recovered", False), bool)
            or not isinstance(data.get("error", ""), str)):
        raise ArchiveError("Invalid recording state")
    if "transcription" in data:
        result = data["transcription"]
        if (not isinstance(result, dict) or result.get("status") not in ("pending", "complete", "failed")
                or not all(isinstance(value, str) for value in result.values())
                or len(result.get("text", "").encode()) > 32768
                or result.get("status") == "complete" and not result.get("text", "").strip()):
            # A damaged optional transcript must not hide a playable recording.
            data["transcription"] = {"status": "failed", "error": "invalid_transcript"}
    created = data.get("created_at", -1)
    if isinstance(created, str):
        # Older JSON imports accepted numeric text. Retain the validated
        # instant when sorting those records with native numeric timestamps.
        data["created_at"] = created = float(created)
    if not isinstance(created, (int, float)) or not math.isfinite(created):
        raise ArchiveError("Invalid recording state")
    for segment in data["segments"]:
        if isinstance(segment, dict) and isinstance(segment.get("start"), str):
            segment["start"] = float(segment["start"])
        if (not isinstance(segment, dict) or segment.get("channel") not in {"caller", "callee"}
                or not isinstance(segment.get("file"), str)
                or segment.get("sample_width") not in {2, 3, 4}
                or not isinstance(segment.get("sample_rate"), int) or not isinstance(segment.get("channels"), int)
                or not isinstance(segment.get("frames"), int) or segment["frames"] < 0
                or not isinstance(segment.get("start"), (float, int))
                or not math.isfinite(segment["start"]) or segment["start"] < 0):
            raise ArchiveError("Invalid recording audio format")
        AudioFormat(segment["sample_rate"], {2: PcmFormat.S16LE, 3: PcmFormat.S24LE, 4: PcmFormat.S32LE}[segment["sample_width"]],
                    segment["channels"], 20)
    return True


def _read_entry(path: Path, identity: str) -> ArchiveEntry:
    if path.is_symlink() or path.stat().st_size > _METADATA_RESERVE:
        raise ArchiveError("Invalid recording metadata")
    data: object = json.loads(path.read_text())
    if not _validate_entry(data, identity):
        raise ArchiveError("Invalid recording metadata")
    return data


def _audio_bytes(root: Path, active: tuple[str, ...] = ()) -> int:
    private = 0
    if root.is_symlink() or not root.is_dir():
        return mailbox_media.published_size(root)
    with os.scandir(root) as children:
        for child in children:
            if child.is_file(follow_symlinks=False):
                private += child.stat(follow_symlinks=False).st_size
            elif child.is_dir(follow_symlinks=False):
                with os.scandir(child) as files:
                    for item in files:
                        # Diagnostics and other folders are not part of the archive.
                        owner = _PRIVATE_FILE.fullmatch(f"{child.name}/{item.name}")
                        if (owner and owner[1] not in active and is_record(owner[1])
                                and item.is_file(follow_symlinks=False)):
                            private += item.stat(follow_symlinks=False).st_size
    return private + mailbox_media.published_size(root)


def _consolidate(root: Path, entry: ArchiveEntry) -> ArchiveEntry:
    """Commit one complete conversation file before removing format-change fragments."""
    from .conversation_wave import write_wave

    original = entry["segments"]
    result = deepcopy(entry)
    result["segments"] = [write_wave(root, entry, _segment_path(root, entry["id"], f'{entry["id"]}-final.wav'))]
    _atomic_json(root / f'{entry["id"]}.json', result)
    for segment in original:
        _segment_path(root, entry["id"], segment["file"]).unlink(missing_ok=True)
    return result


def _slot(name: str) -> tuple[str, str]:
    """One date opens one message of a folder, whoever left it."""
    return name.partition("/")[0], mailbox_media.message_date(name)


def _free_name(root: Path, taken: Collection[tuple[str, str]], names: Iterable[str]) -> str:
    for name in names:
        if _slot(name) not in taken and not any(
                mailbox_media.media_path(root, name + suffix).exists() for suffix in (".wav", ".opus")):
            return name
    raise ArchiveError("Too many recordings in one second")


def _rename_record(root: Path, entry: ArchiveEntry, taken: Collection[tuple[str, str]]) -> str:
    """Move an earlier record, once, from its random identifier to its message name."""
    old, first = entry["id"], entry["segments"][0]["file"]
    folder = (first.partition("/")[0] if _is_published(old, first)
              else entry.get("account_name") or entry["mailbox_id"])
    name = _free_name(root, taken, mailbox_media.message_names(folder, entry.get("caller", ""), entry["created_at"]))
    (root / name).parent.mkdir(mode=0o700, exist_ok=True)
    result = deepcopy(entry)
    result["id"] = name
    moves = []
    for segment in result["segments"]:
        file = segment["file"]
        published = _is_published(old, file)
        segment["file"] = name + (Path(file).suffix if published else file[len(old):])
        moves.append((_segment_path(root, old, file), _segment_path(root, name, segment["file"])))
        if published and mailbox_media.media_path(root, file, text=True).exists():
            moves.append((mailbox_media.media_path(root, file, text=True),
                          mailbox_media.media_path(root, segment["file"], text=True)))
    moved = []
    try:
        for source, target in moves:
            source.rename(target)
            moved.append((source, target))
        _atomic_json(root / f"{name}.json", result)
    except OSError:
        for source, target in moved:
            target.rename(source)
        raise
    (root / f"{old}.json").unlink()
    return name


def _rename_records(root: Path, keep: Collection[str]) -> None:
    taken = {_slot(identity) for _path, identity in _records(root, ".json")}
    for path, identity in _records(root, ".json"):
        if not _LEGACY.fullmatch(identity) or identity in keep:
            continue
        try:
            entry = _read_entry(path, identity)
            if entry["segments"] and all(_segment_path(root, identity, item["file"]).is_file()
                                         for item in entry["segments"]):
                taken.add(_slot(_rename_record(root, entry, taken)))
        except (OSError, ValueError, KeyError, TypeError, OverflowError, ArchiveError):
            _LOGGER.warning("Unable to rename recording %s", identity, exc_info=True)


def _load(root: Path, quota_bytes: int = 1024 ** 3,
          keep: Collection[str] = ()) -> tuple[dict[str, ArchiveEntry], int, int]:
    entries: dict[str, ArchiveEntry] = {}
    errors = 0
    if not root.exists():
        return entries, mailbox_media.published_size(root), 0
    for temporary in root.glob(".voicemail-*.tmp"):
        temporary.unlink()
    for pending, identity in _records(root, ".pending.json"):
        try:
            committed = root / f"{identity}.json"
            if committed.exists():
                final = _read_entry(committed, identity)
                if (final.get("status") in {"complete", "partial"} and final["segments"]
                        and all(_segment_path(root, identity, item["file"]).is_file() for item in final["segments"])):
                    pending.unlink()
                    continue
            data = _read_entry(pending, identity)
            segments = []
            for segment in data["segments"]:
                path = _segment_path(root, identity, segment["file"])
                if not path.exists() or path.stat().st_size == 0:
                    path.unlink(missing_ok=True)
                    continue
                if path.suffix == ".opus":
                    segment["frames"] = mailbox_media.opus_samples(path)
                    if segment["frames"]:
                        segments.append(segment)
                    else:
                        path.unlink()
                    continue
                with path.open("r+b") as stream:
                    header = stream.read(44)
                    if len(header) != 44 or header[:4] != b"RIFF" or header[8:12] != b"WAVE" or header[36:40] != b"data":
                        raise ArchiveError("Invalid interrupted WAV header")
                    stride = int(segment["channels"]) * int(segment["sample_width"])
                    if stride not in {2, 3, 4, 6, 8}:
                        raise ArchiveError("Invalid interrupted WAV format")
                    size = (path.stat().st_size - 44) // stride * stride
                    stream.truncate(44 + size)
                    stream.seek(4)
                    stream.write(struct.pack("<I", 36 + size))
                    stream.seek(40)
                    stream.write(struct.pack("<I", size))
                if size:
                    segment["frames"] = size // stride
                    segments.append(segment)
                else:
                    path.unlink(missing_ok=True)
            if segments:
                data.update({"segments": segments, "recovered": True, "status": "partial", "error": "interrupted"})
                _atomic_json(root / f"{identity}.json", data)
            pending.unlink()
        except (OSError, ValueError, KeyError, TypeError, ArchiveError):
            errors += 1
    _rename_records(root, keep)
    for metadata, identity in _records(root, ".json"):
        try:
            data = _read_entry(metadata, identity)
            if not data["segments"]:
                raise ArchiveError("Empty recording metadata")
            for segment in data["segments"]:
                if not _segment_path(root, identity, segment["file"]).is_file():
                    raise ArchiveError("Missing recording segment")
            if len(data["segments"]) > 1 and data["kind"] == "recording":
                from .conversation_wave import wave_format

                _segment_path(root, identity, f"{identity}-final.wav").unlink(missing_ok=True)
                fmt, frames = wave_format(data)
                if _audio_bytes(root) + frames * fmt.channels * fmt.container_bytes_per_sample + 44 > quota_bytes:
                    raise ArchiveError("Insufficient quota to finalize the recovered recording")
                data = _consolidate(root, data)
            elif data["segments"][0]["file"].endswith("-final.wav"):
                # A crash after the atomic manifest commit can leave only old
                # fragments to remove. The final WAV is already authoritative.
                for fragment in root.glob(f"{identity}-[0-9][0-9][0-9].wav"):
                    fragment.unlink()
            if data.get("transcription", {}).get("status") == "pending":
                # Never resend a private recording after an interrupted provider job.
                data["transcription"] = {"status": "failed", "error": "interrupted"}
                try:
                    _atomic_json(metadata, data)
                except OSError:
                    _LOGGER.warning("Unable to persist interrupted transcription for %s", identity)
            entries[identity] = data
        except (OSError, ValueError, KeyError, TypeError, ArchiveError):
            errors += 1
    return entries, _audio_bytes(root), errors


class _DiskRecording:
    def __init__(self, root: Path, entry: ArchiveEntry) -> None:
        self.root, self.entry = root, entry
        self.open_files: dict[str, tuple[wave.Wave_write, BinaryIO]] = {}
        self.current: dict[str, ArchiveSegment] = {}
        self.pending = root / f'{entry["id"]}.pending.json'
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.pending.parent.mkdir(exist_ok=True, mode=0o700)
        self.message: OpusRecorder | None = None
        if entry["kind"] == "voicemail":
            name = entry["id"] + ".opus"
            path = mailbox_media.media_path(root, name)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.message = OpusRecorder(path)
            entry["segments"] = [{"file": name, "channel": "caller", "sample_rate": 48000,
                                  "sample_width": 2, "channels": 1, "frames": 0, "start": 0.0}]
        _atomic_json(self.pending, entry)

    def _close_channel(self, channel: str) -> None:
        pair = self.open_files.pop(channel, None)
        if pair is not None:
            wav, stream = pair
            try:
                wav.close()
                stream.flush()
                os.fsync(stream.fileno())
            finally:
                stream.close()

    def write(self, frames: Sequence[RecordingFrame]) -> None:
        for channel, pcm, fmt, offset in frames:
            if self.message is not None:
                self.message.write(pcm, fmt, offset)
                continue
            width = 3 if fmt.pcm_format is PcmFormat.S24LE_IN_S32 else fmt.container_bytes_per_sample
            if fmt.pcm_format is PcmFormat.S24LE_IN_S32:
                pcm = b"".join(pcm[index:index + 3] for index in range(0, len(pcm), 4))
            previous = self.current.get(channel)
            end = previous["start"] + previous["frames"] / previous["sample_rate"] if previous else 0.0
            if (previous is None or (previous["sample_rate"], previous["sample_width"], previous["channels"])
                    != (fmt.sample_rate, width, fmt.channels) or offset > end + 0.1):
                self._close_channel(channel)
                if len(self.entry["segments"]) >= _MAX_SEGMENTS:
                    raise ArchiveError("Too many recording format changes or gaps")
                name = f'{self.entry["id"]}-{len(self.entry["segments"]):03d}.wav'
                stream = os.fdopen(os.open(self.root / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
                wav = wave.open(stream, "wb")
                wav.setnchannels(fmt.channels)
                wav.setsampwidth(width)
                wav.setframerate(fmt.sample_rate)
                self.open_files[channel] = (wav, stream)
                previous = {"file": name, "channel": channel, "sample_rate": fmt.sample_rate,
                            "sample_width": width, "channels": fmt.channels, "frames": 0,
                            "start": max(offset, end)}
                self.entry["segments"].append(previous)
                self.current[channel] = previous
                _atomic_json(self.pending, self.entry)
            self.open_files[channel][0].writeframesraw(pcm)
            previous["frames"] += len(pcm) // (width * fmt.channels)

    def finish(self, error: str = "") -> ArchiveEntry | None:
        if self.message is not None:
            self.entry["segments"][0]["frames"] = self.message.finish()
        try:
            for channel in tuple(self.open_files):
                self._close_channel(channel)
        finally:
            for _wav, stream in self.open_files.values():
                stream.close()
            self.open_files.clear()
        for segment in self.entry["segments"]:
            if not segment["frames"]:
                _segment_path(self.root, self.entry["id"], segment["file"]).unlink(missing_ok=True)
        self.entry["segments"] = [segment for segment in self.entry["segments"] if segment["frames"]]
        if self.entry["segments"]:
            self.entry.update({"status": "partial" if error else "complete", "error": error})
            _atomic_json(self.root / f'{self.entry["id"]}.json', self.entry)
            result = self.entry
        else:
            for path in self.root.glob(f'{self.entry["id"]}-*.wav'):
                path.unlink()
            result = None
        self.pending.unlink(missing_ok=True)
        if result is None:
            mailbox_media.remove_empty_folders(self.root, {self.entry["id"] + ".opus"})
        return result


class ArchiveWriter:
    """One bounded recording sink. Offering PCM never waits for disk I/O."""

    def __init__(self, store: MediaArchive, disk: _DiskRecording, identity: str) -> None:
        self.store, self.disk, self.identity = store, disk, identity
        self.queue: asyncio.Queue[RecordingFrame | None] = asyncio.Queue(maxsize=_QUEUE_FRAMES)
        self.failed = asyncio.Event()
        self.error = ""
        self.reserved = _METADATA_RESERVE
        self.started = time.monotonic()
        self.accepting = True
        self.result: ArchiveEntry | None = None
        self.task = create_deferred_task(self._run(), name=f"voip-archive-{identity}")
        self._finish_task: asyncio.Task[ArchiveEntry | None] | None = None
        self._final_headroom = 0
        self._recording_timeline: dict[str, tuple[tuple[int, int, int], float]] = {}
        self._final_shape = (0, 0, 0)

    def fail(self, reason: str) -> None:
        """Mark this recording failed while retaining its normal finalization owner."""
        self._fail(reason)

    def _fail(self, reason: str) -> None:
        self.error = reason
        self.accepting = False
        self.failed.set()
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

    def offer(self, pcm: bytes, fmt: AudioFormat, *, channel: str = "caller", offset: float | None = None) -> bool:
        if not self.accepting:
            return False
        offset = time.monotonic() - self.started if offset is None else float(offset)
        if (channel not in {"caller", "callee"} or not pcm or len(pcm) > _MAX_PCM_CHUNK
                or len(pcm) % (fmt.channels * fmt.container_bytes_per_sample)
                or not math.isfinite(offset) or offset < 0):
            self._fail("invalid_audio")
            return False
        headroom = self._final_headroom
        if self.disk.entry["kind"] == "recording":
            width = 3 if fmt.pcm_format is PcmFormat.S24LE_IN_S32 else fmt.container_bytes_per_sample
            layout = (fmt.sample_rate, width, fmt.channels)
            previous_layout, previous_end = self._recording_timeline.get(channel, (None, 0.0))
            start = max(offset, previous_end) if previous_layout != layout or offset > previous_end + 0.1 else previous_end
            end = start + len(pcm) / (fmt.sample_rate * fmt.channels * fmt.container_bytes_per_sample)
            shape = (max(self._final_shape[0], layout[0]), max(self._final_shape[1], layout[1]),
                     max(self._final_shape[2], layout[2]))
            total_end = max(end, *(value[1] for value in self._recording_timeline.values()), 0.0)
            # Reserve finalization space as audio arrives, before accepting a
            # frame. Quota exhaustion can then retain a usable partial WAV.
            headroom = max(headroom, (math.ceil(total_end * shape[0]) + 2) * shape[1] * shape[2] + 44)
        reserved = len(pcm) + headroom - self._final_headroom
        if not self.store._reserve(reserved):
            self._fail("quota_exceeded")
            return False
        self.reserved += reserved
        try:
            self.queue.put_nowait((channel, bytes(pcm), fmt, offset))
        except asyncio.QueueFull:
            self.store._reserved -= reserved
            self.reserved -= reserved
            self._fail("writer_overrun")
            return False
        if self.disk.entry["kind"] == "recording":
            self._recording_timeline[channel] = (layout, end)
            self._final_shape = shape
            self._final_headroom = headroom
        return True

    async def _run(self) -> None:
        try:
            while not self.error:
                first = await self.queue.get()
                if first is None:
                    break
                batch = [first]
                last = False
                while len(batch) < 32 and not self.queue.empty():
                    item = self.queue.get_nowait()
                    if item is None:
                        last = True
                        break
                    batch.append(item)
                await self.store.run_io(self.disk.write, batch)
                if last:
                    break
        except Exception:
            self._fail("storage_error")
        finally:
            self.accepting = False
            while not self.queue.empty():
                self.queue.get_nowait()
            try:
                self.result = await self.store.run_io(self.disk.finish, self.error)
            except Exception:
                self._fail("finalization_failed")
            await self.store._finished(self)

    async def finish(self) -> ArchiveEntry | None:
        if self._finish_task is None:
            self.accepting = False
            async def finish() -> ArchiveEntry | None:
                if not self.task.done():
                    await self.queue.put(None)
                await self.task
                if self.error == "finalization_failed":
                    raise ArchiveError("Recording could not be finalized")
                return deepcopy(self.result)
            self._finish_task = create_deferred_task(finish(), name=f"voip-archive-close-{self.identity}")
        return await async_wait_for_cleanup(self._finish_task)


def _account_rebind_entries(root: Path, mapping: Mapping[str, str]) -> tuple[dict[str, ArchiveEntry], dict[str, str]]:
    """Read migration inputs without recovering, deleting or rewriting any file."""
    entries, faults = {}, {}
    for path, identity in (*_records(root, '.json'), *_records(root, '.pending.json')):
        try:
            entry = _read_entry(path, identity)
            if path.stem.endswith('.pending'):
                if mapping.get(entry['mailbox_id'], entry['mailbox_id']) != entry['mailbox_id']:
                    raise ArchiveError('interrupted_recording')
                continue
            for segment in entry['segments']:
                if not _segment_path(root, identity, segment['file']).is_file():
                    raise ArchiveError('missing_recording_segment')
            entries[identity] = entry
        except (OSError, ValueError, KeyError, TypeError, RecursionError, ArchiveError) as error:
            faults[path.relative_to(root).as_posix()] = (str(error) if isinstance(error, ArchiveError)
                                 and str(error) in {'interrupted_recording', 'missing_recording_segment'}
                                 else 'invalid_recording_metadata')
    return entries, faults


class _PreparedAccountRebind:
    """Commit only validated archive metadata while preserving every WAV segment."""

    def __init__(self, owner: MediaArchive, previous: dict[str, ArchiveEntry], future: dict[str, ArchiveEntry], *,
                 faults: dict[str, str] | None = None, mailboxes: dict[str, str] | None = None) -> None:
        self.owner, self.previous, self.future = owner, previous, future
        self.faults = faults or {}
        self.mailboxes = mailboxes or {}
        self.cache_previous = {key: deepcopy(owner._entries.get(key)) for key in previous}
        self.committed = False

    def recording_mailbox(self, identity: str) -> str:
        if identity not in self.mailboxes:
            raise ArchiveError('Unknown recording')
        return self.mailboxes[identity]

    async def commit(self) -> None:
        async with self.owner._lock:
            if self.owner._active or any(self.owner._entries.get(key) != value for key, value in self.cache_previous.items()):
                raise ArchiveError("Media archive changed during account migration")
            def write() -> None:
                written = []
                try:
                    for identity, data in self.previous.items():
                        if _read_entry(self.owner.root / f"{identity}.json", identity) != data:
                            raise ArchiveError("Media archive metadata changed during account migration")
                    for identity, data in self.future.items():
                        if data != self.previous[identity]:
                            _atomic_json(self.owner.root / f"{identity}.json", data)
                            written.append(identity)
                except BaseException:
                    for identity in reversed(written):
                        _atomic_json(self.owner.root / f"{identity}.json", self.previous[identity])
                    raise
            async def apply() -> None:
                await self.owner.run_io(write)
                self.owner._entries.update(deepcopy(self.future))
                self.committed = True
            await async_wait_for_cleanup(self.owner._start_operation(apply, name="voip-archive-account-rebind"))

    async def rollback(self) -> None:
        if not self.committed:
            return
        async with self.owner._lock:
            def write() -> None:
                for identity, data in self.previous.items():
                    _atomic_json(self.owner.root / f"{identity}.json", data)
            async def apply() -> None:
                await self.owner.run_io(write)
                for identity, value in self.cache_previous.items():
                    if value is None:
                        self.owner._entries.pop(identity, None)
                    else:
                        self.owner._entries[identity] = deepcopy(value)
                self.committed = False
            await async_wait_for_cleanup(self.owner._start_operation(apply, name="voip-archive-account-rebind-rollback"))


class MediaArchive:
    def __init__(self, root: Path, run_io: ArchiveIO, *, quota_bytes: int = 1024 ** 3) -> None:
        self.root, self.run_io = Path(root), run_io
        self.quota_bytes = int(quota_bytes)
        self._entries: dict[str, ArchiveEntry] = {}
        self._active: dict[str, ArchiveWriter] = {}
        self._used = self._reserved = self.recovery_errors = 0
        self._usage_dirty = False
        self._lock = asyncio.Lock()
        self.recovery_faults: dict[str, str] = {}
        self._operations: set[asyncio.Task[object]] = set()
        self._close_task: asyncio.Task[None] | None = None
        self._transcriptions: dict[str, asyncio.Task[None]] = {}
        self._deliveries: dict[str, asyncio.Task[None]] = {}
        self._transcription_slots = asyncio.Semaphore(2)

    def _start_operation(self, operation: Callable[[], Awaitable[_T]], *, name: str) -> asyncio.Task[_T]:
        """Retain a filesystem transaction until disk I/O and its in-memory effects finish."""
        async def execute() -> _T:
            return await operation()

        task = create_deferred_task(execute(), name=name)
        self._operations.add(task)
        task.add_done_callback(self._operations.discard)
        return task

    async def load(self, *, keep: Collection[str] = ()) -> None:
        """Read every record. Those awaiting confirmation in Repairs keep their files as they are."""
        async with self._lock:
            if self._active or any(not job.done() for job in self._transcriptions.values()):
                raise ArchiveError("Cannot reload an active archive")
            async def read() -> None:
                entries, used, errors = await self.run_io(_load, self.root, self.quota_bytes, keep)
                _, faults = await self.run_io(_account_rebind_entries, self.root, {})
                self._entries, self._used, self.recovery_errors = entries, used, errors
                self.recovery_faults = faults
                self._usage_dirty = False

            await async_wait_for_cleanup(self._start_operation(read, name="voip-archive-load"))

    async def _recount_usage(self, active: Iterable[str]) -> None:
        try:
            used = await self.run_io(_audio_bytes, self.root, tuple(active))
        except BaseException:
            self._usage_dirty = True
            raise
        self._used = used
        self._usage_dirty = False

    @property
    def mailbox_owners(self) -> tuple[str, ...]:
        """Expose validated ownership references for the one account migration owner."""
        return tuple(sorted({entry['mailbox_id'] for entry in self._entries.values()}))

    def quarantine_records(self, identities: Iterable[str]) -> None:
        """Keep restored-but-unconfirmed metadata out of mailbox views without deleting files."""
        for identity in identities:
            if identity not in self._active:
                self._entries.pop(identity, None)

    async def prepare_account_rebind(self, mapping: Mapping[str, str], *, load_from_storage: bool = False,
                                     record_ids: Collection[str] | None = None, exclude_ids: Collection[str] = (),
    ) -> _PreparedAccountRebind:
        """Prepare exact mailbox ownership updates using the existing archive owner."""
        async with self._lock:
            if self._active:
                raise ArchiveError("Cannot migrate an active media archive")
            entries = self._entries
            if load_from_storage:
                entries, self.recovery_faults = await self.run_io(_account_rebind_entries, self.root, mapping)
                self._usage_dirty = True
            previous: dict[str, ArchiveEntry] = {}
            future: dict[str, ArchiveEntry] = {}
            for identity, entry in entries.items():
                if identity in exclude_ids:
                    continue
                if record_ids is not None and identity not in record_ids:
                    continue
                target = mapping.get(entry['mailbox_id'], entry['mailbox_id'])
                if not isinstance(target, str) or not 1 <= len(target) <= 255:
                    raise ArchiveError("Invalid migrated mailbox identity")
                if target != entry['mailbox_id'] or (record_ids is not None and self._entries.get(identity) != entry):
                    previous[identity] = deepcopy(entry)
                    future[identity] = {**deepcopy(entry), 'mailbox_id': target}
            return _PreparedAccountRebind(self, previous, future, faults=dict(self.recovery_faults),
                mailboxes={identity: row['mailbox_id'] for identity, row in entries.items()})

    def _reserve(self, count: int) -> bool:
        if self._used + self._reserved + count > self.quota_bytes:
            return False
        self._reserved += count
        return True

    async def begin(self, mailbox_id: str, *, kind: str = "voicemail", caller: str = "",
                    caller_number: str = "", caller_name: str = "", caller_origin: str = "",
                    account_name: str = "") -> ArchiveWriter:
        if kind not in {"voicemail", "recording"} or not 1 <= len(mailbox_id) <= 255:
            raise ArchiveError("Invalid recording destination")
        async with self._lock:
            if self._close_task is not None:
                raise ArchiveError("The media archive is closing")
            if self._usage_dirty:
                try:
                    await self._recount_usage(self._active)
                except OSError as error:
                    raise ArchiveError("Media archive storage is unavailable") from error
            if not self._reserve(_METADATA_RESERVE):
                raise ArchiveError("Media archive quota exceeded")
            created = time.time()
            try:
                folder = account_name or mailbox_id
                names = mailbox_media.message_names(folder, caller, created)
                first = next(names)
                prefix, stamp = first.partition("/")[0], first[-len("2026-12-27_12-05-38"):]
                taken = {_slot(name) for name in chain(self._entries, self._active)
                         if stamp in name and name.startswith(prefix + "/")}
                identity = await self.run_io(_free_name, self.root, taken, chain((first,), names))
            except BaseException:
                self._reserved -= _METADATA_RESERVE
                raise
            entry: ArchiveEntry = {"id": identity, "mailbox_id": mailbox_id, "kind": kind,
                     "caller": str(caller)[:255], "created_at": created, "read": False,
                     "recovered": False, "status": "recording", "error": "", "segments": []}
            if kind == "voicemail" and (caller_number or caller_name or caller_origin):
                entry.update({"caller_number": caller_number[:255], "caller_name": caller_name[:255],
                              "caller_origin": caller_origin[:32]})
            try:
                creation = self._start_operation(lambda: self.run_io(_DiskRecording, self.root, entry),
                    name=f"voip-archive-create-{identity}")
            except BaseException:
                self._reserved -= _METADATA_RESERVE
                raise
            try:
                disk = await async_wait_for_owned_task(creation)
            except BaseException:
                async def rollback() -> None:
                    try:
                        created = await creation
                        await self.run_io(created.finish)
                    finally:
                        self._reserved -= _METADATA_RESERVE
                cleanup = self._start_operation(rollback, name=f"voip-archive-create-rollback-{identity}")
                await async_wait_for_cleanup(cleanup)
                raise
            writer = ArchiveWriter(self, disk, identity)
            self._active[identity] = writer
            return writer

    async def _finished(self, writer: ArchiveWriter) -> None:
        async with self._lock:
            if writer.result is not None and len(writer.result["segments"]) > 1:
                from .conversation_wave import wave_format

                try:
                    fmt, frames = wave_format(writer.result)
                    extra = max(0, frames * fmt.channels * fmt.container_bytes_per_sample + 44 - writer._final_headroom)
                    if not self._reserve(extra):
                        raise ArchiveError("Insufficient quota to finalize the recording")
                    writer.reserved += extra
                    writer.result = await self.run_io(_consolidate, self.root, writer.result)
                except (ArchiveError, OSError, ValueError):
                    writer._fail("finalization_failed")
                    writer.result = None
            try:
                await self._recount_usage(identity for identity in self._active if identity != writer.identity)
            except OSError:
                # The reservation bounds this recording's disk footprint. Keep
                # it as used space until a later scan can measure the files.
                self._used += writer.reserved
                _LOGGER.warning("Media archive size scan failed; retaining conservative quota accounting", exc_info=True)
            finally:
                self._active.pop(writer.identity, None)
                self._reserved -= writer.reserved
                writer.reserved = 0
                if writer.result is not None:
                    self._entries[writer.identity] = deepcopy(writer.result)

    def _ordered(self, mailbox_id: str, kind: str) -> list[ArchiveEntry]:
        return sorted((entry for entry in self._entries.values()
                       if entry["mailbox_id"] == mailbox_id and entry["kind"] == kind),
                      key=lambda entry: entry["created_at"], reverse=True)

    def media_folders(self, owners: Collection[str]) -> tuple[dict[tuple[str, str], list[tuple[str, str]]], set[str]]:
        """Detach only file references and transcript availability for the Media browser."""
        audio: dict[tuple[str, str], list[tuple[str, str]]] = {}
        texts: set[str] = set()
        for entry in self._entries.values():
            owner, kind = entry["mailbox_id"], entry["kind"]
            if owner not in owners:
                continue
            if len(entry["segments"]) == 1:
                audio.setdefault((owner, kind), []).append((entry["id"], entry["segments"][0]["file"]))
            if kind == "voicemail" and owner not in texts and transcript(entry):
                texts.add(owner)
        return audio, texts

    def message_ids(self, mailbox_id: str) -> tuple[str, ...]:
        """Freeze only the menu order. Playback reads the current message."""
        return tuple(entry["id"] for entry in self._ordered(mailbox_id, "voicemail"))

    def list(self, mailbox_id: str, *, kind: str = "voicemail", offset: int = 0,
             limit: int | None = None) -> list[ArchiveEntry]:
        entries = self._ordered(mailbox_id, kind)
        return deepcopy(entries[offset:None if limit is None else offset + limit])

    def message(self, identity: str, mailbox_id: str) -> ArchiveEntry:
        return deepcopy(self._require(identity, mailbox_id))

    def counts(self, mailbox_id: str) -> tuple[int, int]:
        new = old = 0
        for entry in self._entries.values():
            if entry["mailbox_id"] == mailbox_id and entry["kind"] == "voicemail":
                if entry["read"]:
                    old += 1
                else:
                    new += 1
        return new, old

    def mailbox_counts(self) -> dict[str, tuple[int, int]]:
        """Count all voicemail once for a roster refresh."""
        counts: dict[str, tuple[int, int]] = {}
        for entry in self._entries.values():
            if entry["kind"] == "voicemail":
                owner = entry["mailbox_id"]
                new, old = counts.get(owner, (0, 0))
                counts[owner] = (new, old + 1) if entry["read"] else (new + 1, old)
        return counts

    async def store_transcription(self, identity: str, mailbox_id: str, result: Mapping[str, str]) -> None:
        """Atomically update the current message, never a stale copy or deleted ID."""
        async with self._lock:
            if self._close_task is not None:
                raise ArchiveError("Media archive is closing")
            entry = deepcopy(self._require(identity, mailbox_id))
            if entry["kind"] != "voicemail":
                raise ArchiveError("Transcription requires a voicemail message")
            if entry.get("transcription", {}).get("status") == "complete":
                raise ArchiveError("The message already has a transcript")
            if result.get("status") not in {"complete", "failed", "pending"}:
                raise ArchiveError("Invalid transcription state")
            if result.get("status") == "complete" and not result.get("text", "").strip():
                raise ArchiveError("Empty voicemail transcription")
            entry["transcription"] = dict(result)
            path = self.root / f"{identity}.json"
            async def commit() -> None:
                if self._usage_dirty:
                    await self._recount_usage(self._active)
                old_size = await self.run_io(lambda: path.stat().st_size)
                new_size = len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode())
                name = entry["segments"][0]["file"]
                content = (result["text"].encode()
                           if _is_published(identity, name) and result["status"] == "complete" else b"")
                # The atomic replacement temporarily occupies both metadata files.
                if (new_size > _METADATA_RESERVE - 8192
                        or not self._reserve(new_size + len(content))):
                    raise ArchiveError("Transcription exceeds archive quota")
                def write() -> None:
                    text = None
                    if content:
                        try:
                            text = mailbox_media.media_path(self.root, name, text=True)
                        except ValueError as exc:
                            raise ArchiveError("Invalid transcript path") from exc
                        mailbox_media.publish_text(text, content)
                    try:
                        _atomic_json(path, entry)
                    except BaseException:
                        if text is not None:
                            text.unlink(missing_ok=True)
                        raise
                try:
                    await self.run_io(write)
                finally:
                    self._reserved -= new_size + len(content)
                self._entries[identity] = entry
                self._used += new_size + len(content) - old_size
            await async_wait_for_cleanup(self._start_operation(commit, name="voip-archive-transcription"))

    async def schedule_transcription(self, identity: str, mailbox_id: str, *,
                               language: str, timeout: float,
                               transcribe: Callable[[], Awaitable[str]],
                               on_committed: Callable[[], None] | None = None) -> asyncio.Task[None] | None:
        """Own a bounded, post-recording STT job independent of the SIP call."""
        if self._close_task is not None or identity in self._transcriptions:
            return None
        entry = self._require(identity, mailbox_id)
        if entry["kind"] != "voicemail":
            raise ArchiveError("Transcription requires a voicemail message")
        if entry.get("transcription", {}).get("status") == "complete":
            return None
        if len(self._transcriptions) >= 16:
            # Persist the refusal inline. A burst cannot create another queue of
            # background tasks just to write failure statuses.
            try:
                await self.store_transcription(identity, mailbox_id, {
                    "status": "failed", "language": language, "error": "queue_full",
                })
            except (ArchiveError, OSError):
                if identity in self._entries and self._close_task is None:
                    _LOGGER.warning("Unable to save transcription queue status for %s", identity)
            else:
                if on_committed is not None:
                    on_committed()
            _LOGGER.warning("Voicemail transcription queue full (message %s); audio retained", identity)
            return None

        async def run() -> None:
            try:
                await self.store_transcription(identity, mailbox_id, {
                    "status": "pending", "language": language})
                async with asyncio.timeout(timeout):
                    async with self._transcription_slots:
                        message = await transcribe()
                if not message.strip():
                    result = {"status": "failed", "language": language, "error": "empty_transcript"}
                elif len(json.dumps(message, ensure_ascii=False).encode()) > 32768:
                    result = {"status": "failed", "language": language, "error": "transcript_too_large"}
                else:
                    result = {"status": "complete", "language": language, "text": message}
            except TimeoutError:
                result = {"status": "failed", "language": language, "error": "timeout"}
            except (ArchiveError, OSError):
                result = {"status": "failed", "language": language, "error": "storage_error"}
            except Exception:
                # Provider errors may include spoken text or credentials.
                result = {"status": "failed", "language": language, "error": "provider_failed"}
            try:
                await self.store_transcription(identity, mailbox_id, result)
            except (ArchiveError, OSError):
                # Deletion, quota or a failing disk must never resurrect the message.
                if identity in self._entries and self._close_task is None:
                    _LOGGER.warning("Voicemail transcription was not saved (message %s)", identity)
                    try:
                        await self.store_transcription(identity, mailbox_id, {
                            "status": "failed", "language": language, "error": "storage_error"})
                    except (ArchiveError, OSError):
                        return
                else:
                    return
            if on_committed is not None:
                on_committed()

        task = create_deferred_task(run(), name=f"voip-stt-{identity}")
        self._transcriptions[identity] = task

        def finished(completed: asyncio.Task[None]) -> None:
            if self._transcriptions.get(identity) is completed:
                self._transcriptions.pop(identity)
            if not completed.cancelled() and completed.exception() is not None:
                _LOGGER.warning("Voicemail transcription job failed (message %s)", identity)

        task.add_done_callback(finished)
        return task

    def schedule_delivery(self, identity: str, mailbox_id: str, *,
                          after: asyncio.Task[None] | None,
                          deliver: Callable[[ArchiveEntry], Awaitable[None]]) -> None:
        """One outbound notification per committed message, independent of call teardown."""
        if self._close_task or identity in self._deliveries:
            return
        entry = self._require(identity, mailbox_id)
        if entry["kind"] != "voicemail" or entry.get("email_claimed"):
            return
        if len(self._deliveries) >= 64:
            _LOGGER.warning("Voicemail email queue full, recording retained")
            return

        async def send() -> None:
            if after is not None:
                await asyncio.shield(after)
            async with self._lock:
                if self._close_task or identity not in self._entries:
                    return
                current = deepcopy(self._require(identity, mailbox_id))
                if current.get("email_claimed"):
                    return
                # Persist the claim before handoff. A failed or interrupted SMTP
                # operation may already have reached the server, so never retry it.
                current["email_claimed"] = True
                path = self.root / f"{identity}.json"
                async def commit() -> None:
                    await self.run_io(_atomic_json, path, current)
                    self._entries[identity] = current
                    self._usage_dirty = True
                await async_wait_for_cleanup(self._start_operation(commit, name="voip-message-claim"))
            async with asyncio.timeout(60):
                await deliver(deepcopy(current))

        task = create_deferred_task(send(), name=f"voip-message-delivery-{identity}")
        self._deliveries[identity] = task

        def finish(completed: asyncio.Task[None]) -> None:
            self._deliveries.pop(identity, None)
            if not completed.cancelled() and completed.exception() is not None:
                _LOGGER.warning("Voicemail email failed for message %s, recording retained", identity)

        task.add_done_callback(finish)

    async def mark_read(self, identity: str, mailbox_id: str, *,
                        on_committed: Callable[[], None] | None = None) -> None:
        """Notify the mailbox after both disk and the in-memory message reflect the read."""
        async with self._lock:
            entry = deepcopy(self._require(identity, mailbox_id))
            entry["read"] = True
            async def commit() -> None:
                await self.run_io(_atomic_json, self.root / f"{identity}.json", entry)
                self._entries[identity] = entry
                if on_committed is not None:
                    on_committed()
            await async_wait_for_cleanup(self._start_operation(commit, name="voip-archive-mark-read"))

    def _require(self, identity: str, mailbox_id: str) -> ArchiveEntry:
        entry = self._entries.get(identity)
        if entry is None or entry["mailbox_id"] != mailbox_id:
            raise ArchiveError("Recording does not belong to this mailbox")
        return entry

    def segment_path(self, identity: str, mailbox_id: str, index: int = 0) -> Path:
        entry = self._require(identity, mailbox_id)
        if not 0 <= index < len(entry["segments"]):
            raise ArchiveError("Recording segment does not exist")
        return _segment_path(self.root, identity, entry["segments"][index]["file"])

    async def pcm_frames(self, identity: str, mailbox_id: str, index: int = 0) -> AsyncGenerator[bytes, None]:
        """Read one stored native format in bounded chunks outside the loop."""
        path = self.segment_path(identity, mailbox_id, index)
        async def open_stream() -> mailbox_media.OpusReader | wave.Wave_read:
            if path.suffix == ".opus":
                return await self.run_io(mailbox_media.OpusReader, path)
            return await self.run_io(wave.open, str(path), "rb")
        opening = self._start_operation(open_stream,
            name=f"voip-archive-open-{identity}")
        try:
            handle = await async_wait_for_owned_task(opening)
        except asyncio.CancelledError:
            async def release_opening() -> None:
                handle = await opening
                await self.run_io(handle.close)
            await async_wait_for_cleanup(self._start_operation(release_opening,
                name=f"voip-archive-discard-open-{identity}"))
            raise
        try:
            frame_samples = handle.getframerate() // 50
            while True:
                reading = self._start_operation(lambda: self.run_io(handle.readframes, frame_samples),
                    name=f"voip-archive-read-{identity}")
                pcm = await async_wait_for_cleanup(reading)
                if not pcm:
                    break
                yield pcm
        finally:
            await async_wait_for_cleanup(self._start_operation(lambda: self.run_io(handle.close),
                name=f"voip-archive-close-stream-{identity}"))

    async def delete(self, identity: str, mailbox_id: str, *,
                     on_committed: Callable[[], None] | None = None) -> None:
        """Publish a completed deletion even if its initiating waiter has left."""
        async with self._lock:
            entry = self._require(identity, mailbox_id)
            job = self._transcriptions.get(identity)
            delivery = self._deliveries.get(identity)
            def remove() -> None:
                for segment in entry["segments"]:
                    if (_is_published(identity, segment["file"])
                            and entry.get("transcription", {}).get("status") == "complete"):
                        try:
                            text = mailbox_media.media_path(self.root, segment["file"], text=True)
                        except ValueError as exc:
                            raise ArchiveError("Invalid transcript path") from exc
                        text.unlink(missing_ok=True)
                    _segment_path(self.root, identity, segment["file"]).unlink(missing_ok=True)
                (self.root / f"{identity}.json").unlink(missing_ok=True)
            async def commit() -> None:
                await self.run_io(remove)
                self._entries.pop(identity)
                if delivery is not None:
                    delivery.cancel()
                if job is not None:
                    job.cancel()
                try:
                    await self._recount_usage(self._active)
                except OSError:
                    _LOGGER.warning("Media archive size scan failed after deletion; retaining previous quota accounting", exc_info=True)
                if on_committed is not None:
                    on_committed()
            await async_wait_for_cleanup(self._start_operation(commit, name="voip-archive-delete"))
        # A late provider may still attempt to acquire the lock to save a result.
        if job is not None:
            await asyncio.gather(job, return_exceptions=True)

    async def remove_mailbox(self, mailbox_id: str) -> None:
        """Delete mailbox messages without touching separate call recordings."""
        for writer in tuple(self._active.values()):
            if writer.disk.entry["mailbox_id"] == mailbox_id and writer.disk.entry["kind"] == "voicemail":
                await writer.finish()
        published: set[str] = set()
        for entry in tuple(self.list(mailbox_id)):
            await self.delete(entry["id"], mailbox_id)
            published.update(segment["file"] for segment in entry["segments"]
                             if _is_published(entry["id"], segment["file"]))
        if published:
            # Account labels can collide or change. Only remove empty folders
            # proven by the deleted messages, leaving unrelated files intact.
            async with self._lock:
                await self.run_io(mailbox_media.remove_empty_folders, self.root, published)

    async def close(self) -> None:
        """Close writer admission before any outstanding disk transaction suspends."""
        if self._close_task is None:
            self._close_task = create_deferred_task(self._close(), name="voip-archive-close")
        await async_wait_for_cleanup(self._close_task)

    async def _close(self) -> None:
        jobs = (*self._deliveries.values(), *self._transcriptions.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        # A writer can be preparing its journal under this lock before it is
        # visible in _active. Capture the full set after preparation finishes.
        async with self._lock:
            writers = tuple(self._active.values())
        await asyncio.gather(*(writer.finish() for writer in writers), return_exceptions=True)
        while operations := tuple(self._operations):
            await asyncio.gather(*(async_wait_for_cleanup(task) for task in operations),
                return_exceptions=True)
