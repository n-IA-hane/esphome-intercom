"""Anonymous registered UDP peers exercise both sides of the production B2BUA."""

import asyncio
import audioop
from dataclasses import dataclass, replace
from itertools import product
import struct

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from custom_components.voip_stack.ha.sip.capabilities import async_probe
from .support.sip_invite_auth import send_authenticated_invite
from .test_automation_originate_ha import (
    PHONE_PASSWORD, assert_call_resources_released, lab as lab, refresh_shared_phone,
)

pytestmark = pytest.mark.ha


@dataclass(frozen=True)
class PhoneAudio:
    """One microphone and the ordered mono formats accepted by the speaker."""

    tx_rate: int
    transmit_ms: int
    rx_rate: int
    ptime: int
    maxptime: int
    fallback: tuple[int, ...] = ()

    @property
    def rates(self):
        return tuple(dict.fromkeys((self.rx_rate, self.tx_rate, *self.fallback)))

    def description(self, port, payloads):
        rows = ["v=0", "o=- 1 1 IN IP4 127.0.0.1", "s=-", "c=IN IP4 127.0.0.1", "t=0 0",
                f"m=audio {port} RTP/AVP " + " ".join(str(payloads[rate]) for rate in self.rates)]
        for rate in self.rates:
            codec = "PCMA" if rate == 8000 else "L16"
            rows.append(f"a=rtpmap:{payloads[rate]} {codec}/{rate}/1")
        rows.extend((f"a=ptime:{self.ptime}", f"a=maxptime:{self.maxptime}", "a=sendrecv", ""))
        return "\r\n".join(rows).encode()


# The full-duplex ESP uses 16 kHz/20 ms TX and prefers 48 kHz/10 ms RX.
# SDP signals receive timing. The test microphones send their own real quantum.
NATIVE = PhoneAudio(16000, 20, 48000, 10, 10)
LINEAR = [PhoneAudio(rate, ms, rate, ms, ms) for rate, ms in product((16000, 48000), (10, 20))]
LANDLINE = PhoneAudio(8000, 20, 8000, 20, 20)
FLEXIBLE = PhoneAudio(48000, 10, 48000, 10, 20, (16000,))
CASES = [*product([NATIVE, *LINEAR], repeat=2), (NATIVE, LANDLINE), (LANDLINE, NATIVE),
         (NATIVE, FLEXIBLE), (FLEXIBLE, NATIVE), (FLEXIBLE, FLEXIBLE)]
PAYLOADS = {8000: 8, 16000: 110, 48000: 111}


def peer_id(profile):
    if profile == NATIVE:
        return "mic16-20-speaker48-10"
    if profile == FLEXIBLE:
        return "48k-10-with-16k-fallback"
    return f"{profile.rx_rate // 1000}k-{profile.ptime}"


def mappings(body):
    return {fmt.sample_rate: fmt.payload_type for fmt in sdp.offered_pcm_formats(body)
            if fmt.channels == 1 and fmt.encoding == ("PCMA" if fmt.sample_rate == 8000 else "L16")}


async def exchange(source, microphone, source_sdp, sink, speaker, sink_sdp, level):
    """Check actual clock, payload mapping, packet size, timing and received PCM."""
    source_map, sink_map = mappings(source_sdp), mappings(sink_sdp)
    assert microphone.tx_rate in source_map
    assert speaker.rx_rate in sink_map
    remote = sdp.parse_sdp(source_sdp)
    assert not remote["maxptime"] or microphone.transmit_ms <= remote["maxptime"]
    destination = ("127.0.0.1", remote["media_port"])
    samples = microphone.tx_rate * microphone.transmit_ms // 1000
    payload = struct.pack("!h", level) * samples
    if microphone.tx_rate == 8000:
        payload = audioop.lin2alaw(struct.pack("<h", level) * samples, 2)
    # A peer can send 1920-byte L16/48k/20ms frames. The PBX must repacketize
    # these before sending, preserving all samples and the 48 kHz clock.
    loop = asyncio.get_running_loop()
    for seq in range(80 // microphone.transmit_ms):
        header = struct.pack("!BBHII", 0x80, source_map[microphone.tx_rate], seq, seq * samples, 9100 + level)
        await loop.sock_sendto(source.rtp_socket, header + payload, destination)

    received = 0
    last = None
    last_samples = 0
    async with asyncio.timeout(2):
        while received < speaker.rx_rate * 80 // 1000:
            raw, _ = await sink.audio.get()
            packet = rtp.parse_packet(raw)
            assert packet.payload_type == sink_map[speaker.rx_rate]
            assert 0 < len(packet.payload) <= 1200
            if speaker.rx_rate == 8000:
                pcm = audioop.alaw2lin(packet.payload, 2)
                values = struct.unpack(f"<{len(pcm) // 2}h", pcm)
            else:
                values = struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)
            assert len(values) * 1000 <= speaker.maxptime * speaker.rx_rate
            if speaker.rx_rate == 48000:
                assert len(values) == 480
            elif speaker.rx_rate == 16000:
                assert len(values) in {160, 320}
            if last:
                assert packet.ssrc == last.ssrc
                assert packet.sequence == (last.sequence + 1) & 0xFFFF
                assert packet.timestamp == (last.timestamp + last_samples) & 0xFFFFFFFF
                assert max(abs(value - level) for value in values) < abs(level) / 12
            received += len(values)
            last, last_samples = packet, len(values)
    assert received == speaker.rx_rate * 80 // 1000


