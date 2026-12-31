# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Refresh the directory projection installed on a live Home Assistant entry."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .entry import runtime_data

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


PHONEBOOK_UPDATED = "voip_stack_phonebook_updated"
# After every rebuild, also when only details outside the public roster changed.
CONTACTS_UPDATED = "voip_stack_contacts_updated"


async def async_refresh_directory(hass: HomeAssistant) -> None:
    runtime = runtime_data(hass)
    if runtime is not None and runtime.phonebook is not None:
        await runtime.phonebook.async_refresh(deliver=True)
