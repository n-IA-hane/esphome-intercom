"""A UAS refresh applies the complete wire answer on its permanent media leg."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import replace
import socket
import struct
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.media.media_renegotiation import async_prepare_media_update
from custom_components.voip_stack.drivers.sip.sip_listener import SipInviteResult, SipUdpEndpoint
from custom_components.voip_stack.drivers.sip.sip_local_media import (
    admit_local_offer, local_offer_is_admitted, same_media_contract,
)
from .test_automation_originate_ha import lab as lab


pytestmark = pytest.mark.ha


def datagram():
    value = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    value.bind(("127.0.0.1", 0))
    value.setblocking(False)
    return value


def description(audio, control, *, frame_ms=20, events=15, rtcp=True, offered=None):
    fmt = (sdp.offered_pcm_formats(offered)[0] if offered is not None
           else sdp.RtpPcmFormat(96, "L16", 16000, 1, 20))
    dtmf = (sdp.offered_dtmf_formats(offered)[0] if offered is not None
            else sdp.RtpDtmfFormat(101, 16000, frozenset(range(16))))
    bandwidth = "" if rtcp else "b=RS:0\r\nb=RR:0\r\n"
    return ("v=0\r\no=- 81 1 IN IP4 127.0.0.1\r\ns=Independent refresh peer\r\n"
        "c=IN IP4 127.0.0.1\r\nt=0 0\r\n" + bandwidth
        + f"m=audio {audio.getsockname()[1]} RTP/AVP {fmt.payload_type} {dtmf.payload_type}\r\n"
        + f"a=rtpmap:{fmt.payload_type} {fmt.encoding}/{fmt.sample_rate}/{fmt.channels}\r\n"
        + f"a=rtpmap:{dtmf.payload_type} telephone-event/{dtmf.sample_rate}\r\n"
        + f"a=fmtp:{dtmf.payload_type} 0-{events}\r\na=ptime:{frame_ms}\r\na=maxptime:40\r\n"
        + f"a=rtcp:{control.getsockname()[1]} IN IP4 127.0.0.1\r\na=sendrecv\r\n").encode()


class IndependentPeer(asyncio.DatagramProtocol):
    def __init__(self, pairs):
        self.pairs = pairs
        self.messages = asyncio.Queue()
        self.requests = []
        self.offers = []
        self.answers = []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            self.messages.put_nowait(message)
            return
        self.requests.append(message)
        if message.method not in {"INVITE", "BYE"}:
            return
        headers = [(key, message.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq")]
        headers.append(("Contact", f"<sip:peer@127.0.0.1:{self.transport.get_extra_info('sockname')[1]}>"))
        body = b""
        if message.method == "INVITE":
            self.offers.append(message)
            stage = len(self.offers)
            assert stage <= 2, "Compensation must settle without another unbounded offer"
            audio, control = self.pairs[stage]
            body = description(audio, control, frame_ms=10 if stage == 1 else 15,
                events=11 if stage == 1 else 7, rtcp=stage == 1, offered=message.body)
            headers.append(("Content-Type", "application/sdp"))
            self.answers.append(body)
        self.transport.sendto(sip.build_response(200, "OK", headers, body), address)


async def wait_for(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.parametrize("failure", ["none", "prepare", "commit", "cancel"])
async def test_uas_refresh_and_compensation_apply_actual_contract_without_rebinding(lab, failure):
    loop = asyncio.get_running_loop()
    pairs = [(datagram(), datagram()) for _ in range(3)]
    bound = datagram()
    port = bound.getsockname()[1]
    call_id = "uas-full-refresh-" + failure
    state = SimpleNamespace(media=None, source=None)
    callbacks, publications, discards = [], [], []
    entered, release = asyncio.Event(), asyncio.Event()
    refresh = None

    async def on_invite(invite):
        invite = replace(invite, audio_rtcp_min_interval=5)
        lab.calls.upsert(call_id, state="ringing", owner="refresh_application")
        lab.calls.observe_leg(call_id, call_id, kind=LegKind.SIP, role="caller", state="ringing", sip_call_id=call_id)
        driver = lab.calls.get_session(call_id).legs[call_id].driver
        driver.bind_incoming_contract(invite)
        source = await driver.acquire_source()
        async def completed(reason):
            lab.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, reason))
        prepared = await source.prepare_application(completed)
        media = prepared.commit()
        lab.calls.attach_relay(call_id, media)
        state.media, state.source = media, source
        return SipInviteResult(200, "OK", answer_sdp=driver.source_answer_sdp(media, local_ip="127.0.0.1"),
            media_contract=invite)

    async def on_terminated(identity, reason):
        await lab.calls.request_termination(identity, legacy_intent_from(TerminationIntent, reason))

    async def prepare(previous, candidate, method):
        session = lab.calls.get_session(call_id)
        assert method == "LOCAL_OFFER" and session.video_intent_lock.locked()
        assert local_offer_is_admitted(session)
        result = await async_prepare_media_update(lab.hass, "127.0.0.1", previous, candidate, method)
        assert isinstance(result, SipInviteResult) and result.status == 200
        # This is the complete answer already received from the independent
        # peer. Settling it must retain that exact contract, without composing
        # another answer or negotiating it again as an incoming remote offer.
        assert not result.answer_sdp
        assert same_media_contract(result.media_contract, candidate)
        callbacks.append(candidate)
        original_commit, original_rollback = result.commit, result.rollback

        async def rollback():
            discards.append(candidate)
            await original_rollback()

        async def commit():
            if len(callbacks) == 1 and failure == "commit":
                raise RuntimeError("Injected accepted application failure")
            await original_commit()
            publications.append(candidate)

        if len(callbacks) == 1:
            if failure == "prepare":
                await rollback()
                return SipInviteResult(488, "Injected local refusal")
            if failure == "cancel":
                entered.set()
                await release.wait()
        return replace(result, commit=commit, rollback=rollback)

    async def acquire_local_offer(wire_id):
        return await admit_local_offer(lab.calls.get_session(lab.calls.resolve_session_id(wire_id)))

    prepare.local_offer_admission = acquire_local_offer

    owner = SipUdpEndpoint(local_ip="127.0.0.1", local_sip_port=port,
        local_rtp_port=40000, supported_formats=[AudioFormat(16000)],
        on_invite=on_invite, on_terminated=on_terminated,
        on_media_update=prepare)
    transport, _ = await loop.create_datagram_endpoint(lambda: owner, sock=bound)
    peer_transport, peer = await loop.create_datagram_endpoint(lambda: IndependentPeer(pairs),
        local_addr=("127.0.0.1", 0))
    peer_port = peer_transport.get_extra_info("sockname")[1]
    headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{peer_port};branch=z9hG4bK-initial;rport"),
        ("From", "<sip:peer@127.0.0.1>;tag=peer"), ("To", "<sip:application@127.0.0.1>"),
        ("Call-ID", call_id), ("CSeq", "1 INVITE"),
        ("Contact", f"<sip:peer@127.0.0.1:{peer_port}>"), ("Content-Type", "application/sdp")]
    try:
        peer_transport.sendto(sip.build_request("INVITE", f"sip:application@127.0.0.1:{port}",
            headers, description(*pairs[0])), ("127.0.0.1", port))
        async with asyncio.timeout(3):
            while True:
                answer = await peer.messages.get()
                if int(answer.status_code or 0) >= 200:
                    break
        assert answer.status_code == 200
        ack = [(key, answer.header(key)) for key in ("Via", "From", "To", "Call-ID")]
        ack.append(("CSeq", "1 ACK"))
        peer_transport.sendto(sip.build_request("ACK", f"sip:application@127.0.0.1:{port}", ack),
            ("127.0.0.1", port))
        await wait_for(lambda: call_id in owner.active_dialogs)
        lab.calls.upsert(call_id, state="in_call", owner="refresh_application")
        lab.calls.observe_leg(call_id, call_id, kind=LegKind.SIP, role="caller", state="in_call")
        active = owner.active_dialogs[call_id]
        previous = active.invite
        session = lab.calls.get_session(call_id)
        leg = state.media.audio_leg
        identity = (leg, leg.sender, leg.stream, leg.stream.rtp_transport, leg.stream.rtcp_transport,
            leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease)
        received = []
        remove_pcm = leg.receiver.add_pcm_observer(lambda pcm, fmt: received.append((pcm, fmt)))
        await session.video_intent_lock.acquire()
        refresh = asyncio.create_task(owner._send_session_refresh(call_id, active, "INVITE"))
        await asyncio.sleep(.03)
        assert not peer.offers and not refresh.done()
        assert not local_offer_is_admitted(session)
        session.video_intent_lock.release()
        if failure == "cancel":
            await asyncio.wait_for(entered.wait(), 3)
            refresh.cancel()
            await asyncio.sleep(0)
            assert not refresh.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(refresh, 3)
        else:
            result = await asyncio.wait_for(refresh, 3)
            assert (result is not None and result.status_code == 200) if failure == "none" else result is None
        accepted = active.invite
        stage = 1 if failure == "none" else 2
        assert len(peer.offers) == len(callbacks) == stage
        assert accepted is callbacks[-1] and accepted is not previous
        assert publications == [accepted]
        assert len(discards) == (0 if failure == "none" else 1)
        assert active.prepared_video_reinvite is None and not active.local_offer_in_progress
        assert not session.video_intent_lock.locked() and not local_offer_is_admitted(session)
        assert not any(request.method == "BYE" for request in peer.requests)
        assert leg.contract.send_format == accepted.send_format
        assert leg.contract.recv_format == accepted.recv_format
        assert leg.contract.remote_rtp_port == accepted.remote_rtp_port == pairs[stage][0].getsockname()[1]
        assert leg.contract.remote_audio_rtcp_port == pairs[stage][1].getsockname()[1]
        # A third packet duration differs from both the original 20 ms and
        # the failed accepted 10 ms revision, within the offered limit.
        assert leg.contract.send_format.frame_ms == (10 if stage == 1 else 15)
        assert leg.contract.audio_rtcp_allowed is (stage == 1)
        assert leg.contract.send_dtmf_formats == accepted.send_dtmf_formats
        assert leg.contract.recv_dtmf_formats == accepted.recv_dtmf_formats
        assert accepted.send_dtmf_formats[0].events == frozenset(range(12 if stage == 1 else 8))
        assert (leg, leg.sender, leg.stream, leg.stream.rtp_transport, leg.stream.rtcp_transport,
            leg.stream.rtp_socket.fileno(), leg.stream.rtcp_socket.fileno(), leg.stream.lease) == identity
        assert not identity[-1].released
        # Both directions use the actual newly accepted remote RTP address.
        remove_pcm()
        remove_pcm = leg.receiver.add_pcm_observer(lambda pcm, fmt: received.append((pcm, fmt)))
        receive_format = accepted.recv_format
        samples = receive_format.audio_format.nominal_frame_samples
        for sequence in (30, 31):
            payload = struct.pack(f"!{samples}h", *([2134] * samples))
            raw = rtp.build_packet(rtp.RtpPacket(receive_format.payload_type, sequence,
                sequence * samples, 0x4433, payload))
            await loop.sock_sendto(pairs[stage][0], raw, ("127.0.0.1", leg.local_port))
        await wait_for(lambda: bool(received))
        assert any(struct.unpack(f"<{len(pcm)//2}h", pcm)[-1] == 2134 for pcm, _fmt in received)
        send_format = accepted.send_format
        pcm = struct.pack(f"<{send_format.audio_format.nominal_frame_samples}h",
            *([-3210] * send_format.audio_format.nominal_frame_samples))
        leg.send_pcm(pcm, send_format.audio_format)
        async with asyncio.timeout(3):
            while True:
                raw, _address = await loop.sock_recvfrom(pairs[stage][0], 65535)
                packet = rtp.parse_packet(raw)
                if packet.payload and struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)[-1] == -3210:
                    break
        assert packet.payload_type == send_format.payload_type
        assert leg.rtcp.remote_port == pairs[stage][1].getsockname()[1]
        assert leg.rtcp.reporting_allowed is (stage == 1)
        leg.rtcp.send_report()
        if stage == 1:
            report, _address = await asyncio.wait_for(loop.sock_recvfrom(pairs[stage][1], 4096), 2)
            assert report[1] in {200, 201}
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(loop.sock_recvfrom(pairs[stage][1], 4096), .03)
        remove_pcm()
    finally:
        release.set()
        if refresh is not None and not refresh.done():
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
        if call_id in owner.active_dialogs:
            await owner._terminate_dialog(call_id, "test_done")
        transport.close()
        await owner.wait_closed()
        peer_transport.close()
        for pair in pairs:
            for value in pair:
                value.close()
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
