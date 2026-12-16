# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Capture route inputs once and refresh live Contacts for each admitted target."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.core import HomeAssistant

from .directory_runtime import roster_from_peers
from ..configuration.config import async_advertise_host
from .peer_snapshot import async_build_peer_snapshot
from .entries import registered_roster_entries
from ...pbx.plan.roster import RosterEntry
from ..runtime.entry import require_runtime_data
from ...pbx.plan.peer import Peer


@dataclass(frozen=True, slots=True)
class ApplicationCallPreparation:
    """One start-time directory and network snapshot for application-owned calls."""

    peers: tuple[Peer, ...]
    entries: tuple[RosterEntry, ...]
    local_ip: str


async def async_prepare_application_calls(hass: HomeAssistant) -> ApplicationCallPreparation:
    """Prepare shared routing inputs before the per-call owners start."""
    local_ip = await async_advertise_host(hass)
    peers = await async_build_peer_snapshot(hass)
    entries = roster_from_peers(hass, peers, registered_roster_entries(hass))
    return ApplicationCallPreparation(tuple(peers), tuple(entries), local_ip)


def application_call_routes(hass: HomeAssistant, preparation: ApplicationCallPreparation):
    """Rejoin shared declarations with current Contact and endpoint owners."""
    from .directory_runtime import application_routing_snapshot
    return application_routing_snapshot(require_runtime_data(hass), preparation.peers, preparation.entries)
