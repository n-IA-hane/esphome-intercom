"""Real UDP witnesses for dialog-owned media and connection transactions."""

import asyncio
from dataclasses import replace
import socket
from unittest.mock import patch

import pytest

from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection, StaleMediaConnection
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay

pytestmark = [pytest.mark.ha, pytest.mark.usefixtures("socket_enabled")]


def udp():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    return sock


def leg(fmt, peer, *, internal=False):
    while True:
        data = udp()
        control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            port = data.getsockname()[1]
            control.bind(("127.0.0.1", port + 1))
            control.setblocking(False)
            break
        except OSError:
            data.close()
            control.close()
    return AudioMediaLeg(LocalAudioContract(str(port), "127.0.0.1", peer.getsockname()[1],
        fmt, fmt, recv_formats=(fmt,), send_formats=(fmt,)),
        MediaStream(port, rtp_socket=data, rtcp_socket=control),
        internal_peer=peer.getsockname() if internal else None)


async def exchange(source, packet, port, receiver):
    loop = asyncio.get_running_loop()
    await loop.sock_sendto(source, packet, ("127.0.0.1", port))
    async with asyncio.timeout(2):
        return rtp.parse_packet(await loop.sock_recv(receiver, 4096))


@pytest.mark.parametrize("encoded", [False, True])
async def test_initial_ingress_flushes_once_after_all_tokens_and_never_replays_reconnect(encoded):
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    peers = [udp(), udp()]
    owners = [leg(fmt, peer) for peer in peers]
    delivered = []
    loop = asyncio.get_running_loop()

    async def receive(sequence):
        raw = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 320, 123,
            sequence.to_bytes(2, "big") * 320))
        await loop.sock_sendto(peers[0], raw, ("127.0.0.1", owners[0].local_port))
        async with asyncio.timeout(1):
            while owners[0].counters["rtp_rx"] < sequence:
                await asyncio.sleep(.001)
        return raw

    def packet(_leg, packet, _fmt, _changed):
        assert all(owner.attachment is not None and owner.attachment.current for owner in owners)
        delivered.append(packet.payload)
        return True

    def pcm(frame, _fmt):
        assert all(owner.attachment is not None and owner.attachment.current for owner in owners)
        delivered.append(frame)

    def prepare():
        return MediaConnection(owners[0].prepare_consumer("receiver", on_packet=packet if encoded else None,
            on_pcm=None if encoded else pcm), owners[1].prepare_consumer("other", on_pcm=lambda *_: None))

    try:
        await asyncio.gather(*(owner.start() for owner in owners))
        with patch.object(owners[0].receiver, "decode_rtp", wraps=owners[0].receiver.decode_rtp) as decode:
            initial = await receive(1)
            assert not delivered and decode.call_count == 0
            prepared = prepare()
            prepared.commit(flush=False)
            assert not delivered
            assert prepared.rollback()  # A failed publication has exposed no media.
            prepared = prepare()
            prepared.commit(flush=False)
            assert not delivered
            prepared.flush()
            assert delivered == [(b"\x00\x01" if encoded else b"\x01\x00") * 320]
            assert decode.call_count == (0 if encoded else 1)
            prepared.flush()
            await loop.sock_sendto(peers[0], initial, ("127.0.0.1", owners[0].local_port))
            async with asyncio.timeout(1):
                while owners[0].counters["drop_sequence"] != 1:
                    await asyncio.sleep(.001)
            assert len(delivered) == 1 and owners[0].counters["rtp_rx"] == 1
            prepared.detach()
            await receive(2)
            replacement = prepare()
            replacement.commit()
            assert len(delivered) == 1  # Nothing is recorded between later routes.
            await receive(3)
            assert delivered[-1] == (b"\x00\x03" if encoded else b"\x03\x00") * 320
            assert len(delivered) == 2
    finally:
        await asyncio.gather(*(owner.close() for owner in owners))
        for peer in peers:
            peer.close()


