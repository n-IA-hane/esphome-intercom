"""A trunk finds its provider through DNS when no remote port is configured."""

import asyncio

import pytest

from .voip_phase1_support import _load_intercom_module, sip, sip_client, sip_resolution, sip_trunk

trunk_identity = _load_intercom_module("drivers.sip.trunk_identity")
trunk_signaling = _load_intercom_module("drivers.sip.trunk_signaling")


class Provider:
    """Publish local registrars through SRV, without an address on the domain."""

    def __init__(self):
        self.registrars, self.records, self.queries = {}, [], []
        self.addresses = {}

    async def add(self, host, *, priority):
        requests = []
        provider = self

        class Registrar(asyncio.DatagramProtocol):
            status = 200

            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, raw, address):
                request = sip.parse_message(raw)
                requests.append(request)
                headers = [(name, request.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
                headers.append(("Expires", request.header("Expires") or "300"))
                self.transport.sendto(sip.build_response(self.status, "Fixture", headers), address)

        transport, registrar = await asyncio.get_running_loop().create_datagram_endpoint(
            Registrar, local_addr=("127.0.0.1", 0))
        registrar.requests = requests
        provider.registrars[host] = registrar
        provider.records.append(sip_resolution.SrvRecord(
            priority, 0, transport.get_extra_info("sockname")[1], f"{host}."))
        return registrar

    def resolver(self):
        async def dns_query(name, kind):
            self.queries.append((name, kind))
            return (tuple(self.records) if (name, kind) == ("_sip._udp.provider.example", "SRV") else ()), 0

        async def address_query(host, _port, _transport):
            if host not in self.registrars:
                raise OSError(f"{host} has no address")
            return (self.addresses.get(host, "127.0.0.1"),)

        return sip_resolution.SipServerResolver(dns_query=dns_query, address_query=address_query)

    def trunk(self, **config):
        return sip_trunk.SipTrunkClient(
            config=sip_trunk.SipTrunkConfig(**{
                "enabled": True, "transport": "udp", "server": "provider.example", "port": 0, "domain": "",
                "username": "+4930123456", "auth_username": "", "password": "fixture-only", "expires": 300,
                "options_interval": 0, **config}),
            local_ip="127.0.0.1", local_sip_port=5060, target_resolver=self.resolver())

    def close(self):
        for registrar in self.registrars.values():
            registrar.transport.close()


@pytest.fixture
async def provider():
    peer = Provider()
    yield peer
    peer.close()


@pytest.mark.parametrize("config", [
    {},
    {"server": "logical.example", "domain": "logical.example", "outbound_proxy": "provider.example"},
    {"server": "logical.example", "domain": "logical.example", "outbound_proxy": "sip:provider.example;lr"},
])
async def test_automatic_port_registers_with_the_preferred_srv_server(provider, config):
    backup = await provider.add("backup.example", priority=20)
    primary = await provider.add("primary.example", priority=10)
    trunk = provider.trunk(**config)
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=5)
        assert [request.method for request in primary.requests] == ["REGISTER"]
        assert primary.requests[0].uri == f"sip:{config.get('domain', 'provider.example')}"
        assert backup.requests == []
    finally:
        await trunk.stop()


async def test_automatic_port_registers_with_the_backup_when_the_preferred_server_is_unavailable(provider):
    primary = await provider.add("primary.example", priority=10)
    backup = await provider.add("backup.example", priority=20)
    primary.status = 503
    trunk = provider.trunk()
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=5)
        assert len(primary.requests) == len(backup.requests) == 1
    finally:
        await trunk.stop()


async def test_automatic_port_registers_when_another_published_server_has_no_address(provider):
    current = await provider.add("current.example", priority=20)
    provider.records.insert(0, sip_resolution.SrvRecord(10, 0, 5060, "retired.example."))
    trunk = provider.trunk()
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=5)
        assert len(current.requests) == 1
    finally:
        await trunk.stop()


