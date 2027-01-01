"""A trunk finds its provider through DNS and recovers when servers change."""

import asyncio
import ssl
import subprocess
from types import SimpleNamespace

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

    def resolver(self, transport="udp"):
        service = {"udp": "_sip._udp", "tcp": "_sip._tcp", "tls": "_sips._tcp"}[transport]

        async def dns_query(name, kind):
            self.queries.append((name, kind))
            return (tuple(self.records) if (name, kind) == (f"{service}.provider.example", "SRV") else ()), 0

        async def address_query(host, _port, _transport):
            if host not in self.registrars and host not in self.addresses:
                raise OSError(f"{host} has no address")
            return (self.addresses.get(host, "127.0.0.1"),)

        return sip_resolution.SipServerResolver(dns_query=dns_query, address_query=address_query)

    def trunk(self, *, tls_context=None, **config):
        return sip_trunk.SipTrunkClient(
            config=sip_trunk.SipTrunkConfig(**{
                "enabled": True, "transport": "udp", "server": "provider.example", "port": 0, "domain": "",
                "username": "+4930123456", "auth_username": "", "password": "fixture-only", "expires": 300,
                "options_interval": 0, **config}),
            local_ip="127.0.0.1", local_sip_port=5060, tls_context=tls_context,
            target_resolver=self.resolver(config.get("transport", "udp")))

    def close(self):
        for registrar in self.registrars.values():
            registrar.transport.close()


@pytest.fixture
async def provider():
    peer = Provider()
    yield peer
    peer.close()


class StreamRegistrar:
    """A local SIP server that can drop the connection after a final reply."""

    def __init__(self):
        self.status = 200
        self.close_after_reply = False
        self.requests = []
        self.arrivals = asyncio.Queue()

    async def accept(self, reader, writer):
        self.writer = writer
        try:
            while raw := await sip_trunk._read_sip_stream_message(reader):
                request = sip.parse_message(raw)
                self.requests.append(request)
                self.arrivals.put_nowait(asyncio.get_running_loop().time())
                headers = [(key, request.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq", "Expires")]
                writer.write(sip.build_response(self.status, "Fixture", headers))
                await writer.drain()
                if self.close_after_reply:
                    return
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.fixture(params=["tcp", "tls"])
async def stream_line(request, provider, tmp_path):
    server_tls = client_tls = None
    if request.param == "tls":
        cert, key = tmp_path / "test.pem", tmp_path / "test.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
            "-subj", "/CN=provider.example", "-addext", "subjectAltName=DNS:provider.example",
            "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(cert, key)
        key.unlink()
        client_tls = ssl.create_default_context(cafile=str(cert))

    primary, backup = StreamRegistrar(), StreamRegistrar()
    async with await asyncio.start_server(backup.accept, "127.0.0.2", 0, ssl=server_tls) as backup.server:
        port = backup.server.sockets[0].getsockname()[1]
        async with await asyncio.start_server(
                primary.accept, "127.0.0.1", port, ssl=server_tls, start_serving=False) as primary.server:
            provider.addresses = {"primary.example": "127.0.0.1", "backup.example": "127.0.0.2",
                                  "provider.example": "127.0.0.2"}
            provider.records = [sip_resolution.SrvRecord(10, 0, port, "primary.example."),
                                sip_resolution.SrvRecord(20, 0, port, "backup.example.")]

            def make_trunk(*, fixed=False):
                return provider.trunk(transport=request.param, port=port if fixed else 0, tls_context=client_tls)

            yield make_trunk, primary, backup


@pytest.mark.parametrize("fixed", [False, True], ids=["recovered-srv-primary", "fixed-port-new-ip"])
async def test_stream_reconnect_rediscovers_the_provider_after_loss(stream_line, provider, fixed):
    make_trunk, primary, backup = stream_line
    trunk = make_trunk(fixed=fixed)
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=2)
        assert len(backup.requests) == 1
        await primary.server.start_serving()
        provider.addresses["provider.example"] = "127.0.0.1"
        writer = trunk.writer
        assert await trunk.register(timeout=1) == "registered"
        assert trunk.writer is writer
        assert len(backup.requests) == 2 and not primary.requests

        recovered = asyncio.Event()
        trunk.on_state_change = lambda: trunk.ready and recovered.set()
        backup.server.close()
        backup.writer.close()
        await asyncio.wait_for(recovered.wait(), 2)
        assert trunk.active_registrar_target[0] == "127.0.0.1"
        assert [msg.method for msg in primary.requests] == ["REGISTER"]
        if fixed:
            assert provider.queries == []
    finally:
        await trunk.stop()
    assert primary.requests[-1].header("Expires") == "0"


async def test_one_failed_refresh_keeps_the_connection_of_a_live_call(stream_line):
    make_trunk, primary, backup = stream_line
    trunk = make_trunk(fixed=True)
    calls = {"incoming": object()}
    trunk.inbound_endpoint = SimpleNamespace(
        pending_invites=calls, active_dialogs={}, completed_invites={}, completed_byes={}, on_terminated=None)
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=2)
        writer = trunk.writer
        backup.status = 503
        assert await trunk.register(timeout=1) != "registered"
        assert trunk.writer is writer and not writer.is_closing()
        calls.clear()
        await trunk.register(timeout=1)
        assert writer.is_closing()
    finally:
        await trunk.stop()


