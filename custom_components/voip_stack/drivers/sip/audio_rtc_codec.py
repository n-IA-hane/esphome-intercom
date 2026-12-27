# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional encoded Opus boundary for one aiortc audio transceiver.

MediaStreamTrack.recv() accepts a PyAV packet on send. On receive, aiortc
1.17.2 exposes decoded frames only. Its single private dependency here is the
receiver's jitter buffer slot. Use the shared RTP sequence window for Opus,
where each packet is a complete access unit. Other negotiations retain
aiortc's own jitter buffer. PCM conversion still uses its decoder.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
import inspect
import logging
from time import monotonic

import aiortc
from av import Packet

from ...core import rtp
from ...core.sdp_document import SdpDocument
from ...core.sdp_parser import fmtp_parameters, parse_media_sections, parse_packet_time, section_rtpmap
from ...core.sdp_types import RtpPcmFormat

_LOGGER = logging.getLogger(__name__)
_TIME_BASE = Fraction(1, 48000)
_JITTER_SLOT = "_RTCRtpReceiver__jitter_buffer"


def opus_packet(payload: bytes, timestamp: int) -> Packet:
    """Supply one validated Opus access unit to aiortc's ordinary sender."""
    duration = rtp.opus_packet_duration_ms(payload)
    packet = Packet(payload)
    packet.time_base = _TIME_BASE
    packet.pts = packet.dts = timestamp
    packet.duration = round(duration * 48)
    return packet


def _opus(sdp: str, payload_type: int | None = None) -> RtpPcmFormat | None:
    """Read the receiver envelope of the single authorized audio section."""
    document = SdpDocument.parse(sdp)
    _, _, sections = parse_media_sections(sdp)
    if len(sections) != 1:
        return None
    section = sections[0]
    if section["media"] != "audio" or not section["port"] or section["direction"] != "sendrecv":
        return None
    pt = int(section["formats"][0]) if payload_type is None else payload_type
    if (str(pt) not in section["formats"] or not 0 <= pt <= 127
            or section_rtpmap(section, pt) != ("OPUS", 48000, 2)):
        return None
    fmtp = section["fmtp"].get(pt, "")
    minimum = fmtp_parameters(fmtp).get("minptime")
    lower = parse_packet_time(minimum) if minimum else 0
    upper = 120
    preferred = 0
    in_audio = False
    for line in document.lines:
        if line.startswith("m="):
            in_audio = True
        elif in_audio and line.startswith("a=ptime:"):
            preferred = parse_packet_time(line.partition(":")[2])
        elif in_audio and line.startswith("a=minptime:"):
            lower = max(lower, parse_packet_time(line.partition(":")[2]))
        elif in_audio and line.startswith("a=maxptime:"):
            upper = min(upper, parse_packet_time(line.partition(":")[2]))
    if lower > upper or preferred > upper:
        return None
    return RtpPcmFormat(pt, "OPUS", 48000, 2, preferred or min(20, upper), lower, upper, fmtp)


def _supported_buffer(receiver):
    """Decline private interposition unless the installed contract is exact."""
    if getattr(aiortc, "__version__", None) != "1.17.2" or type(receiver) is not aiortc.RTCRtpReceiver:
        return None
    try:
        from aiortc.jitterbuffer import JitterBuffer, JitterFrame, MAX_MISORDER

        buffer = getattr(receiver, _JITTER_SLOT, None)
        if (type(buffer) is not JitterBuffer or buffer.capacity != 16
                or tuple(inspect.signature(buffer.add).parameters) != ("packet", "retransmitted")
                or tuple(inspect.signature(JitterFrame).parameters) != ("data", "timestamp")):
            return None
        return buffer, JitterFrame, MAX_MISORDER
    except (ImportError, AttributeError, TypeError, ValueError):
        return None


class RtcAudioCodec:
    """Own only this receiver's encoded-frame decision, never its transport."""

    def __init__(self, transceiver: aiortc.RTCRtpTransceiver,
                 consume: Callable[[bytes, RtpPcmFormat, int], bool]):
        self.source: RtpPcmFormat | None = None
        self.target: RtpPcmFormat | None = None
        self._consume = consume
        self._receiver = transceiver.receiver
        binding = _supported_buffer(self._receiver) if transceiver.kind == "audio" else None
        self._original = None
        self._ssrc = None
        # The playout clock already absorbs jitter. Ordered packets need no
        # second prefill. Wait less than one 20 ms packet for a missing sequence.
        self._voice = rtp.RtpReorderBuffer(max_delay=.015, max_packets=2)
        if binding:
            self._original, self._frame, self._max_misorder = binding
            codecs = aiortc.RTCRtpSender.getCapabilities("audio").codecs
            transceiver.setCodecPreferences(sorted(codecs, key=lambda c: c.mimeType.lower() != "audio/opus"))
            setattr(self._receiver, _JITTER_SLOT, self)

    def negotiated(self, local_sdp: str, remote_sdp: str) -> None:
        """Use the answer's chosen PT and each side's own receive limits."""
        self.source = self.target = None
        self._voice.reset()
        if getattr(self._receiver, _JITTER_SLOT, None) is not self:
            return
        try:
            source = _opus(local_sdp)
            target = _opus(remote_sdp, source.payload_type) if source else None
        except ValueError:
            return
        if source is not None and target is not None:
            self.source, self.target = source, target

    def add(self, packet, retransmitted=False):
        """RFC 7587 section 4.2 carries exactly one Opus packet per RTP payload."""
        source = self.source
        if source is None:
            return self._original.add(packet, retransmitted=retransmitted)
        expected = self._voice.expected
        if self._ssrc != packet.ssrc:
            self._voice.reset()
            self._ssrc = packet.ssrc
        elif expected is not None and not retransmitted:
            # Follow aiortc's restart rule, preserving 16-bit sequence wrap.
            behind = (expected - packet.sequence_number) & 0xFFFF
            if self._max_misorder <= behind < 0x8000:
                self._voice.reset()
        remaining = []
        for ready in self._voice.push(packet.sequence_number, packet, monotonic()):
            frame = self._frame(data=ready.payload, timestamp=ready.timestamp)
            if ready.payload_type == source.payload_type and self._accepted(source, frame):
                continue
            remaining.append(frame)
        return False, remaining

    def _accepted(self, source, frame):
        try:
            duration = rtp.opus_packet_duration_ms(frame.data)
            if duration > source.max_frame_ms or len(frame.data) > rtp.MAX_RTP_PAYLOAD_BYTES:
                return False
            # The forwarding decision concerns this actual packet. A peer can
            # send shorter packets than the preferred SDP packetization time.
            actual = replace(source, frame_ms=duration, max_frame_ms=duration)
            return self._consume(frame.data, actual, frame.timestamp)
        except rtp.RtpError:
            return False
        except Exception:
            _LOGGER.debug("Encoded Opus consumer unavailable", exc_info=True)
            return False

    def close(self) -> None:
        """Detach only this adapter and release pending frames."""
        self.source = self.target = None
        self._voice.reset()
        if getattr(self._receiver, _JITTER_SLOT, None) is self:
            setattr(self._receiver, _JITTER_SLOT, self._original)
