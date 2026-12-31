# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Locate the configured HA entry without opening its runtime or storage services."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .. import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


# The optional second entry. It only owns the devices of the shared phonebook.
CONTACTS_KIND = "contacts"


def is_contacts_entry(entry: Any) -> bool:
    data = getattr(entry, "data", None)
    return isinstance(data, Mapping) and data.get("kind") == CONTACTS_KIND


def is_pbx_entry(entry: Any) -> bool:
    return getattr(entry, "source", None) != "ignore" and not is_contacts_entry(entry)


def config_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """The one entry that runs the PBX."""
    return next((entry for entry in hass.config_entries.async_entries(DOMAIN) if is_pbx_entry(entry)), None)
