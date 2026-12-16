# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Match SIP trunks by authenticated accounts, signaling flows and network addresses."""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from ...core.sip import parse_sip_uri

if TYPE_CHECKING:
    from .sip_trunk import SipTrunkClient

type TrunkConfig = Mapping[str, Any]
type Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def authenticated_inbound_trunk(configs: Mapping[str, TrunkConfig], username: str) -> str:
    """Resolve an existing account's explicit peer binding after Digest succeeds."""
    principal = str(username or "").casefold()
    if not principal:
        return ""
    matches = [(identity, config) for identity, config in configs.items()
               if str(config.get("trunk_inbound_account") or "").strip().casefold() == principal]
    if not matches:
        return ""
    enabled = [identity for identity, config in matches if config.get("trunk_enabled", False)]
    if len(enabled) != 1:
        raise ValueError("The authenticated SIP account needs one enabled incoming trunk")
    return enabled[0]


def validate_static_trunk_sources(configs: Mapping[str, TrunkConfig]) -> None:
    """Reject overlapping source rules on the same signaling transport."""
    seen = []
    for identity, config in configs.items():
        if (not config.get("trunk_enabled", False) or config.get("trunk_register", True)
                or config.get("trunk_inbound_account")):
            continue
        transport = str(config.get("trunk_transport") or "udp").casefold()
        for network in trusted_networks(config.get("trunk_allowed_ips")):
            for previous_id, previous_transport, previous in seen:
                if (previous_id != identity and previous_transport == transport
                        and previous.version == network.version and previous.overlaps(network)):
                    raise ValueError("Static trunks on the same transport need non-overlapping incoming networks")
            seen.append((identity, transport, network))


def identify_inbound_trunk(
    clients: Mapping[str, SipTrunkClient], host: str, port: int, transport: str,
    *, flow_trunk_id: str = "", contact_line: str = "",
) -> str:
    """Bind an owned flow, or require one unambiguous trusted source match."""
    if flow_trunk_id:
        client = clients.get(flow_trunk_id)
        return flow_trunk_id if client is not None and trunk_inbound_source_available(client) else ""
    matches = [identity for identity, client in clients.items()
               if trunk_inbound_source_available(client) and client.accepts_inbound_source(host, port, transport)]
    if contact_line and matches:
        matches = [identity for identity in matches if getattr(clients[identity], "contact_line", "") == contact_line]
        if not matches:
            raise ValueError("Incoming SIP Contact identifies an inactive trunk registration")
    if len(matches) > 1:
        raise ValueError("Incoming SIP source matches multiple trunks")
    return matches[0] if matches else ""


def trunk_inbound_source_available(trunk: SipTrunkClient | None) -> bool:
    """Keep source authentication separate from the outbound reachability gate."""
    return bool(getattr(trunk, "inbound_source_ready", trunk_available(trunk)))


def trusted_networks(values: str | Iterable[str] | None) -> tuple[Network, ...]:
    """Validate literal IPs/CIDRs; never infer inbound trust from SIP headers."""
    if isinstance(values, str):
        values = [values]
    networks = tuple(ipaddress.ip_network(str(value).strip(), strict=False) for value in (values or ()))
    if not networks or any(network.prefixlen == 0 for network in networks):
        raise ValueError("Specify at least one IP address or restricted network")
    return networks


def trunk_available(trunk: SipTrunkClient | None) -> bool:
    """Keep registration status distinct from static trunk availability."""
    return bool(getattr(trunk, "ready", getattr(trunk, "registered", False)))


def is_trunk_uri(
    uri: str, trunk_config: TrunkConfig, active_target: tuple[str, int] | None = None,
) -> bool:
    """Recognize configured trunk routes without DNS work or trusting SIP From."""
    if not uri or not trunk_config.get("trunk_server"):
        return False

    def normalize_host(host):
        host = str(host).strip("[]").casefold().rstrip(".")
        try:
            return str(ipaddress.ip_address(host))
        except ValueError:
            return host

    def address(value, default_port=None):
        raw = str(value or "").strip()
        if not raw:
            return None
        if not raw.lower().startswith(("sip:", "sips:")):
            raw = "sip:" + raw
        try:
            parsed = parse_sip_uri(raw)
        except (ValueError, TypeError):
            return None
        port = parsed.port or default_port or (5061 if raw.lower().startswith("sips:") else 5060)
        return normalize_host(parsed.host), int(port)

    requested = address(uri)
    targets = {
        address(trunk_config.get("trunk_server"), trunk_config.get("trunk_port")),
        address(trunk_config.get("trunk_domain"), trunk_config.get("trunk_port")),
        address(trunk_config.get("trunk_outbound_proxy")),
    }
    if active_target:
        targets.add((normalize_host(active_target[0]), int(active_target[1])))
    return requested is not None and requested in targets
