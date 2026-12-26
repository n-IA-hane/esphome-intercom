"""One DNS refresh owner per PBX. No I/O while selecting a SIP leg."""
from __future__ import annotations

import asyncio
from ipaddress import IPv4Address, IPv4Network
import logging
from time import monotonic

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later

_LOGGER = logging.getLogger(__name__)
_LAN = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16")))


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
    """Select by transport source, retaining only an unexpired public A record."""

    def __init__(self, hass, config):
        self.hass = hass
        self.config = config
        self.networks = _LAN + tuple(IPv4Network(net, strict=False) for net in config.get("sip_local_networks", ()))
        self.address = ""
        self.expires = 0.0
        self._cancel = self._task = None
        self._dns = None
        self._closed = False
        self._failed = False

    @property
    def ready(self):
        return not self._closed and bool(self.address) and monotonic() < self.expires

    def is_remote(self, source):
        """Classify the observed SIP peer even during a DNS refresh."""
        try:
            peer = IPv4Address(source)
        except ValueError:
            return False
        return not any(peer in net for net in self.networks)

    def __call__(self, local, source):
        if not self.is_remote(source):
            return local
        return self.address if self.ready else ""

    @callback
    def start(self, _now=None):
        self._cancel = None
        if not self._closed:
            self._task = self.hass.async_create_background_task(self._refresh(), "VoIP Stack SIP public address")

    async def _lookup(self, host):
        try:
            return [IPv4Address(host)], 300
        except ValueError:
            pass
        if self._dns is None:
            self._dns = await self.hass.async_add_executor_job(_resolver, self.config.get("sip_public_dns"))
        from dns.exception import DNSException
        try:
            answer = await self._dns.resolve(host.rstrip(".") + ".", "A", lifetime=4, search=False)
        except DNSException as exc:
            raise OSError("Public SIP DNS lookup failed") from exc
        return [IPv4Address(row.address) for row in answer], max(1, int(answer.chaining_result.minimum_ttl))

    async def _refresh(self):
        from ..configuration.remote_phones import public_host

        try:
            host = public_host(self.hass, self.config)
            if not host:
                raise ValueError("Missing SIP hostname")
            addresses, ttl = await self._lookup(host)
            valid = [str(ip) for ip in addresses if ip.is_global and not ip.is_multicast]
            if not valid:
                raise ValueError("No public IPv4 address")
            self.address = self.address if self.address in valid else valid[0]
            self.expires = monotonic() + ttl
            delay = min(300, ttl * 0.85)
            if self._failed:
                _LOGGER.info("Public SIP address available again")
            self._failed = False
        except (OSError, ValueError):
            if not self._failed:
                _LOGGER.warning("Cannot resolve a public SIP address. Check the external hostname and DNS server. LAN calls remain available")
            self._dns = None
            self._failed = True
            delay = 15
        if not self._closed:
            self._cancel = async_call_later(self.hass, delay, self.start)

    async def async_close(self):
        self._closed = True
        if self._cancel:
            self._cancel()
            self._cancel = None
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
