"""Alternate negotiated audio payloads through permanent media owners."""

import asyncio
from dataclasses import replace
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.composition import conference
from custom_components.voip_stack.ha.media import local_call_media
from custom_components.voip_stack.apps.conference import room as mixer_room
from custom_components.voip_stack.core.media import rtp_audio_receiver
from custom_components.voip_stack.drivers.sip import sip_rtp_bridge
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.drivers.sip.sip_client import rtp_payload_to_pcm

from .permanent_media_support import (
    attach_runtime,
    make_memory_audio_leg,
    make_memory_relay,
)


@pytest.fixture
async def media_owners():
    """Use real owners and port leases, with only the UDP boundary in memory."""
    registry = CallRegistry(allow_dark_sessions=True)
    hass = SimpleNamespace(data={}, loop=asyncio.get_running_loop())
    runtime = attach_runtime(hass, registry)
    owned, relays = [], []

    def own(audio):
        audio.stream.lease = runtime.rtp_port_pool.retain(audio.local_port)
        call_id = audio.contract.call_id
        registry.upsert(call_id, owner="sip_bridge", state="in_call")
        leg = registry.add_leg(call_id, call_id, kind=LegKind.SIP, role="caller", state="in_call")
        registry.attach_leg_media(call_id, call_id, "audio", audio)
        owned.append((leg, audio, audio.transport, audio.stream.lease))
        assert leg.media.audio is audio
        return audio

    def relay(left, right, **options):
        connection = make_memory_relay(left, right, **options)
        relays.append(connection)
        own(connection.left_media)
        own(connection.right_media)
        return connection

    try:
        yield SimpleNamespace(hass=hass, runtime=runtime, registry=registry,
                              own=own, relay=relay)
    finally:
        try:
            await asyncio.gather(*(relay.stop() for relay in relays))
        finally:
            await asyncio.gather(*(leg.close("test_complete") for leg, *_ in owned))
        for leg, audio, transport, lease in owned:
            assert leg.closed and audio.closed and transport.closed and lease.released
        assert not runtime.rtp_port_pool.snapshot().used_ports
        assert not runtime.rtp_port_pool.snapshot().lease_counts
        assert not registry.media_legs


def _formats():
    return (sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20),
            sdp.RtpPcmFormat(97, "PCM", 16000, 1, 20))


def _packet(pt=97, sequence=1, *, timestamp=None, payload=None):
    return rtp.build_packet(rtp.RtpPacket(
        payload_type=pt, sequence=sequence,
        timestamp=(sequence - 1) * 320 if timestamp is None else timestamp,
        ssrc=55,
        payload=struct.pack("<320h", *([1000] * 320)) if payload is None else payload,
    ))


def _assert_signal(frame):
    values = struct.unpack(f"<{len(frame)//2}h", frame)
    assert len(values) >= 160
    assert all(950 <= sample <= 1050 for sample in values[64:-32])


def _owner_state(audio):
    return (audio.stream, audio.transport, audio.stream.lease,
            audio.sender, audio.receiver.receive_state, audio.stream.attachment)


def _assert_owner_retained(audio, previous):
    assert all(current is old for current, old in zip(_owner_state(audio), previous, strict=True))
    assert not audio.closed and not audio.transport.is_closing()
    assert not audio.stream.lease.released
    assert audio.stream.attachment.current
    assert audio.stream.attachment.owner is audio
    assert audio.stream.consumer_errors == 0


