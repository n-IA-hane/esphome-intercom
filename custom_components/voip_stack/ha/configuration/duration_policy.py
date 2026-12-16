# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read user-owned action durations without inventing runtime defaults."""

from __future__ import annotations

from ...pbx.plan.durations import validate_duration, configured_service_timeout


def resolve_service_timeout(hass, key: str, override=None) -> float:
    """Use an explicit action value or the live PBX setting for omission."""
    from homeassistant.exceptions import ServiceValidationError

    from .entry import config_entry

    try:
        if override is not None:
            return validate_duration(override, key)
        entry = config_entry(hass)
        if entry is None:
            raise ValueError("The PBX is not configured")
        return configured_service_timeout(entry.data, key)
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error
