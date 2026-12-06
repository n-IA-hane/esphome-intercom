"""Bridge packet-time alternatives come from the actual listener TX policy."""

from dataclasses import replace
import struct
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.media.bridge import plan_caller_audio
from custom_components.voip_stack.core.media.capability import AnswerOrder, MediaCompatibility
from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver
from custom_components.voip_stack.drivers.sip.bridge_contract import bridge_source_audio
from custom_components.voip_stack.drivers.sip.sip_client import RtpPayloadEncoder
from custom_components.voip_stack.drivers.sip.sip_listener import SipUdpEndpoint


pytestmark = pytest.mark.ha


OFFER = (
    "v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Independent peer\r\n"
    "c=IN IP4 127.0.0.2\r\nt=0 0\r\nm=audio 35000 RTP/AVP 96 97\r\n"
    "a=rtpmap:96 L16/16000/1\r\na=rtpmap:97 L16/48000/1\r\n"
    "a=ptime:10\r\na=maxptime:10\r\na=sendrecv\r\n"
)


def parse_with_send_formats(formats):
    endpoint = SipUdpEndpoint(
        local_ip="127.0.0.1", local_sip_port=5060, local_rtp_port=40000,
        supported_formats=formats, supported_send_formats=formats,
        supported_recv_formats=[AudioFormat(16000, frame_ms=20)], on_invite=None,
    )
    request = sip.parse_message(sip.build_request("INVITE", "sip:phone@127.0.0.1", [
        ("Via", "SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bK-local-tx"),
        ("From", "<sip:peer@127.0.0.2>;tag=source"), ("To", "<sip:phone@127.0.0.1>"),
        ("Call-ID", "local-transmit-policy"), ("CSeq", "1 INVITE"),
        ("Contact", "<sip:peer@127.0.0.2:5060>"), ("Content-Type", "application/sdp"),
    ], OFFER.encode()))
    return endpoint._parse_invite(request, ("127.0.0.2", 5060))


@pytest.mark.parametrize("other", [None, AudioFormat(16000, "s24le", 1, 10),
                                  AudioFormat(16000, "s16le", 2, 10)])
def test_bridge_uses_real_dynamic_backend_without_inventing_local_capability_rows(other):
    formats = [AudioFormat(16000, frame_ms=20), AudioFormat(48000, frame_ms=10)]
    if other is not None:
        formats.append(other)
    invite = parse_with_send_formats(formats)
    assert invite is not None
    assert invite.local_send_capabilities == tuple(formats)
    destination = SimpleNamespace(
        recv_format=sdp.RtpPcmFormat(100, "L16", 16000, 1, 20),
        send_format=sdp.RtpPcmFormat(101, "L16", 48000, 1, 10),
    )
    selected = bridge_source_audio(invite, destination)
    assert (selected.send_format.sample_rate, selected.send_format.frame_ms) == (16000, 10)
    assert selected.local_send_capabilities is invite.local_send_capabilities
    assert selected.local_recv_capabilities is invite.local_recv_capabilities


def test_20ms_preference_uses_backend10ms_with_receiver_maxptime10():
    preferred=AudioFormat(16000,frame_ms=20)
    invite=parse_with_send_formats([preferred])
    assert invite is not None
    assert invite.local_send_capabilities==(preferred,)
    assert invite.send_format.audio_format==AudioFormat(16000,frame_ms=10)
    assert HA_AUDIO_CAPABILITIES.supports_rtp(invite.send_format)
    assert invite.send_format.frame_ms<=sdp.parse_sdp(OFFER)['maxptime']==10
    assert invite.recv_format.frame_ms==20
    values=tuple(range(-80,80))
    pcm=struct.pack('<160h',*values)
    payload=RtpPayloadEncoder(invite.send_format).encode(pcm)
    assert payload==struct.pack('!160h',*values)
    assert RtpAudioReceiver(invite.send_format).decode(invite.send_format.payload_type,payload)==[pcm]


def test_answered_source_retains_the_existing_media_contract():
    invite = parse_with_send_formats([AudioFormat(16000, frame_ms=20), AudioFormat(48000, frame_ms=10)])
    invite = replace(invite, initial_response_sent=True)
    destination = SimpleNamespace(
        recv_format=sdp.RtpPcmFormat(100, "L16", 16000, 1, 20),
        send_format=sdp.RtpPcmFormat(101, "L16", 48000, 1, 10),
    )
    assert bridge_source_audio(invite, destination) is invite


def test_receive_geometry_comparison_does_not_construct_a_fractional_frame():
    invite = parse_with_send_formats([AudioFormat(16000, frame_ms=20), AudioFormat(48000, frame_ms=10)])
    source_receive = AudioFormat(16000, frame_ms=16)
    destination_send = AudioFormat(44100, frame_ms=20)
    invite = replace(invite,
        recv_format=sdp.RtpPcmFormat(96, "L16", source_receive.sample_rate, 1, source_receive.frame_ms),
        local_recv_capabilities=(source_receive,),
        remote_sdp=invite.remote_sdp.replace(b"a=ptime:10", b"a=ptime:16").replace(b"a=maxptime:10", b"a=maxptime:32"),
    )
    destination = SimpleNamespace(
        recv_format=sdp.RtpPcmFormat(100, "L16", 48000, 1, 10),
        send_format=sdp.RtpPcmFormat(101, "L16", destination_send.sample_rate, 1, destination_send.frame_ms),
    )
    selected = bridge_source_audio(invite, destination)
    assert selected.recv_format.audio_format == source_receive
    assert selected.recv_format is invite.recv_format
    answer = sdp.build_answer_directional('127.0.0.1', '127.0.0.1', 40000,
        selected.send_format, selected.recv_format, remote_sdp=invite.remote_sdp)
    assert 'a=ptime:16\r\n' in answer
    values = tuple(range(-128, 128))
    assert RtpAudioReceiver(selected.recv_format).decode(96, struct.pack('!256h', *values)) == [
        struct.pack('<256h', *values)]


