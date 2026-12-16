# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Validate the on-link network and return address of a phone provisioning exchange."""

import ipaddress

from ...core import sip


async def async_same_phone_lan(hass, granted_host, source):
    """The address can change within the on-link network seen at enrollment."""
    from homeassistant.components.network import async_get_adapters

    addresses = (ipaddress.IPv4Address(granted_host), ipaddress.IPv4Address(source))
    for adapter in await async_get_adapters(hass):
        if adapter["enabled"]:
            for assignment in adapter["ipv4"]:
                interface = ipaddress.ip_interface(f"{assignment['address']}/{assignment['network_prefix']}")
                if all(ip in interface.network and ip not in (interface.ip, interface.network.broadcast_address,
                       interface.network.network_address) for ip in addresses):
                    return True
    return False


def direct_pnp_contact(request, addr, transport):
    """A provisioning NOTIFY may return only to this UDP handset's socket."""
    if transport != "UDP" or request.header_values("Record-Route"):
        return False
    try:
        contact = sip.parse_sip_uri(sip.name_addr_uri(request.header("Contact")))
    except (ValueError, sip.SipError):
        return False
    return (contact.scheme == "sip" and (contact.host, sip.sip_default_port(contact)) == addr
            and all(name.casefold() == "transport" and str(value).casefold() == "udp"
                    for name, value in contact.params))