async def test_initial_admission_is_bounded_and_new_remote_contract_discards_stale_payload():
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    peers = [udp(), udp()]
    owner = leg(fmt, peers[0])
    loop = asyncio.get_running_loop()
    frames = []
    try:
        await owner.start()
        for sequence in range(1, 41):
            await loop.sock_sendto(peers[0], rtp.build_packet(rtp.RtpPacket(96, sequence,
                sequence * 320, 123, b"\x00\x01" * 320)), ("127.0.0.1", owner.local_port))
            await asyncio.sleep(0)
        async with asyncio.timeout(1):
            while owner.counters["rtp_rx"] != 40:
                await asyncio.sleep(.001)
        assert len(owner._initial_packets) == 10 and owner._initial_packet_ms == 200
        await owner.prepare_media_update(replace(owner.contract,
            remote_rtp_port=peers[1].getsockname()[1])).async_commit()
        owner.connect_pcm("browser", lambda pcm, _fmt: frames.append(pcm))
        assert not frames and not owner._initial_packets
        await loop.sock_sendto(peers[1], rtp.build_packet(rtp.RtpPacket(96, 41,
            41 * 320, 123, b"\x00\x02" * 320)), ("127.0.0.1", owner.local_port))
        async with asyncio.timeout(1):
            while not frames:
                await asyncio.sleep(.001)
        assert frames == [b"\x02\x00" * 320] and owner.counters["rtp_rx"] == 41
    finally:
        await owner.close()
        for peer in peers:
            peer.close()


async def test_dialog_udp_and_codec_survive_browser_app_bridge_and_stale_stop():
    fmt = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20, max_frame_ms=40)
    peers = [udp(), udp(), udp()]
    legs = [leg(fmt, peer) for peer in peers]
    first = SipRtpRelay(left_media=legs[0], right_media=legs[1])
    second = SipRtpRelay(left_media=legs[0], right_media=legs[2])
    try:
        await first.start()
        owner = legs[0]
        identity = (owner.transport, owner.stream.rtcp_transport, owner.receiver, owner.encoder,
                    owner.sender, owner.local_port, owner.stream.rtp_socket.fileno())
        payload = bytes(range(160)) * 2  # Hikvision's admitted 40 ms packet under a 20 ms offer.
        first_packet = rtp.build_packet(rtp.RtpPacket(0, 1, 1000, 4321, payload))
        with patch.object(owner.receiver, "decode_rtp", wraps=owner.receiver.decode_rtp) as decode:
            received = await exchange(peers[0], first_packet, owner.local_port, peers[1])
            assert received.payload == payload and decode.call_count == 0
        pcm = []
        browser = owner.connect_pcm("browser", lambda frame, fmt: pcm.append(frame))
        await asyncio.get_running_loop().sock_sendto(peers[0],
            rtp.build_packet(rtp.RtpPacket(0, 2, 1320, 4321, bytes([255]) * 160)),
            ("127.0.0.1", owner.local_port))
        async with asyncio.timeout(2):
            while not pcm:
                await asyncio.sleep(.001)
        await second.prepare()
        assert browser.current
        second.commit()
        await first.stop()  # A retired route cannot detach its successor.
        assert second.connected and not browser.detach()
        received = await exchange(peers[0], rtp.build_packet(rtp.RtpPacket(0, 3, 1480, 4321, payload)),
                                  owner.local_port, peers[2])
        assert received.payload == payload
        assert identity == (owner.transport, owner.stream.rtcp_transport, owner.receiver, owner.encoder,
                            owner.sender, owner.local_port, owner.stream.rtp_socket.fileno())
        await second.stop()
        assert owner.transport.is_closing() is False
    finally:
        await first.stop()
        await second.stop()
        await asyncio.gather(*(item.close() for item in legs))
        for peer in peers:
            peer.close()


async def test_multi_leg_prepare_is_atomic_and_rollback_cannot_undo_successor():
    fmt = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    peers = [udp(), udp()]
    legs = [leg(fmt, peer) for peer in peers]
    try:
        initial = [item.connect_pcm("old", lambda *_: None) for item in legs]
        pending = MediaConnection(*(item.prepare_consumer("new", on_pcm=lambda *_: None) for item in legs))
        newer = legs[1].connect_pcm("other", lambda *_: None)
        with pytest.raises(StaleMediaConnection):
            pending.commit()
        assert initial[0].current and newer.current
        pending = MediaConnection(*(item.prepare_consumer("new", on_pcm=lambda *_: None) for item in legs))
        pending.commit()
        assert pending.rollback()
        assert initial[0].current and newer.current
        pending = MediaConnection(*(item.prepare_consumer("next", on_pcm=lambda *_: None) for item in legs))
        pending.commit()
        legs[1].connect_pcm("last", lambda *_: None)
        assert not pending.rollback()
    finally:
        await asyncio.gather(*(item.close() for item in legs))
        for peer in peers:
            peer.close()


