# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve saved audio selections against the current VoIP media folder."""

from urllib.parse import quote, urlsplit

from .storage_paths import LEGACY_MEDIA_FOLDER, MEDIA_FOLDER, legacy_media_pending, media_directory


def audio_reference(hass, reference: str) -> str:
    """Follow a completed folder move only within the selected HA media source."""
    if f"/{LEGACY_MEDIA_FOLDER}/" not in reference:
        return reference
    directory = media_directory(hass)
    if not directory or legacy_media_pending(hass):
        return reference
    key, _ = directory
    source = f"media-source://media_source/{key}/"
    if reference.startswith(source + LEGACY_MEDIA_FOLDER + "/"):
        return reference.replace(source + LEGACY_MEDIA_FOLDER + "/", source + MEDIA_FOLDER + "/", 1)

    url = urlsplit(reference)
    base = f"/media/{quote(key, safe='')}/"
    if not url.path.startswith(base + LEGACY_MEDIA_FOLDER + "/"):
        return reference
    if url.scheme or url.netloc:
        from homeassistant.helpers.network import is_hass_url

        if url.scheme not in {"http", "https"} or not is_hass_url(hass, reference):
            return reference
    path = url.path.replace(base + LEGACY_MEDIA_FOLDER + "/", base + MEDIA_FOLDER + "/", 1)
    return url._replace(path=path).geturl()
