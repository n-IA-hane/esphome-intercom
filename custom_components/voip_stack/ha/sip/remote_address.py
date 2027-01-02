"""One DNS refresh owner per PBX. No I/O while selecting a SIP leg."""
from __future__ import annotations

import asyncio
from ipaddress import ip_address, ip_network
import logging
from time import monotonic

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later

_LOGGER = logging.getLogger(__name__)
_LAN = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16",
                               "::1/128", "fc00::/7", "fe80::/10")))


def is_public_source(source, networks=()):
    """Tell an Internet host from a local one without the Internet phones setting.

    A LAN phone can have a global IPv6 address, so only IPv4 is unambiguous.
    """
    try:
        peer = ip_address(source)
    except ValueError:
        return False
    return peer.version == 4 and peer.is_global and not any(peer in ip_network(net, strict=False) for net in networks)


def _resolver(server):
    import dns.asyncresolver

    import dns.rdata

    dns.rdata.load_all_types()
    try:
        resolver = dns.asyncresolver.Resolver(configure=not server)
    except dns.exception.DNSException as exc:
        raise OSError("No system DNS resolver available") from exc
    if server:
        resolver.nameservers = [server]
    return resolver


class RemoteAddress:
    """Select by transport source, with independent public address lifetimes."""

    def __init__(self, hass, config):
        self.hass = hass
        self.config = config
        self.networks = _LAN + tuple(ip_network(net, strict=False) for net in config.get("sip_local_networks", ()))
        self.local6 = config.get("sip_ipv6_address", "")
        self.public6 = self.local6 if self.local6 and ip_address(self.local6).is_global else ""
        self.expires6 = float("inf") if self.public6 else 0.0
        self.address = ""
        self.expires = 0.0
        self._cancel = self._task = None
        self._dns = None
        self._closed = False
        self._failed: set[int] = set()

    @property
    def ready(self):
        return not self._closed and bool(self.address) and monotonic() < self.expires

    def is_remote(self, source):
        """Classify the observed SIP peer even during a DNS refresh."""
        try:
            peer = ip_address(source)
        except ValueError:
            return False
        return not any(peer in net for net in self.networks)

    @property
    def ready6(self):
        return not self._closed and bool(self.public6) and monotonic() < self.expires6

    def __call__(self, local, source):
        ipv6 = ":" in str(source)
        if not self.config.get("sip_remote_phones", True) or not self.is_remote(source):
            return self.local6 if ipv6 else local
        if ipv6:
            return self.public6 if self.ready6 else ""
        return self.address if self.ready else ""

    @callback
    def start(self, _now=None):
        self._cancel = None
        if not self._closed:
            self._task = self.hass.async_create_background_task(self._refresh(), "VoIP Stack SIP public address")

    async def _lookup(self, host, family="A"):
        try:
            return [ip_address(host)], 300
        except ValueError:
            pass
        from dns.exception import DNSException
        try:
            answer = await self._dns.resolve(host.rstrip(".") + ".", family, lifetime=4, search=False)
        except DNSException as exc:
            raise OSError("Public SIP DNS lookup failed") from exc
        return [ip_address(row.address) for row in answer], max(1, int(answer.chaining_result.minimum_ttl))

    async def _refresh_family(self, host, version):
        try:
            if not host:
                raise ValueError("Missing SIP hostname")
            addresses, ttl = await self._lookup(host, "AAAA" if version == 6 else "A")
            valid = [str(ip) for ip in addresses if ip.version == version and ip.is_global and not ip.is_multicast]
            if not valid:
                raise ValueError("Missing public address")
            if version == 6:
                self.public6 = self.public6 if self.public6 in valid else valid[0]
                self.expires6 = monotonic() + ttl
            else:
                self.address = self.address if self.address in valid else valid[0]
                self.expires = monotonic() + ttl
            if version in self._failed:
                _LOGGER.info("Public SIP IPv%d address available again", version)
                self._failed.discard(version)
            return min(300, ttl * 0.85)
        except (OSError, ValueError):
            if version not in self._failed:
                _LOGGER.warning("Cannot resolve a public SIP IPv%d address. Check the external hostname and DNS server. LAN calls remain available", version)
            self._failed.add(version)
            return 15

    async def _refresh(self):
        from ..configuration.remote_phones import public_host

        host = public_host(self.hass, self.config)
        versions = [4]
        if self.local6 and not ip_address(self.local6).is_global:
            versions.append(6)
        if host and self._dns is None:
            try:
                ip_address(host)
            except ValueError:
                try:
                    self._dns = await self.hass.async_add_executor_job(_resolver, self.config.get("sip_public_dns"))
                except OSError:
                    host = ""
        delays = await asyncio.gather(*(self._refresh_family(host, version) for version in versions))
        if not self._closed:
            self._cancel = async_call_later(self.hass, min(delays), self.start)

    async def async_close(self):
        self._closed = True
        if self._cancel:
            self._cancel()
            self._cancel = None
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
