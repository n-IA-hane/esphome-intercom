# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Reframe admitted RTP audio without changing the encoded samples."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache

from ..audio_capabilities import HA_AUDIO_CAPABILITIES
from ..packet_time import payload_octets
from ..rtp import next_timestamp
from ..rtp_codecs import CODECS
from ..sdp_parser import fmtp_parameters
from ..sdp_types import RtpPcmFormat


@dataclass(frozen=True, slots=True)
class PacketShape:
    """One integral target quantum, measured in octets or in G.723.1 frames."""

    octets: int
    ticks: int
    frames: int = 0


@lru_cache(maxsize=256)
def packet_shape(source: RtpPcmFormat, target: RtpPcmFormat) -> PacketShape | None:
    """Require the same wire representation, independent of the two payload IDs."""
    if (source.encoding != target.encoding or source.sample_rate != target.sample_rate
            or source.channels != target.channels or fmtp_parameters(source.fmtp) != fmtp_parameters(target.fmtp)):
        return None
    spec = CODECS.get(target.encoding)
    if not spec or spec.auxiliary or (not spec.octets_per_sample and spec.name != "G723"):
        return None
    if target.max_frame_ms and target.frame_ms > target.max_frame_ms:
        return None
    # This also checks G.726 codeword alignment, integral channel samples
    # and complete G.723.1 frames. G.722 uses its 8 kHz RTP clock here.
    size = payload_octets(spec, target.rtp_clock_rate, target.channels, target.frame_ms)
    if not size or size > HA_AUDIO_CAPABILITIES.transmit_payload_bytes:
        return None
    count = int(target.frame_ms / spec.frame_duration_ms) if spec.frame_duration_ms else 0
    return PacketShape(size, target.rtp_timestamp_step, count)


class EncodedPacketizer:
    """Keep less than one destination packet per direction. The leg owns ordering."""

    def __init__(self, shape: PacketShape) -> None:
        self.shape = shape
        self.tail = b""
        self.start = 0
        self.expected = 0
        self.marker = False

    def flush(self) -> tuple[bytes, int, bool] | None:
        """End a talkspurt with the remaining whole samples, without padding."""
        if not self.tail:
            return None
        result = self.tail, self.start, self.marker
        self.tail = b""
        return result

    def push(self, payload: bytes, timestamp: int, ticks: int, marker: bool,
             frames: tuple[bytes, ...] = ()) -> Iterator[tuple[bytes, int, bool]]:
        """Emit oldest first, using the timestamp of the first sample in each packet."""
        shape = self.shape
        if self.tail and (marker or self.expected != timestamp):
            if last := self.flush():
                yield last
        self.expected = next_timestamp(timestamp, ticks)
        if not self.tail:
            self.start, self.marker = timestamp, marker
            if ticks == shape.ticks:
                yield payload, timestamp, marker
                return

        if shape.frames:
            # RFC 3551 4.5.3 permits mixing 6.3, 5.3 and SID in one payload.
            from ..g723_codec import g723_frames

            if self.tail:
                frames = g723_frames(self.tail) + frames
            offset = 0
            while offset + shape.frames <= len(frames):
                yield b"".join(frames[offset:offset + shape.frames]), self.start, self.marker
                offset += shape.frames
                self.start = next_timestamp(self.start, shape.ticks)
                self.marker = False
            self.tail = b"".join(frames[offset:])
        else:
            data = self.tail + payload
            offset = 0
            while offset + shape.octets <= len(data):
                yield data[offset:offset + shape.octets], self.start, self.marker
                offset += shape.octets
                self.start = next_timestamp(self.start, shape.ticks)
                self.marker = False
            self.tail = data[offset:]