async def test_relay_normalizes_alternate_codec_and_preserves_single_codec_passthrough(media_owners):
    relay_module = sip_rtp_bridge
    pcmu, pcm = _formats()
    left = relay_module.RtpPeer("127.0.0.2", 40000, 0, pcmu.audio_format,
                               rtp_format=pcmu, send_rtp_format=pcmu, inbound_rtp_formats=(pcmu, pcm))
    right = relay_module.RtpPeer("127.0.0.3", 41000, 97, pcm.audio_format, rtp_format=pcm, send_rtp_format=pcm)
    relay = media_owners.relay(left, right)
    permanent = tuple(_owner_state(audio) for audio in (relay.left_media, relay.right_media))
    sent = relay.right_transport.sent
    relay.left_media.stream.receive(_packet(), (left.host, left.port))
    assert relay.dropped == 0
    assert len(sent) == 1
    _assert_signal(rtp.parse_packet(sent[0][0]).payload)
    # PCMU byte 0xce independently represents +988; this packet really decodes
    # and resamples to the destination's 16 kHz PCM contract.
    relay.left_media.stream.receive(
        _packet(pt=0, sequence=2, timestamp=160, payload=b"\xce" * 160),
        (left.host, left.port),
    )
    assert len(sent) == 2
    _assert_signal(rtp.parse_packet(sent[1][0]).payload)
    relay.left_media.stream.receive(_packet(pt=111, sequence=3), (left.host, left.port))
    assert len(sent) == 2
    assert relay.left_media.counters["rtp_rx"] == 2
    assert relay.left_media.counters["drop_payload"] == 1
    assert relay.dropped == 0  # Admission drops belong to the permanent leg.

    direct = media_owners.relay(right, right, left_port=42004, right_port=42006)
    direct.left_decoder.decode_packet = Mock(wraps=direct.left_decoder.decode_packet)
    direct.right_encoder.encode = Mock(wraps=direct.right_encoder.encode)
    direct.left_media.stream.receive(_packet(), (right.host, right.port))
    assert direct.left_to_right_passthrough
    assert len(direct.right_transport.sent) == 1
    assert rtp.parse_packet(direct.right_transport.sent[0][0]).payload == rtp.parse_packet(_packet()).payload
    direct.left_decoder.decode_packet.assert_not_called()
    direct.right_encoder.encode.assert_not_called()
    await relay.stop()
    assert not relay.connected
    for audio, previous in zip((relay.left_media, relay.right_media), permanent, strict=True):
        _assert_owner_retained(audio, previous)
        assert audio.attachment is None


async def test_relay_codec_update_retains_only_bounded_receive_overlap(monkeypatch, media_owners):
    module = sip_rtp_bridge
    receiver_module = rtp_audio_receiver
    now = [100.0]
    monkeypatch.setattr(receiver_module, "monotonic", lambda: now[0])
    pcmu, pcm = _formats()
    left = module.RtpPeer("127.0.0.2", 40000, 0, pcmu.audio_format,
                          rtp_format=pcmu, send_rtp_format=pcmu, inbound_rtp_formats=(pcmu, pcm))
    right = module.RtpPeer("127.0.0.3", 41000, 0, pcmu.audio_format,
                           rtp_format=pcmu, send_rtp_format=pcmu)
    relay = media_owners.relay(left, right)
    permanent = _owner_state(relay.left_media)
    attachment = relay.left_media.attachment
    sent = relay.right_transport.sent
    relay.prepare_peer_reconfiguration("left", replace(left, inbound_rtp_formats=(pcmu,)))()
    assert relay.left_media.receiver.format_for(pcm.payload_type) == pcm
    relay.left_media.stream.receive(_packet(), (left.host, left.port))
    assert not relay.left_to_right_passthrough
    assert len(sent) == 1
    packet = rtp.parse_packet(sent[0][0])
    assert packet.payload_type == pcmu.payload_type
    _assert_signal(rtp_payload_to_pcm(packet.payload, pcmu))
    now[0] += 61
    relay.left_media.stream.receive(_packet(sequence=2), (left.host, left.port))
    assert len(sent) == 1
    assert relay.left_media.receiver.format_for(pcm.payload_type) is None
    assert relay.left_media.counters["drop_payload"] == 1
    assert relay.left_media.attachment is attachment and attachment.current
    _assert_owner_retained(relay.left_media, permanent)


async def test_multiple_allowed_codecs_preserve_opus_bytes_and_clock_after_codec_switch(media_owners):
    module = sip_rtp_bridge
    opus = sdp.RtpPcmFormat(106, "OPUS", 48000, 2, 20)
    pcmu, _pcm = _formats()
    left = module.RtpPeer("127.0.0.2", 40000, 106, opus.audio_format,
                         rtp_format=opus, send_rtp_format=opus, inbound_rtp_formats=(opus, pcmu))
    right = module.RtpPeer("127.0.0.3", 41000, 106, opus.audio_format,
                          rtp_format=opus, send_rtp_format=opus, timestamp=10000)
    relay = media_owners.relay(left, right)
    permanent = tuple(_owner_state(audio) for audio in (relay.left_media, relay.right_media))
    relay.left_decoder.decode_packet = Mock(wraps=relay.left_decoder.decode_packet)
    relay.right_encoder.encode = Mock(wraps=relay.right_encoder.encode)
    opus_silence = b"\xf8\xff\xfe"
    for sequence, (pt, timestamp, payload) in enumerate([
        (106, 1000, opus_silence), (106, 1960, opus_silence),
        (0, 320, b"\xff" * 160),
        (106, 100000, opus_silence), (106, 100960, opus_silence),
    ]):
        packet = rtp.build_packet(rtp.RtpPacket(
            payload_type=pt, sequence=sequence, timestamp=timestamp, ssrc=55, payload=payload,
        ))
        relay.left_media.stream.receive(packet, (left.host, left.port))
    sent = [rtp.parse_packet(raw) for raw, _address in relay.right_transport.sent]
    assert relay.dropped == 0
    assert len(sent) == 5
    assert [packet.timestamp for packet in sent] == [10000 + 960 * i for i in range(5)]
    assert all(sent[index].payload == opus_silence for index in (0, 1, 3, 4))
    assert all(packet.payload_type == 106 for packet in sent)
    assert [call.args[0] for call in relay.left_decoder.decode_packet.call_args_list] == [0]
    assert relay.right_encoder.encode.call_count == 1
    assert relay.left_to_right_passthrough
    for audio, previous in zip((relay.left_media, relay.right_media), permanent, strict=True):
        _assert_owner_retained(audio, previous)


