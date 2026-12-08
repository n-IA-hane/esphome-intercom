"""Locate the configured HA entry without opening its runtime or storage services."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def config_entry(hass: HomeAssistant) -> ConfigEntry | None:
    return next((entry for entry in hass.config_entries.async_entries(DOMAIN)
                 if getattr(entry, "source", None) != "ignore"), None)
