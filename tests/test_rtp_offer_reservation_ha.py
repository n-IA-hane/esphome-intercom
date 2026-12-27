"""Immediate peer RTP is retained by one existing bridge socket owner."""

from tests.terminal_test_inputs import legacy_intent_from
import asyncio
import errno
import re
import socket
import struct

import pytest
from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sip_transaction import SIP_TIMER_F
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from tests.test_queue_call_ha import queue_lab as queue_lab
from tests.test_automation_originate_ha import assert_call_resources_released
from tests.test_trunk_calls_ha import sip_test_account, lab as lab, trunks as trunks

pytestmark = pytest.mark.ha

@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_bridge_retains_first_rtp_after_ack_before_media_commit(trunks, monkeypatch):
    """The current offer must own real sockets while its relay commit yields."""
    from custom_components.voip_stack.ha.composition.routing.forward_group import ForwardGroup

    lab = trunks
    target = lab.phones[0]
    lab.runtime.endpoints.update("bedroom0", availability="available")
    commit_entered, release_commit, first_sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = {}
    from custom_components.voip_stack.drivers.sip import media_stream
    from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver
    decoded, received = [], []
    original_decoder = RtpAudioReceiver.__init__
    original_packet = media_stream._MediaProtocol.datagram_received

    def initialize(decoder, *args, **kwargs):
        decoded.append(decoder)
        original_decoder(decoder, *args, **kwargs)

    def packet_received(protocol, raw, address):
        if raw == observed.get("first_packet"):
            received.append(raw)
        original_packet(protocol, raw, address)

    monkeypatch.setattr(RtpAudioReceiver, "__init__", initialize)
    monkeypatch.setattr(media_stream._MediaProtocol, "datagram_received", packet_received)
    original_commit = ForwardGroup.adopt_winner

    async def delayed_commit(group, winner):
        observed["reservation"] = winner.ports
        source = group.operation.source.driver.media_source().audio_leg
        observed["source_stream"] = source.stream
        commit_entered.set()
        await release_commit.wait()
        return await original_commit(group, winner)

    monkeypatch.setattr(ForwardGroup, "adopt_winner", delayed_commit)
    source_payload = struct.pack("!160h", *([2345] * 160))
    original_receive = target.datagram_received

    def receive(raw, address):
        request = sip.parse_message(raw)
        if request.method == "INVITE":
            port = int(re.search(rb"m=audio (\d+)", request.body)[1])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                try:
                    probe.bind(("0.0.0.0", port))
                except OSError:
                    observed["port_reserved_on_offer"] = True
                else:
                    observed["port_reserved_on_offer"] = False
        original_receive(raw, address)
        if request.method == "ACK" and not first_sent.is_set():
            offer = target.last_request
            observed["offered_port"] = int(re.search(rb"m=audio (\d+)", offer.body)[1])
            observed["target_call_id"] = offer.header("Call-ID")
            packet = rtp.build_packet(rtp.RtpPacket(target.payload_type, 46567, 1600, 902, source_payload))
            observed["first_packet"] = packet
            target.rtp_socket.sendto(packet, ("127.0.0.1", observed["offered_port"]))
            first_sent.set()

    monkeypatch.setattr(target, "datagram_received", receive)
    # Linux reports the real ICMP port-unreachable on the sender's error queue.
    # No synthetic ICMP or production admission/forwarding result is injected.
    ip_recverr = getattr(socket, "IP_RECVERR", 11)
    original_recverr = target.rtp_socket.getsockopt(socket.IPPROTO_IP, ip_recverr)
    target.rtp_socket.setsockopt(socket.IPPROTO_IP, ip_recverr, 1)
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Immediate RTP caller",
        local_uri_user=account.username, username=account.username, password=account.password,
        local_sip_port=0, local_rtp_port=audio.getsockname()[1],
        supported_send_formats=[AudioFormat(16000, frame_ms=10)],
        supported_recv_formats=[AudioFormat(16000, frame_ms=10)])
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.2", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]

    async def dial():
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        return await caller.wait_for_final(timeout=3) if result == "ringing" else result

    task = asyncio.create_task(dial())
    try:
        await asyncio.wait_for(first_sent.wait(), 3)
        await asyncio.wait_for(commit_entered.wait(), 3)
        await asyncio.sleep(0)
        try:
            error = target.rtp_socket.recvmsg(4096, 4096, socket.MSG_ERRQUEUE | socket.MSG_DONTWAIT)
        except BlockingIOError:
            error = None
        assert error is None, "Current offered RTP port generated ICMP before bridge media commit"
        # The accepted dialog may already own its decoder; the graph is not
        # published until this delayed commit, and the first packet must survive.
        assert lab.calls.resource_for(caller.dialog_ids.call_id, "relay") is None
        assert observed["port_reserved_on_offer"], "Offered RTP port was not bound when INVITE arrived"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            with pytest.raises(OSError, match="Address already in use"):
                probe.bind(("0.0.0.0", observed["offered_port"]))
        reservation = observed["reservation"]
        reserved_fds = tuple((reservation.audio_socket(port) or
            lab.runtime.media_streams.snapshot()[port].rtp_socket).fileno() for port in reservation.ports)
        release_commit.set()
        assert await asyncio.wait_for(task, 3) == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        relay = lab.calls.resource_for(session.call_id, "relay")
        assert relay.left_media.stream is observed["source_stream"]
        assert relay.left_transport.get_extra_info("socket").fileno() >= 0
        assert relay.right_transport.get_extra_info("socket").fileno() in reserved_fds
        assert reservation._audio_sockets is None
        async with asyncio.timeout(3):
            packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
        assert packet.payload == source_payload
        assert received == [observed["first_packet"]], "The exact first packet must be read once after fd adoption"
        with pytest.raises(BlockingIOError):
            audio.recv(4096, socket.MSG_DONTWAIT)
        assert packet.payload_type == caller.dialog.recv_format.payload_type
        assert observed["target_call_id"] == target.last_request.header("Call-ID")
        assert caller.bye()
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(session.call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", observed["offered_port"]))
    finally:
        release_commit.set()
        await caller.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        target.rtp_socket.setsockopt(socket.IPPROTO_IP, ip_recverr, original_recverr)
        audio.close()

@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("failure", ["validation", "start-left", "start-right", "stop-before-start"])
async def test_prebound_relay_keeps_one_owner_on_adoption_and_start_failure(trunks, monkeypatch, failure):
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    from custom_components.voip_stack.ha.media.media_ports import acquire_audio_leg
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer, peer_audio_contract
    from .permanent_media_support import make_reserved_relay, close_relay

    lab = trunks
    reservation = reserve_rtp_ports(lab.hass)
    reservation.bind_audio_sockets()
    sockets = reservation._audio_sockets
    fmt = AudioFormat(16000, frame_ms=10)
    left, right = RtpPeer("127.0.0.2", 9, 96, fmt), RtpPeer("127.0.0.1", 9, 96, fmt)
    relay = None
    try:
        if failure == "validation":
            with pytest.raises(RuntimeError, match="reservation no longer owns"):
                acquire_audio_leg(lab.hass, peer_audio_contract(left),
                    reservation.ports[-1] + 4, reservation=reservation)
            assert reservation._audio_sockets is sockets
            assert all(sock.fileno() >= 0 for sock in sockets)
            assert not lab.runtime.media_streams.snapshot()
            reservation.release()
        else:
            relay = make_reserved_relay(lab.hass, reservation, left, right)
            assert reservation._audio_sockets is None
            legs = (relay.left_media, relay.right_media)
            assert tuple(leg.stream.rtp_socket for leg in legs) == (sockets[0], sockets[2])
            assert tuple(leg.stream.rtcp_socket for leg in legs) == (sockets[1], sockets[3])
            reservation.release()
            assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == set(reservation.ports)
            leases = tuple(leg.stream.lease for leg in legs)
            if failure != "stop-before-start":
                original_create = lab.hass.loop.create_datagram_endpoint
                rejected = sockets[0 if failure == "start-left" else 2]

                async def create(*args, **kwargs):
                    if kwargs.get("sock") is rejected:
                        raise OSError("controlled endpoint start failure")
                    return await original_create(*args, **kwargs)

                with monkeypatch.context() as patch:
                    patch.setattr(lab.hass.loop, "create_datagram_endpoint", create)
                    with pytest.raises(OSError, match="controlled endpoint"):
                        await relay.start()
            await relay.stop()
            # Ending an uncommitted connection never takes ownership of a
            # signaling leg's sockets or releases its permanent lease.
            assert all(not lease.released for lease in leases)
            if failure == "stop-before-start":
                assert all(sock.fileno() >= 0 for sock in sockets)
            await close_relay(relay)
            assert all(lease.released for lease in leases)
        async with asyncio.timeout(2):
            while any(sock.fileno() >= 0 for sock in sockets):
                await asyncio.sleep(0)
        for port in tuple(value for port in reservation.ports for value in (port, port + 1)):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("0.0.0.0", port))
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.runtime.media_streams.snapshot()
    finally:
        if relay is not None:
            await close_relay(relay)
        reservation.release()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("failure", [
    "decline", "cancel",
    # The existing behavioral budgets are 12s plus 35s (Timer F + 3s).
    # Allow 5s for fixture setup/teardown without changing either deadline.
    pytest.param("timeout", marks=pytest.mark.timeout(12 + SIP_TIMER_F + 3 + 5)),
    "session-adoption",
])
async def test_inbound_bridge_failure_releases_prebound_audio(trunks, monkeypatch, failure):
    from custom_components.voip_stack.core.media.ports import RtpPortReservation

    lab = trunks
    target = lab.phones[0]
    lab.runtime.endpoints.update("bedroom0", availability="available")
    target.final_status = 486 if failure == "decline" else 200
    target.auto_answer = failure not in {"cancel", "timeout"}
    if failure == "timeout":
        original_receive = target.datagram_received

        def silent(raw, address):
            if sip.parse_message(raw).method == "INVITE":
                target.invited.set()  # An independently received request, no response.
                return
            original_receive(raw, address)

        monkeypatch.setattr(target, "datagram_received", silent)
    owners = []
    bound = RtpPortReservation.bind_audio_sockets

    def observe(owner, *args, **kwargs):
        bound(owner, *args, **kwargs)
        owners.append((owner, owner._audio_sockets))

    monkeypatch.setattr(RtpPortReservation, "bind_audio_sockets", observe)
    if failure == "session-adoption":
        def reject(_registry, _call_id, _relay):
            raise RuntimeError("controlled session adoption failure")

        monkeypatch.setattr(type(lab.calls), "attach_relay", reject)
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Aborted bridge caller",
        local_uri_user=account.username, username=account.username, password=account.password,
        local_sip_port=0, local_rtp_port=audio.getsockname()[1],
        supported_send_formats=[AudioFormat(16000, frame_ms=10)],
        supported_recv_formats=[AudioFormat(16000, frame_ms=10)])
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.2", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]

    # A silent destination starts its 8s route timeout followed by Timer F.
    # Keep the caller's API deadline inside the existing 12s test watchdog;
    # two equal deadlines can cancel the caller before it reports its timeout.
    caller_timeout = 10 if failure == "timeout" else 3

    async def dial():
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=caller_timeout)
        return await caller.wait_for_final(timeout=caller_timeout) if result == "ringing" else result

    task = asyncio.create_task(dial())
    try:
        await asyncio.wait_for(target.invited.wait(), 3)
        # The incoming pair is already promoted to its permanent stream.
        # The outgoing reservation stays with the client through Timer F.
        (incoming, incoming_sockets), (outgoing, outgoing_sockets) = owners
        assert incoming.released and incoming._audio_sockets is None
        assert len(incoming_sockets) == len(outgoing_sockets) == 2
        if failure == "cancel":
            assert caller.cancel()
        assert await asyncio.wait_for(task, 12 if failure == "timeout" else 3) != "in_call"
        # A completely silent SIP destination has not admitted CANCEL. After
        # the route's initial deadline, close retains the allocation for its
        # Timer F fallback; the caller's shorter API deadline cannot release it.
        if failure == "timeout":
            assert caller.dialog is None
            session = lab.calls.get_session(caller.dialog_ids.call_id)
            assert session is None or session.state != "in_call"
            # Inspect the actual media-close barrier, not a minimum elapsed
            # time: a completed cleanup is allowed to have released its ports.
            media_pending = session is not None and any(
                isinstance(leg.dialog, SipCallClient)
                and not leg.dialog._media_closed.is_set()
                for leg in session.legs.values()
            )
            if media_pending:
                assert outgoing._audio_sockets is outgoing_sockets
                assert all(sock.fileno() >= 0 for sock in outgoing_sockets)
                for port in outgoing.ports:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                        with pytest.raises(OSError, match="Address already in use"):
                            probe.bind(("0.0.0.0", port))
        async with asyncio.timeout(35 if failure == "timeout" else 3):
            while (lab.calls.sessions or lab.runtime.rtp_port_pool.snapshot().used_ports
                   or any(sock.fileno() >= 0 for _owner, sockets in owners for sock in sockets)):
                await asyncio.sleep(0)
        for owner, sockets in owners:
            assert owner._audio_sockets is None
            assert all(sock.fileno() < 0 for sock in sockets)
            for port in owner.ports:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.bind(("0.0.0.0", port))
    finally:
        await caller.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        audio.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("finish", ["answer", "cancel"])
