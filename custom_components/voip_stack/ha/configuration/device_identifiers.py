# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read the identifiers HA assigns to a device across its integrations."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import DeviceEntry


# Starts every identifier and unique ID of the devices and entities that show contacts.
CONTACT_PREFIX = "phonebook:"


def device_identifier_values(device: DeviceEntry, domain: str) -> Iterator[str]:
    """Read the plain identifier pairs owned by one integration."""
    for identifier in device.identifiers:
        match identifier:
            case (owner, str(value)) if owner == domain:
                yield value


def contact_device_key(device: DeviceEntry) -> str:
    """The contact a phonebook device stands for, or an empty string."""
    return next((value.removeprefix(CONTACT_PREFIX) for value in device_identifier_values(device, DOMAIN)
                 if value.startswith(CONTACT_PREFIX)), "")
