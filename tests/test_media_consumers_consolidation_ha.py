"""Native receive owners preserve source admission and conference call lifetimes."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_pcm import PcmFrameConverter as PcmFrameConverter
from custom_components.voip_stack.drivers.ws.audio_ws_frames import BrowserAudioReceiver
from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
from custom_components.voip_stack.apps.conference.room import ConferenceLeg, CONFERENCE_FORMAT
from custom_components.voip_stack.ha.composition.conference import ConferenceRoom, conference_manager
from custom_components.voip_stack.ha.composition.conference_ringing import ConferenceRingRuntime, async_ring_conference_members
from custom_components.voip_stack.pbx.call.session import CallSession, SessionHandoff
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
from custom_components.voip_stack.drivers.sip.application_source import application_source_from_client
from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
from custom_components.voip_stack.drivers.sip.audio_contract import source_dtmf_formats
from custom_components.voip_stack.ha.media.local_application import LocalCallApplication
from custom_components.voip_stack.pbx.call.application_receipt import ApplicationCommitReceipt
from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDialog
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from tests.test_automation_originate_ha import lab as lab
from tests.test_sip_capabilities_ha import register_peer, wait_until
from tests.test_trunk_calls_ha import trunks as trunks
from .permanent_media_support import make_memory_audio_leg

pytestmark = pytest.mark.ha

FORMAT = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20, max_frame_ms=20)


def test_dialog_events_use_the_negotiated_contract_including_empty_and_legacy_primary():
    dialog = SipDialog(target="member", remote_host="192.0.2.2", remote_sip_port=5060,
        remote_rtp_host="192.0.2.2", remote_rtp_port=40000, local_rtp_port=42000,
        call_id="event-contract", local_uri="sip:ha@192.0.2.1", remote_uri="sip:member@192.0.2.2",
        send_format=FORMAT, recv_format=FORMAT)
    assert not hasattr(dialog, "remote_sdp")
    assert source_dtmf_formats(dialog) == ()
    primary = sdp.RtpDtmfFormat(110, 16000)
    legacy = replace(dialog, dtmf_payload_type=110, dtmf_clock_rate=16000)
    assert source_dtmf_formats(legacy) == (primary,)
    alternate = sdp.RtpDtmfFormat(111, 48000)
    accepted = replace(legacy, recv_dtmf_formats=(alternate, primary))
    assert source_dtmf_formats(accepted) == (primary, alternate)


def packet(sequence, *, ssrc=7, value=100, payload_type=96):
    return struct.pack("!BBHII", 0x80, payload_type, sequence, sequence * 320, ssrc) + struct.pack("!320h", *([value] * 320))


def test_browser_receiver_admits_new_source_after_probation_and_decodes_each_packet_once():
    receiver = RtpAudioReceiver(FORMAT)
    incoming = BrowserAudioReceiver("192.0.2.2", 40000)
    session = SimpleNamespace(call_id="browser", recv_format=FORMAT,
        remote_rtp_host="192.0.2.2", signaling_host="192.0.2.2", local_audio_direction="recvonly")
    counters = dict.fromkeys(("drop_addr", "drop_payload_type", "drop_direction", "drop_payload_size", "rtp_rx", "rtp_rx_bytes"), 0)
    observed = []
    receiver.add_pcm_observer(lambda pcm, audio: observed.append((pcm, audio)))

    def receive(raw, port=40000, host="192.0.2.2"):
        return incoming.decode(raw, (host, port), session, decoder=receiver,
            encoder=SimpleNamespace(follow_received=lambda _fmt: False), dtmf_decoder=None,
            dtmf_send_lock=asyncio.Lock(), counters=counters)

    try:
        assert receive(packet(0), host="192.0.2.99") is None
        assert receiver.source_ssrc is None
        assert receive(packet(0)) is not None
        assert receive(packet(0)) is None
        assert receive(packet(10, ssrc=8), port=41000) is None
        assert incoming.ssrc == 7 and incoming.remote_port == 40000
        assert receive(packet(11, ssrc=8, value=500), port=41000) is not None
        assert incoming.ssrc == 8 and incoming.remote_port == 41000
        assert receive(packet(1)) is None
        assert len(observed) == counters["rtp_rx"] == 2
        assert all(audio.sample_rate == 16000 for _pcm, audio in observed)
    finally:
        receiver.close()


async def test_local_application_receiver_keeps_native_observers_and_new_source_proof():
    contract = LocalAudioContract("application", "192.0.2.2", 40000, FORMAT, FORMAT,
                                  local_audio_direction="recvonly")
    audio = make_memory_audio_leg(contract)
    media = bind_local_call_media(
        None, invite=contract, port=audio, reservation=None,
        session_id=contract.call_id, leg_id=contract.call_id, on_complete=AsyncMock(),
    )
    media._attachment = audio.connect_pcm(media, media._receive_pcm,
        on_discontinuity=media._drain_rx)
    media._accepting_input = True
    observed = []
    media.decoder.add_pcm_observer(lambda pcm, audio: observed.append((pcm, audio)))
    try:
        audio.stream.receive(packet(0), ("192.0.2.99", 40000))
        assert media.remote_ssrc is None and media.decoder.source_ssrc is None
        audio.stream.receive(packet(0), ("192.0.2.2", 40000))
        audio.stream.receive(packet(0), ("192.0.2.2", 40001))
        assert media.remote_rtp_port == 40000
        assert media.counters["drop_sequence"] == 1  # Exact duplicate.
        audio.stream.receive(packet(10, ssrc=8), ("192.0.2.2", 41000))
        assert media.remote_ssrc == 7
        assert media.counters["drop_sequence"] == 2  # New-source probation.
        audio.stream.receive(packet(11, ssrc=8, value=500), ("192.0.2.2", 41000))
        assert media.remote_ssrc == 8 and media.remote_rtp_port == 41000
        audio.stream.receive(packet(1), ("192.0.2.2", 40000))
        assert len(observed) == media.counters["rtp_rx"] == 2
        assert media.counters["drop_sequence"] == 3  # Retired source is not revived by one packet.
    finally:
        await media.stop()
        await audio.close()


async def test_conference_receiver_changes_source_without_joining_old_partial_pcm():
    room = ConferenceRoom(SimpleNamespace(), name="Room", local_ip="192.0.2.1")
    audio = make_memory_audio_leg(LocalAudioContract("member", "192.0.2.2", 40000, FORMAT, FORMAT))
    leg = ConferenceLeg(call_id="member", caller="Member", role="manual",
        media=audio, control=CallSession("member", generation=1).control)
    room.legs["member"] = leg
    leg.attachment = audio.connect_pcm(leg, lambda pcm, _fmt: room._receive_pcm(leg, pcm),
        pcm_format=CONFERENCE_FORMAT, on_discontinuity=lambda: room._clear_input(leg))
    try:
        audio.stream.receive(packet(0), ("192.0.2.2", 40000))
        audio.stream.receive(packet(0), ("192.0.2.2", 40000))
        audio.stream.receive(packet(10, ssrc=8), ("192.0.2.2", 41000))
        assert audio.receiver.source_ssrc == 7
        audio.stream.receive(packet(11, ssrc=8, value=500), ("192.0.2.2", 41000))
        assert audio.receiver.source_ssrc == 8 and leg.media.remote_port == 41000
        assert leg.rx_packets == 2 and len(leg.in_fifo) == 1
        assert set(struct.unpack("<320h", leg.in_fifo[0])) == {500}
    finally:
        await audio.close()


class IndependentSipPeer(asyncio.DatagramProtocol):
    def __init__(self):
        self.queue = asyncio.Queue()
        self.messages = asyncio.Queue()
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        message = sip.parse_message(data)
        if message.is_response:
            self.messages.put_nowait((message, address))
        elif message.method == "OPTIONS":
            self.answer(message, address, 405)
        else:
            self.queue.put_nowait((message, address))

    async def receive(self, method):
        async with asyncio.timeout(5):
            while True:
                message, address = await self.queue.get()
                if message.method == method:
                    return message, address

    def answer(self, request, address, status, *, body=b""):
        port = self.transport.get_extra_info("sockname")[1]
        headers = [("Via", value) for value in request.header_values("Via")]
        headers += [("From", request.header("From")),
            ("To", request.header("To") if ";tag=" in request.header("To") else request.header("To") + ";tag=peer"),
            ("Call-ID", request.header("Call-ID")), ("CSeq", request.header("CSeq")),
            ("Contact", f"<sip:member@127.0.0.1:{port}>")]
        if body:
            headers.append(("Content-Type", "application/sdp"))
        self.transport.sendto(sip.build_response(status, "Response", headers, body), address)


@pytest.fixture
async def join_browser(trunks):
    from custom_components.voip_stack.ha.media.document import create_browser_application_source
    from .browser_document_test_inputs import connect_browser
    from .document_media_test_inputs import connected_document

    async with AsyncExitStack() as documents:
        async def join(manager, room, call_id):
            endpoint_id = f"browser:{call_id}"
            endpoint = trunks.runtime.endpoints.register(PhoneEndpoint(endpoint_id=endpoint_id,
                name=call_id, kind=EndpointKind.BROWSER, device_id=endpoint_id))
            document_id = f"conference-document-{call_id}"
            connect_browser(trunks.runtime, endpoint_id, document_id=document_id)
            session = trunks.calls.upsert(call_id, state="connecting", owner="router",
                caller=call_id, callee=room.name, source_endpoint_id=endpoint_id)
            assert trunks.calls.claim_endpoint(call_id, endpoint_id, role="source")
            source = create_browser_application_source(trunks.hass, session, endpoint, document_id)
            document = await documents.enter_async_context(connected_document(trunks, endpoint_id,
                document_id, call_id=call_id))
            result = await manager.join_participation(room.name, session, source.leg.driver,
                caller=call_id)
            assert result.application is session.control.application
            assert room.legs[call_id].media is document.media.frame_audio
            assert session.answer_committed
            return session

        yield join


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("hangup_target", ["owner", "member"])
async def test_caller_hangup_cancels_pending_conference_invite_and_cleans_late_2xx(trunks, join_browser, hangup_target):
    lab = trunks
    manager = conference_manager(lab.hass, local_ip="127.0.0.1")
    room = ConferenceRoom(lab.hass, name="Pending room", local_ip="127.0.0.1")
    manager.rooms[room.name] = room
    for call_id in ("conference-owner", "conference-resident"):
        await join_browser(manager, room, call_id)
    owner = lab.calls.get_session("conference-owner")
    resident = lab.calls.get_session("conference-resident")
    transport, peer = await asyncio.get_running_loop().create_datagram_endpoint(
        IndependentSipPeer, local_addr=("127.0.0.1", 0))
    fmt = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20, max_frame_ms=20)
    ports = reserve_rtp_ports(lab.hass, count=1)
    ports.bind_audio_sockets(ports=(ports.ports[0],))
    client = SipCallClient(local_ip="127.0.0.1", local_name="Room", local_sip_port=0,
        local_rtp_port=ports.ports[0], media_reservation=ports, supported_send_formats=[fmt.audio_format],
        supported_recv_formats=[fmt.audio_format], supported_send_rtp_formats=(fmt,),
        supported_recv_rtp_formats=(fmt,))
    uri = sip.parse_sip_uri(f"sip:member@127.0.0.1:{transport.get_extra_info('sockname')[1]}")
    endpoint = lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="sip:conference-member",
        name="Pending member", kind=EndpointKind.SIP_ACCOUNT, username="member"))
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("member", endpoint.name, "fixture-only")])
    await register_peer(lab, peer, username="member", call_id="conference-member-registration")
    await wait_until(lambda: lab.runtime.endpoints.require(endpoint.endpoint_id).availability.value == "available")
    assert registrar.registered_contacts("member")[0].contact_uri == str(uri)
    attempt = OutboundLeg("Pending member", uri, client, ports, endpoint_id=endpoint.endpoint_id)
    runtime = ConferenceRingRuntime(lab.hass, {}, "127.0.0.1", lambda *_args: (),
                                    lambda **_kwargs: attempt)
    task = owner.create_task(async_ring_conference_members(runtime, room_name=room.name,
        caller="Owner", source_host="192.0.2.1", entry=RosterEntry("room",
        metadata={"ring_members": ["Pending member"]}), peers=[], roster_entries=[],
        owner_call_id=owner.call_id), name="conference_ringing")
    termination = None
    try:
        invite, address = await peer.receive("INVITE")
        peer.answer(invite, address, 180)
        departing = owner if hangup_target == "owner" else lab.calls.get_session(lab.calls.resolve_session_id(client.dialog_ids.call_id))
        termination = asyncio.create_task(departing.terminate(TerminationIntent(TerminalReason.REMOTE_HANGUP)))
        cancel, address = await peer.receive("CANCEL")
        peer.answer(cancel, address, 200)
        answer = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Member\r\nc=IN IP4 127.0.0.1\r\n"
                  "t=0 0\r\nm=audio 40000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000/1\r\n"
                  "a=ptime:20\r\na=maxptime:20\r\na=sendrecv\r\n").encode()
        peer.answer(invite, address, 200, body=answer)
        ack, _address = await peer.receive("ACK")
        bye, address = await peer.receive("BYE")
        peer.answer(bye, address, 200)
        await asyncio.wait_for(termination, 5)
        if hangup_target == "member":
            await asyncio.wait_for(task, 5)
        assert ack.header("Call-ID") == bye.header("Call-ID") == invite.header("Call-ID")
        assert task.done() and not owner.tasks
        expected = {resident.call_id} | ({owner.call_id} if hangup_target == "member" else set())
        assert resident.live and not room._closed and set(room.legs) == expected
        assert owner.live is (hangup_target == "member")
        assert lab.calls.get_session(lab.calls.resolve_session_id(client.dialog_ids.call_id)) is None or not lab.calls.get_session(lab.calls.resolve_session_id(client.dialog_ids.call_id)).live
        assert ports.released
    finally:
        if termination is not None and not termination.done():
            termination.cancel()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, *(tuple([termination]) if termination is not None else ()), return_exceptions=True)
        await client.close()
        await register_peer(lab, peer, username="member", call_id="conference-member-registration", cseq=3, expires=0)
        ports.release()
        transport.close()
        await manager.close(reason=TerminalReason.COMPLETED)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("member_retirement", [None, "terminated", "replaced", "handoff"])
async def test_answered_conference_member_moves_to_its_own_session_lifetime(trunks, join_browser, monkeypatch, member_retirement):
    lab = trunks
    manager = conference_manager(lab.hass, local_ip="127.0.0.1")
    room = ConferenceRoom(lab.hass, name="Answered room", local_ip="127.0.0.1")
    manager.rooms[room.name] = room
    owner = await join_browser(manager, room, "joined-owner")
    media_started, resume = asyncio.Event(), asyncio.Event()
    if member_retirement is not None:
        start = AudioMediaLeg.start
        async def pause_before_commit(media, **kwargs):
            await start(media, **kwargs)
            if not media_started.is_set():
                media_started.set()
                await resume.wait()
        monkeypatch.setattr(AudioMediaLeg, "start", pause_before_commit)
    transport, peer = await asyncio.get_running_loop().create_datagram_endpoint(
        IndependentSipPeer, local_addr=("127.0.0.1", 0))
    ports = reserve_rtp_ports(lab.hass, count=1)
    ports.bind_audio_sockets(ports=(ports.ports[0],))
    fmt = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20, max_frame_ms=20)
    client = SipCallClient(local_ip="127.0.0.1", local_name="Room", local_sip_port=0,
        local_rtp_port=ports.ports[0], media_reservation=ports, supported_send_formats=[fmt.audio_format],
        supported_recv_formats=[fmt.audio_format], supported_send_rtp_formats=(fmt,),
        supported_recv_rtp_formats=(fmt,))
    uri = sip.parse_sip_uri(f"sip:member@127.0.0.1:{transport.get_extra_info('sockname')[1]}")
    endpoint = lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="sip:conference-member",
        name="Answered member", kind=EndpointKind.SIP_ACCOUNT, username="member"))
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("member", endpoint.name, "fixture-only")])
    await register_peer(lab, peer, username="member", call_id="conference-member-registration")
    await wait_until(lambda: lab.runtime.endpoints.require(endpoint.endpoint_id).availability.value == "available")
    assert registrar.registered_contacts("member")[0].contact_uri == str(uri)
    attempt = OutboundLeg("Answered member", uri, client, ports, endpoint_id=endpoint.endpoint_id)
    runtime = ConferenceRingRuntime(lab.hass, {}, "127.0.0.1", lambda *_args: (),
                                    lambda **_kwargs: attempt)
    ringing = owner.create_task(async_ring_conference_members(runtime, room_name=room.name,
        caller="Owner", source_host="192.0.2.1", entry=RosterEntry("room",
        metadata={"ring_members": ["Answered member"]}), peers=[], roster_entries=[],
        owner_call_id=owner.call_id), name="conference_ringing")
    cleanup = None
    try:
        invite, address = await peer.receive("INVITE")
        answer = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Member\r\nc=IN IP4 127.0.0.1\r\n"
                  "t=0 0\r\nm=audio 40000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000/1\r\n"
                  "a=ptime:20\r\na=maxptime:20\r\na=sendrecv\r\n").encode()
        peer.answer(invite, address, 200, body=answer)
        await peer.receive("ACK")
        if member_retirement is not None:
            await asyncio.wait_for(media_started.wait(), 2)
            old_member = lab.calls.get_session(lab.calls.resolve_session_id(client.dialog_ids.call_id))
            if member_retirement == "handoff":
                media = client.audio_media
                identity = (media, media.sender, media.receiver, media.encoder,
                    media.stream.rtp_socket.fileno(), media.stream.rtcp_socket.fileno(), media.stream.lease)
                source = application_source_from_client(client, call_id=old_member.call_id,
                    caller=old_member.caller, target=old_member.callee)
                consumer = bind_local_call_media(
                    lab.hass, invite=source, port=media, reservation=None,
                    session_id=source.call_id, leg_id=source.call_id, on_complete=AsyncMock(),
                )
                await consumer.prepare()
                application = LocalCallApplication(lab.hass, old_member, source,
                    RosterEntry("New application"), "127.0.0.1", source_client=client)
                with SessionHandoff(lab.calls, old_member):
                    old_member.add_resource(application.resource_name, application,
                        lambda _reason: consumer.stop())
                    old_member.control.bind_application(application)
                    application.publish_media(consumer)
                    consumer.commit()
                    application.commit_receipt = ApplicationCommitReceipt.capture(old_member,
                        application, media=consumer)
                resume.set()
                await asyncio.wait_for(ringing, 2)
                assert old_member.live and old_member.control.application is application
                assert client.dialog is not None and media.attachment.owner is consumer
                assert media.attachment.current and application.commit_receipt.current
                assert old_member.call_id not in room.legs
                assert (media, media.sender, media.receiver, media.encoder,
                    media.stream.rtp_socket.fileno(), media.stream.rtcp_socket.fileno(), media.stream.lease) == identity
                assert owner.live and not room._closed and set(room.legs) == {owner.call_id}
                terminate = asyncio.create_task(old_member.terminate(TerminationIntent(TerminalReason.LOCAL_HANGUP)))
                bye, address = await peer.receive("BYE")
                peer.answer(bye, address, 200)
                await asyncio.wait_for(terminate, 5)
                assert media.closed and media.stream.lease.released and ports.released
                cleanup = asyncio.create_task(manager.close(reason=TerminalReason.COMPLETED))
                await cleanup
                return
            terminate = asyncio.create_task(old_member.terminate(TerminationIntent(TerminalReason.LOCAL_HANGUP)))
            bye, address = await peer.receive("BYE")
            peer.answer(bye, address, 200)
            await asyncio.wait_for(terminate, 5)
            assert lab.calls.get_session(old_member.call_id) is None
            successor = (lab.calls.upsert(old_member.call_id, state="ringing", owner="router")
                if member_retirement == "replaced" else None)
            resume.set()
            await asyncio.wait_for(ringing, 2)
            assert lab.calls.get_session(old_member.call_id) is successor
            assert successor is None or (successor.live and successor.generation != old_member.generation)
            assert owner.live and not room._closed and set(room.legs) == {owner.call_id}
            assert client.audio_media.closed and client.audio_media.stream.lease.released and ports.released
            cleanup = asyncio.create_task(manager.close(reason=TerminalReason.COMPLETED))
            await cleanup
            return
        await asyncio.wait_for(ringing, 2)
        member = lab.calls.get_session(lab.calls.resolve_session_id(client.dialog_ids.call_id))
        assert member is not None and member.live
        driver = member.legs[client.dialog_ids.call_id].driver
        assert member.named_tasks[driver.lifetime_name] is driver.lifetime_task
        assert not driver.lifetime_task.done()
        audio = lab.calls.get_leg_media(member.call_id, client.dialog_ids.call_id).audio
        identity = (audio, audio.sender, audio.receiver, audio.encoder, audio.stream.rtp_socket.fileno(),
            audio.stream.rtcp_socket.fileno(), audio.stream.lease)
        await owner.terminate(TerminationIntent(TerminalReason.REMOTE_HANGUP))
        assert member.live and client.dialog is not None
        assert not room._closed and set(room.legs) == {member.call_id}
        assert ports.released and not audio.stream.lease.released
        assert (audio, audio.sender, audio.receiver, audio.encoder, audio.stream.rtp_socket.fileno(),
            audio.stream.rtcp_socket.fileno(), audio.stream.lease) == identity
        cleanup = asyncio.create_task(manager.close(reason=TerminalReason.LOCAL_HANGUP))
        bye, address = await peer.receive("BYE")
        peer.answer(bye, address, 200)
        await asyncio.wait_for(cleanup, 5)
        assert ports.released
        assert audio.closed and audio.stream.lease.released
    finally:
        resume.set()
        if not ringing.done():
            ringing.cancel()
        if cleanup is None:
            cleanup = asyncio.create_task(manager.close(reason=TerminalReason.COMPLETED))
            try:
                bye, address = await peer.receive("BYE")
                peer.answer(bye, address, 200)
            except TimeoutError:
                pass
        await asyncio.gather(ringing, cleanup, return_exceptions=True)
        await client.close()
        await register_peer(lab, peer, username="member", call_id="conference-member-registration", cseq=3, expires=0)
        ports.release()
        transport.close()


async def test_local_receiver_one_shot_delivers_the_last_packet_without_future_rtp():
    contract = LocalAudioContract("tail", "192.0.2.2", 40000, FORMAT, FORMAT,
                                  local_audio_direction="recvonly")
    audio = make_memory_audio_leg(contract)
    media = bind_local_call_media(
        None, invite=contract, port=audio, reservation=None,
        session_id=contract.call_id, leg_id=contract.call_id, on_complete=AsyncMock(),
    )
    media._attachment = audio.connect_pcm(media, media._receive_pcm,
        on_discontinuity=media._drain_rx)
    media._accepting_input = True
    native = []
    media.decoder.add_pcm_observer(lambda pcm, _format: native.append(pcm))
    try:
        audio.stream.receive(packet(0), ("192.0.2.2", 40000))
        assert await asyncio.wait_for(media.rx_queue.get(), .5) == struct.pack("<320h", *([100] * 320))
        audio.stream.receive(packet(2, value=500), ("192.0.2.2", 40000))
        assert media.decoder.pending_reorder_deadline is not None
        tail = await asyncio.wait_for(media.rx_queue.get(), .5)
        assert set(struct.unpack("<320h", tail)) == {500}
        assert media.decoder.pending_reorder_deadline is None
        assert len(native) == media.counters["rtp_rx"] == 2
    finally:
        await media.stop()
        await audio.close()
