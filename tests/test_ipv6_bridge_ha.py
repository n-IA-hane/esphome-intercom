"""Authenticated SIP calls across two address families with native HA routing."""

import asyncio
import socket

import pytest

from custom_components.voip_stack.core import sip, rtp, sdp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.configuration import config
from custom_components.voip_stack.ha.runtime.entry import sip_registrar, sip_endpoint_manager
from .test_automation_originate_ha import Phone, PHONE_PASSWORD, lab as lab, register_shared_phone

pytestmark = pytest.mark.ha


@pytest.fixture
def ipv6_config(monkeypatch):
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
    original = config.entry_transport_config
    monkeypatch.setattr(config, "entry_transport_config", lambda entry: {
        **original(entry), "sip_ipv6_address": "::1", CONF_SIP_VIDEO: True,
    })


class V6Phone(Phone):
    def respond(self, request, address, status, body=b""):
        headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        to = request.header("To")
        headers.append(("To", to if ";tag=" in to else to + ";tag=bedroom"))
        if body:
            port = self.transport.get_extra_info("sockname")[1]
            headers.extend([("Content-Type", "application/sdp"), ("Contact", f"<sip:bedroom1@[::1]:{port}>")])
            body = body.replace(b"IN IP4 127.0.0.1", b"IN IP6 ::1")
        self.transport.sendto(sip.build_response(status, "OK" if status == 200 else "Ringing", headers, body), address)


@pytest.fixture
async def dual_lab(ipv6_config, lab):
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    assert sip_endpoint_manager(lab.hass).ipv6_ready
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    await register_shared_phone(lab, 1, network=True, expires=0)
    audio = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    audio.bind(("::1", 0))
    audio.setblocking(False)
    transport, phone = await lab.hass.loop.create_datagram_endpoint(lambda: V6Phone(audio), local_addr=("::1", 0))
    previous = lab.phones[1]
    lab.phones[1] = phone

    async def collect():
        while True:
            raw = await lab.hass.loop.sock_recv(audio, 4096)
            await phone.audio.put((raw, lab.hass.loop.time()))

    collector = asyncio.create_task(collect())
    try:
        await register_shared_phone(lab, 1, network=True)
        registrar = sip_registrar(lab.hass)
        lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
        lab.runtime.directory.replace(lab.roster)
        yield lab
    finally:
        lab.phones[1] = previous
        collector.cancel()
        await asyncio.gather(collector, return_exceptions=True)
        transport.close()
        audio.close()


@pytest.mark.parametrize("source,caller_family", [(0, 0), (1, 1), (0, 1), (1, 0)])
async def test_dual_stack_call_audio_round_trip(dual_lab, source, caller_family):
    lab = dual_lab
    target = lab.phones[1 - source]
    hosts = ("127.0.0.1", "::1")
    local, remote = hosts[caller_family], hosts[1 - source]
    audio = socket.socket(socket.AF_INET6 if caller_family else socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind((local, 0))
    audio.setblocking(False)
    caller = SipCallClient(local_ip=local, local_name=f"bedroom{source}",
        username=f"bedroom{source}", password=PHONE_PASSWORD, local_sip_port=0,
        local_rtp_port=audio.getsockname()[1], supported_formats=[AudioFormat(16000, frame_ms=20)])
    try:
        result = await caller.invite(target=f"bedroom{1-source}", remote_host=local,
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        assert caller.dialog.remote_rtp_host == local
        offer = sdp.parse_sdp(target.last_request.body)
        assert offer["connection_ip"] == remote
        for seq in range(1, 6):
            for sock, host, port, pt, tone in [
                (audio, local, caller.dialog.remote_rtp_port, caller.dialog.send_format.payload_type, 27),
                (target.rtp_socket, remote, offer["media_port"], target.payload_type, 61),
            ]:
                raw = rtp.build_packet(rtp.RtpPacket(pt, seq, seq * 320, 1000 + tone, bytes([tone]) * 640))
                await lab.hass.loop.sock_sendto(sock, raw, (host, port))
            await asyncio.sleep(.02)
        async with asyncio.timeout(2):
            received, _ = await target.audio.get()
            returned = await lab.hass.loop.sock_recv(audio, 4096)
        assert set(rtp.parse_packet(received).payload) == {27}
        assert set(rtp.parse_packet(returned).payload) == {61}
        assert caller.bye()
        await asyncio.wait_for(target.bye.wait(), 2)
        async with asyncio.timeout(3):
            while lab.runtime.rtp_port_pool.snapshot().used_ports:
                await asyncio.sleep(.01)
    finally:
        await caller.close()
        audio.close()
