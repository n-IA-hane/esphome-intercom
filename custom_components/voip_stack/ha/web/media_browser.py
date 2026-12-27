# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Present the phone library through the user's Home Assistant Media connection."""

from urllib.parse import quote

from homeassistant.components.media_player import BrowseError
from homeassistant.components.media_source import BrowseMediaSource, MediaSource, MediaSourceItem, PlayMedia, Unresolvable
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.translation import async_get_translations

from ...core.media_archive import ArchiveError, transcript
from .. import DOMAIN
from ..media.library import audio_items, available_audio, media_folder
from ..media.mailbox import get_archive
from ..runtime.entry import runtime_data
from ..runtime.storage_paths import archive_path, media_directory
from .text_view import messages_for, permitted, resolve_text, text_item


class PhoneLibrary(MediaSource):
    """Folder identifiers select accounts, never filesystem paths."""

    name = "VoIP Stack"

    def __init__(self) -> None:
        super().__init__(DOMAIN)

    @staticmethod
    def _accounts(hass):
        runtime = runtime_data(hass)
        return {quote(e.endpoint_id, safe=""): e for e in runtime.endpoints} if runtime else {}

    @staticmethod
    async def _archive(hass):
        runtime = runtime_data(hass)
        if runtime is None or runtime.sip is None or not media_directory(hass):
            return None
        try:
            archive = await get_archive(hass)
        except (ServiceValidationError, ArchiveError, OSError) as exc:
            raise BrowseError("Phone audio is unavailable") from exc
        if archive.root != archive_path(hass):
            raise BrowseError("Media directory changed")
        return archive

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        # Audio already has native HA identifiers. Only private texts resolve here.
        archive = None
        if "/transcripts/" in (item.identifier or ""):
            try:
                archive = await self._archive(item.hass)
            except BrowseError as exc:
                raise Unresolvable("Message unavailable") from exc
        return await resolve_text(item, self._accounts(item.hass), archive)

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        hass = item.hass
        accounts = self._accounts(hass)
        account, _, section = (item.identifier or "").partition("/")
        audio = ("voicemail", "recording")
        directions = ("received", "sent")
        if item.identifier and (account not in accounts or section not in (
            "", *audio, "transcripts", "messages", "messages/received", "messages/sent"
        )):
            raise BrowseError("Unknown phone folder")
        if not accounts:
            return media_folder(self.name, "")
        archive = None if section.startswith("messages") else await self._archive(hass)
        translations = await async_get_translations(hass, hass.config.language, "common", [DOMAIN])
        labels = {key: translations.get(f"component.{DOMAIN}.common.media_{key}", default)
                  for key, default in (("voicemail", "Voicemail"), ("recording", "Recordings"),
                                       ("transcripts", "Transcripts"), ("messages", "Messages"),
                                       ("received", "Received"), ("sent", "Sent"))}
        if not section:
            selected = {account: accounts[account]} if account else accounts
            available = set()
            if archive:
                owners = {endpoint.endpoint_id: key for key, endpoint in selected.items()}
                groups, texts = archive.media_folders(owners)
                for owner in texts:
                    key = owners[owner]
                    if permitted(hass, selected[key]):
                        available.add((key, "transcripts"))
                if groups:
                    playable = await hass.async_add_executor_job(available_audio, archive.root, groups)
                    available.update((owners[owner], kind) for owner, kind in playable)
            for key, endpoint in selected.items():
                if any((await messages_for(hass, endpoint)).values()):
                    available.add((key, "messages"))
            if not account:
                root = media_folder(self.name, "")
                root.children = [
                    media_folder(endpoint.name, key)
                    for key, endpoint in sorted(accounts.items(), key=lambda pair: pair[1].name.casefold())
                    if any((key, kind) in available for kind in labels)
                ]
                return root
            folder = media_folder(accounts[account].name, account)
            folder.children = [media_folder(title, f"{account}/{kind}") for kind, title in labels.items()
                               if (account, kind) in available]
            return folder

        endpoint = accounts[account]
        folder = media_folder(labels[section.split("/")[-1]], item.identifier)
        if section in audio:
            media = media_directory(hass)
            if archive and media:
                entries = archive.list(endpoint.endpoint_id, kind=section)
                folder.children = await hass.async_add_executor_job(audio_items, archive.root, media[0], entries)
        elif section == "transcripts":
            if archive and permitted(hass, endpoint):
                folder.children = [text_item(item.identifier, row["id"], row["created_at"], row.get("caller"))
                                   for row in archive.list(endpoint.endpoint_id) if transcript(row)]
        else:
            messages = await messages_for(hass, endpoint)
            if section == "messages":
                folder.children = [media_folder(labels[d], f"{item.identifier}/{d}") for d in directions if messages.get(d)]
            else:
                folder.children = [text_item(item.identifier, row["id"], row["time"], row["peer"])
                                   for row in messages.get(section.split("/")[1], ())]
        return folder
