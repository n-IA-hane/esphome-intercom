# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve configured HA account identity at the integration boundary."""

from homeassistant.core import HomeAssistant

from ...pbx.account.phone_endpoint import PhoneEndpoint
from ..runtime.entry import endpoint_directory


def initial_ha_phone(hass: HomeAssistant) -> PhoneEndpoint | None:
    """Resolve the original account identity without choosing another HA receiver."""
    from ..configuration.account_records import ha_reference_origins, phone_endpoint_id, phone_subentries
    from ...pbx.account.phone_endpoint import DEFAULT_ENDPOINT_ID
    from ..configuration.entry import config_entry

    endpoints = endpoint_directory(hass)
    identities = {DEFAULT_ENDPOINT_ID}
    entry = config_entry(hass)
    if entry is not None:
        identities.update(phone_endpoint_id(row) for row in phone_subentries(entry)
                          if DEFAULT_ENDPOINT_ID in ha_reference_origins(row.data))
    matches = [endpoint for identity in identities
               if (endpoint := endpoints.get(identity)) is not None and endpoint.supports_ha_client]
    return matches[0] if len(matches) == 1 else None

