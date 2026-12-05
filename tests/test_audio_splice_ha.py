"""Audio handoff preserves transport addresses, RTP clocks and ownership."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from dataclasses import replace
import socket
import struct
import pytest

from custom_components.voip_stack.core import audio_format, sdp, rtp
from custom_components.voip_stack.drivers.sip import sip_rtp_bridge
from custom_components.voip_stack.ha.media.media_connections import PreparedMediaConnection
from .test_automation_call import application as application
from .permanent_media_support import make_relay, close_relay

pytestmark = pytest.mark.ha


async def test_application_pickup_keeps_bound_socket_and_bidirectional_audio(application):
    app, registry, caller, released = application
    picker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    picker.bind(("127.0.0.1", 0))
    picker.setblocking(False)
    handoff = None
    try:
        await app.answer()
        media = app.media
        transport = media.transport
        pickup = replace(app.invite, call_id="pickup", remote_rtp_port=picker.getsockname()[1])
        abandoned = await PreparedMediaConnection.prepare(media, pickup)
        await abandoned.rollback()
        assert media.transport is transport and not media.closed.is_set()
        assert released == []
        handoff = await PreparedMediaConnection.prepare(media, pickup)
        source_ssrc = media.rtp_source.ssrc
        relay = handoff.commit()
        registry.release_resource(app.session.call_id, f"relay:{app.session.call_id}", value=media)
        registry.attach_relay(app.session.call_id, relay)
        app.media = None
        await media.stop()
        assert relay.left_transport is transport and not transport.is_closing()
        assert released == []

        sequences = {}
        async def exchange(sender, target, port, sample, source_ssrc):
            sequence = sequences.get(source_ssrc, 0) + 1
            sequences[source_ssrc] = sequence
            payload = struct.pack("!320h", *([sample] * 320))
            packet = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 320, source_ssrc, payload))
            await asyncio.get_running_loop().sock_sendto(sender, packet, ("127.0.0.1", port))
            async with asyncio.timeout(2):
                while True:
                    received = rtp.parse_packet(await asyncio.get_running_loop().sock_recv(target, 2048))
                    if received.payload == payload:
                        return received
        recorded, errors = [], []
        detach_recording = relay.observe_audio(lambda side, pcm, fmt: recorded.append((side, pcm, fmt)), errors.append)
        await exchange(caller, picker, relay.left_port, 1700, 123)
        received = await exchange(picker, caller, relay.right_port, -2100, 456)
        assert received.ssrc == source_ssrc
        assert [(side, struct.unpack('<320h', pcm)[0]) for side, pcm, _fmt in recorded] == [('left', 1700), ('right', -2100)]
        assert relay.left_to_right_passthrough and relay.right_to_left_passthrough
        decode = relay.left_decoder.decode_packet
        def failed_decode(*_args):
            raise ValueError('injected recording decode failure')
        relay.left_decoder.decode_packet = failed_decode
        await exchange(caller, picker, relay.left_port, 1900, 123)
        relay.left_decoder.decode_packet = decode
        assert errors == ['decode_error']
        detach_recording()
        await exchange(caller, picker, relay.left_port, 2000, 123)
        assert len(recorded) == 2
        async def complete(_reason):
            raise AssertionError("Retaining the caller must not terminate it")
        prepared = await app.source_driver.prepare_application(complete)
        try:
            parked_again = prepared.commit()
        except BaseException:
            await prepared.rollback()
            raise
        assert parked_again.audio_leg is relay.left_media
        registry.release_resource(app.session.call_id, f"relay:{app.session.call_id}", value=relay)
        registry.attach_relay(app.session.call_id, parked_again)
        app.media = parked_again
        await relay.stop()
        assert parked_again.transport is transport and not transport.is_closing()
        assert parked_again.rtp_source.ssrc == source_ssrc and not released
        await registry.terminate_call_wait(app.session.call_id, intent=legacy_intent_for(registry.terminate_call_wait, "test_complete"))
        assert len(released) == 1 and not registry.sessions
        assert transport.is_closing()
    finally:
        if handoff is not None:
            await handoff.rollback()
        await registry.shutdown()
        picker.close()


async def test_application_pickup_rejects_changed_contract_without_detaching(application):
    app, registry, _caller, released = application
    await app.answer()
    media = app.media
    transport = media.transport
    handoff = await PreparedMediaConnection.prepare(media, replace(app.invite, call_id="pickup"))
    try:
        media.audio_leg.prepare_media_update(replace(media.audio_leg.contract, remote_rtp_port=49999)).commit()
        with pytest.raises(RuntimeError, match="changed"):
            handoff.commit()
        await handoff.rollback()
        assert media.transport is transport and not media.closed.is_set()
        assert not transport.is_closing() and released == []
    finally:
        await handoff.rollback()
        await registry.shutdown()


async def test_accepted_source_video_without_owner_still_blocks_audio_handoff(application):
    """An accepted source video contract cannot disappear during pickup."""
    app, registry, _caller, released = application
    try:
        await app.answer()
        media = app.media
        media.update_source(replace(media.invite,
            video_format=sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"), remote_video_rtp_port=42002))
        transport = media.transport
        with pytest.raises((ValueError, RuntimeError), match="video"):
            await PreparedMediaConnection.prepare(media, replace(app.invite, call_id="pickup"))
        assert media.transport is transport and not media.closed.is_set()
        assert not transport.is_closing() and not released
    finally:
        await registry.shutdown()


def udp_peer():
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    return peer


def peer_contract(peer):
    wire = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    return sip_rtp_bridge.RtpPeer("127.0.0.1", peer.getsockname()[1], 96,
        wire.audio_format, rtp_format=wire, send_rtp_format=wire,
        inbound_rtp_formats=(wire,), outbound_rtp_formats=(wire,))


async def assert_duplex(relay, left_peer, right_peer, *, sequence=1):
    for side, source, target, sample, ssrc in (
        ("left", left_peer, right_peer, 1700, 123),
        ("right", right_peer, left_peer, -2100, 456),
    ):
        payload = struct.pack("!320h", *([sample] * 320))
        raw = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 320, ssrc, payload))
        await asyncio.get_running_loop().sock_sendto(source, raw,
            ("127.0.0.1", getattr(relay, f"{side}_port")))
        async with asyncio.timeout(1):
            received, address = await asyncio.get_running_loop().sock_recvfrom(target, 4096)
        packet = rtp.parse_packet(received)
        destination = relay.right_media if side == "left" else relay.left_media
        assert packet.payload == payload and packet.ssrc == destination.sender.ssrc
        assert address[1] == destination.local_port


async def test_reconnect_keeps_sockets_and_duplex_samples_until_each_signaling_leg_ends(socket_enabled):
    peers = [udp_peer() for _ in range(4)]
    first = make_relay(peer_contract(peers[0]), peer_contract(peers[1]))
    second = make_relay(peer_contract(peers[2]), peer_contract(peers[3]))
    combined = sip_rtp_bridge.SipRtpRelay(left_media=first.left_media, right_media=second.right_media)
    legs = (first.left_media, first.right_media, second.left_media, second.right_media)
    try:
        await first.start()
        await second.start()
        await assert_duplex(first, *peers[:2])
        await assert_duplex(second, *peers[2:])
        identity = [(owner.transport, owner.stream.rtcp_transport, owner.receiver, owner.encoder,
            owner.sender, owner.stream.rtp_socket.fileno()) for owner in legs]
        await combined.prepare()
        assert first.connected and second.connected
        combined.commit()
        await first.stop()
        await second.stop()
        assert all(not owner.transport.is_closing() for owner in legs)
        assert identity == [(owner.transport, owner.stream.rtcp_transport, owner.receiver, owner.encoder,
            owner.sender, owner.stream.rtp_socket.fileno()) for owner in legs]
        # Ending the discarded B legs is a separate signaling lifecycle action.
        await first.right_media.close()
        await second.left_media.close()
        assert not first.left_media.closed and not second.right_media.closed
        await assert_duplex(combined, peers[0], peers[3], sequence=2)
        await combined.stop()
        await combined.stop()
        assert not first.left_media.closed and not second.right_media.closed
        assert first.left_media.transport.get_protocol() is identity[0][0].get_protocol()
    finally:
        await combined.stop()
        await close_relay(first)
        await close_relay(second)
        for peer in peers:
            peer.close()


async def test_failed_connection_preparation_preserves_both_original_relays(socket_enabled, monkeypatch):
    peers = [udp_peer() for _ in range(4)]
    first = make_relay(peer_contract(peers[0]), peer_contract(peers[1]))
    second = make_relay(peer_contract(peers[2]), peer_contract(peers[3]))
    combined = sip_rtp_bridge.SipRtpRelay(left_media=first.left_media, right_media=second.right_media)
    try:
        await first.start()
        await second.start()
        owners = (first.left_media, second.right_media)
        protocols = tuple(owner.transport.get_protocol() for owner in owners)
        with monkeypatch.context() as fault:
            fault.setattr(second.right_media, "prepare_consumer", lambda *_args, **_kwargs: (
                (_ for _ in ()).throw(RuntimeError("injected consumer preparation failure"))))
            with pytest.raises(RuntimeError, match="consumer preparation failure"):
                await combined.prepare()
        assert first.connected and second.connected
        assert protocols == tuple(owner.transport.get_protocol() for owner in owners)
        await assert_duplex(first, *peers[:2])
        await assert_duplex(second, *peers[2:])
        await combined.prepare()
        combined.commit()
        await first.stop()
        await second.stop()
        await assert_duplex(combined, peers[0], peers[3], sequence=2)
    finally:
        await combined.stop()
        await close_relay(first)
        await close_relay(second)
        for peer in peers:
            peer.close()


async def test_stale_destination_prevents_any_source_swap_and_allows_retry(socket_enabled):
    peers = [udp_peer() for _ in range(4)]
    first = make_relay(peer_contract(peers[0]), peer_contract(peers[1]))
    second = make_relay(peer_contract(peers[2]), peer_contract(peers[3]))
    combined = sip_rtp_bridge.SipRtpRelay(left_media=first.left_media, right_media=second.right_media)
    try:
        await first.start()
        await second.start()
        old_source = first.left_media.attachment
        await combined.prepare()
        newer_destination = second.right_media.connect_pcm("new policy", lambda *_: None)
        with pytest.raises(RuntimeError, match="changed"):
            combined.commit()
        assert old_source.current and newer_destination.current
        assert first.connected
        await assert_duplex(first, *peers[:2])
        await combined.prepare()
        combined.commit()
        await first.stop()
        await second.stop()
        assert not old_source.detach() and not newer_destination.detach()
        await assert_duplex(combined, peers[0], peers[3], sequence=2)
    finally:
        await combined.stop()
        await close_relay(first)
        await close_relay(second)
        for peer in peers:
            peer.close()


@pytest.mark.parametrize("failure", ["activate", "activated", "flush"])
async def test_application_activation_failure_restores_exact_consumer_and_unsent_pcm(application, monkeypatch, failure):
    from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
    from custom_components.voip_stack.ha.media.media_connections import prepare_application_media
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection

    app, registry, peer, released = application
    await app.answer()
    source = app.media
    source._tx_task.cancel()
    await asyncio.gather(source._tx_task, return_exceptions=True)
    owner, previous = source.audio_leg, source.audio_leg.attachment
    transport, native_decoder = owner.transport, owner.receiver
    short_format = audio_format.AudioFormat(16000, "s16le", 1, 10)
    assert owner.send_pcm(b"\x11\x00" * 160, short_format) == 0
    pending = owner.tx_inputs
    activation = LocalCallMedia.activate
    def fail_activate(candidate):
        if failure == "activated":
            activation(candidate)
        raise RuntimeError("activation witness")
    if failure == "flush":
        monkeypatch.setattr(MediaConnection, "flush", lambda *_: (
            (_ for _ in ()).throw(RuntimeError("activation witness"))))
    else:
        monkeypatch.setattr(LocalCallMedia, "activate", fail_activate)
    with pytest.raises(RuntimeError, match="activation witness"):
        prepared = await prepare_application_media(source.hass, source, lambda _reason: None)
        try:
            prepared.commit()
        finally:
            await prepared.rollback()
    assert previous.current and not source.closed.is_set()
    assert owner.transport is transport and owner.receiver is native_decoder
    assert owner.tx_inputs is pending and owner.has_pending_pcm and owner.pending_native_pcm_bytes == 320
    assert not released
    assert owner.send_pcm(b"\x22\x00" * 160, short_format) == 1
    async with asyncio.timeout(1):
        while True:
            packet = rtp.parse_packet(await asyncio.get_running_loop().sock_recv(peer, 4096))
            if any(packet.payload):
                assert packet.payload == b"\x00\x11" * 160 + b"\x00\x22" * 160
                break
