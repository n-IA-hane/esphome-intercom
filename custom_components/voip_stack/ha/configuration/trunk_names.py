# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve current HA trunk titles without mixing display names into SIP settings."""

def trunk_titles(hass, identities) -> dict[str, str]:
    """Read current subentry titles for the identities one event carries."""
    wanted = {identity for identity in identities if identity}
    if not wanted:
        return {}
    from .entry import config_entry
    from .trunk_config import trunk_identity, trunk_subentries

    entry = config_entry(hass)
    if entry is None:
        return {}
    titles = {}
    for record in trunk_subentries(entry):
        identity = trunk_identity(record)
        if identity in wanted:
            titles[identity] = str(record.title or "")
    return titles


def trunk_display_name(hass, identity: str) -> str:
    """Return the current subentry title for one stable trunk identity."""
    return trunk_titles(hass, (identity,)).get(identity, "")