@pytest.mark.parametrize("fixed", [True, False], ids=["dns-down", "srv-lookup-fails"])
async def test_stream_reconnects_to_the_known_server_while_dns_fails(stream_line, provider, monkeypatch, fixed):
    monkeypatch.setattr(sip_trunk, "_REGISTER_RETRY_INITIAL", 0.1)
    make_trunk, _, backup = stream_line
    trunk = make_trunk(fixed=fixed)
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=2)
        provider.addresses.clear()
        if not fixed:
            provider.records.clear()
            trunk.target_resolver._cache.clear()
            provider.addresses["provider.example"] = "127.0.0.9"
        recovered = asyncio.Event()
        trunk.on_state_change = lambda: trunk.ready and recovered.set()
        backup.writer.close()
        await asyncio.wait_for(recovered.wait(), 2)
        assert [msg.method for msg in backup.requests] == ["REGISTER", "REGISTER"]
    finally:
        await trunk.stop()


async def test_stop_does_not_wait_for_a_silent_server(stream_line):
    make_trunk, _, backup = stream_line
    trunk = make_trunk(fixed=True)
    await trunk.start()
    assert await trunk.wait_for_registration(timeout=2)
    backup.writer.transport.pause_reading()
    try:
        async with asyncio.timeout(8):
            await trunk.stop()
    finally:
        backup.writer.transport.abort()


async def test_stream_retry_resolves_a_fixed_port_host_after_startup_failure(stream_line, provider, monkeypatch):
    monkeypatch.setattr(sip_trunk, "_REGISTER_RETRY_INITIAL", 0.1)
    make_trunk, _, backup = stream_line
    provider.addresses["provider.example"] = "127.0.0.1"
    trunk = make_trunk(fixed=True)
    try:
        await trunk.start()
        assert not await trunk.wait_for_registration(timeout=2)
        recovered = asyncio.Event()
        trunk.on_state_change = lambda: trunk.ready and recovered.set()
        provider.addresses["provider.example"] = "127.0.0.2"
        await asyncio.wait_for(recovered.wait(), 2)
        assert [msg.method for msg in backup.requests] == ["REGISTER"]
        assert provider.queries == []
    finally:
        await trunk.stop()


@pytest.mark.parametrize("close_after_reply", [False, True], ids=["keep-open", "close-after-503"])
async def test_stream_registration_exhausts_srv_once_then_retries_after_backoff(
        stream_line, monkeypatch, close_after_reply):
    monkeypatch.setattr(sip_trunk, "_REGISTER_RETRY_INITIAL", 0.1)
    make_trunk, primary, backup = stream_line
    await primary.server.start_serving()
    primary.status = backup.status = 503
    primary.close_after_reply = backup.close_after_reply = close_after_reply
    trunk = make_trunk()
    try:
        await trunk.start()
        assert not await trunk.wait_for_registration(timeout=2)
        assert trunk.status_code == 503
        assert len(primary.requests) == len(backup.requests) == 1
        failed_at = backup.arrivals.get_nowait()
        primary.status = 200
        primary.close_after_reply = False
        recovered = asyncio.Event()
        trunk.on_state_change = lambda: trunk.ready and recovered.set()
        await asyncio.wait_for(recovered.wait(), 2)
        assert len(primary.requests) == 2 and len(backup.requests) == 1
        primary.arrivals.get_nowait()
        assert primary.arrivals.get_nowait() - failed_at >= 0.1
    finally:
        await trunk.stop()


async def test_stream_peer_that_closes_every_registration_cannot_cause_a_retry_loop(stream_line, monkeypatch):
    monkeypatch.setattr(sip_trunk, "_REGISTER_RETRY_INITIAL", 0.1)
    make_trunk, _, backup = stream_line
    backup.close_after_reply = True
    trunk = make_trunk()
    writers = set()
    trunk.on_state_change = lambda: trunk.writer and writers.add(trunk.writer)
    try:
        await trunk.start()
        async with asyncio.timeout(2):
            first = await backup.arrivals.get()
            await backup.arrivals.get()
            third = await backup.arrivals.get()
        assert third - first >= 0.1
    finally:
        await trunk.stop()
    assert writers and all(writer.is_closing() for writer in writers)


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
