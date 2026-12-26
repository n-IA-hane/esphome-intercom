"""Restored datagram phones need fresh codec discovery after listener restart."""

import asyncio
import socket

import pytest

from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from .test_automation_originate_ha import PHONE_PASSWORD, lab as lab

pytestmark = pytest.mark.ha


async def test_restored_phone_rediscovers_linear_pcm_without_new_register(lab):
    phone = lab.phones[1]
    former, = sip_registrar(lab.hass).registered_contacts("bedroom1")
    assert former.capabilities_fresh
    before = len([req for req in phone.requests if req.method == "OPTIONS"])
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    try:
        binding, = sip_registrar(lab.hass).registered_contacts("bedroom1")
        assert binding.registered_at == former.registered_at
        assert binding.capability_generation != former.capability_generation
        registrar = sip_registrar(lab.hass)
        lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
        lab.runtime.directory.replace(lab.roster)
        await first_call(lab, phone)
        assert binding.capabilities_fresh
        assert any(token.startswith("L16/16000/") for token in binding.capabilities["sip_audio_rx_formats"])
        assert len([req for req in phone.requests if req.method == "OPTIONS"]) == before + 1
    finally:
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)


async def first_call(lab, phone):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        client = SipCallClient(local_ip="127.0.0.1", local_name="Caller", username="bedroom0",
            password=PHONE_PASSWORD, local_sip_port=0, local_rtp_port=sock.getsockname()[1],
            supported_formats=[AudioFormat(16000, frame_ms=20)])
        try:
            status = await client.invite(target="bedroom1", remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
            if status == "ringing":
                status = await client.wait_for_final(timeout=3)
            assert status == "in_call"
            offer = sdp.parse_sdp(phone.last_request.body)
            assert b"L16/16000" in phone.last_request.body
            for seq in range(1, 6):
                for source, port, pt, level in (
                    (sock, client.dialog.remote_rtp_port, client.dialog.send_format.payload_type, 27),
                    (phone.rtp_socket, offer["media_port"], phone.payload_type, 61),
                ):
                    raw = rtp.build_packet(rtp.RtpPacket(pt, seq, seq * 320, 1000 + level, bytes([level]) * 640))
                    await lab.hass.loop.sock_sendto(source, raw, ("127.0.0.1", port))
                await asyncio.sleep(.02)
            async with asyncio.timeout(2):
                received, _ = await phone.audio.get()
                returned = await lab.hass.loop.sock_recv(sock, 4096)
            assert set(rtp.parse_packet(received).payload) == {27}
            assert set(rtp.parse_packet(returned).payload) == {61}
            assert client.bye()
            await asyncio.wait_for(phone.bye.wait(), 2)
            async with asyncio.timeout(2):
                while lab.calls.sessions or lab.runtime.rtp_port_pool.snapshot().used_ports:
                    await asyncio.sleep(.01)
        finally:
            await client.close()
