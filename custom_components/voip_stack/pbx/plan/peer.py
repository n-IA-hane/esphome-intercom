# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed peer model for roster/routing decisions."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping

from ...core.sip import SipUri
from ...core.sip_contacts import discovered_contact_uri


@dataclass(frozen=True)
class Peer:
    """One routable voip endpoint known to Home Assistant."""

    name: str
    host: str
    endpoint_id: str = ""
    endpoint_kind: str = ""
    capabilities: tuple[str, ...] = ()
    local_ha: bool = False
    sip_port: int | None = None
    rtp_port: int | None = None
    extension: str = ""
    sip_uri_user: str = ""
    contact_uri: str = ""
    conference_group: str = ""
    conference_ring: bool = False
    ring_group: str = ""
    device: Mapping[str, object] | None = None

    @property
    def is_ha(self) -> bool:
        return self.local_ha

    @property
    def device_id(self) -> str | None:
        if self.device is None:
            return None
        identity = self.device.get("device_id")
        return identity if isinstance(identity, str) else None

    @property
    def request_uri_user(self) -> str:
        """Return the stable SIP user used to address this peer."""
        return self.sip_uri_user or self.extension or self.name


def sip_uri_for_peer(
    peer: Peer,
    *,
    default_port: int,
    fallback_user: str = "",
) -> SipUri:
    """Preserve a registered Contact as the transport destination."""

    return discovered_contact_uri(
        peer.contact_uri, peer.request_uri_user or fallback_user, peer.host, peer.sip_port or default_port,
        (peer.device or {}).get("sip_transport"),
    )
