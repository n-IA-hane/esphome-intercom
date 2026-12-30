"""Both external legs must open their own media path before a forwarded call can speak."""

import asyncio
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
import re
import struct

import pytest

from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip import trunk_media
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_trunk import _UdpBinding
from custom_components.voip_stack.ha.runtime.entry import sip_trunks
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy

from .sip_peer_sockets import bind_media_pair
from .test_automation_originate_ha import assert_call_resources_released
from .test_media_stun import _Server, _response
from .test_mobile_forwarding_ha import book_lab as book_lab, lab as lab, link, trunks as trunks
from .test_queue_call_ha import wait_for_bridge
from .test_trunk_local_port_wire_ha import LOOPBACK, provider as provider

pytestmark = pytest.mark.ha
_MAPPED_HOST = "198.51.100.23"
_REGISTERED = ("45.50.60.70", 41023)
_DID = "00990088"


@asynccontextmanager
async def _incoming_call(provider, fixed_port, *, rtcp=False):
    # Both dialogs share the provider's signaling address. The inbound
    # caller and the dialed mobile have separate, independently gated RTP.
    audio, control = bind_media_pair()
    with audio, control:
        target = (LOOPBACK, fixed_port)
        caller = SipCallClient(local_ip=LOOPBACK, local_name="Provider", local_uri_user="555",
            local_sip_port=provider.transport.get_extra_info("sockname")[1],
            local_rtp_port=audio.getsockname()[1], audio_rtcp_min_interval=5 if rtcp else 0,
            supported_formats=[AudioFormat(16000, frame_ms=20)])
        caller.use_reused_signaling_flow(send=lambda raw: provider.transport.sendto(raw, target),
            responses=provider.responses, close=lambda: None)
        try:
            result = await caller.invite(target=_DID, remote_host=target[0], remote_sip_port=target[1], timeout=3)
            if result == "ringing":
                result = await caller.wait_for_final(timeout=3)
            assert result == "in_call"
            yield caller, audio
        finally:
            try:
                await caller.terminate(timeout=1)
            finally:
                await caller.close()


async def _starter(peer, expected):
    """The provider should see plain silence in its negotiated format."""
    sock, address, pt = peer
    try:
        async with asyncio.timeout(1 if expected else .25):
            data, sender = await asyncio.get_running_loop().sock_recvfrom(sock, 4096)
    except TimeoutError:
        assert not expected, "No datagram reached the provider from the announced RTP socket"
        return None
    assert expected and sender[:2] == address
    packet = rtp.parse_packet(data)
    assert packet.payload_type == pt and packet.payload == bytes(640)
    return packet


