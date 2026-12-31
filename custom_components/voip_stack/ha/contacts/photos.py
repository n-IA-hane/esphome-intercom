# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Contact photos: one small square JPEG file per photo, apart from the contact store.

A photo is stored as a 256x256 baseline JPEG without metadata. A phone may request
a smaller PNG derived from that JPEG. Its file name is its content id, which the
contact references: the same picture is stored once, and a changed picture gets a
new id (and URL), so clients can cache it forever.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Collection
from datetime import UTC, datetime
import hashlib
import io
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time

from homeassistant.core import HomeAssistant
from PIL import Image, ImageOps

from ...pbx.contacts.model import valid_photo_id
from ...pbx.contacts.vcard import MAX_PHOTO_INPUT

PHOTO_SIZE = 256
PHOTO_QUALITY = 85
_PHONE_PNG_SIZE = 96
_PHONE_PNG_CACHE_SIZE = 16
# A larger picture is refused before it is decoded.
MAX_PHOTO_PIXELS = 40_000_000
# An unreferenced file younger than this survives a prune: an import preview
# stores its photos before the admin commits the import.
PRUNE_MIN_AGE = 3600.0
_SUFFIX = ".jpg"


def photo_id(jpeg: bytes) -> str:
    """The content id of a stored photo: 20 bytes of SHA-256 as hex."""
    return hashlib.sha256(jpeg).hexdigest()[:40]


def normalize_photo(data: bytes) -> bytes:
    """Any common image as a 256x256 JPEG, cropped square from the center.

    Applies the EXIF orientation, flattens transparency onto white and drops all
    metadata. Blocking: run it in the executor. Raises ``ValueError`` for data that
    is empty, too large or not an image.
    """
    if not data or len(data) > MAX_PHOTO_INPUT:
        raise ValueError("photo is empty or too large")
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width < 1 or height < 1 or width * height > MAX_PHOTO_PIXELS:
                raise ValueError("photo has too many pixels")
            image.seek(0)
            upright = ImageOps.exif_transpose(image)
            if upright.mode in ("RGBA", "LA") or (upright.mode == "P" and "transparency" in upright.info):
                rgba = upright.convert("RGBA")
                flat = Image.new("RGB", rgba.size, "white")
                flat.paste(rgba, mask=rgba.getchannel("A"))
                upright = flat
            square = ImageOps.fit(
                upright.convert("RGB"), (PHOTO_SIZE, PHOTO_SIZE), Image.Resampling.LANCZOS
            )
    except ValueError:
        raise
    except Exception as err:  # noqa: BLE001 - a malformed image can make a decoder raise anything
        raise ValueError("photo is not a readable image") from err
    out = io.BytesIO()
    square.save(out, format="JPEG", quality=PHOTO_QUALITY, optimize=True)
    return out.getvalue()