def parse_offer(body, send_formats, recv_formats):
    endpoint = SipUdpEndpoint(
        local_ip="127.0.0.1", local_sip_port=5060, local_rtp_port=40000,
        supported_formats=list(send_formats), supported_send_formats=list(send_formats),
        supported_recv_formats=list(recv_formats), on_invite=None,
    )
    request = sip.parse_message(sip.build_request("INVITE", "sip:phone@127.0.0.1", [
        ("Via", "SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bK-bridge-quality"),
        ("From", "<sip:peer@127.0.0.2>;tag=source"), ("To", "<sip:phone@127.0.0.1>"),
        ("Call-ID", "bridge-quality"), ("CSeq", "1 INVITE"),
        ("Contact", "<sip:peer@127.0.0.2:5060>"), ("Content-Type", "application/sdp"),
    ], body.encode()))
    return endpoint._parse_invite(request, ("127.0.0.2", 5060))


def test_uncompressed_caller_keeps_its_receive_rate_when_the_destination_sends_less():
    from custom_components.voip_stack.core.audio_format import HA_SIP_PCM_RX_FORMATS, HA_SIP_PCM_TX_FORMATS

    # A phone that receives 48 kHz and transmits 16 kHz, calling a phone with the same profile.
    invite = parse_offer(
        "v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Wideband receiver\r\n"
        "c=IN IP4 127.0.0.2\r\nt=0 0\r\nm=audio 35000 RTP/AVP 96 97\r\n"
        "a=rtpmap:96 L16/48000/1\r\na=rtpmap:97 L16/16000/1\r\n"
        "a=ptime:10\r\na=sendrecv\r\n",
        HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS,
    )
    assert (invite.send_format.sample_rate, invite.send_format.frame_ms) == (48000, 10)
    assert (invite.recv_format.sample_rate, invite.recv_format.frame_ms) == (16000, 20)
    destination = SimpleNamespace(
        recv_format=sdp.RtpPcmFormat(97, "L16", 16000, 1, 20),
        send_format=sdp.RtpPcmFormat(96, "L16", 48000, 1, 10),
    )

    selected = bridge_source_audio(invite, destination)

    # The destination transmits 16 kHz. The bridge resamples; the caller is not lowered.
    assert (selected.send_format.encoding, selected.send_format.sample_rate, selected.send_format.frame_ms) == (
        "L16", 48000, 10)
    assert (selected.recv_format.sample_rate, selected.recv_format.frame_ms) == (16000, 20)


def compressed_caller(*, pcma_only=False):
    from custom_components.voip_stack.core.audio_format import HA_TRUNK_AUDIO_FORMATS

    body = (
        "v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Ordinary softphone\r\n"
        "c=IN IP4 127.0.0.2\r\nt=0 0\r\nm=audio 35000 RTP/AVP 9 8 0\r\n"
        "a=rtpmap:9 G722/8000\r\na=rtpmap:8 PCMA/8000\r\na=rtpmap:0 PCMU/8000\r\n"
        "a=ptime:20\r\na=sendrecv\r\n")
    if pcma_only:
        body = body.replace("RTP/AVP 9 8 0", "RTP/AVP 8")
        body = body.replace("a=rtpmap:9 G722/8000\r\n", "").replace("a=rtpmap:0 PCMU/8000\r\n", "")
    return parse_offer(body, HA_TRUNK_AUDIO_FORMATS, HA_TRUNK_AUDIO_FORMATS)


def test_compressed_caller_still_follows_the_destination_codec_to_avoid_coding_twice():
    invite = compressed_caller(pcma_only=True)
    assert invite.send_format.encoding == invite.recv_format.encoding == "PCMA"
    pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)

    selected = plan_caller_audio(invite.remote_sdp,
        sdp.RtpPcmDirection(invite.send_format,invite.recv_format,invite.recv_formats,invite.send_formats),
        sdp.RtpPcmDirection(pcma,pcma),codec_policy=invite.codec_policy,
        send_capabilities=invite.local_send_capabilities,receive_capabilities=invite.local_recv_capabilities,
        capabilities=invite.local_audio_capabilities,
        compatibility=MediaCompatibility(answer_order=AnswerOrder.LOCAL)).caller

    assert selected.send.encoding == selected.recv.encoding == "PCMA"
    assert selected.send.payload_type == selected.recv.payload_type == 8


def test_compressed_caller_keeps_peer_transmit_preference_with_independent_receive_codec():
    invite = compressed_caller()
    pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    selected = bridge_source_audio(invite, SimpleNamespace(recv_format=pcma, send_format=pcma))

    assert (selected.send_format.encoding,selected.send_format.payload_type)==("G722",9)
    assert (selected.recv_format.encoding,selected.recv_format.payload_type)==("G722",9)
    answer=sdp.build_answer_directional('127.0.0.1','127.0.0.1',40000,
        selected.send_format,selected.recv_format,recv_formats=selected.recv_formats,
        send_formats=selected.send_formats,remote_sdp=selected.remote_sdp)
    assert sdp.offered_pcm_formats(answer)[0].encoding=="G722"
