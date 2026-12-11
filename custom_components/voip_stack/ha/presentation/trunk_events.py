"""Resolve configured trunk display names for Home Assistant call events."""

from ..configuration.trunk_names import trunk_display_name as trunk_display_name, trunk_titles


def add_trunk_names(hass, payload: dict) -> None:
    """Attach current display names without changing stable trunk identities."""
    inbound = str(payload.get("inbound_trunk_id") or "").strip()
    outbound = str(payload.get("outbound_trunk_id") or "").strip()
    titles = trunk_titles(hass, (inbound, outbound))
    if titles.get(inbound):
        payload["inbound_trunk_name"] = titles[inbound]
    if titles.get(outbound):
        payload["outbound_trunk_name"] = titles[outbound]