async def test_g722_media_clock_advances_on_hold_encode_error_and_transport_failure():
    fmt = sdp.RtpPcmFormat(9, "G722", 8000, 1, 20)
    peer = udp()
    owner = leg(fmt, peer)
    try:
        await owner.start()
        frame = bytes(owner.encoder.input_format.nominal_frame_bytes)
        step = 160
        stamp = owner.sender.timestamp
        owner.contract = replace(owner.contract, remote_audio_connection_held=True)
        assert owner.send_pcm(frame, owner.encoder.input_format) == 0
        assert owner.sender.timestamp == (stamp + step) & 0xFFFFFFFF
        owner.contract = replace(owner.contract, remote_audio_connection_held=False)
        with patch.object(owner.encoder, "encode", side_effect=ValueError("codec failed")):
            assert owner.send_pcm(frame, owner.encoder.input_format) == 0
        assert owner.sender.timestamp == (stamp + 2 * step) & 0xFFFFFFFF
        with patch.object(owner.stream, "send_rtp", side_effect=OSError("send failed")):
            assert owner.send_pcm(frame, owner.encoder.input_format) == 0
        assert owner.sender.timestamp == (stamp + 3 * step) & 0xFFFFFFFF
    finally:
        await owner.close()
        peer.close()


async def test_failed_second_publication_restores_first_leg_and_its_pending_pcm(monkeypatch):
    from custom_components.voip_stack.drivers.sip.audio_media_leg import PreparedAudioAttachment
    from custom_components.voip_stack.core.audio_format import AudioFormat

    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    peers = [udp(), udp()]
    owners = [leg(fmt, peer) for peer in peers]
    try:
        await asyncio.gather(*(owner.start() for owner in owners))
        previous = [owner.connect_pcm("browser", lambda *_: None) for owner in owners]
        half = AudioFormat(16000, "s16le", 1, 10)
        assert owners[0].send_pcm(b"\x11\x00" * 160, half) == 0
        old_inputs = owners[0].tx_inputs
        pending = MediaConnection(*(owner.prepare_consumer("new", on_pcm=lambda *_: None) for owner in owners))
        original = PreparedAudioAttachment.commit
        def fail_second(prepared, **kwargs):
            if prepared is pending.prepared[1]:
                raise RuntimeError("second publication failed")
            return original(prepared, **kwargs)
        with monkeypatch.context() as fault:
            fault.setattr(PreparedAudioAttachment, "commit", fail_second)
            with pytest.raises(RuntimeError, match="second publication failed"):
                pending.commit()
        assert all(attachment.current for attachment in previous)
        assert owners[0].tx_inputs is old_inputs and owners[0].pending_native_pcm_bytes == 320
        assert owners[0].send_pcm(b"\x22\x00" * 160, half) == 1
        async with asyncio.timeout(1):
            actual = rtp.parse_packet(await asyncio.get_running_loop().sock_recv(peers[0], 4096))
        assert actual.payload == b"\x00\x11" * 160 + b"\x00\x22" * 160
        assert all(not owner.transport.is_closing() for owner in owners)
    finally:
        await asyncio.gather(*(owner.close() for owner in owners))
        for peer in peers:
            peer.close()


async def test_quiesce_keeps_fd_until_final_close_and_reinvite_keeps_port():
    fmt = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    peer = udp()
    owner = leg(fmt, peer)
    try:
        await owner.start()
        transport, socket_id = owner.transport, owner.stream.rtp_socket.fileno()
        before = owner.prepare_media_update(replace(owner.contract, local_audio_direction="recvonly"))
        consumer = owner.connect_pcm("latest", lambda *_: None)
        before.commit()
        assert consumer.current and not owner.can_send and owner.media_generation == 1
        assert owner.transport is transport and owner.stream.rtp_socket.fileno() == socket_id
        owner.quiesce()
        assert not transport.is_closing() and owner.stream.rtp_socket.fileno() == socket_id
        await owner.close()
        await asyncio.sleep(0)
        assert transport.is_closing()
    finally:
        await owner.close()
        peer.close()


