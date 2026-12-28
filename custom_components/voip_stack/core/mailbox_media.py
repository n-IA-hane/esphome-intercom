# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish voicemail files under HA Media. These functions run on the archive executor."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from datetime import datetime
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import unicodedata

# <account folder>/<caller>-<date>_<time>, numbered when two share a second.
MESSAGE_NAME = re.compile(
    r"(?![ .])[\w +().-]+/(?![ .])[\w +().-]+"
    r"-([0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}(?:-(?:[2-9]|[1-9][0-9]))?)")
# The same date, time and number as digits only, short enough for a keypad.
MESSAGE_DATE = r"[0-9]{14}(?:[2-9]|[1-9][0-9])?"


def _label(value: str, fallback: str) -> str:
    """Keep useful phone punctuation and Unicode, without paths or URI credentials."""
    value = unicodedata.normalize("NFC", value.strip())
    if "@" in value:
        value = value.partition("@")[0]
    value = re.sub(r"^sips?:", "", value, flags=re.IGNORECASE).partition(":")[0]
    value = re.sub(r"[^\w +().-]+", "_", value).strip(" ._")
    value = value.encode()[:84].decode(errors="ignore").rstrip(" .")
    return value or fallback


def message_names(account: str, caller: str, created: float) -> Iterator[str]:
    """Name a message by its folder, caller and local time, then number a clash."""
    stamp = datetime.fromtimestamp(created).strftime("%Y-%m-%d_%H-%M-%S")
    name = f"{_label(account, 'Mailbox')}/{_label(caller, 'Unknown')}-{stamp}"
    yield name
    yield from (f"{name}-{index}" for index in range(2, 100))


def message_date(name: str) -> str:
    """The digits that end a message name, or nothing for another name."""
    match = MESSAGE_NAME.fullmatch(name)
    return re.sub("[-_]", "", match[1]) if match else ""


def media_root(root: Path) -> Path:
    return root.parent / "VoIP_Stack"


def media_path(root: Path, name: str, *, text: bool = False) -> Path:
    """Accept only the relative account/file pair of a message."""
    account, sep, filename = name.partition("/")
    if (not sep or not account or not filename or _label(account, "") != account
            or not re.fullmatch(r"[\w +().-]+-\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d(?:-\d+)?\.(?:wav|opus)", filename)
            or filename.startswith((".", " "))):
        raise ValueError("Invalid voicemail media reference")
    base = media_root(root)
    if base.is_symlink():
        raise ValueError("Invalid voicemail media directory")
    directory = base / account
    path = directory / filename
    if text:
        path = directory / "txt" / (path.stem + ".txt")
    if (text and path.parent.is_symlink()) or path.is_symlink():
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
        private = root / ".archive"
        folders = [] if directory.is_symlink() else [directory / "txt", directory]
        if not private.is_symlink():
            folders.append(private / directory.name)
        if root != directory.parent:
            folders.append(root / directory.name)
        for folder in folders:
            try:
                folder.rmdir()
            except OSError:
                # Nonempty or user-managed folders do not belong to this operation.
                pass


def published_size(root: Path, active: tuple[str, ...] = ()) -> int:
    """Count only named messages and transcripts, excluding reserved or linked data."""
    def file_size(account: str, item: os.DirEntry[str], suffixes: tuple[str, ...]) -> int:
        if not item.name.endswith(suffixes) or not item.is_file(follow_symlinks=False):
            return 0
        identity = f"{account}/{item.name.rsplit('.', 1)[0]}"
        if identity in active or not MESSAGE_NAME.fullmatch(identity):
            return 0
        return item.stat(follow_symlinks=False).st_size

    base = media_root(root)
    if base.is_symlink() or not base.is_dir():
        return 0
    size = 0
    with os.scandir(base) as folders:
        for folder in folders:
            if folder.name.startswith(".") or not folder.is_dir(follow_symlinks=False):
                continue
            with os.scandir(folder) as files:
                for item in files:
                    if item.name == "txt" and item.is_dir(follow_symlinks=False):
                        with os.scandir(item) as texts:
                            size += sum(file_size(folder.name, text, (".txt",)) for text in texts)
                    else:
                        size += file_size(folder.name, item, (".opus", ".wav"))
    return size


def publish_text(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.parent.is_symlink():
        # A linked account receives only the completed text, without a draft
        # or a hard-link requirement on the remote filesystem.
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            try:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        return
    with NamedTemporaryFile(dir=path.parent, mode="wb", prefix=".voicemail-") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)


def opus_samples(path: Path) -> int:
    """Count what an interrupted recording holds."""
    reader = OpusReader(path)
    try:
        return sum(len(frame) // 2 for frame in reader.frames)
    finally:
        reader.close()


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
