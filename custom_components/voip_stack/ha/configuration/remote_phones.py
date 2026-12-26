# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Remote SIP phone settings, independent of the local directory and trunks."""

from __future__ import annotations

from collections.abc import Mapping
from ipaddress import IPv6Address, ip_address, ip_network
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _public_address(value: str) -> str:
    """Validate an IP literal or a fully qualified DNS name without resolving it."""
    from homeassistant.util.network import is_host_valid

    host = value.lower().removesuffix(".")
    try:
        address = ip_address(host)
    except ValueError:
        if ("." not in host or ":" in host or len(host) > 253 or host == "home.arpa"
                or host.endswith((".", ".local", ".localhost", ".home.arpa"))
                or host.rsplit(".", 1)[1].isdigit() or not is_host_valid(host)):
            return ""
        return host
    return str(address) if address.is_global and not address.is_multicast and "%" not in host else ""


def public_host(hass: HomeAssistant, config: Mapping) -> str:
    """Read the current HA external hostname only when no override was saved."""
    override = config.get("sip_public_host", "")
    if not isinstance(override, str):
        return ""
    if override.strip():
        return _public_address(override.strip())
    external = hass.config.external_url
    if not isinstance(external, str) or not external.isprintable():
        return ""
    try:
        url = urlsplit(external)
        if url.scheme not in {"http", "https"} or url.username is not None or url.port == 0:
            return ""
    except ValueError:
        return ""
    return _public_address(url.hostname or "")


def remote_phone_config(data: Mapping) -> dict:
    """Normalize native form values and stored options without saving a DNS result."""
    host = data.get("sip_public_host", "")
    dns = data.get("sip_public_dns", "")
    if not isinstance(host, str) or not isinstance(dns, str):
        raise ValueError("invalid_sip_public_address")
    host, dns = host.strip(), dns.strip()
    if host and not (host := _public_address(host)):
        raise ValueError("invalid_sip_public_address")
    if dns:
        try:
            server = ip_address(dns)
            if server.is_unspecified or server.is_multicast or server.is_reserved or "%" in dns:
                raise ValueError
        except ValueError:
            raise ValueError("invalid_sip_public_address") from None
    local6 = data.get("sip_ipv6_address", "")
    if not isinstance(local6, str):
        raise ValueError("invalid_sip_ipv6_address")
    local6 = local6.strip()
    if local6:
        try:
            ip = IPv6Address(local6)
            if (ip.is_multicast or ip.is_link_local or ip.is_unspecified or ip.is_loopback
                    or ip.ipv4_mapped or ip.is_reserved or "%" in local6):
                raise ValueError
            local6 = str(ip)
        except ValueError:
            raise ValueError("invalid_sip_ipv6_address") from None
    configured = data.get("sip_local_networks", ())
    if not isinstance(configured, (list, tuple)):
        raise ValueError("invalid_sip_local_networks")
    networks = []
    try:
        for value in configured:
            cidr = value.strip()
            if not cidr:
                continue
            network = ip_network(cidr, strict=False)
            if not cidr.partition("/")[2].isdigit() or not network.prefixlen or network.is_multicast:
                raise ValueError
            if str(network) not in networks:
                networks.append(str(network))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("invalid_sip_local_networks") from None
    return {
        "sip_ipv6_address": local6,
        "sip_remote_phones": data.get("sip_remote_phones", False) is True,
        "sip_public_host": host,
        "sip_public_dns": dns,
        "sip_local_networks": networks,
    }