async def test_conference_accepts_alternate_codec_into_existing_mixer_fifo(media_owners):
    pcmu, pcm = _formats()
    contract = LocalAudioContract("call", "127.0.0.2", 40000, pcmu, pcmu,
                                       recv_formats=(pcmu, pcm), source_host="127.0.0.2")
    audio = media_owners.own(make_memory_audio_leg(contract))
    permanent = _owner_state(audio)
    room = conference.ConferenceRoom(media_owners.hass, name="Test", local_ip="127.0.0.1")
    leg = mixer_room.ConferenceLeg("call", "Door", "sip", media=audio,
        control=media_owners.registry.get_session("call").control)
    room.legs["call"] = leg
    leg.attachment = audio.connect_pcm(
        leg, lambda frame, _format: room._receive_pcm(leg, frame),
        pcm_format=mixer_room.CONFERENCE_FORMAT,
        on_discontinuity=lambda: room._clear_input(leg),
    )
    fifo = leg.in_fifo
    audio.stream.receive(_packet(), (audio.remote_host, audio.remote_port))
    assert leg.rx_packets == 1
    assert len(fifo) == 1
    _assert_signal(fifo[0])
    for sequence in (2, 3, 4):
        audio.stream.receive(_packet(sequence=sequence), (audio.remote_host, audio.remote_port))
    assert leg.rx_packets == 4
    assert leg.in_fifo is fifo and len(fifo) == 3
    assert leg.dropped_frames == 1
    for frame in fifo:
        _assert_signal(frame)
    previous = tuple(fifo)
    audio.stream.receive(_packet(pt=111, sequence=5), (audio.remote_host, audio.remote_port))
    assert leg.rx_packets == 4
    assert audio.counters["drop_payload"] == 1
    assert tuple(fifo) == previous
    assert leg.attachment.current and leg.attachment.owner is leg
    _assert_owner_retained(audio, permanent)


async def test_local_assist_media_accepts_alternate_codec_without_new_transport(media_owners):
    module = local_call_media
    pcmu, pcm = _formats()
    invite = LocalAudioContract("call", "127.0.0.2", 40000, pcmu, pcmu,
                                      recv_formats=(pcmu, pcm), source_host="127.0.0.2")
    audio = media_owners.own(make_memory_audio_leg(invite))
    permanent = _owner_state(audio)
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    session = bind_local_call_media(
        media_owners.hass, invite=invite, port=audio, reservation=None,
        session_id=invite.call_id, leg_id=invite.call_id, on_complete=None,
    )
    # Only the application task is idle. Admission, decoder, converter and
    # consumer token are the same permanent engine used by the live adapter.
    session._attachment = audio.connect_pcm(
        session, session._receive_pcm, pcm_format=module.LOCAL_PCM_FORMAT,
        on_discontinuity=session._drain_rx,
    )
    queue = session.rx_queue
    session._accepting_input = True
    try:
        audio.stream.receive(_packet(), (invite.remote_rtp_host, invite.remote_rtp_port))
        assert session.counters["rtp_rx"] == 1
        _assert_signal(queue.get_nowait())
        assert session.rx_queue is queue
        audio.stream.receive(_packet(pt=111, sequence=2), (invite.remote_rtp_host, invite.remote_rtp_port))
        assert session.counters["drop_payload"] == 1
        assert queue.empty()
        assert session._attachment.current and session._attachment.owner is session
        assert session.audio_leg is audio
        assert media_owners.registry.get_leg_media("call", "call").audio is audio
        _assert_owner_retained(audio, permanent)
    finally:
        await session.stop()
    assert audio.attachment is None
    _assert_owner_retained(audio, permanent)
