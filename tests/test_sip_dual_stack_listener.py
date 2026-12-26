"""One real SIP listener and registrar serving IPv4 and IPv6 concurrently."""

import asyncio
from contextlib import AsyncExitStack
import socket

import pytest

from .test_linphone_registrar_wire import _digest, _response
from .test_registrar_hardening_wire import registrar
from .voip_phase1_support import audio_format, sdp, sip_endpoint, sip_listener


def listener(owner, port=0, ipv6_host="::1"):
    async def answer(invite):
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", 44000,
            invite.send_format, invite.recv_format, remote_sdp=invite.remote_sdp,
            recv_formats=invite.recv_formats)
        return sip_listener.SipInviteResult(200, "OK", answer_sdp=body)

    async def update(previous, invite, method):
        return await answer(invite)

    return sip_endpoint.SipEndpointManager(
        host="127.0.0.1", ipv6_host=ipv6_host, port=port, local_ip="127.0.0.1",
        local_rtp_port=44000, supported_formats=[audio_format.AudioFormat(16000, frame_ms=20)],
        on_invite=answer, on_media_update=update,
        on_register=owner.handle_register, on_flow_closed=owner.remove_flow)


async def exercise(stack, host, port, transport):
    loop = asyncio.get_running_loop()
    if transport == "TCP":
        reader, writer = await asyncio.open_connection(host, port)
        stack.push_async_callback(writer.wait_closed)
        stack.callback(writer.close)
        source = writer.get_extra_info("sockname")[1]
    else:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = stack.enter_context(socket.socket(family, socket.SOCK_DGRAM))
        sock.bind((host, 0))
        sock.setblocking(False)
        source = sock.getsockname()[1]
    literal = "[::1]" if host == "::1" else host
    uri = f"sip:{literal}:{port}"
    identity = f"{transport}-{literal}-{source}"

    family = "IP6" if host == "::1" else "IP4"

    async def exchange(method, sequence, challenge="", to=""):
        target = uri if method == "REGISTER" else f"sip:desk@{literal}:{port}"
        lines = [
            f"{method} {target} SIP/2.0",
            f"Via: SIP/2.0/{transport} [2001:db8::1]:{source};branch=z9hG4bK-{transport}-{source}-{sequence};rport",
            f"From: <sip:phone@{literal}>;tag=phone", to or f"To: <sip:phone@{literal}>",
            f"Call-ID: {identity}", f"CSeq: {sequence} {method}",
            f"Contact: <sip:phone@{literal}:{source};transport={transport.lower()}>",
        ]
        if challenge:
            lines.append("Authorization: " + _digest(challenge, uri, "phone", "wire-only-password"))
        body = b""
        if method == "INVITE":
            lines.append("Content-Type: application/sdp")
            body = (f"v=0\r\no=- 1 1 IN {family} {host}\r\ns=Phone\r\nc=IN {family} {host}\r\nt=0 0\r\n"
                    "m=audio 35000 RTP/AVP 96\r\na=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n").encode()
        raw = ("\r\n".join(lines) + f"\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body
        async with asyncio.timeout(2):
            if transport == "TCP":
                writer.write(raw)
                await writer.drain()
            else:
                await loop.sock_sendto(sock, raw, (host, port))
            if method == "ACK":
                return
            while True:
                if transport == "TCP":
                    reply = await sip_listener._read_sip_stream_message(reader)
                else:
                    reply, address = await loop.sock_recvfrom(sock, 65535)
                    assert address[:2] == (host, port)
                if _response(reply)[0] >= 200:
                    break
        status, headers = _response(reply)
        assert f"[2001:db8::1]:{source};" in headers["via"]
        assert f";received={host};rport={source}" in headers["via"]
        return status, headers, reply

    status, headers, _ = await exchange("REGISTER", 1)
    assert status == 401
    assert (await exchange("REGISTER", 2, headers["www-authenticate"]))[0] == 200
    status, headers, reply = await exchange("OPTIONS", 3)
    assert status == 200
    assert f"c=IN {family} {host}\r\n".encode() in reply
    to = ""
    for sequence in (4, 5):
        status, headers, reply = await exchange("INVITE", sequence, to=to)
        assert status == 200
        assert f"@{literal}:{port}" in headers["contact"]
        assert f"c=IN {family} {host}\r\n".encode() in reply
        assert f" IN {family} {host}\r\n".encode() in reply.split(b"s=", 1)[0]
        assert b"m=audio 44000 RTP/AVP" in reply
        to = "To: " + headers["to"]
        await exchange("ACK", sequence, to=to)
    assert (await exchange("BYE", 6, to=to))[0] == 200
    return host, source, transport


async def test_four_live_flows_share_one_registrar_and_port():
    owner = registrar()
    manager = listener(owner)
    assert await manager.start()
    assert manager.ipv6_ready
    async with AsyncExitStack() as stack:
        try:
            expected = {await exercise(stack, host, manager.port, transport)
                        for host in ("::1", "127.0.0.1") for transport in ("UDP", "TCP")}
            assert {(binding.source_host, binding.source_port, binding.transport)
                    for binding in owner.registered_contacts("phone")} == expected
        finally:
            await manager.stop()
        assert not manager.ipv6_ready
        assert {binding.transport for binding in owner.registered_contacts("phone")} == {"UDP"}
    replacement = listener(owner, manager.port)
    assert await replacement.start()
    await replacement.stop()


@pytest.mark.parametrize("kind", [socket.SOCK_DGRAM, socket.SOCK_STREAM])
async def test_failed_ipv6_bind_releases_all_partial_listeners(kind):
    with socket.socket(socket.AF_INET6, kind) as blocker:
        blocker.bind(("::1", 0))
        if kind == socket.SOCK_STREAM:
            blocker.listen()
        port = blocker.getsockname()[1]
        manager = listener(registrar(), port)
        assert not await manager.start()
        assert manager.udp_server is None and manager.tcp_server is None
    replacement = listener(registrar(), port)
    assert await replacement.start()
    await replacement.stop()


async def test_missing_ipv6_interface_preserves_ipv4(caplog):
    manager = listener(registrar(), ipv6_host="2001:db8::feed")
    assert await manager.start()
    try:
        assert not manager.ipv6_ready
        assert "continuing on IPv4" in caplog.text
        async with AsyncExitStack() as stack:
            for transport in ("UDP", "TCP"):
                await exercise(stack, "127.0.0.1", manager.port, transport)
    finally:
        await manager.stop()


async def test_disabling_ipv6_releases_both_listeners_while_ipv4_serves_the_same_port():
    server = listener(registrar())
    assert await server.start()
    port = server.port
    assert server.ipv6_ready
    await server.stop()
    only_v4 = listener(registrar(), port, ipv6_host="")
    assert await only_v4.start()
    try:
        assert not only_v4.ipv6_ready
        async with AsyncExitStack() as stack:
            for kind, transport in ((socket.SOCK_STREAM, "TCP"), (socket.SOCK_DGRAM, "UDP")):
                with socket.socket(socket.AF_INET6, kind) as check:
                    check.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    check.bind(("::1", port))
                    await exercise(stack, "127.0.0.1", port, transport)
    finally:
        await only_v4.stop()