async def busy_refresh(lab, target, monkeypatch):
    """A temporary busy reply during a call must not change accepted media."""
    binding, = sip_registrar(lab.hass).registered_contacts("bedroom1")
    deadline = binding.capability_valid_until
    original = target.datagram_received
    requests = []

    def busy(raw, address):
        msg = sip.parse_message(raw)
        if msg.method == "OPTIONS":
            requests.append(msg)
            target.respond(msg, address, 486)
        else:
            original(raw, address)

    with monkeypatch.context() as patch:
        patch.setattr(target, "datagram_received", busy)
        binding.capability_probe_due = True
        await async_probe(lab.hass, "bedroom1", binding.capability_generation)
    assert requests
    assert binding.capabilities_fresh and binding.capability_valid_until == deadline


@pytest.mark.parametrize("left,right", CASES, ids=peer_id)
async def test_anonymous_audio_bridge(lab, monkeypatch, left, right):
    caller, target = lab.phones
    for index, profile in enumerate((left, right)):
        row = await refresh_shared_phone(lab, index, capabilities=profile.description(0, PAYLOADS))
        assert not row.sip_contacts.media.user_agent

    responses = asyncio.Queue()
    receive = caller.datagram_received

    def capture(raw, address):
        msg = sip.parse_message(raw)
        if msg.is_response:
            responses.put_nowait((msg, address))
        else:
            receive(raw, address)

    monkeypatch.setattr(caller, "datagram_received", capture)
    target.auto_answer = False
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    local = str(sip.SipUri("bedroom0", *caller.transport.get_extra_info("sockname")))
    remote = str(sip.SipUri("bedroom1", *listener))
    ids = sip.SipDialogIds(call_id=sip.make_call_id("audio"), local_tag=sip.make_tag())
    headers = sip.dialog_headers(request_uri=remote, local_uri=local, remote_uri=remote,
        contact_uri=local, dialog=ids, method="INVITE", content_type="application/sdp")
    offer = left.description(caller.rtp_socket.getsockname()[1], PAYLOADS)
    signed = await send_authenticated_invite(caller.transport, listener,
        sip.build_request("INVITE", remote, headers, offer), responses.get, "bedroom0", PHONE_PASSWORD)
    assert not signed.header("User-Agent")
    await asyncio.wait_for(target.invited.wait(), 3)
    outgoing = target.last_request
    offered = mappings(outgoing.body)
    assert set(right.rates) <= offered.keys(), outgoing.body
    answer = right.description(target.rtp_socket.getsockname()[1], offered)
    target.respond(outgoing, target.remote, 200, answer)
    async with asyncio.timeout(3):
        while True:
            final, _ = await responses.get()
            if final.status_code >= 200:
                break
    assert final.status_code == 200
    assert mappings(final.body) == {rate: PAYLOADS[rate] for rate in left.rates}, final.body
    ids = replace(ids, cseq=sip.parse_cseq(signed.header("CSeq")).number,
                  remote_tag=sip.extract_tag(final.header("To")), branch=sip.make_branch())
    uri = sip.name_addr_uri(final.header("Contact"))
    ack = sip.dialog_headers(request_uri=uri, local_uri=local, remote_uri=remote,
        contact_uri=local, dialog=ids, method="ACK")
    caller.transport.sendto(sip.build_request("ACK", uri, ack), listener)
    session = lab.calls.get_session(ids.call_id)
    try:
        await exchange(caller, left, final.body, target, right, outgoing.body, 2000)
        if left == right == NATIVE:
            await busy_refresh(lab, target, monkeypatch)
        await exchange(target, right, outgoing.body, caller, left, final.body, -3000)
    finally:
        target.remote_hangup()
        await asyncio.wait_for(session.terminated.wait(), 3)
    assert_call_resources_released(lab)
