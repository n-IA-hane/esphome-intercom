"""Resolve configured trunk display names for Home Assistant call events."""

def _trunk_titles(hass, identities) -> dict[str, str]:
    """Read current subentry titles for the identities one event carries."""
    wanted = {identity for identity in identities if identity}
    if not wanted:
        return {}
    from ..configuration.entry import config_entry
    from ..configuration.trunk_config import trunk_identity, trunk_subentries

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
    return _trunk_titles(hass, (identity,)).get(identity, "")


def add_trunk_names(hass, payload: dict) -> None:
    """Attach current display names without changing stable trunk identities."""
    inbound = str(payload.get("inbound_trunk_id") or "").strip()
    outbound = str(payload.get("outbound_trunk_id") or "").strip()
    titles = _trunk_titles(hass, (inbound, outbound))
    if titles.get(inbound):
        payload["inbound_trunk_name"] = titles[inbound]
    if titles.get(outbound):
        payload["outbound_trunk_name"] = titles[outbound]