@pytest.mark.parametrize("closed_kind", ["rtp", "rtcp"])
async def test_prepared_audio_and_route_reject_a_closed_bound_descriptor(closed_kind):
    fmt = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    peer = udp()
    owner = leg(fmt, peer)
    revision = owner.prepare_media_update(replace(owner.contract, local_audio_direction="recvonly"))
    route = MediaConnection(owner.prepare_consumer("browser", on_pcm=lambda *_: None))
    previous = owner.contract
    port = owner.local_port
    try:
        owner.stream.validate_binding(require_bound=True)
        getattr(owner.stream, closed_kind + "_socket").close()
        with pytest.raises(StaleMediaConnection, match="descriptor changed"):
            revision.validate()
        with pytest.raises(StaleMediaConnection, match="descriptor changed"):
            route.commit()
        assert owner.contract is previous and owner.media_generation == 0
        assert owner.attachment is None and owner.local_port == port
        assert getattr(owner.stream, ("rtcp" if closed_kind == "rtp" else "rtp") + "_socket").fileno() >= 0
    finally:
        revision.discard()
        await owner.close()
        peer.close()


async def test_reinvite_invalidates_prepared_route_and_publishes_full_audio_contract():
    original = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    updated = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 40)
    peers = [udp(), udp(), udp()]
    owner, other = (leg(original, peer) for peer in peers[:2])
    try:
        await owner.start(reporting=False)
        active = owner.connect_pcm("browser", lambda *_: None)
        pending = MediaConnection(owner.prepare_consumer("bridge", on_pcm=lambda *_: None),
            other.prepare_consumer("bridge", on_pcm=lambda *_: None))
        original_fd = owner.stream.rtp_socket.fileno()
        original_transport = owner.transport
        receive_event = sdp.RtpDtmfFormat(112, 8000, frozenset(range(16)))
        send_event = sdp.RtpDtmfFormat(113, 8000, frozenset(range(16)))
        candidate = replace(owner.contract, recv_format=updated, send_format=updated,
            recv_formats=(updated,), send_formats=(updated,),
            remote_rtp_port=peers[2].getsockname()[1], source_host="127.0.0.2",
            recv_dtmf_formats=(receive_event,), send_dtmf_formats=(send_event,),
            dtmf_payload_type=112, dtmf_clock_rate=8000, dtmf_events=receive_event.events,
            remote_audio_rtcp_host="127.0.0.3", remote_audio_rtcp_port=19001,
            audio_rtcp_min_interval=4, audio_rtcp_allowed=False)
        revision = owner.prepare_media_update(candidate)
        assert owner.contract is not candidate and owner.rtcp is None
        with patch("custom_components.voip_stack.drivers.sip.audio_rtcp.AudioRtcpSession",
                   side_effect=AssertionError("RTCP construction must precede commit")):
            revision.commit()
        with pytest.raises(StaleMediaConnection):
            pending.commit()
        assert active.current and other.attachment is None
        assert owner.contract is candidate
        assert owner.receiver.selected_format == owner.encoder.fmt == updated
        assert owner.dtmf_decoder.accepts(112) and owner.outgoing_dtmf_format() == send_event
        assert (owner.rtcp.remote_host, owner.rtcp.remote_port) == ("127.0.0.3", 19001)
        assert not owner.rtcp.reporting_allowed and owner.rtcp.minimum_interval == 4
        assert owner.transport is original_transport and owner.stream.rtp_socket.fileno() == original_fd
        assert owner.send_pcm(bytes(updated.audio_format.nominal_frame_bytes), updated.audio_format) == 1
        async with asyncio.timeout(2):
            packet = rtp.parse_packet(await asyncio.get_running_loop().sock_recv(peers[2], 4096))
        assert packet.payload_type == 8 and len(packet.payload) == 320
    finally:
        await asyncio.gather(owner.close(), other.close())
        for peer in peers:
            peer.close()


