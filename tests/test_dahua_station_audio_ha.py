"""A door station that offers PCMU first but speaks PCM/16000 hears its own codec."""

import asyncio
import math
import re
import struct

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.ha.directory.entries import merge_registered_entries
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_automation_originate_ha import assert_call_resources_released, register_shared_phone
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge, wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]

PCMU = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
PCM = sdp.RtpPcmFormat(97, "PCM", 16000, 1, 20)
L16 = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)


def _offer(port):
    """The audio offer of a VTO4202F (issue 206), which names no packet time."""
    return ("v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Door\r\nc=IN IP4 127.0.0.2\r\nt=0 0\r\n"
            f"m=audio {port} RTP/AVP 0 97 101\r\na=rtpmap:97 PCM/16000\r\na=rtpmap:0 PCMU/8000\r\n"
            "a=rtpmap:101 telephone-event/8000\r\na=sendrecv\r\n")


def _tone(index, amplitude=6000):
    return struct.pack("<320h", *(round(amplitude * math.sin(2 * math.pi * 1000 * n / 16000))
                                  for n in range(index * 320, (index + 1) * 320)))


async def _converse(lab, audio, station, phone, speaks, packets=40):
    """Speak on both phones and return the RTP packets played at the door."""
    heard = []
    station_port = station.dialog.remote_rtp_port
    phone_port = int(re.search(rb"m=audio (\d+)", phone.invites[-1].body)[1])
    for index in range(packets):
        payload, clock = (_tone(index), 320) if speaks.payload_type else (bytes([0xFF]) * 160, 160)
        header = struct.pack("!BBHII", 0x80, speaks.payload_type, index + 1, index * clock, 77)
        audio.sendto(header + payload, ("127.0.0.1", station_port))
        phone.rtp_socket.sendto(rtp.build_packet(rtp.RtpPacket(phone.payload_type, 100 + index,
            32000 + index * 320, 88, struct.pack("!320h", *([2400] * 320)))), ("127.0.0.1", phone_port))
        try:
            async with asyncio.timeout(.02):
                while True:
                    raw = await lab.hass.loop.sock_recv(audio, 2048)
                    if len(raw) >= 12 and raw[0] >> 6 == 2 and raw[1] & 127 in {0, 97}:
                        heard.append(rtp.parse_packet(raw))
        except TimeoutError:
            pass
    return heard