def test_call_restrictions_recognize_a_trunk_without_a_configured_port():
    config = {"trunk_server": "provider.example", "trunk_port": 0}
    assert trunk_identity.is_trunk_uri("sip:030123@provider.example;transport=udp", config)
    assert not trunk_identity.is_trunk_uri("sip:030123@other.example;transport=udp", config)


async def test_refresh_stays_on_the_registered_server_when_dns_order_changes(provider):
    first = await provider.add("first.example", priority=10)
    second = await provider.add("second.example", priority=20)
    trunk = provider.trunk()
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=5)
        provider.records.reverse()
        provider.records[:] = [
            sip_resolution.SrvRecord(10, 0, record.port, record.target) for record in provider.records]
        trunk.target_resolver = provider.resolver()
        await trunk._connect_udp()
        assert await trunk.register() == "registered"
        assert len(first.requests) == 2
        assert second.requests == []
    finally:
        await trunk.stop()


async def test_refresh_moves_when_dns_no_longer_lists_the_registered_server(provider):
    await provider.add("retired.example", priority=10)
    trunk = provider.trunk()
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=5)
        provider.records.clear()
        current = await provider.add("current.example", priority=10)
        trunk.target_resolver = provider.resolver()
        await trunk._connect_udp()
        assert await trunk.register() == "registered"
        assert len(current.requests) == 1
    finally:
        await trunk.stop()


async def test_calls_from_srv_servers_are_accepted_when_registering_through_a_separate_proxy(provider):
    await provider.add("edge.example", priority=10)
    provider.addresses["edge.example"] = "192.0.2.10"
    proxy = await provider.add("proxy.example", priority=10)
    provider.records.pop()
    proxy_port = proxy.transport.get_extra_info("sockname")[1]
    trunk = provider.trunk(outbound_proxy=f"proxy.example:{proxy_port}")
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=5)
        assert len(proxy.requests) == 1
        assert trunk.accepts_inbound_source("192.0.2.10", 5060, "UDP")
        assert not trunk.accepts_inbound_source("192.0.2.11", 5060, "UDP")
    finally:
        await trunk.stop()


async def test_configured_port_registers_without_srv(provider):
    registrar = await provider.add("provider.example", priority=10)
    trunk = provider.trunk(port=registrar.transport.get_extra_info("sockname")[1])
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=5)
        assert provider.queries == []
    finally:
        await trunk.stop()


@pytest.mark.parametrize("transport", ["udp", "tcp", "tls"])
@pytest.mark.parametrize("domain", ["provider.example", "called.example"])
async def test_call_without_a_registered_flow_uses_the_srv_server(monkeypatch, transport, domain):
    targets = []

    async def dns_query(name, kind):
        service = {"udp": "_sip._udp", "tcp": "_sip._tcp", "tls": "_sips._tcp"}[transport]
        found = (name, kind) == (f"{service}.provider.example", "SRV")
        return ((sip_resolution.SrvRecord(10, 0, 5088, "edge.example."),) if found else ()), 60

    async def address_query(host, _port, _transport):
        return {"edge.example": ("192.0.2.10",)}[host]

    trunk = Provider().trunk(transport=transport, domain=domain)
    client = sip_client.SipCallClient(
        local_ip="127.0.0.1", local_name="Caller", local_sip_port=5060, local_rtp_port=41000,
        signaling_transport=transport.upper(),
        target_resolver=sip_resolution.SipServerResolver(dns_query=dns_query, address_query=address_query))
    assert not trunk_signaling.reuse_registered_trunk_flow(trunk, client)

    async def stop_before_connect(exchange):
        targets.extend(exchange.endpoints)
        return False

    monkeypatch.setattr(client, "_select_next_invite_target", stop_before_connect)
    try:
        await client.invite(target="123", remote_host=domain, remote_sip_port=5060,
                            request_uri=f"sip:123@{domain}", timeout=1)
        assert targets == [("192.0.2.10", 5088, transport.upper())]
    finally:
        await client.close()