async def test_incoming_audio_pair_is_exclusive_while_destination_rings(queue_lab, finish):
    lab = queue_lab
    target = lab.phones[0]
    target.auto_answer = False
    caller, _audio = await lab.caller()
    assert await caller.invite(target="bedroom0", remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3) == "ringing"
    await asyncio.wait_for(target.invited.wait(), 3)
    identity = caller.dialog_ids.call_id
    session = lab.calls.get_session(identity)
    stream = session.legs[identity].media.audio.stream
    ports = (stream.local_port, stream.local_port + 1)
    captured = (stream.rtp_socket, stream.rtcp_socket)
    occupied = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtp_probe, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtcp_probe:
        # Keep any successful competing bind alive through the answer.
        for sock, port in zip((rtp_probe, rtcp_probe), ports, strict=True):
            try:
                sock.bind(("0.0.0.0", port))
            except OSError as error:
                assert error.errno == errno.EADDRINUSE
            else:
                occupied.append(port)
        if finish == "answer":
            target.answer()
            result = await caller.wait_for_final(timeout=3)
            assert result == "in_call", (caller.last_sip_status_code, occupied)
            assert caller.dialog.remote_rtp_port == stream.local_port
            assert (stream.rtp_socket, stream.rtcp_socket) == captured
            await caller.terminate()
        else:
            assert caller.cancel()
            assert await caller.wait_for_final(timeout=3) != "in_call"
        assert not occupied
    await asyncio.wait_for(session.terminated.wait(), 3)
    assert all(sock.fileno() < 0 for sock in captured)
    assert not lab.runtime.media_streams.snapshot()
    assert_call_resources_released(lab)
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", port))


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("failure", ["rtcp", "attach"])
async def test_failed_incoming_pair_admission_releases_sockets(queue_lab, monkeypatch, failure):
    from custom_components.voip_stack.ha.media import media_connections

    lab = queue_lab
    caller, _audio = await lab.caller()
    pool = lab.runtime.rtp_port_pool
    bind = pool.bind_audio_socket
    bound = []

    def observe(port):
        if failure == "rtcp" and bound:
            raise OSError(errno.EADDRINUSE, "controlled RTCP conflict")
        sock = bind(port)
        bound.append(sock)
        return sock

    def reject(*args):
        raise RuntimeError("controlled admission failure")

    monkeypatch.setattr(pool, "bind_audio_socket", observe)
    if failure == "attach":
        monkeypatch.setattr(media_connections, "attach_leg_media", reject)
    result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if result == "ringing":
        result = await caller.wait_for_final(timeout=3)
    assert result != "in_call"
    async with asyncio.timeout(3):
        while lab.calls.sessions:
            await asyncio.sleep(.01)
    assert len(bound) == (1 if failure == "rtcp" else 2)
    assert all(sock.fileno() < 0 for sock in bound)
    assert not lab.runtime.media_streams.snapshot()
    assert_call_resources_released(lab)
