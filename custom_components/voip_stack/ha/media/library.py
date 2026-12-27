# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Browse completed audio and private text by SIP account."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from homeassistant.components.media_player import MediaClass
from homeassistant.components.media_source import (
    BrowseMediaSource,
    DOMAIN as LOCAL_MEDIA,
)
from homeassistant.util import dt as dt_util

from ...core.media_archive import ArchiveError, ArchiveEntry, checked_audio_path, published_audio_path
from .. import DOMAIN


def media_folder(title: str, identifier: str) -> BrowseMediaSource:
    return BrowseMediaSource(
        domain=DOMAIN, identifier=identifier, title=title, media_class=MediaClass.DIRECTORY,
        media_content_type="", can_play=False, can_expand=True, children=[],
    )


def audio_items(root: Path, key: str, entries: list[ArchiveEntry]) -> list[BrowseMediaSource]:
    """Only indexed, finalized audio is playable. Do all filesystem checks off-loop."""
    result = []
    for entry in entries:
        try:
            path = published_audio_path(root, entry)
            created = dt_util.utc_from_timestamp(entry["created_at"])
            stamp = dt_util.as_local(created).strftime("%Y-%m-%d %H:%M:%S")
        except (ArchiveError, OSError, OverflowError, ValueError):
            continue
        title = f"{stamp} · {entry['caller']}" if entry.get("caller") else stamp
        result.append(BrowseMediaSource(
            domain=LOCAL_MEDIA, identifier=f"{quote(key, safe='')}/{path.relative_to(root.parent).as_posix()}",
            title=title, media_class=MediaClass.MUSIC, can_play=True, can_expand=False,
            media_content_type="audio/ogg" if path.suffix == ".opus" else "audio/wav",
        ))
    return result


def available_audio(root: Path, groups: dict[tuple[str, str], list[tuple[str, str]]]) -> set[tuple[str, str]]:
    """Stop at the first playable file for each account and category."""
    result = set()
    for key, entries in groups.items():
        for identity, filename in entries:
            try:
                checked_audio_path(root, identity, filename)
            except (ArchiveError, OSError):
                continue
            result.add(key)
            break
    return result
