# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant Media source for the loaded VoIP Stack accounts."""

from homeassistant.components.media_source import MediaSource
from homeassistant.core import HomeAssistant

from .ha.web.media_browser import PhoneLibrary


async def async_get_media_source(hass: HomeAssistant) -> MediaSource:
    """Let HA discover the source without creating an archive at startup."""
    return PhoneLibrary()
