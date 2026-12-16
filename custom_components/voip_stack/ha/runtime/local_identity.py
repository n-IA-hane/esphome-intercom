# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Public identity of the phone represented by this Home Assistant instance."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def home_phone_name(hass: HomeAssistant) -> str:
    """Use the configured location name for dialing and native account defaults."""
    return (hass.config.location_name or "").strip() or "voip-stack"
