# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish voicemail files under HA Media. These functions run on the archive executor."""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime
import errno
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import unicodedata


def _label(value: str, fallback: str) -> str:
    """Keep useful phone punctuation and Unicode, without paths or URI credentials."""
    value = unicodedata.normalize("NFC", value.strip())
    if "@" in value:
        value = value.partition("@")[0]
    value = re.sub(r"^sips?:", "", value, flags=re.IGNORECASE).partition(":")[0]
    value = re.sub(r"[^\w +().-]+", "_", value).strip(" ._")
    value = value.encode()[:84].decode(errors="ignore").rstrip(" .")
    return value or fallback


def media_root(root: Path) -> Path:
    return root.parent / "VoIP_Stack"


def media_path(root: Path, name: str, *, text: bool = False) -> Path:
    """Accept only the relative account/file pair written by publish_audio."""
    account, sep, filename = name.partition("/")
    if (not sep or not account or not filename or _label(account, "") != account
            or not re.fullmatch(r"[\w +().-]+-\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d(?:-\d+)?\.(?:wav|opus)", filename)
            or filename.startswith((".", " "))):
        raise ValueError("Invalid voicemail media reference")
    base = media_root(root)
    directory = base / account
    path = directory / filename
    if text:
        path = directory / "txt" / (path.stem + ".txt")
    if any(item.is_symlink() for item in (base, directory, path.parent, path)):
        raise ValueError("Voicemail media cannot use symbolic links")
    return path


def remove_empty_folders(root: Path, names: set[str]) -> None:
    """Retire empty media folders without following links or deleting other files."""
    directories = set()
    for name in names:
        try:
            directories.add(media_path(root, name).parent)
        except ValueError:
            continue
    for directory in directories:
        for folder in (directory / "txt", directory):
            try:
                folder.rmdir()
            except OSError:
                # Nonempty or user-managed folders do not belong to this operation.
                pass


def published_size(root: Path) -> int:
    """Quota includes published files, without traversing user symlinks."""
    base = media_root(root)
    if base.is_symlink() or not base.is_dir():
        return 0
    size = 0
    for folder in base.iterdir():
        if folder.is_symlink() or not folder.is_dir():
            continue
        for directory in (folder, folder / "txt"):
            if not directory.is_symlink() and directory.is_dir():
                size += sum(path.stat().st_size for path in directory.iterdir()
                            if not path.is_symlink() and path.is_file())
    return size


def publish_audio(root: Path, source: Path, account: str, caller: str, created: float) -> tuple[str, Path]:
    """Link the completed file exclusively, retaining its original until metadata commits."""
    directory = _label(account, "Mailbox")
    stamp = datetime.fromtimestamp(created).strftime("%Y-%m-%d_%H-%M-%S")
    base = f"{_label(caller, 'Unknown')}-{directory}-{stamp}"
    for index in range(1, 1001):
        stem = base if index == 1 else f"{base}-{index}"
        name = f"{directory}/{stem}{source.suffix}"
        path = media_path(root, name)
        media_root(root).mkdir(mode=0o700, exist_ok=True)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if media_path(root, name, text=True).exists() or path.with_suffix(
                ".wav" if source.suffix == ".opus" else ".opus").exists():
            continue
        try:
            os.link(source, path, follow_symlinks=False)
        except FileExistsError:
            continue
        return name, path
    raise FileExistsError("Voicemail filename collision limit reached")


def publish_text(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="wb", prefix=".voicemail-") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)


def encode_opus(source: Path, target: Path, capacity: int) -> int:
    """Stream native PCM into an Ogg Opus file, bounding disk usage during conversion."""
    import av

    class Output:
        def write(self, data: bytes) -> int:
            if stream.tell() + len(data) > capacity:
                raise OSError(errno.ENOSPC, "Opus conversion exceeds archive quota")
            return stream.write(data)

    samples = 0
    with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        with av.open(str(source), format="wav") as wav, av.open(Output(), "w", format="ogg") as output:
            encoder = output.add_stream("libopus", rate=48000)
            encoder.layout = "mono"
            encoder.bit_rate = 32000
            converter = av.AudioResampler(format="s16", layout="mono", rate=48000)
            for audio in wav.decode(audio=0):
                for frame in converter.resample(audio):
                    samples += frame.samples
                    output.mux(encoder.encode(frame))
            for frame in converter.resample(None):
                samples += frame.samples
                output.mux(encoder.encode(frame))
            output.mux(encoder.encode(None))
        if not samples:
            raise ValueError("Empty Opus recording")
        stream.flush()
        os.fsync(stream.fileno())
    return samples


class OpusReader:
    """Expose the same 20 ms signed PCM reads as a native WAV recording."""

    def __init__(self, path: Path):
        import av

        self.container = av.open(str(path), format="ogg")
        self.frames = self._decode()
        self.pending = bytearray()

    def _decode(self) -> Generator[bytes, None, None]:
        import av

        converter = av.AudioResampler(format="s16", layout="mono", rate=48000)
        for audio in self.container.decode(audio=0):
            for frame in converter.resample(audio):
                yield bytes(frame.planes[0])[:frame.samples * 2]
        for frame in converter.resample(None):
            yield bytes(frame.planes[0])[:frame.samples * 2]

    def getframerate(self) -> int:
        return 48000

    def readframes(self, count: int) -> bytes:
        while len(self.pending) < count * 2:
            frame = next(self.frames, None)
            if frame is None:
                break
            self.pending.extend(frame)
        block = bytes(self.pending[:count * 2])
        del self.pending[:count * 2]
        return block

    def close(self) -> None:
        self.frames.close()
        self.container.close()