async def _duplex(peers):
    """Exercise the UDP bridge with different 20 ms L16 audio in each direction."""
    loop = asyncio.get_running_loop()
    payloads = (struct.pack("!h", 1200) * 320, struct.pack("!h", -2400) * 320)
    for frame in range(12):
        for side, (sock, address, pt) in enumerate(peers):
            packet = rtp.RtpPacket(pt, 100 + frame, 32000 + 320 * frame, 900 + side, payloads[side])
            await loop.sock_sendto(sock, rtp.build_packet(packet), address)
        await asyncio.sleep(.02)

    async def hear(sock, address, payload):
        async with asyncio.timeout(2):
            while True:
                data, source = await loop.sock_recvfrom(sock, 4096)
                assert source[:2] == address
                if len(data) >= 12 and data[0] >> 6 == 2 and rtp.parse_packet(data).payload == payload:
                    return

    await asyncio.gather(*(hear(sock, address, payloads[1 - side])
                           for side, (sock, address, _) in enumerate(peers)))


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("inbound", "outbound", "outbound_line"), [
    ("nat", "nat", "home"), ("nat", "nat", "work"), ("nat", "direct", "work"),
    ("direct", "nat", "work"), ("direct", "direct", "work"), ("lan", "lan", "work"),
    ("manual", "manual", "work"), ("lan", "lan", "home"),
    ("registration", "rtcp_loss", "work"), ("rtcp_loss", "registration", "work"),
    ("registration", "rtp_loss", "work"),
])
async def test_offline_extension_forwards_did_to_mobile_on_registered_line(
    trunks, book_lab, provider, monkeypatch, inbound, outbound, outbound_line, caplog,
):
    runtime = book_lab.runtime
    _, person = link(book_lab, "bedroom0")
    runtime.trunk_configs["home"].update(trunk_inbound_default_target="bedroom1",
        trunk_did_exceptions=[{"number": _DID, "destination": "bedroom0"}])
    runtime.endpoints.update("bedroom0", availability="offline", policy=PhonePolicy.from_data({
        "unavailable": {"kind": "mobile", "target": person.numbers[1].number_id},
        "outbound_trunk_id": outbound_line,
    }))
    lines = sip_trunks(trunks.hass)
    incoming, outgoing = lines["home"], lines[outbound_line]
    before = runtime.directory.snapshot()
    # Keep the actual SIP, STUN and media sockets on loopback. The independent
    # STUN responder records the local side of each advertised translation.
    mappings = {}
    lost = next((name for name in (inbound, outbound) if name.endswith("_loss")), "")

    def reply(server, data, source):
        if lost and source[1] % 2 == int(lost == "rtcp_loss"):
            return
        port = mappings.setdefault(source[1], 18011 + 12 * len(mappings))
        server.transport.sendto(_response(data, ip=_MAPPED_HOST, port=port), source)

    if inbound != "lan":
        monkeypatch.setattr(trunk_media, "needs_media_discovery", lambda host: True)
    stun = _Server(reply)
    transport, _ = await trunks.hass.loop.create_datagram_endpoint(lambda: stun, local_addr=(LOOPBACK, 0))
    try:
        for path, client in ((inbound, incoming), (outbound, outgoing)):
            monkeypatch.setattr(client, "media_stun_urls", lambda: (stun.uri,))
            if path == "registration":
                monkeypatch.setattr(client, "media_stun_urls", lambda: ())
            if path in {"registration", "rtp_loss"}:
                # The registration has a different egress from the media pair.
                monkeypatch.setattr(client, "_udp_binding", _UdpBinding(
                    client.transport, client.active_registrar_target, client.contact_uri, _REGISTERED))
                assert client.public_signaling_address == _REGISTERED
            if path in {"direct", "manual"}:
                monkeypatch.setattr(client, "config", replace(client.config, media_nat_mode=path,
                    outbound_media_address=_MAPPED_HOST if path == "manual" else ""))

        async with _incoming_call(provider, incoming.config.fixed_sip_port, rtcp=bool(lost)) as (caller, audio):
            session = await wait_for_bridge(trunks, caller.dialog_ids.call_id)
            assert session.routing_origin.inbound_trunk_id == "home"
            assert session.metadata["called_number"] == _DID
            assert not any(phone.invites for phone in trunks.phones)
            (invite, source), = [(msg, addr) for msg, addr in provider.wire if msg.method == "INVITE"]
            assert source[1] == outgoing.config.fixed_sip_port
            call_id = caller.dialog_ids.call_id
            assert invite.header("Call-ID") != call_id
            answer = next(msg for msg, _ in provider.wire if msg.status_code == 200 and msg.body
                          and msg.header("Call-ID") == call_id)
            assert f"m=audio {caller.dialog.remote_rtp_port} ".encode() in answer.body
            assert f"c=IN IP4 {caller.dialog.remote_rtp_host}".encode() in answer.body
            assert sip.parse_sip_uri(invite.uri).user == "+393331234567"
            offered = int(re.search(rb"m=audio (\d+)", invite.body)[1])
            hosts = {"manual": _MAPPED_HOST, "nat": _MAPPED_HOST,
                     "rtp_loss": _MAPPED_HOST, "rtcp_loss": _MAPPED_HOST, "registration": _REGISTERED[0]}
            assert caller.dialog.remote_rtp_host == hosts.get(inbound, LOOPBACK)
            assert f"c=IN IP4 {hosts.get(outbound, LOOPBACK)}".encode() in invite.body
            reverse = {mapped: local for local, mapped in mappings.items()}
            assert bool(stun.requests) == (bool(lost) or "nat" in (inbound, outbound))
            if lost:
                missing = "audio_rtcp" if lost == "rtcp_loss" else "audio"
                assert f"STUN failed for {missing} |" in caplog.text
                assert "STUN failed for audio, audio_rtcp" in caplog.text
            peers, expected = [], []
            for path, sock, port, pt, body in (
                (inbound, audio, caller.dialog.remote_rtp_port, caller.dialog.send_format.payload_type, answer.body),
                (outbound, provider.rtp_socket, offered, provider.payload_type, invite.body),
            ):
                translated = path in {"nat", "rtcp_loss"}
                if not translated:
                    assert port not in mappings
                address = (LOOPBACK, reverse[port] if translated else port)
                if lost:
                    assert LOOPBACK.encode() not in body
                    control = address[1] + 1
                    assert f"a=rtcp:{mappings.get(control, control)} IN IP4 {hosts[path]}".encode() in body
                peers.append((sock, address, pt))
                expected.append(path in hosts)
            assert peers[0][1] != peers[1][1]
            assert session.legs[call_id].media.audio.local_port == peers[0][1][1]
            destination = next(leg for leg in session.legs.values()
                               if leg.dialog and leg.dialog.dialog_ids.call_id == invite.header("Call-ID"))
            assert destination.media.audio.local_port == peers[1][1][1]
            # A translated leg only admits inbound traffic after sending
            # to the matching peer from the socket that STUN identified.
            starters = await asyncio.gather(*(_starter(peer, active)
                for peer, active in zip(peers, expected, strict=True)))
            if inbound == outbound == "nat":
                # Drop the initial frame on both sides. A second one must
                # come from the same RTP senders without waiting for input.
                retries = await asyncio.gather(*(_starter(peer, True) for peer in peers))
                for first, retry in zip(starters, retries, strict=True):
                    assert retry.ssrc == first.ssrc
                    assert (retry.sequence - first.sequence) & 0xFFFF == 1
                    assert (retry.timestamp - first.timestamp) & 0xFFFFFFFF == 320
            with ExitStack() as ports:
                if incoming is outgoing and inbound == "nat":
                    # The carrier sends from two new ports on the same host.
                    # Each dialog must learn its own return path from valid RTP.
                    for side, (_, address, pt) in enumerate(peers):
                        media, control = bind_media_pair()
                        ports.enter_context(control)
                        peers[side] = (ports.enter_context(media), address, pt)
                await _duplex(peers)

        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(trunks)
        assert runtime.directory.snapshot() == before
        assert all(client.ready and not client._outbound_dialogs for client in (incoming, outgoing))
        assert not runtime.rtp_port_pool.snapshot().used_ports
    finally:
        transport.close()
        await stun.closed