async def test_candidate_contract_and_new_connection_publish_together_without_stale_generations():
    original = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    accepted = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 40)
    peers = [udp(), udp(), udp()]
    source, destination = (leg(original, peer) for peer in peers[:2])
    relay = SipRtpRelay(left_media=source, right_media=destination)
    try:
        await asyncio.gather(source.start(reporting=False), destination.start(reporting=False))
        previous = [owner.connect_pcm("old", lambda *_: None) for owner in (source, destination)]
        identity = (destination.transport, destination.stream.rtcp_transport,
            destination.stream.rtp_socket.fileno(), destination.sender)
        events = sdp.RtpDtmfFormat(112, 8000, frozenset(range(16)))
        candidate = replace(destination.contract, send_format=accepted, recv_format=accepted,
            send_formats=(accepted,), recv_formats=(accepted,),
            remote_rtp_port=peers[2].getsockname()[1],
            recv_dtmf_formats=(events,), send_dtmf_formats=(events,),
            dtmf_payload_type=112, dtmf_clock_rate=8000, dtmf_events=events.events,
            audio_rtcp_min_interval=4, remote_audio_rtcp_port=19001, audio_rtcp_allowed=False)
        update = destination.prepare_media_update(candidate)
        await relay.prepare(right_update=update)
        stale = MediaConnection(*relay.prepared_attachments)
        replacement = source.connect_pcm("intervening", lambda *_: None)
        with pytest.raises(StaleMediaConnection):
            stale.commit()
        assert not update.applied and destination.contract is not candidate
        assert replacement.current and previous[1].current
        await relay.prepare(right_update=update)
        connection = MediaConnection(*relay.prepared_attachments)
        observed = []
        destination.observe_revision(lambda: observed.append((relay.connected,
            destination.contract is candidate, destination.outgoing_dtmf_format() == events)))
        with patch("custom_components.voip_stack.drivers.sip.audio_media_leg.PcmFrameConverter",
                   side_effect=AssertionError("Conversion must be staged before publication")):
            connection.commit(flush=False)
            assert not observed
            relay.activate()
            connection.flush()
        assert observed == [(True, True, True)]
        assert destination.media_generation == 1 and destination.rtcp.remote_port == 19001
        assert identity == (destination.transport, destination.stream.rtcp_transport,
            destination.stream.rtp_socket.fileno(), destination.sender)
        packet = rtp.build_packet(rtp.RtpPacket(8, 1, 320, 123, b"\xd5" * 320))
        received = await exchange(peers[2], packet, destination.local_port, peers[0])
        assert received.payload_type == 0 and len(received.payload) == 160
        assert relay.connected
    finally:
        await relay.stop()
        await asyncio.gather(source.close(), destination.close())
        for peer in peers:
            peer.close()


async def test_internal_adapter_rejects_foreign_rtp_dtmf_and_rtcp_before_latching():
    from custom_components.voip_stack.drivers.sip.audio_rtcp import AudioRtcpSession
    from custom_components.voip_stack.core.sdp import RtpDtmfFormat

    while True:
        peer = udp()
        control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            control.bind(("127.0.0.1", peer.getsockname()[1] + 1))
            control.setblocking(False)
            break
        except OSError:
            peer.close()
            control.close()
    foreign = udp()
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    owner = leg(fmt, peer, internal=True)
    events = RtpDtmfFormat(101, 8000, frozenset(range(16)))
    owner.prepare_media_update(replace(owner.contract, recv_dtmf_formats=(events,),
        dtmf_payload_type=101, dtmf_clock_rate=8000, dtmf_events=events.events,
        audio_rtcp_min_interval=100)).commit()
    frames, digits = [], []
    owner.prepare_consumer("browser", on_pcm=lambda pcm, _fmt: frames.append(pcm),
        on_dtmf=digits.append).commit()
    remote_report = AudioRtcpSession(local_port=control.getsockname()[1],
        remote_host="127.0.0.1", remote_port=owner.local_port + 1,
        local_ssrc=1337, clock_rate=16000, minimum_interval=100)
    audio_packet = rtp.build_packet(rtp.RtpPacket(96, 1, 1000, 1337, b"\x03\xe8" * 320))
    event_packet = rtp.build_packet(rtp.RtpPacket(101, 2, 1320, 1337, b"\x02\x80\x00\xa0"))
    loop = asyncio.get_running_loop()
    try:
        await owner.start()
        identity = (owner.sender, owner.receiver, owner.encoder, owner.transport,
            owner.stream.rtcp_transport, owner.stream.rtp_socket.fileno(),
            owner.stream.rtcp_socket.fileno())
        for packet in (audio_packet, event_packet):
            await loop.sock_sendto(foreign, packet, ("127.0.0.1", owner.local_port))
        await loop.sock_sendto(foreign, remote_report.build_report(),
            ("127.0.0.1", owner.local_port + 1))
        async with asyncio.timeout(1):
            while owner.counters["drop_addr"] != 2 or owner.counters["drop_rtcp_addr"] != 1:
                await asyncio.sleep(.001)
        assert not frames and not digits
        assert owner.receiver.source_ssrc is None and owner.rtcp.reception.base is None
        assert owner.rtcp.reports_received == 0 and not owner.rtcp.peer_cname
        assert (owner.remote_host, owner.remote_port) == peer.getsockname()

        await loop.sock_sendto(peer, audio_packet, ("127.0.0.1", owner.local_port))
        await loop.sock_sendto(control, remote_report.build_report(),
            ("127.0.0.1", owner.local_port + 1))
        async with asyncio.timeout(1):
            while not frames or owner.rtcp.reports_received != 1:
                await asyncio.sleep(.001)
        assert frames == [b"\xe8\x03" * 320]
        await loop.sock_sendto(peer, event_packet, ("127.0.0.1", owner.local_port))
        async with asyncio.timeout(1):
            while not digits:
                await asyncio.sleep(.001)
        assert owner.counters["dtmf_rx"] == 1
        assert owner.send_pcm(b"\xd0\x07" * 320, owner.encoder.input_format) == 1
        async with asyncio.timeout(1):
            returned = rtp.parse_packet(await loop.sock_recv(peer, 4096))
        assert returned.payload == b"\x07\xd0" * 320
        owner.rtcp.send_report()
        async with asyncio.timeout(1):
            assert await loop.sock_recv(control, 4096)
        assert identity == (owner.sender, owner.receiver, owner.encoder, owner.transport,
            owner.stream.rtcp_transport, owner.stream.rtp_socket.fileno(),
            owner.stream.rtcp_socket.fileno())
        with pytest.raises(ValueError, match="permanent peer"):
            owner.prepare_media_update(replace(owner.contract, remote_rtp_port=foreign.getsockname()[1]))
    finally:
        await owner.close()
        await remote_report.close()
        peer.close()
        control.close()
        foreign.close()


