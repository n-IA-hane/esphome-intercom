"""Negotiated symmetric encoder and RTP source-clock behavior."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_audio


import struct
import asyncio
from importlib import import_module

import pytest

from .permanent_media_support import make_memory_audio_leg
from .test_negotiated_audio_consumers import (
    _assert_owner_retained,
    _owner_state,
    media_owners as media_owners,
)
from .voip_phase1_support import _load_intercom_module, rtp, sdp, sip_client
rtp_payload = import_module(sip_client.RtpPayloadEncoder.__module__)
audio_contract = _load_intercom_module("core.media.audio_contract")


PCMU = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
PCM_RX = sdp.RtpPcmFormat(97, "PCM", 16000, 1, 20)
PCM_TX = sdp.RtpPcmFormat(112, "PCM", 16000, 1, 20)


def test_legacy_payload_imports_refer_to_the_same_production_codec_owners():
    for name in ("RtpPayloadEncoder", "RtpPayloadDecoder", "pcm_to_rtp_payload", "rtp_payload_to_pcm"):
        assert getattr(sip_client, name) is getattr(rtp_payload, name)


def test_symmetric_encoder_follows_only_negotiated_codec_and_preserves_input():
    encoder = sip_client.RtpPayloadEncoder(PCMU, send_formats=(PCMU, PCM_TX), match_received_codec=True)
    assert encoder.follow_received(PCM_RX)
    assert encoder.fmt == PCM_TX
    assert encoder.input_format == PCMU.audio_format
    samples = struct.unpack("<320h", encoder.encode(struct.pack("<160h", *([2000] * 160))))
    assert all(abs(value - 2000) <= 3 for value in samples[64:])
    assert not encoder.follow_received(sdp.RtpPcmFormat(112, "L16", 32000, 1, 20))
    assert encoder.fmt == PCM_TX
    assert encoder.follow_received(PCMU)
    assert encoder.encode(bytes(320)) == bytes([255] * 160)


def test_default_encoder_keeps_selected_codec():
    encoder = sip_client.RtpPayloadEncoder(PCMU, send_formats=(PCMU, PCM_TX))
    assert not encoder.follow_received(PCM_RX)
    assert encoder.fmt == PCMU


def test_clock_change_starts_new_source_and_same_clock_keeps_state():
    source = rtp.AudioRtpSenderState(17, 1000, 123)
    assert not source.use_clock_rate(8000)
    assert (source.sequence, source.timestamp, source.ssrc) == (17, 1000, 123)
    assert source.use_clock_rate(16000)
    second = (source.sequence, source.timestamp, source.ssrc)
    assert second[2] != 123
    assert not source.use_clock_rate(16000)
    assert (source.sequence, source.timestamp, source.ssrc) == second
    assert source.use_clock_rate(8000)
    assert source.ssrc != second[2]


def test_failed_encoder_change_leaves_active_contract_intact(monkeypatch):
    opus = sdp.RtpPcmFormat(98, "OPUS", 48000, 2, 20)
    encoder = sip_client.RtpPayloadEncoder(PCMU, send_formats=(PCMU, opus), match_received_codec=True)
    def unavailable(*_args, fmtp):
        assert fmtp == opus.fmtp
        raise RuntimeError("codec allocation failed")
    monkeypatch.setattr(rtp_payload, "OpusEncoder", unavailable)
    with pytest.raises(RuntimeError):
        encoder.follow_received(opus)
    assert encoder.fmt == PCMU
    assert encoder.encode(bytes(320)) == bytes([255] * 160)


@pytest.mark.asyncio
@pytest.mark.parametrize("symmetric", [False, True])
async def test_local_media_sends_negotiated_tx_payload_after_valid_rx(symmetric, media_owners, monkeypatch):
    media = _load_intercom_module("ha.media.local_call_media")
    contract = audio_contract.LocalAudioContract(
        call_id="local", remote_rtp_host="127.0.0.2", remote_rtp_port=40000,
        source_host="127.0.0.2",
        send_format=PCMU, recv_format=PCMU, recv_formats=(PCMU, PCM_RX),
        send_formats=(PCMU, PCM_TX), match_received_codec=symmetric,
    )
    owner = media_owners.own(make_memory_audio_leg(contract))
    permanent = _owner_state(owner)
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    session = bind_local_call_media(
        media_owners.hass, invite=contract, port=owner, reservation=None,
        session_id=contract.call_id, leg_id=contract.call_id, on_complete=None,
    )
    session._attachment = owner.connect_pcm(
        session, session._receive_pcm, pcm_format=media.LOCAL_PCM_FORMAT,
        on_discontinuity=session._drain_rx,
    )
    session._accepting_input = True
    received = rtp.build_packet(rtp.RtpPacket(
        payload_type=97, sequence=1, timestamp=0, ssrc=44,
        payload=struct.pack("<320h", *([1000] * 320)),
    ))
    sent = []
    transport = owner.transport
    sendto = transport.sendto

    def capture(raw, address):
        sendto(raw, address)
        sent.append(rtp.parse_packet(raw))
        session.closed.set()

    monkeypatch.setattr(transport, "sendto", capture)
    try:
        owner.stream.receive(received, (contract.remote_rtp_host, contract.remote_rtp_port))
        assert session.counters["rtp_rx"] == 1
        assert session._attachment.pcm_format == media.LOCAL_PCM_FORMAT
        pcm = session.rx_queue.get_nowait()
        assert len(pcm) == media.LOCAL_PCM_FORMAT.nominal_frame_bytes
        assert set(struct.unpack("<320h", pcm)) == {1000}
        expected = PCM_TX if symmetric else PCMU
        # The application keeps its PCM contract; the permanent leg encodes
        # directly at the negotiated TX rate without an intermediate old rate.
        assert session.encoder.input_format == expected.audio_format
        assert session.invite.send_format == PCMU
        source = struct.pack("<160h", *([2000] * 160))
        await session.tx_queue.put((source, PCMU.audio_format))
        await asyncio.wait_for(session._send_loop(), 1)
        assert len(sent) == 1
        assert sent[0].payload_type == (112 if symmetric else 0)
        assert len(sent[0].payload) == (640 if symmetric else 160)
        assert owner.sender.clock_rate == expected.rtp_clock_rate
        assert owner.sender.timestamp == rtp.next_timestamp(sent[0].timestamp, expected.rtp_timestamp_step)
        assert session._attachment.pcm_format == media.LOCAL_PCM_FORMAT
        if symmetric:
            samples = struct.unpack("<320h", sent[0].payload)
            assert all(abs(value - 2000) <= 3 for value in samples[64:])
        _assert_owner_retained(owner, permanent)
    finally:
        await session.stop()
    assert owner.attachment is None
    _assert_owner_retained(owner, permanent)


@pytest.mark.asyncio
@pytest.mark.parametrize("symmetric", [False, True])
async def test_conference_mixer_uses_answer_tx_mapping_without_changing_pcm_contract(symmetric, media_owners, monkeypatch):
    conference = _load_intercom_module("ha.composition.conference")
    mixer_room = _load_intercom_module("apps.conference.room")
    contract = audio_contract.LocalAudioContract(
        call_id="door", remote_rtp_host="127.0.0.2", remote_rtp_port=40000,
        source_host="127.0.0.2",
        send_format=PCMU, recv_format=PCMU, recv_formats=(PCMU, PCM_RX),
        send_formats=(PCMU, PCM_TX), match_received_codec=symmetric,
    )
    owner = media_owners.own(make_memory_audio_leg(contract))
    permanent = _owner_state(owner)
    room = conference.ConferenceRoom(media_owners.hass, name="Room", local_ip="127.0.0.1")
    leg = mixer_room.ConferenceLeg("door", "Door", "sip", media=owner,
        control=media_owners.registry.get_session("door").control)
    leg.attachment = owner.connect_pcm(
        leg, lambda pcm, _format: room._receive_pcm(leg, pcm),
        pcm_format=mixer_room.CONFERENCE_FORMAT,
        on_discontinuity=lambda: room._clear_input(leg),
    )
    session = media_owners.registry.upsert("browser", state="in_call", owner="bridge")
    browser = _load_intercom_module("drivers.ws.frame_audio_port").FrameAudioPort(
        input_format=mixer_room.CONFERENCE_FORMAT, output_format=mixer_room.CONFERENCE_FORMAT)
    participant = media_owners.registry.add_leg("browser", "browser:phone", kind=LegKind.BROWSER, role='browser_phone', state="in_call")
    bind_document_audio(participant, browser)
    other = mixer_room.ConferenceLeg("browser", "Browser", "local", media=browser,
        control=session.control)
    other.attachment = browser.prepare_consumer(other,
        on_pcm=lambda pcm, _format: room._receive_pcm(other, pcm),
        pcm_format=mixer_room.CONFERENCE_FORMAT).commit()
    document = browser.acquire_document(
        _load_intercom_module("ha.web.websocket_owner").MediaWebSocketOwner(client_id="mixer-listener"),
        is_current=lambda: True)
    room.legs.update(door=leg, browser=other)
    assert document.send(struct.pack("<320h", *([2000] * 320)))
    fifo = leg.in_fifo
    owner.stream.receive(rtp.build_packet(rtp.RtpPacket(
        payload_type=97, sequence=1, timestamp=0, ssrc=44, payload=bytes(640),
    )), (owner.remote_host, owner.remote_port))
    assert leg.rx_packets == 1
    assert leg.attachment.pcm_format == mixer_room.CONFERENCE_FORMAT
    assert len(fifo) == 1 and fifo[0] == bytes(mixer_room.CONFERENCE_FRAME_BYTES)
    sent = []
    emitted = asyncio.Event()
    transport = owner.transport
    sendto = transport.sendto

    def capture(raw, address):
        sendto(raw, address)
        sent.append(rtp.parse_packet(raw))
        emitted.set()

    monkeypatch.setattr(transport, "sendto", capture)
    mixer = asyncio.create_task(room._mix_loop())
    try:
        await asyncio.wait_for(emitted.wait(), 1)
    finally:
        # Stop scheduling after the first real tick without pretending the
        # call or its permanent media owner has ended.
        mixer.cancel()
        outcomes = await asyncio.gather(mixer, return_exceptions=True)
    try:
        heard = await asyncio.wait_for(document.receive(), 1)
    finally:
        await participant.close(_load_intercom_module("pbx.call.causes").TerminalReason.COMPLETED)
    assert isinstance(outcomes[0], asyncio.CancelledError)
    expected = PCM_TX if symmetric else PCMU
    assert owner.encoder.input_format == expected.audio_format
    assert owner.contract.send_format == PCMU
    assert owner.tx_converter.src == mixer_room.CONFERENCE_FORMAT
    assert owner.tx_converter.dst == expected.audio_format
    assert leg.attachment.pcm_format == mixer_room.CONFERENCE_FORMAT
    assert leg.in_fifo is fifo and not fifo
    assert len(sent) == 1
    assert sent[0].payload_type == (112 if symmetric else 0)
    assert len(sent[0].payload) == (640 if symmetric else 160)
    assert owner.sender.clock_rate == expected.rtp_clock_rate
    assert owner.sender.timestamp == rtp.next_timestamp(sent[0].timestamp, expected.rtp_timestamp_step)
    if symmetric:
        samples = struct.unpack("<320h", sent[0].payload)
        assert all(abs(value - 2000) <= 5 for value in samples[64:])
    assert heard == bytes(mixer_room.CONFERENCE_FRAME_BYTES)
    assert leg.attachment.current and leg.attachment.owner is leg
    _assert_owner_retained(owner, permanent)
