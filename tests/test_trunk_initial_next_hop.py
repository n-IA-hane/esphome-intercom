"""Initial trunk transport discovery is independent of logical URI and dialog routes."""

import socket
import sys

import pytest

from .voip_phase1_support import _load_intercom_module, sip_client, sip_trunk, sip_resolution

trunk_signaling = _load_intercom_module("drivers.sip.trunk_signaling")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PMTU socket options")
@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize(("host", "level", "option"), [
    ("127.0.0.1", socket.IPPROTO_IP, 10),  # Linux IP_MTU_DISCOVER
    pytest.param("::1", socket.IPPROTO_IPV6, 23,
                 marks=pytest.mark.skipif(not socket.has_ipv6, reason="IPv6 unavailable")),
])
async def test_trunk_udp_socket_permits_ip_fragmentation(host, level, option, registered):
    trunk = sip_trunk.SipTrunkClient(config=sip_trunk.SipTrunkConfig(
        enabled=True, register=registered, transport="udp", server=host, port=5060,
        domain="fixture.test", username="line", auth_username="", password="", expires=300,
        allowed_ips=(host,), options_interval=0), local_ip=host, local_sip_port=5060)
    client = sip_client.SipCallClient(local_ip=host, local_name="Caller", local_sip_port=5060,
        local_rtp_port=41000)
    try:
        if registered:
            await trunk._connect_udp()
            trunk.registered = True
        assert trunk_signaling.reuse_registered_trunk_flow(trunk, client) is registered
        await client._select_initial_signaling_target(host, 5060)
        owner = trunk if registered else client
        assert owner.transport.get_extra_info("socket").getsockopt(level, option) == 0
    finally:
        await client.close()
        trunk.registered = False
        await trunk.stop()


@pytest.mark.parametrize("transport", ["UDP", "TCP", "TLS"])
@pytest.mark.parametrize("proxy", [False, True])
async def test_unregistered_trunk_resolves_server_or_proxy_without_resolving_called_domain(monkeypatch, transport, proxy):
    requested = []
    exchanges = []
    proxy_uri = "sip:proxy.example:5088" if proxy else ""
    class Resolver:
        async def resolve(self, uri, *, transport):
            requested.append((uri.host, uri.port, transport))
            return (sip_resolution.SipServerTarget(uri.host, uri.port, transport, ("192.0.2.10",)),)
    trunk = sip_trunk.SipTrunkClient(config=sip_trunk.SipTrunkConfig(options_interval=30,
        enabled=True, transport=transport.lower(), server="server.example", port=5099,
        domain="called.example", username="line", auth_username="", password="", expires=300,
        outbound_proxy=proxy_uri), local_ip="127.0.0.1", local_sip_port=5060)
    client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="Caller", local_sip_port=5060,
        local_rtp_port=41000, signaling_transport=transport, outbound_proxy=proxy_uri, target_resolver=Resolver())
    assert not trunk_signaling.reuse_registered_trunk_flow(trunk, client)
    async def stop_before_connect(exchange):
        exchanges.append((exchange.request_uri, exchange.endpoints))
        return False
    monkeypatch.setattr(client, "_select_next_invite_target", stop_before_connect)
    try:
        await client.invite(target="123", remote_host="called.example", remote_sip_port=5099,
            request_uri="sip:123@called.example:5099", timeout=1)
        selected = ("proxy.example", 5088) if proxy else ("server.example", 5099)
        assert requested == [(*selected, transport)]
        assert exchanges == [("sip:123@called.example:5099", (("192.0.2.10", selected[1], transport),))]
        assert client._tls_server_name == selected[0]
    finally:
        await client.close()