async def test_external_leg_still_learns_symmetric_rtp_from_localhost():
    advertised, nat = udp(), udp()
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    owner = leg(fmt, advertised)
    frames = []
    owner.connect_pcm("browser", lambda pcm, _fmt: frames.append(pcm))
    loop = asyncio.get_running_loop()
    try:
        await owner.start()
        identity = (owner.sender, owner.transport, owner.stream.rtp_socket.fileno())
        await loop.sock_sendto(nat,
            rtp.build_packet(rtp.RtpPacket(96, 1, 1000, 4321, b"\x03\xe8" * 320)),
            ("127.0.0.1", owner.local_port))
        async with asyncio.timeout(1):
            while not frames:
                await asyncio.sleep(.001)
        assert owner.internal_peer is None
        assert (owner.remote_host, owner.remote_port) == nat.getsockname()
        assert owner.send_pcm(frames[0], owner.encoder.input_format) == 1
        async with asyncio.timeout(1):
            returned = rtp.parse_packet(await loop.sock_recv(nat, 4096))
        assert returned.payload == b"\x03\xe8" * 320
        assert identity == (owner.sender, owner.transport, owner.stream.rtp_socket.fileno())
    finally:
        await owner.close()
        advertised.close()
        nat.close()


async def test_receive_only_g726_without_native_encoder_and_resume():
    fmt = sdp.RtpPcmFormat(96, "G726-32", 8000, 1, 20)
    contract = LocalAudioContract("door", "127.0.0.1", 41000, fmt, fmt,
        local_audio_direction="recvonly", match_received_codec=True)
    with patch("custom_components.voip_stack.core.g726_codec._spandsp",
               side_effect=RuntimeError("SpanDSP absent")) as native:
        owner = AudioMediaLeg(contract, MediaStream(40000))
        try:
            frames = []
            owner.prepare_consumer("voicemail", on_pcm=lambda pcm, _fmt: frames.append(pcm)).commit()
            packet = rtp.build_packet(rtp.RtpPacket(96, 1, 160, 123, bytes(80)))
            owner.receive_rtp(packet, ("127.0.0.1", 41000))
            assert len(frames) == 1 and len(frames[0]) == 320
            assert not owner.can_send
            native.assert_not_called()
            with pytest.raises(RuntimeError, match="SpanDSP absent"):
                owner.prepare_media_update(replace(contract, local_audio_direction="sendrecv"))
            assert not owner.can_send
        finally:
            await owner.close()
