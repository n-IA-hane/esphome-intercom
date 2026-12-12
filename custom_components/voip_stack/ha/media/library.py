"""Browse completed call audio by SIP account using Home Assistant's local player."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import (
    BrowseMediaSource,
    DOMAIN as LOCAL_MEDIA,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from ...core.media_archive import ArchiveError, ArchiveEntry, published_audio_path
from .. import DOMAIN
from ..runtime.entry import runtime_data
from ..runtime.storage_paths import archive_path, media_directory
from .mailbox import get_archive


def _folder(title: str, identifier: str) -> BrowseMediaSource:
    return BrowseMediaSource(
        domain=DOMAIN, identifier=identifier, title=title, media_class=MediaClass.DIRECTORY,
        media_content_type="", can_play=False, can_expand=True, children=[],
    )


def _audio_items(root: Path, key: str, entries: list[ArchiveEntry]) -> list[BrowseMediaSource]:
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


class PhoneLibrary(MediaSource):
    """Folder identifiers select accounts, never filesystem paths."""

    name = "VoIP Stack"

    def __init__(self) -> None:
        super().__init__(DOMAIN)

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        # Playable children use HA's existing local media identifiers and permissions.
        raise Unresolvable("Choose an audio file in this folder")

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        hass = item.hass
        runtime = runtime_data(hass)
        accounts = {
            quote(endpoint.endpoint_id, safe=""): endpoint
            for endpoint in runtime.endpoints
        } if runtime is not None else {}
        if not item.identifier:
            root = _folder(self.name, "")
            root.children = [_folder(endpoint.name, key) for key, endpoint in sorted(
                accounts.items(), key=lambda pair: pair[1].name.casefold()
            )]
            return root

        account, _, section = item.identifier.partition("/")
        endpoint = accounts.get(account)
        if endpoint is None:
            raise BrowseError("Unknown phone account")
        translations = await async_get_translations(hass, hass.config.language, "common", [DOMAIN])
        labels = {key: translations.get(f"component.{DOMAIN}.common.media_{key}", default)
                  for key, default in (("voicemail", "Voicemail"), ("recording", "Recordings"))}
        if not section:
            folder = _folder(endpoint.name, account)
            folder.children = [_folder(title, f"{account}/{kind}") for kind, title in labels.items()]
            return folder
        if section not in labels:
            raise BrowseError("Unknown audio folder")
        folder = _folder(labels[section], item.identifier)
        media = media_directory(hass)
        if media is None:
            return folder
        try:
            archive = await get_archive(hass)
        except (ServiceValidationError, ArchiveError, OSError) as exc:
            raise BrowseError("Phone audio is unavailable") from exc
        if archive.root != archive_path(hass):
            raise BrowseError("Media directory changed")
        entries = archive.list(endpoint.endpoint_id, kind=section)
        folder.children = await hass.async_add_executor_job(_audio_items, archive.root, media[0], entries)
        return folder
