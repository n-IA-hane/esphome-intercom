# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Start an automation call through the runtime that owns the installed Plan."""

from __future__ import annotations

from homeassistant.core import ServiceCall

from ..runtime.entry import automation_commands


async def async_originate_automation_call(call: ServiceCall) -> dict:
    return await automation_commands(call.hass).originate(call)
