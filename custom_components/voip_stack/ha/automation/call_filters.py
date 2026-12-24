# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native call selectors shared by triggers and conditions."""

import voluptuous as vol

from ..configuration.device_identifiers import device_identifier_values

QUEUE_EXIT_REASONS = ("queue_join_empty", "queue_no_agents", "queue_timeout", "queue_key",
                      "queue_disabled", "queue_full", "queue_removed")


def trunk_selector_id(hass, value):
    """Convert the native line device selector to its stable trunk identity."""
    from homeassistant.helpers import device_registry as dr
    device = dr.async_get(hass).async_get(str(value))
    if device is None:
        return value
    identities = [identity.removeprefix("trunk:") for identity in device_identifier_values(device, "voip_stack")
                  if identity.startswith("trunk:")]
    if len(identities) != 1:
        raise vol.Invalid("Select a VoIP Stack SIP trunk")
    return identities[0]


def validate_call_selectors(hass, options):
    """Keep account device references live while resolving a stable line ID."""
    from ..configuration.account_references import ha_account_username

    if options.get("trunk"):
        options["trunk"] = trunk_selector_id(hass, options["trunk"])
    for field in ("caller_account", "original_caller_account", "destination_account"):
        if options.get(field) and not ha_account_username(hass, options[field]):
            raise vol.Invalid("Select a configured SIP account device")
