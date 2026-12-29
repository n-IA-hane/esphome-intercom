"""Repeat a PCMU Assist call on one UDP registration after hanging up mid-intent."""

import asyncio
import logging
from pathlib import Path
import socket
import struct
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.components import assist_pipeline, conversation, stt, tts
from homeassistant.components.assist_pipeline.pipeline import (
    STORAGE_KEY, STORAGE_VERSION, STORAGE_VERSION_MINOR,
)
from homeassistant.helpers import intent
import pytest

from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.assist import assist_pipeline as phone_assist
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_automation_originate_ha import (
    PHONE_PASSWORD, assert_call_resources_released, register_client_capabilities, register_shared_phone,
)
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks
from .test_sip_audio_conference_ha import isolated_room as isolated_room
from .test_sip_capabilities_ha import wait_until

pytestmark = pytest.mark.ha

_PCMU = (
    b"v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Phone\r\nc=IN IP4 127.0.0.2\r\n"
    b"t=0 0\r\nm=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=ptime:20\r\na=sendrecv\r\n"
)


class Speech(stt.SpeechToTextEntity):
    """Consume actual Core audio without calling a speech provider."""

    transcript = "Hello"
    supported_languages = ["en"]
    supported_formats = [stt.AudioFormats.WAV]
    supported_codecs = [stt.AudioCodecs.PCM]
    supported_bit_rates = [stt.AudioBitRates.BITRATE_16]
    supported_sample_rates = [stt.AudioSampleRates.SAMPLERATE_16000]
    supported_channels = [stt.AudioChannels.CHANNEL_MONO]
    audio_processing = stt.SpeechAudioProcessing(False, False, False)

    async def async_process_audio_stream(self, metadata, stream):
        async for chunk in stream:
            if any(chunk):
                return stt.SpeechResult(self.transcript, stt.SpeechResultState.SUCCESS)
        raise AssertionError("STT received no caller audio")


class Reply:
    engine, token, content_type = "tts.fixture", "fixture", "audio/wav"
    media_source_id, url, supports_streaming_input = "fixture", "/fixture", False

    def delete(self):
        pass

    def async_set_message(self, message):
        assert message == "Voice reply"

    async def async_stream_result(self):
        yield struct.pack("<h", 4161) * 1600


