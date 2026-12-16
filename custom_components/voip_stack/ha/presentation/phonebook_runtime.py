# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Runtime projections for the existing Home Assistant phonebook sensor."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from ...pbx.plan.peer import Peer


def format_entry_unified(peer: Peer) -> str:
    """Return the compact row retained by the existing HA phonebook sensor."""
    name = peer.name
    peer_ip = peer.host or ""
    if not peer_ip:
        return name
    transport = str((peer.device or {}).get("sip_transport") or ("tcp" if peer.is_ha else "")).lower()
    if transport not in {"tcp", "udp", "tls"}:
        return name
    if not peer.sip_uri_user or peer.sip_port is None:
        return name
    return f"{name}|{peer.sip_uri_user}|{peer_ip}|{peer.sip_port}|{peer.rtp_port or 0}|{transport}"


def available_esphome_services(hass: HomeAssistant) -> set[str]:
    """Return currently registered ESPHome service names."""
    try:
        services = hass.services.async_services().get("esphome", {})
    except Exception:
        return set()
    if isinstance(services, dict):
        return set(services)
    return set(services or [])
