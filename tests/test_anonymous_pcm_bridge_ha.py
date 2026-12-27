"""Anonymous registered UDP peers exercise both sides of the production B2BUA."""

import asyncio
import audioop
from dataclasses import dataclass, replace
from itertools import product
import struct
import time

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
from custom_components.voip_stack.ha.sip import invite_router
from .support.sip_invite_auth import send_authenticated_invite
from .test_automation_originate_ha import (
    PHONE_PASSWORD, assert_call_resources_released, lab as lab, refresh_shared_phone, register_shared_phone,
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


async def register_pair(lab, left, right):
    for index, profile in enumerate((left, right)):
        row = await refresh_shared_phone(lab, index, capabilities=profile.description(0, PAYLOADS))
        assert not row.sip_contacts.media.user_agent


async def call(lab, monkeypatch, left, right, *, reverse=False, during_call=None):
    source, destination = (1, 0) if reverse else (0, 1)
    caller, target = lab.phones[source], lab.phones[destination]
    username = f"bedroom{source}"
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
    local = str(sip.SipUri(username, *caller.transport.get_extra_info("sockname")))
    remote = str(sip.SipUri(f"bedroom{destination}", *listener))
    ids = sip.SipDialogIds(call_id=sip.make_call_id("audio"), local_tag=sip.make_tag())
    headers = sip.dialog_headers(request_uri=remote, local_uri=local, remote_uri=remote,
        contact_uri=local, dialog=ids, method="INVITE", content_type="application/sdp")
    offer = left.description(caller.rtp_socket.getsockname()[1], PAYLOADS)
    signed = await send_authenticated_invite(caller.transport, listener,
        sip.build_request("INVITE", remote, headers, offer), responses.get, username, PHONE_PASSWORD)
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
        if during_call is not None:
            await during_call()
        await exchange(target, right, outgoing.body, caller, left, final.body, -3000)
    finally:
        target.remote_hangup()
        await asyncio.wait_for(session.terminated.wait(), 3)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("left,right", CASES, ids=peer_id)
async def test_anonymous_audio_bridge(lab, monkeypatch, left, right):
    await register_pair(lab, left, right)
    await call(lab, monkeypatch, left, right)


@pytest.mark.parametrize("second_line", [False, True], ids=["single-line", "shared-udp-socket"])
async def test_busy_options_expire_and_recover_before_reverse_call(lab, monkeypatch, second_line):
    """The first caller is the next destination, without a new REGISTER."""
    await register_pair(lab, NATIVE, NATIVE)
    # Use the current registered Contacts on both calls, not the lab's static roster.
    monkeypatch.setattr(invite_router, "_roster_from_peers", roster_from_peers)
    registrar = sip_registrar(lab.hass)
    caller = lab.phones[0]
    if second_line:
        registrar.update_accounts([*registrar.accounts.values(), SipAccount("bedroom2", "Second", PHONE_PASSWORD)])
        await register_shared_phone(lab, 2, network=True, peer=caller)
        sibling, = registrar.registered_contacts("bedroom2")
        sibling_observation = sibling.capability_observation_id
        assert sibling.capabilities_fresh
    binding, = registrar.registered_contacts("bedroom0")
    previous = binding.capability_observation_id
    original = caller.datagram_received
    replies = []
    requests = []

    def respond(raw, address):
        msg = sip.parse_message(raw)
        if msg.method == "OPTIONS":
            requests.append((sip.parse_sip_uri(msg.uri).user, caller.bye.is_set()))
            if len(replies) < 2:
                replies.append(486)
                caller.respond(msg, address, 486)
                return
            replies.append(200)
        original(raw, address)

    monkeypatch.setattr(caller, "datagram_received", respond)

    async def expire_while_busy():
        # Shorten just the observation lifetime. Let the production registrar
        # timer issue both requests and process the two real 486 replies.
        now = time.monotonic()
        deadline = binding.capability_valid_until = now + 1
        binding.capability_refresh_at = now + .05
        lab.runtime.services.get("registrar_expiry").reschedule()
        async with asyncio.timeout(3):
            while not replies or lab.runtime.capability_probes:
                await asyncio.sleep(.01)
            assert replies == [486]
            assert binding.capabilities_fresh and binding.capability_valid_until == deadline
            while len(replies) < 2 or lab.runtime.capability_probes:
                await asyncio.sleep(.01)
        assert replies == [486, 486]
        assert not binding.capabilities_fresh and binding.capabilities is None
        assert lab.calls.sessions

    with monkeypatch.context() as patch:
        await call(lab, patch, NATIVE, NATIVE, during_call=expire_while_busy)
    async with asyncio.timeout(3):
        while not binding.capabilities_fresh:
            await asyncio.sleep(.01)
    assert replies == [486, 486, 200]
    assert requests == [("bedroom0", False), ("bedroom0", False), ("bedroom0", True)]
    assert binding.capability_observation_id != previous
    assert registrar.registered_contacts("bedroom0")[0] is binding
    await call(lab, monkeypatch, NATIVE, NATIVE, reverse=True)
    if second_line:
        assert registrar.registered_contacts("bedroom2")[0] is sibling
        assert sibling.capabilities_fresh and sibling.capability_observation_id == sibling_observation


async def test_two_calls_from_one_udp_phone_get_one_challenge_each(lab, monkeypatch):
    """A client may restart its count at one on each fresh challenge."""
    from functools import partial
    from .support import sip_invite_auth

    await register_pair(lab, NATIVE, NATIVE)
    monkeypatch.setattr(sip_invite_auth, "build_digest_authorization",
                        partial(sip_invite_auth.build_digest_authorization, cnonce="fixed", nonce_count=1))
    original = sip_invite_auth.authenticated_invite_retry
    challenges = []

    def observe(request, response, *args):
        challenges.append((request.header("Call-ID"), response.header("WWW-Authenticate")))
        return original(request, response, *args)

    monkeypatch.setattr(sip_invite_auth, "authenticated_invite_retry", observe)
    for _ in range(2):
        lab.phones[1].invited.clear()
        with monkeypatch.context() as patch:
            await call(lab, patch, NATIVE, NATIVE)
    assert len(challenges) == 2
    assert challenges[0][0] != challenges[1][0]
    assert challenges[0][1] != challenges[1][1]
    assert all("stale=true" not in challenge for _, challenge in challenges)