class PhotoStore:
    """The photo folder of one config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self.root = Path(hass.config.path(".storage", "voip_stack_contact_photos", entry_id))
        self.on_write: Callable[[], None] | None = None
        self.next_cleanup: float | None = None
        self.sources = None
        self.call_photos = OrderedDict()
        self._phone_pngs: OrderedDict[str, bytes] = OrderedDict()
        self._phone_png_lock = threading.Lock()

    def _path(self, pid: str) -> Path | None:
        return self.root / f"{pid}{_SUFFIX}" if valid_photo_id(pid) else None

    def has(self, pid: str) -> bool:
        path = self._path(pid)
        return path is not None and path.is_file()

    # -- blocking helpers, run in the executor ---------------------------------------

    def _write(self, data: bytes) -> str:
        jpeg = normalize_photo(data)
        pid = photo_id(jpeg)
        path = self.root / f"{pid}{_SUFFIX}"
        if path.is_file():
            os.utime(path)  # A re-used photo counts as fresh for the prune grace period.
            return pid
        self.root.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=self.root, prefix=".tmp-", suffix=_SUFFIX)
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(jpeg)
            os.replace(temp, path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
        return pid

    def _write_many(self, items: list[bytes]) -> list[str]:
        out = []
        for data in items:
            try:
                out.append(self._write(data))
            except (ValueError, OSError):
                out.append("")
        return out

    def store_local(self, path: Path, previous):
        """Normalize a changed regular file in the executor. Never follow links."""
        try:
            if path.resolve(strict=True) != path.absolute():
                return None, ""
            info = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PHOTO_INPUT:
                return None, ""
            stamp = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if previous and previous[0] == stamp and (not previous[1] or self.has(previous[1])):
                return previous
            with path.open("rb") as source:
                try:
                    return stamp, self._write(source.read(MAX_PHOTO_INPUT + 1))
                except ValueError:
                    # Do not keep decoding a bad file until it changes.
                    return stamp, ""
        except (OSError, RuntimeError, ValueError):
            return None, ""

    def _read(self, pid: str) -> bytes | None:
        path = self._path(pid)
        try:
            return path.read_bytes() if path is not None else None
        except OSError:
            return None

    def _read_phone_png(self, pid: str) -> bytes | None:
        """Decode only this store's normalized JPEG. Never persist a second copy."""
        jpeg = self._read(pid)
        if not jpeg or photo_id(jpeg) != pid:
            return None
        # Some phones request the same image twice in parallel. Serialize only
        # these small conversions in the executor, never the SIP or HA loop.
        with self._phone_png_lock:
            if pid in self._phone_pngs:
                self._phone_pngs.move_to_end(pid)
                return self._phone_pngs[pid]
            data = self._encode_phone_png(jpeg)
            if data is not None:
                self._phone_pngs[pid] = data
                if len(self._phone_pngs) > _PHONE_PNG_CACHE_SIZE:
                    self._phone_pngs.popitem(last=False)
            return data

    @staticmethod
    def _encode_phone_png(jpeg: bytes) -> bytes | None:
        try:
            with Image.open(io.BytesIO(jpeg), formats=("JPEG",)) as image:
                if image.size != (PHOTO_SIZE, PHOTO_SIZE):
                    return None
                icon = image.resize((_PHONE_PNG_SIZE, _PHONE_PNG_SIZE), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                # Pillow writes non-interlaced, 8-bit RGBA for this mode.
                icon.convert("RGBA").save(out, format="PNG")
                return out.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError):
            return None

    def _prune(self, referenced: frozenset[str], min_age: float) -> tuple[int, float | None]:
        try:
            entries = list(os.scandir(self.root))
        except FileNotFoundError:
            return 0, None
        cutoff = time.time() - min_age
        removed = 0
        next_cleanup = None
        for item in entries:
            name = item.name
            pid = name[: -len(_SUFFIX)] if name.endswith(_SUFFIX) else ""
            # A temp file left by a crash is swept with the same grace period.
            temp = name.startswith(".tmp-")
            if not temp and (not valid_photo_id(pid) or pid in referenced):
                continue
            try:
                remaining = item.stat().st_mtime - cutoff
                if remaining <= 0:
                    Path(item.path).unlink(missing_ok=True)
                    removed += not temp
                elif next_cleanup is None or remaining < next_cleanup:
                    next_cleanup = remaining
            except FileNotFoundError:
                continue
        return removed, next_cleanup

    # -- async API ----------------------------------------------------------------------

    async def async_store(self, data: bytes) -> str:
        """Normalize and keep one photo; its content id. ``ValueError`` for a bad image."""
        pid = await self._hass.async_add_executor_job(self._write, data)
        if self.on_write is not None:
            self.on_write()
        return pid

    async def async_store_many(self, items: list[bytes]) -> list[str]:
        """Keep several photos in one executor job; ``""`` for each one that failed."""
        if not items:
            return []
        ids = await self._hass.async_add_executor_job(self._write_many, items)
        if self.on_write is not None:
            self.on_write()
        return ids

    async def async_existing(self, ids: Collection[str]) -> set[str]:
        """The ids among ``ids`` that have a stored file."""
        return await self._hass.async_add_executor_job(lambda: {pid for pid in ids if self.has(pid)})

    async def async_read(self, pid: str) -> bytes | None:
        return await self._hass.async_add_executor_job(self._read, pid)

    async def async_stored_at(self, pids: Collection[str]) -> dict[str, datetime | None]:
        """When each photo was saved, or None without a file."""
        def read(pid: str) -> datetime | None:
            path = self._path(pid)
            try:
                return datetime.fromtimestamp(path.stat().st_mtime, UTC) if path else None
            except OSError:
                return None
        return await self._hass.async_add_executor_job(lambda: {pid: read(pid) for pid in pids})

    async def async_read_phone_png(self, pid: str) -> bytes | None:
        """Keep both file access and image processing off the event loop."""
        return await self._hass.async_add_executor_job(self._read_phone_png, pid)

    async def async_prune(self, referenced: Collection[str], *, min_age: float = PRUNE_MIN_AGE) -> int:
        """Delete photo files no contact references; the number removed."""
        removed, self.next_cleanup = await self._hass.async_add_executor_job(self._prune, frozenset(referenced), min_age)
        return removed

    async def async_remove_all(self) -> None:
        await self._hass.async_add_executor_job(shutil.rmtree, self.root, True)