async def _install_pipeline(hass, hass_storage, monkeypatch, agent):
    """Run the native Assist pipeline, controlling only the external providers."""
    pipeline = dict(id="repeat", name="Repeat", language="en", conversation_language="*",
                    conversation_engine="conversation.fixture", prefer_local_intents=False,
                    stt_engine="stt.fixture", stt_language="en", tts_engine="tts.fixture",
                    tts_language="en", tts_voice=None, wake_word_id=None, wake_word_entity=None)
    hass_storage[STORAGE_KEY] = {"version": STORAGE_VERSION, "minor_version": STORAGE_VERSION_MINOR,
                                "data": {"preferred_item": "repeat", "items": [pipeline]}}
    assert await assist_pipeline.async_setup(hass, {})
    speech = Speech()
    speech.entity_id = "stt.fixture"
    monkeypatch.setattr(speech, "async_write_ha_state", lambda: None)
    monkeypatch.setattr(stt, "async_get_speech_to_text_engine", lambda hass, engine: speech)
    monkeypatch.setattr(tts, "async_create_stream", lambda **kwargs: Reply())
    monkeypatch.setattr(tts, "async_get_stream", lambda hass, token: Reply())
    monkeypatch.setattr(conversation, "async_get_agent_info",
                        lambda hass, agent_id: SimpleNamespace(id=agent_id, supports_streaming=False))
    monkeypatch.setattr(conversation, "async_handle_sentence_triggers", AsyncMock(return_value=None))
    monkeypatch.setattr(conversation, "async_prepare_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(conversation, "async_converse", agent)
    return speech


async def _prepare_voice(lab, encoding, sample_rate):
    """Send the same speech sample through the negotiated telephone codec."""
    lab.runtime.assist_config.update(assist_name="Assistant", assist_pipeline="repeat",
        assist_advanced_call_context=False, assist_extension="1001", assist_endpoint_enabled=True)
    lab.roster.append(RosterEntry("Assistant", extension="1001", metadata={"virtual_endpoint": "assist_pipeline"}))
    lab.runtime.directory.replace(lab.roster)
    await register_shared_phone(lab, 0, network=True, expires=0)
    return await asyncio.to_thread(subprocess.check_output, [
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(Path(__file__).parents[1] / "assets/sounds/available.flac"),
        "-f", encoding, "-ac", "1", "-ar", str(sample_rate), "pipe:1",
    ])


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_registered_pcmu_redial_after_hangup_during_intent(queue_lab, monkeypatch, hass_storage, tmp_path, caplog):
    lab = queue_lab
    hass = lab.hass
    hass.config.config_dir = str(tmp_path)
    conversations = []
    interrupted = asyncio.Event()
    caplog.set_level(logging.DEBUG, logger=phone_assist.__name__)

    async def agent(*, conversation_id, text, **kwargs):
        assert text == "Hello"
        conversations.append(conversation_id)
        if len(conversations) == 1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise
        response = intent.IntentResponse(language="en")
        response.async_set_speech("Voice reply")
        return conversation.ConversationResult(response=response, conversation_id=conversation_id)

    await _install_pipeline(hass, hass_storage, monkeypatch, agent)
    voice = await _prepare_voice(lab, "mulaw", 8000)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as signal, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as audio:
        for channel in (signal, audio):
            channel.bind(("127.0.0.2", 0))
            channel.setblocking(False)
        for index, silence in enumerate((25, 25, 150, 25, 120)):
            silent_call = index == 4
            # Keep both sockets open across the four voice calls and the final silent call.
            client = SipCallClient(local_ip="127.0.0.2", local_name="Phone", local_uri_user="bedroom0",
                local_sip_port=signal.getsockname()[1], local_rtp_port=audio.getsockname()[1],
                username="bedroom0", password=PHONE_PASSWORD, include_common_codecs=True,
                codec_policy=CodecPolicy(audio=("PCMU",)))
            client.transport, client.protocol = await hass.loop.create_datagram_endpoint(
                lambda: SipDatagramQueueProtocol(client.queue), sock=signal.dup())
            try:
                if index == 0:
                    await register_client_capabilities(lab, 0, client, _PCMU)
                result = await client.invite(target="1001", remote_host="127.0.0.1",
                    remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
                if result in {"ringing", "progress"}:
                    result = await client.wait_for_final(timeout=3)
                assert result == "in_call"
                dialog = client.dialog
                fmt = dialog.send_format
                assert (fmt.encoding, fmt.payload_type, fmt.rtp_clock_rate, fmt.frame_ms) == ("PCMU", 0, 8000, 20)
                session = lab.calls.get_session(dialog.call_id)
                counters = session.control.application.media.counters
                target = (dialog.remote_rtp_host, dialog.remote_rtp_port)
                payload = b"\xff" * (160 * silence) + (b"" if silent_call else voice)
                for sequence, start in enumerate(range(0, len(payload), 160)):
                    if sequence == silence:
                        await wait_until(lambda: counters["rtp_rx"] >= silence)
                        assert counters["speech_gate_opens"] == counters["pipeline_runs"] == 0
                    # The source reuses its SSRC and resets the RTP clock on redial.
                    packet = struct.pack("!BBHII", 128, 0, sequence, sequence * 160, 1234567)
                    await hass.loop.sock_sendto(audio, packet + payload[start:start + 160].ljust(160, b"\xff"), target)
                    await asyncio.sleep(.02)
                    if len(conversations) > index:
                        break
                if silent_call:
                    await wait_until(lambda: counters["rtp_rx"] == silence)
                    assert counters["speech_gate_opens"] == counters["pipeline_runs"] == 0
                else:
                    await wait_until(lambda: len(conversations) == index + 1)
                    assert counters["speech_gate_opens"] == counters["pipeline_runs"] == 1
                if index and not silent_call:
                    replies = 0
                    async with asyncio.timeout(2):
                        while replies < 3:
                            raw, sender = await hass.loop.sock_recvfrom(audio, 2000)
                            if sender == target and any(byte not in (0xFF, 0x7F) for byte in raw[12:]):
                                replies += 1
                assert await client.terminate() == "remote_hangup"
                await asyncio.wait_for(session.terminated.wait(), 3)
                assert interrupted.is_set()
                assert_call_resources_released(lab)
                summaries = [message for message in caplog.messages if "Assist speech gate closed without opening" in message]
                if silent_call:
                    summary, = summaries
                    assert "pcm_peak=0" in summary and "vad_max=" in summary
                    assert "pcm_ms=0 " not in summary and dialog.call_id not in summary
                else:
                    assert not summaries
            finally:
                await client.close()
    assert len(set(conversations)) == 4


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("codec", ["L16", "OPUS"])
async def test_empty_transcripts_silently_reopen_the_same_call(isolated_room, monkeypatch, hass_storage, tmp_path, codec):
    """The telephone detects real speech. Only a nonempty transcript reaches the agent."""
    from custom_components.voip_stack.core import rtp
    from custom_components.voip_stack.core.opus_codec import OpusDecoder, OpusEncoder
    from .test_automation_originate_ha import PHONE_CAPABILITIES

    lab, hass = isolated_room, isolated_room.hass
    hass.config.config_dir = str(tmp_path)
    commands, events, expected = [], [], []

    async def agent(*, text, **kwargs):
        commands.append(text)
        response = intent.IntentResponse(language="en")
        response.async_set_speech("Voice reply")
        return conversation.ConversationResult(response=response, conversation_id=kwargs["conversation_id"])

    speech = await _install_pipeline(hass, hass_storage, monkeypatch, agent)
    observe = phone_assist.AssistConversation._pipeline_event

    class PaddedReply(Reply):
        async def async_stream_result(self):
            # A zero-mean signal avoids the codec's DC filter ringing into
            # the next turn. Synthesized speech ends with 100 ms of quiet.
            yield struct.pack("<4h", 4161, 0, -4161, 0) * 400
            yield bytes(3200)

    monkeypatch.setattr(tts, "async_get_stream", lambda *_: PaddedReply())
    onsets = []
    receive = phone_assist.PcmInput.__anext__

    async def observe_input(reader):
        frame = await receive(reader)
        if events and events[-1] == "tts-end":
            onsets.append(max(abs(s) for s, in struct.iter_unpack("<h", frame)))
        return frame

    monkeypatch.setattr(phone_assist.PcmInput, "__anext__", observe_input)

    def record(self, turn, event):
        if event.type in {"error", "tts-end"}:
            events.append(event.data["code"] if event.type == "error" else event.type)
        observe(self, turn, event)

    monkeypatch.setattr(phone_assist.AssistConversation, "_pipeline_event", record)
    opus = codec == "OPUS"
    voice = await _prepare_voice(lab, "s16le" if opus else "s16be", 16000)
    media_options = {}
    capabilities = PHONE_CAPABILITIES
    if opus:
        from custom_components.voip_stack.core.sdp import RtpPcmFormat
        offered = RtpPcmFormat(111, "OPUS", 48000, 2, 20)
        media_options = dict(supported_send_formats=[offered.audio_format], supported_recv_formats=[offered.audio_format],
                             supported_send_rtp_formats=(offered,), supported_recv_rtp_formats=(offered,))
        capabilities = _PCMU.replace(b"AVP 0", b"AVP 111").replace(b"0 PCMU/8000", b"111 opus/48000/2")
        encoder, decoder = OpusEncoder(16000, 1), OpusDecoder(16000, 1)
    client, audio = await lab.caller("bedroom0", **media_options)
    await register_client_capabilities(lab, 0, client, capabilities)
    result = await client.invite(target="1001", remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if result in {"ringing", "progress"}:
        result = await client.wait_for_final(timeout=3)
    assert result == "in_call"
    dialog = client.dialog
    fmt = dialog.send_format
    assert (fmt.encoding, fmt.rtp_clock_rate, fmt.frame_ms) == (codec, 48000 if opus else 16000, 20)
    session = lab.calls.get_session(dialog.call_id)
    media = session.control.application.media
    target = (dialog.remote_rtp_host, dialog.remote_rtp_port)
    sequence = 0
    try:
        await wait_until(lambda: media._accepting_input)
        for turn, text in enumerate(("", "   ", "Check the lights", ""), start=1):
            speech.transcript = text
            expected.append("tts-end" if text.strip() else "stt-no-text-recognized")
            reader = media._input
            for offset in range(0, len(voice), 640):
                payload = voice[offset:offset + 640].ljust(640, b"\0")
                packet = rtp.RtpPacket(fmt.payload_type, sequence, sequence * fmt.rtp_timestamp_step,
                                       1234567, encoder.encode(payload) if opus else payload)
                await hass.loop.sock_sendto(audio, rtp.build_packet(packet), target)
                sequence += 1
                await asyncio.sleep(.02)
                if media.counters["pipeline_runs"] == turn:
                    break
            sounded = False
            if text.strip():
                # Answer right after the last voiced packet, without waiting
                # for the PBX to declare itself ready. A single 20 ms word
                # onset must reach the next listener, even in the TTS padding.
                async with asyncio.timeout(3):
                    while True:
                        raw = await hass.loop.sock_recv(audio, 4096)
                        payload = rtp.parse_packet(raw).payload
                        pcm = decoder.decode(payload) if opus else payload
                        if any(abs(s) > 200 for s, in struct.iter_unpack("<h", pcm)):
                            sounded = True
                            break
                    for _ in range(5):
                        raw = await hass.loop.sock_recv(audio, 4096)
                        if opus:
                            decoder.decode(rtp.parse_packet(raw).payload)
                marker = struct.pack("<4h" if opus else ">4h", 13000, 0, -13000, 0) * 80
                packet = rtp.RtpPacket(fmt.payload_type, sequence, sequence * fmt.rtp_timestamp_step,
                                       1234567, encoder.encode(marker) if opus else marker)
                await hass.loop.sock_sendto(audio, rtp.build_packet(packet), target)
                sequence += 1
            await wait_until(lambda: not session.live or (media._accepting_input and media._input is not reader))
            if text.strip():
                await wait_until(lambda: onsets)
                assert onsets[0] > 5000
            assert events == expected
            assert session.live and lab.calls.get_session(dialog.call_id) is session
            assert media.counters["speech_gate_opens"] == media.counters["pipeline_runs"] == turn
            assert commands == (["Check the lights"] if turn >= 3 else [])
            while True:
                try:
                    raw, sender = audio.recvfrom(2000)
                except BlockingIOError:
                    break
                if sender == target:
                    payload = rtp.parse_packet(raw).payload
                    if opus:
                        pcm = decoder.decode(payload)
                        sounded |= any(abs(sample) > 200 for sample, in struct.iter_unpack("<h", pcm))
                    else:
                        sounded |= any(payload)
            assert sounded == bool(text.strip())
    finally:
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
    assert_call_resources_released(lab)
