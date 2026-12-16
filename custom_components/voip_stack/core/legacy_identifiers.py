# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read-only identifiers from historical installations and saved card data.

These values identify existing data, never a current account type, event bus or
new entity. Migration readers keep them literal so user registries, settings and
dashboards can be upgraded without creating replacement identities.
"""

LEGACY_INITIAL_ACCOUNT_DND_KEY = "ha_softphone_dnd"
LEGACY_INITIAL_ACCOUNT_EXTENSION_KEY = "ha_softphone_extension"
LEGACY_INITIAL_ACCOUNT_RING_GROUP_KEY = "ha_softphone_ring_group"
LEGACY_INITIAL_ACCOUNT_CONFERENCE_GROUP_KEY = "ha_softphone_conference_group"
LEGACY_INITIAL_ACCOUNT_CONFERENCE_RING_KEY = "ha_softphone_conference_ring"
LEGACY_INITIAL_ACCOUNT_STORE_KEY = "voip_stack_ha_softphone"
LEGACY_INITIAL_ACCOUNT_STORE_VERSION = 1
LEGACY_INITIAL_ACCOUNT_DEVICE_ID = "__voip_stack_ha_softphone__"
LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID = "voip_stack_ha_softphone_call_state"
LEGACY_ACCOUNT_CARD_MODE = "ha_softphone"


def canonical_card_mode(value: str) -> str:
    """Read the old logical account/card label as the current SIP account."""
    return "sip_account" if value == LEGACY_ACCOUNT_CARD_MODE else value