@pytest.mark.parametrize("agent,speaks,expected", [
    ("Dahua UAC/2.0", PCM, PCM),
    ("Dahua UAC/2.0", PCMU, PCMU),
    # Any other phone keeps hearing the codec chosen by the negotiation.
    ("Desk phone", PCMU, PCMU),
    ("Desk phone", L16, PCMU),
])
@pytest.mark.parametrize("target", ["bedroom1", "Door phones"])
async def test_station_hears_the_phone_in_the_codec_it_speaks(
    queue_lab, monkeypatch, agent, speaks, expected, target,
):
    lab = queue_lab
    phone = lab.phones[1]
    lab.phones[0].auto_answer = False
    lab.roster.append(RosterEntry("Door phones", metadata={
        "group_type": "ring", "members": ["bedroom0", "bedroom1"], "step_timeout": 15}))
    lab.runtime.directory.replace(lab.roster)
    wideband = PCM if agent.startswith("Dahua") else L16
    station, audio = await lab.caller(include_dahua_pcm=wideband is PCM,
        supported_send_rtp_formats=(PCMU, wideband), supported_recv_rtp_formats=(PCMU, wideband))
    if wideband is PCM:
        monkeypatch.setattr(station, "_render_initial_offer", lambda _plan: _offer(audio.getsockname()[1]))
    send = station._send_raw

    async def identify(raw, host, port, **options):
        request = sip.parse_message(raw)
        if request.method == "INVITE":
            headers = [(name, value) for name, value in request.headers
                       if name.casefold() not in {"user-agent", "content-length"}]
            raw = sip.build_request("INVITE", request.uri, [*headers, ("User-Agent", agent)], request.body)
        return await send(raw, host, port, **options)

    monkeypatch.setattr(station, "_send_raw", identify)
    try:
        status = await station.invite(target=target, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if status == "ringing":
            status = await station.wait_for_final(timeout=3)
        assert status == "in_call", (status, station.last_sip_status_code)
        session = await wait_for_bridge(lab, station.dialog_ids.call_id)
        heard = await _converse(lab, audio, station, phone, speaks)
        assert len(heard) > 20
        played = heard[len(heard) // 2:]
        assert {packet.payload_type for packet in played} == {expected.payload_type}
        assert {len(packet.payload) for packet in played} == {160 if expected is PCMU else 640}
        if expected is PCM:
            # The station reads signed little-endian samples: the phone's voice
            # must arrive at its real level, not byte-swapped.
            assert all(abs(sample - 2400) <= 2 for packet in played
                       for sample in struct.unpack("<320h", packet.payload))
        relay = lab.calls.resource_for(session.call_id, "relay")
        assert relay.left_media.encoder.fmt.encoding == expected.encoding
    finally:
        await station.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("agent,speaks,expected", [
    ("Dahua UAC/2.0", "PCM", "PCM"), ("Dahua UAC/2.0", "PCMU", "PCMU"), ("Desk phone", "PCMU", "L16"),
])
async def test_registered_station_is_called_in_the_codec_it_speaks(
    queue_lab, monkeypatch, agent, speaks, expected,
):
    """The door stayed silent when HA sent PCMU to a station speaking PCM (issue 115)."""
    lab = queue_lab
    station = lab.phones[0]
    chosen = {}

    def answer():
        offer = station.last_request
        number = {encoding: int(found[1]) for encoding in ("PCM", "L16")
                  if (found := re.search(rb"a=rtpmap:(\d+) %s/16000(?:/1)?\r" % encoding.encode(), offer.body))}
        wideband = "PCM" if "PCM" in number else "L16"
        assert wideband == ("PCM" if is_station else "L16")
        chosen.update(PCMU=0, wideband=number[wideband])
        station.respond(offer, station.remote, 200, (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Door\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {station.rtp_socket.getsockname()[1]} RTP/AVP 0 {chosen['wideband']}\r\n"
            f"a=rtpmap:{chosen['wideband']} {wideband}/16000\r\na=rtpmap:0 PCMU/8000\r\na=sendrecv\r\n").encode())

    monkeypatch.setattr(station, "answer", answer)
    is_station = agent.startswith("Dahua")
    if is_station:
        station.capabilities = b""  # The reported station describes no codec in OPTIONS.
    await register_shared_phone(lab, 0, network=not is_station, user_agent=agent)
    registrar = integration_services(lab.hass).get("registrar")
    lab.roster[:] = merge_registered_entries(
        [row for row in lab.roster if row.metadata.get("endpoint_id") != "bedroom0"],
        registrar.registered_roster_entries(), lab.runtime.endpoints)
    lab.runtime.directory.replace(lab.roster)
    caller, audio = await lab.caller()
    try:
        status = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if status == "ringing":
            status = await caller.wait_for_final(timeout=3)
        assert status == "in_call", (status, caller.last_sip_status_code)
        await wait_for_bridge(lab, caller.dialog_ids.call_id)
        port = int(re.search(rb"m=audio (\d+)", station.invites[-1].body)[1])
        voice = struct.pack("!320h", *([2400] * 320))
        for index in range(40):
            wide = speaks != "PCMU"
            station.rtp_socket.sendto(rtp.build_packet(rtp.RtpPacket(
                chosen["wideband"] if wide else 0, index + 1, index * (320 if wide else 160), 77,
                _tone(index) if wide else bytes([0xFF]) * 160)), ("127.0.0.1", port))
            audio.sendto(rtp.build_packet(rtp.RtpPacket(caller.dialog.send_format.payload_type,
                index + 1, index * 320, 88, voice)), ("127.0.0.1", caller.dialog.remote_rtp_port))
            await asyncio.sleep(.02)
        heard = []
        while not station.audio.empty():
            raw, _address = station.audio.get_nowait()
            if len(raw) >= 12 and raw[0] >> 6 == 2 and raw[1] & 127 in chosen.values():
                heard.append(rtp.parse_packet(raw))
        assert len(heard) > 20
        played = heard[len(heard) // 2:]
        assert {packet.payload_type for packet in played} == {0 if expected == "PCMU" else chosen["wideband"]}
        if speaks == "PCM":
            assert all(abs(sample - 2400) <= 2 for packet in played
                       for sample in struct.unpack("<320h", packet.payload))
    finally:
        await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)

