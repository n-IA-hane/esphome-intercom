# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Select VoIP storage within Home Assistant's configured media directories."""

from contextlib import suppress
import logging
import os
from pathlib import Path
import stat


MEDIA_FOLDER = "VoIP_Stack"
LEGACY_MEDIA_FOLDER = "voip_stack"
_MIGRATION_PENDING = "voip_stack.legacy_media_pending"
_LOGGER = logging.getLogger(__name__)


def legacy_media_pending(hass) -> bool:
    """Keep original references until every file is available in the new folder."""
    return hass.data.get(_MIGRATION_PENDING, MEDIA_FOLDER) != MEDIA_FOLDER


def media_directory(hass) -> tuple[str, Path] | None:
    """Keep the native HA source identifier paired with its configured directory."""
    directories = hass.config.media_dirs
    key = "local" if directories.get("local") else next(iter(directories), None)
    if key is None or not directories[key]:
        return None
    return key, Path(directories[key])


def archive_path(hass) -> Path | None:
    """Use local media when available, otherwise the first configured root."""
    media = media_directory(hass)
    folder = hass.data.get(_MIGRATION_PENDING, MEDIA_FOLDER)
    return media[1] / folder if media and folder else None


def debug_capture_path(hass) -> Path | None:
    """Keep opt-in diagnostics beside recordings in HA's native media source."""
    root = archive_path(hass)
    return root / "debug" if root is not None else None


def _info(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _merge_folders(legacy: Path, current: Path) -> tuple[dict[Path, Path], list[Path]]:
    """Publish every file exclusively before retiring any legacy name."""
    from ...core.media_archive import archive_folder, is_record

    folders = [legacy]
    destinations: dict[Path, None] = {current: None}
    files: dict[Path, Path] = {}
    pending = [(legacy, current)]
    while pending:
        source, target = pending.pop()
        if (existing := _info(target)) and not stat.S_ISDIR(existing.st_mode):
            raise FileExistsError("A media folder is occupied by a file or link")
        for item in source.iterdir():
            info = item.lstat()
            destination = target / item.name
            if stat.S_ISDIR(info.st_mode):
                if source == legacy and item.name not in {"debug", ".archive"}:
                    destination = archive_folder(current, item.name)
                    if destination.parent != current:
                        # Only a mailbox journal identifies a linked account.
                        # User audio must remain reachable under its original name.
                        if not any(record.name.endswith(".json") and is_record(
                                f"{item.name}/{record.name.removesuffix('.json').removesuffix('.pending')}")
                                   for record in item.iterdir()):
                            raise FileExistsError("A linked media folder conflicts with local files")
                        destinations[destination.parent] = None
                destinations[destination] = None
                folders.append(item)
                pending.append((item, destination))
                continue
            if not stat.S_ISREG(info.st_mode):
                raise OSError("The legacy folder contains a link or special file")
            existing = _info(destination)
            if destination in files or (existing and not os.path.samestat(existing, info)):
                raise FileExistsError("Conflicting media files have the same name")
            files[destination] = item

    if _info(current) is None:
        legacy.rename(current)
        return {}, []
    # Hard links keep both trees usable until publication completes. A retry
    # accepts only an existing link to the same file, never a namesake.
    created: list[Path] = []
    linked: list[Path] = []
    try:
        for folder in destinations:
            try:
                folder.mkdir(mode=0o700)
                created.append(folder)
            except FileExistsError:
                if not stat.S_ISDIR(folder.lstat().st_mode):
                    raise
        for target, source in files.items():
            try:
                os.link(source, target, follow_symlinks=False)
                linked.append(target)
            except FileExistsError:
                if not os.path.samestat(source.lstat(), target.lstat()):
                    raise
    except OSError:
        # If publication failed the old archive remains writable. Remove our
        # new names so a later metadata update cannot leave stale duplicates.
        for target in linked:
            with suppress(OSError):
                if os.path.samestat(target.lstat(), files[target].lstat()):
                    target.unlink()
        for directory in reversed(created):
            with suppress(OSError):
                directory.rmdir()
        raise
    return files, folders


def _migrate_media(base: Path) -> tuple[bool, str | None]:
    """Select the complete archive even if migration cannot finish."""
    from ...core.media_archive import ArchiveError

    legacy, current = base / LEGACY_MEDIA_FOLDER, base / MEDIA_FOLDER
    fallback = None
    try:
        old, new = _info(legacy), _info(current)
        if any(info and not stat.S_ISDIR(info.st_mode) for info in (old, new)):
            raise OSError("The media root is a file or symbolic link")
        if old is None:
            return True, MEDIA_FOLDER
        fallback = LEGACY_MEDIA_FOLDER
        if new and os.path.samestat(old, new):
            # A case-insensitive mount resolves both names to the same folder.
            if MEDIA_FOLDER not in os.listdir(base):
                legacy.rename(current)
                if MEDIA_FOLDER not in os.listdir(base):
                    raise OSError("The media volume did not apply the new folder name")
        else:
            files, folders = _merge_folders(legacy, current)
            fallback = MEDIA_FOLDER
            for target, source in files.items():
                if not os.path.samestat(source.lstat(), target.lstat()):
                    raise OSError("A media file changed during migration")
                source.unlink()
            for folder in reversed(folders):
                folder.rmdir()
    except (OSError, ArchiveError) as error:
        reason = error.strerror if isinstance(error, OSError) and error.errno else str(error)
        _LOGGER.warning(
            "Cannot finish moving %s into %s (%s). Archive folder is %s. "
            "Resolve the conflict or permissions and restart Home Assistant to retry",
            LEGACY_MEDIA_FOLDER, MEDIA_FOLDER, reason, fallback or "unavailable",
        )
        return False, fallback
    return True, MEDIA_FOLDER


async def async_migrate_media(hass) -> None:
    """Run before account migrations and before any calls can open the archive."""
    media = media_directory(hass)
    if media:
        complete, folder = await hass.async_add_executor_job(_migrate_media, media[1])
        if not complete:
            hass.data[_MIGRATION_PENDING] = folder
            return
    hass.data.pop(_MIGRATION_PENDING, None)
