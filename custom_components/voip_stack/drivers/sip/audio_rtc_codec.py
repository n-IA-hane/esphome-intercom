# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional encoded Opus boundary for one aiortc audio transceiver.

MediaStreamTrack.recv() accepts a PyAV packet on send. On receive, aiortc
1.17.2 exposes decoded frames only. Its single private dependency here is the
receiver's jitter buffer slot. Delegate every add to the original instance,
then consume only complete Opus frames accepted by the current destination.
All other frames follow the original timestamp mapper and PCM decoder.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
import inspect
import logging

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
        from aiortc.jitterbuffer import JitterBuffer, JitterFrame

        buffer = getattr(receiver, _JITTER_SLOT, None)
        if (type(buffer) is not JitterBuffer or buffer.capacity != 16
                or tuple(inspect.signature(buffer.add).parameters) != ("packet", "retransmitted")
                or tuple(inspect.signature(JitterFrame).parameters) != ("data", "timestamp")):
            return None
        return buffer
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
        self._original = _supported_buffer(self._receiver) if transceiver.kind == "audio" else None
        # JitterFrame omits the original PT. Keep only metadata for one jitter
        # window, since the latest packet may release several earlier frames.
        self._payloads: OrderedDict[int, tuple[int, int] | None] = OrderedDict()
        if self._original is not None:
            codecs = aiortc.RTCRtpSender.getCapabilities("audio").codecs
            transceiver.setCodecPreferences(sorted(codecs, key=lambda c: c.mimeType.lower() != "audio/opus"))
            setattr(self._receiver, _JITTER_SLOT, self)

    def negotiated(self, local_sdp: str, remote_sdp: str) -> None:
        """Use the answer's chosen PT and each side's own receive limits."""
        self.source = self.target = None
        self._payloads.clear()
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
        """Delegate SRTP-admitted RTP to aiortc, including gaps and reordering."""
        pli, frames = self._original.add(packet, retransmitted=retransmitted)
        source = self.source
        if source is None:
            return pli, frames
        stamp = packet.timestamp
        self._payloads[stamp] = (None if stamp in self._payloads
                                 else (packet.payload_type, len(packet.payload)))
        remaining = []
        for frame in frames:
            metadata = self._payloads.pop(frame.timestamp, None)
            if metadata == (source.payload_type, len(frame.data)) and self._accepted(source, frame):
                continue
            remaining.append(frame)
        while len(self._payloads) > self._original.capacity:
            self._payloads.popitem(last=False)
        return pli, remaining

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
        """Restore the exact live buffer, including its prefetched packets."""
        self.source = self.target = None
        self._payloads.clear()
        if getattr(self._receiver, _JITTER_SLOT, None) is self:
            setattr(self._receiver, _JITTER_SLOT, self._original)
