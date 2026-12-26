"""Outbound address selection across IPv6 and IPv4 SIP attempts."""

import asyncio
import socket
import ssl
import subprocess

import pytest

from .voip_phase1_support import audio_format, sip, sip_client, sip_resolution, sip_trunk, _load_intercom_module


@pytest.mark.skipif(not socket.has_ipv6, reason="IPv6 unavailable")
@pytest.mark.parametrize("ipv6", ["::1", ""])
async def test_direct_dual_stack_invite_uses_the_family_of_each_attempt(ipv6):
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as v4, socket.socket(
            socket.AF_INET6, socket.SOCK_DGRAM) as v6:
        v4.bind(("127.0.0.1", 0))
        port = v4.getsockname()[1]
        v6.bind(("::1", port))
        for peer in (v4, v6):
            peer.setblocking(False)

        async def addresses(*args):
            return ("::1", "127.0.0.1")

        client = sip_client.SipCallClient(local_ip="127.0.0.1", local_ipv6=ipv6,
            local_name="caller", local_sip_port=0, local_rtp_port=41000,
            supported_formats=[audio_format.AudioFormat(8000)],
            target_resolver=sip_resolution.SipServerResolver(address_query=addresses))
        client.local_contact_uri = "sip:caller@127.0.0.1:5060;transport=udp;gr=test"
        invite = asyncio.create_task(client.invite(target="phone", remote_host="phone.test",
            remote_sip_port=port, request_uri=f"sip:phone@phone.test:{port}", timeout=1))
        try:
            peers = [(v4, "127.0.0.1", "IP4")]
            if ipv6:
                peers.insert(0, (v6, "::1", "IP6"))
            for peer, host, family in peers:
                raw, source = await asyncio.wait_for(loop.sock_recvfrom(peer, 65535), 2)
                request = sip.parse_message(raw)
                assert request.method == "INVITE" and source[0] == host
                assert sip.format_host_port(host, source[1]) in request.header("Via")
                contact = sip.parse_sip_uri(request.header("Contact"))
                assert contact.host == host and ("gr", "test") in contact.params
                assert f"c=IN {family} {host}\r\n" in request.body.decode()
                assert f" IN {family} {host}\r\n" in request.body.decode().split("s=", 1)[0]
                if peer is v4:
                    response = sip.build_response(486, "Busy Here", [
                        (key, request.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq")])
                    await loop.sock_sendto(peer, response, source)
            await invite
            assert client.last_sip_status_code == 486
            if not ipv6:
                with pytest.raises(BlockingIOError):
                    v6.recv(1)
        finally:
            invite.cancel()
            await asyncio.gather(invite, return_exceptions=True)
            await client.close()


@pytest.mark.skipif(not socket.has_ipv6, reason="IPv6 unavailable")
@pytest.mark.parametrize("transport", ["udp", "tcp", "tls"])
async def test_ipv6_trunk_register_invite_and_unregister(transport, tmp_path):
    server_tls = client_tls = None
    if transport == "tls":
        # The actual AAAA target is ::1, but both handshakes must verify the
        # registrar DNS name, including the independent outbound call flow.
        cert, key = tmp_path / "test.pem", tmp_path / "test.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
            "-subj", "/CN=proxy.test", "-addext", "subjectAltName=DNS:proxy.test",
            "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(cert, key)
        key.unlink()
        client_tls = ssl.create_default_context(cafile=str(cert))
    loop = asyncio.get_running_loop()
    requests = []
    bind = _load_intercom_module("drivers.sip.trunk_signaling").reuse_registered_trunk_flow

    def reply(raw, source):
        request = sip.parse_message(raw)
        requests.append((request, source))
        if request.method == "ACK":
            return None
        headers = [(key, request.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq")]
        if request.method == "REGISTER":
            headers.append(("Expires", request.header("Expires")))
            return sip.build_response(200, "OK", headers)
        return sip.build_response(486, "Busy Here", headers)

    class Registrar(asyncio.DatagramProtocol):
        def connection_made(self, channel):
            self.channel = channel

        def datagram_received(self, raw, source):
            if response := reply(raw, source):
                self.channel.sendto(response, source)

    async def connected(reader, writer):
        try:
            while raw := await sip_trunk._read_sip_stream_message(reader, writer=writer):
                if response := reply(raw, writer.get_extra_info("peername")):
                    writer.write(response)
                    await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    if transport == "udp":
        server, _ = await loop.create_datagram_endpoint(Registrar, local_addr=("::1", 0))
        port = server.get_extra_info("sockname")[1]
    else:
        server = await asyncio.start_server(connected, "::1", 0, ssl=server_tls)
        port = server.sockets[0].getsockname()[1]

    async def addresses(*args):
        return ("::1",)

    resolver = sip_resolution.SipServerResolver(address_query=addresses)
    trunk = sip_trunk.SipTrunkClient(config=sip_trunk.SipTrunkConfig(
        enabled=True, transport=transport, server="proxy.test", port=port, domain="provider.test",
        username="line", auth_username="", password="", expires=300, options_interval=30),
        local_ip="127.0.0.1", local_ipv6="::1", local_sip_port=5060, target_resolver=resolver, tls_context=client_tls)
    client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="caller",
        local_sip_port=0, local_rtp_port=41000, signaling_transport=transport,
        supported_formats=[audio_format.AudioFormat(8000)], target_resolver=resolver, tls_context=client_tls)
    try:
        await trunk.start()
        assert await trunk.wait_for_registration(timeout=1)
        assert bind(trunk, client) == (transport == "udp")
        await client.invite(target="phone", remote_host="provider.test", remote_sip_port=5060,
                            request_uri="sip:phone@provider.test", timeout=1)
        assert client.last_sip_status_code == 486
        await client.close()
        assert not trunk._outbound_dialogs
        await trunk.stop()
        assert requests[-1][0].header("Expires") == "0"
        assert {request.method for request, _ in requests} >= {"REGISTER", "INVITE", "ACK"}
        for request, source in requests:
            assert source[0] == "::1"
            if transport == "udp":
                assert source == requests[0][1]
            assert "[::1]:" in request.header("Via")
            if request.method in {"REGISTER", "INVITE"}:
                assert "[::1]:" in request.header("Contact")
            if request.method == "INVITE":
                assert request.uri == "sip:phone@provider.test"
                assert b"c=IN IP6 ::1\r\n" in request.body
    finally:
        await client.close()
        await trunk.stop()
        server.close()
        if transport != "udp":
            await server.wait_closed()


@pytest.mark.skipif(not socket.has_ipv6, reason="IPv6 unavailable")
async def test_udp_trunk_family_change_waits_for_dialog_release():
    results = ("::1", "127.0.0.1")

    async def addresses(*args):
        return results

    trunk = sip_trunk.SipTrunkClient(config=sip_trunk.SipTrunkConfig(
        enabled=True, transport="udp", server="proxy.test", port=5060, domain="provider.test",
        username="line", auth_username="", password="", expires=300, options_interval=30),
        local_ip="127.0.0.1", local_ipv6="::1", local_sip_port=5060,
        target_resolver=sip_resolution.SipServerResolver(address_query=addresses))
    try:
        await trunk._connect_udp()
        trunk.registered = True
        original = trunk.transport
        assert trunk.open_outbound_dialog("call") is not None
        assert not await trunk._failover_registrar()
        results = ("127.0.0.1", "::1")
        await trunk._connect_udp()
        assert trunk.transport is original and not original.is_closing()
        assert trunk.active_registrar_target == ("::1", 5060)
        trunk.close_outbound_dialog("call")
        await trunk._connect_udp()
        assert original.is_closing()
        assert trunk.active_registrar_target == ("127.0.0.1", 5060)
        assert sip.parse_sip_uri(trunk.contact_uri).host == "127.0.0.1"
        assert trunk.transport.get_extra_info("socket").family == socket.AF_INET
    finally:
        trunk.registered = False
        await trunk.stop()
