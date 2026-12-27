# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""RTP v2 packet helpers for PCM audio."""

from __future__ import annotations

import math

from dataclasses import dataclass, field
import secrets
import struct
from typing import Protocol

from .audio_capabilities import HA_AUDIO_CAPABILITIES
from .rtp_codecs import CODECS, OCTETS_PER_SAMPLE
from .sdp_types import RtpPcmFormat


RTP_VERSION = 2
DEFAULT_REORDER_DELAY = 0.020
DEFAULT_REORDER_PACKETS = 128
RTP_HEADER_SIZE = 12
MAX_RTP_PAYLOAD_BYTES = 1400
MAX_RTP_RECEIVE_PAYLOAD_BYTES = 65507
# Audio is decoded in-process and has a much smaller useful payload envelope
# than generic RTP (which is also used by video).  This ceiling still covers
# every supported PCM frame and a 20 ms Opus packet containing 2.5 ms frames.
MAX_AUDIO_RTP_PAYLOAD_BYTES = 12 * 1024
_MAX_OPUS_FRAME_BYTES = 1275
_MIN_OPUS_FRAME_US = 2500
_RTP_HEADER = struct.Struct("!BBHII")


class RtpError(ValueError):
    """Malformed RTP packet."""


class _AudioRtpFormat(Protocol):
    @property
    def encoding(self) -> str: ...
    @property
    def sample_rate(self) -> int: ...
    @property
    def channels(self) -> int: ...
    @property
    def frame_ms(self) -> float: ...


@dataclass(frozen=True, slots=True)
class RtpPacket:
    payload_type: int
    sequence: int
    timestamp: int
    ssrc: int
    payload: bytes
    marker: bool = False

    def audio_duration_ms(self, fmt: RtpPcmFormat) -> float:
        return audio_payload_duration_ms(self.payload, fmt)


@dataclass(frozen=True, slots=True, kw_only=True)
class G723Packet(RtpPacket):
    """Framing belongs to a single received packet, including its reorder wait."""

    fmt: RtpPcmFormat
    frames: tuple[bytes, ...] = field(init=False)
    duration_ms: int = field(init=False)

    def __post_init__(self) -> None:
        framing = _validate_audio_payload(self.payload, self.fmt)
        if framing is None:
            raise RtpError("Expected a G.723.1 payload mapping")
        object.__setattr__(self, "frames", framing[0])
        object.__setattr__(self, "duration_ms", framing[1])

    def audio_duration_ms(self, fmt: RtpPcmFormat) -> float:
        return self.duration_ms


@dataclass(slots=True)
class AudioRtpSenderState:
    """RTP audio source identity owned by one SIP call, not one WebSocket."""

    sequence: int
    timestamp: int
    ssrc: int
    clock_rate: int = 0

    def use_clock_rate(self, clock_rate: int) -> bool:
        return use_audio_clock(self, clock_rate)

    @classmethod
    def create(cls, *, ssrc: int = 0) -> "AudioRtpSenderState":
        return cls(
            sequence=secrets.randbelow(0x10000),
            timestamp=secrets.randbelow(0x100000000),
            ssrc=int(ssrc) & 0xFFFFFFFF or secrets.randbelow(0xFFFFFFFF) + 1,
        )


class _AudioSourceClock(Protocol):
    clock_rate: int
    ssrc: int
    sequence: int
    timestamp: int


def use_audio_clock(source: _AudioSourceClock, clock_rate: int) -> bool:
    """Use a new SSRC when switching RTP clocks, as recommended by RFC 7160.

    Audio sources here do not emit RTCP. Each call owns its sequence/timestamp
    state; neither another leg's PT nor its RTP source identity is copied.
    """
    changed = bool(source.clock_rate and source.clock_rate != clock_rate)
    if changed:
        fresh = AudioRtpSenderState.create()
        if fresh.ssrc == source.ssrc:
            fresh.ssrc = (source.ssrc + 1) & 0xFFFFFFFF or 1
        source.sequence, source.timestamp, source.ssrc = fresh.sequence, fresh.timestamp, fresh.ssrc
    source.clock_rate = clock_rate
    return changed


def audio_payload_size_limit(fmt: RtpPcmFormat) -> int:
    """Return the receive limit for one negotiated audio RTP payload."""

    try:
        encoding = str(fmt.encoding).strip().upper()
        sample_rate = int(fmt.sample_rate)
        channels = int(fmt.channels)
        frame_ms = float(fmt.frame_ms)
        max_frame_ms = float(getattr(fmt, "max_frame_ms", 0) or 0)
    except (AttributeError, TypeError, ValueError) as err:
        raise RtpError("invalid RTP audio format") from err
    if sample_rate <= 0 or channels <= 0 or (frame_ms <= 0 and encoding != "CN"):
        raise RtpError("invalid RTP audio format")
    spec = CODECS.get(encoding)
    # An omitted SDP maxptime leaves the local decoder's safety limit in force.
    # A peer may send a longer valid packet than the preferred receive ptime.
    limit_ms = max_frame_ms or HA_AUDIO_CAPABILITIES.max_receive_packet_ms(fmt)
    codec_limit: float
    if encoding == "CN":
        from .comfort_noise import MAX_CN_PAYLOAD_BYTES

        codec_limit = MAX_CN_PAYLOAD_BYTES
    elif spec is not None and spec.frame_duration_ms and spec.max_frame_octets:
        if frame_ms % spec.frame_duration_ms:
            raise RtpError("RTP audio ptime does not contain whole codec frames")
        codec_limit = math.floor(limit_ms / spec.frame_duration_ms) * spec.max_frame_octets * channels
    elif encoding == "OPUS":
        # RFC 6716 permits multiple same-duration frames in one Opus packet.
        # Bound the maximum frame count by the receive limit and include the
        # worst-case two-byte VBR length field per frame.
        frame_us = limit_ms * 1000
        frame_count = max(1, (frame_us + _MIN_OPUS_FRAME_US - 1) // _MIN_OPUS_FRAME_US)
        codec_limit = frame_count * (_MAX_OPUS_FRAME_BYTES + 2)
    else:
        bytes_per_sample = OCTETS_PER_SAMPLE.get(encoding)
        if bytes_per_sample is None:
            raise RtpError(f"unsupported RTP audio encoding {encoding or '<empty>'}")
        sample_numerator = sample_rate * frame_ms
        if not math.isclose(sample_numerator / 1000, round(sample_numerator / 1000), abs_tol=1e-8):
            raise RtpError("RTP audio ptime does not produce whole samples")
        if spec is not None and round(sample_numerator / 1000) % spec.sample_quantum:
            raise RtpError("RTP audio ptime ends inside a codeword/octet quantum")
        codec_limit = math.floor(sample_rate * limit_ms / 1000) * channels * bytes_per_sample
    return int(min(codec_limit, MAX_AUDIO_RTP_PAYLOAD_BYTES))


def _g723_framing(payload: bytes) -> tuple[tuple[bytes, ...], int]:
    from .g723_codec import g723_frames

    # RFC 3551 4.5.3: both speech rates and SID have the same frame duration.
    try:
        frames = g723_frames(payload)
    except ValueError as error:
        raise RtpError(str(error)) from error
    frame_ms = CODECS["G723"].frame_duration_ms
    assert frame_ms is not None
    return frames, len(frames) * frame_ms


def validated_audio_packet(packet: RtpPacket, fmt: RtpPcmFormat) -> RtpPacket:
    """Keep the original packet for codecs that need no variable frame boundaries."""
    if fmt.encoding != "G723":
        validate_audio_payload_size(packet.payload, fmt)
        return packet
    if isinstance(packet, G723Packet) and packet.fmt == fmt:
        return packet
    return G723Packet(packet.payload_type, packet.sequence, packet.timestamp, packet.ssrc,
                      packet.payload, packet.marker, fmt=fmt)


def validate_audio_payload_size(payload: bytes, fmt: RtpPcmFormat) -> None:
    """Reject an audio payload that exceeds its negotiated codec envelope."""
    _validate_audio_payload(payload, fmt)


def _validate_audio_payload(payload: bytes, fmt: RtpPcmFormat) -> tuple[tuple[bytes, ...], int] | None:
    limit = audio_payload_size_limit(fmt)
    if len(payload) > limit:
        raise RtpError(
            f"RTP audio payload too large for {fmt.encoding}/{fmt.sample_rate}/"
            f"{fmt.channels}/{fmt.frame_ms}ms: {len(payload)} bytes; max is {limit}"
        )
    if fmt.encoding == "OPUS":
        duration = opus_packet_duration_ms(payload)
        maximum = float(getattr(fmt, "max_frame_ms", 0) or 120)
        if duration > maximum:
            raise RtpError(f"Opus packet duration {duration:g} ms exceeds maxptime {maximum:g} ms")
    spec = CODECS.get(fmt.encoding)
    if spec is not None and spec.pyav_decoder == "g726le":
        if spec.bits_per_sample is None:
            raise RtpError("G.726 requires a declared codeword width")
        quantum_bytes = spec.sample_quantum * spec.bits_per_sample // 8
        if not payload or len(payload) % quantum_bytes:
            raise RtpError("RTP audio payload ends inside a codeword/octet quantum")
    elif fmt.encoding == "G723":
        # The byte ceiling alone cannot bound the number of short speech or SID frames.
        frames, duration = _g723_framing(payload)
        maximum = fmt.max_frame_ms or HA_AUDIO_CAPABILITIES.max_receive_packet_ms(fmt)
        if duration > maximum:
            raise RtpError(f"G.723.1 packet duration {duration:g} ms exceeds receive limit {maximum:g} ms")
        return frames, duration
    elif fmt.encoding == "CN":
        if not payload or payload[0] & 0x80 or 255 in payload[1:]:
            raise RtpError("Invalid RFC 3389 comfort-noise payload")
    elif fmt.encoding in {"L16", "L24", "PCM", "PCMA", "PCMU", "G722"}:
        stride = (2 if fmt.encoding in {"L16", "PCM"} else 3 if fmt.encoding == "L24" else 1) * fmt.channels
        if not payload or len(payload) % stride:
            raise RtpError("RTP audio payload is empty or not sample-aligned")
    return None


def opus_packet_duration_ms(payload: bytes) -> float:
    """Validate RFC 6716 section 3 framing and return actual media duration."""
    if not payload:
        raise RtpError("empty Opus packet")
    config, code = payload[0] >> 3, payload[0] & 3
    frame_ms = ((10, 20, 40, 60)[config & 3] if config < 12 else
                (10, 20)[config & 1] if config < 16 else
                (2.5, 5, 10, 20)[config & 3])
    offset, end = 1, len(payload)

    def length() -> int:
        nonlocal offset
        if offset >= end:
            raise RtpError("truncated Opus frame length")
        first = payload[offset]
        offset += 1
        if first < 252:
            return first
        if offset >= end:
            raise RtpError("truncated Opus two-byte frame length")
        second = payload[offset]
        offset += 1
        return first + 4 * second

    if code == 0:
        sizes = [end - offset]
    elif code == 1:
        if (end - offset) % 2:
            raise RtpError("unequal Opus CBR frame lengths")
        sizes = [(end - offset) // 2] * 2
    elif code == 2:
        first = length()
        sizes = [first, end - offset - first]
    else:
        if offset >= end:
            raise RtpError("missing Opus frame count")
        control = payload[offset]
        offset += 1
        count = control & 63
        if not 1 <= count <= 48 or count * frame_ms > 120:
            raise RtpError("invalid Opus frame count or duration")
        padding = 0
        if control & 64:
            while True:
                if offset >= end:
                    raise RtpError("truncated Opus padding length")
                value = payload[offset]
                offset += 1
                padding += 254 if value == 255 else value
                if value != 255:
                    break
            end -= padding
            if end < offset:
                raise RtpError("Opus padding exceeds packet length")
        if control & 128:
            sizes = [length() for _ in range(count - 1)]
            sizes.append(end - offset - sum(sizes))
        else:
            if (end - offset) % count:
                raise RtpError("unequal Opus CBR frame lengths")
            sizes = [(end - offset) // count] * count
    if any(size < 0 or size > _MAX_OPUS_FRAME_BYTES for size in sizes):
        raise RtpError("invalid Opus frame length")
    duration = len(sizes) * frame_ms
    if duration > 120:
        raise RtpError("Opus packet duration exceeds 120 ms")
    return duration


def audio_payload_duration_ms(payload: bytes, fmt: _AudioRtpFormat) -> float:
    """Media duration from validated encoded data, independent of preferred ptime."""
    if fmt.encoding == "OPUS":
        return opus_packet_duration_ms(payload)
    spec = CODECS.get(fmt.encoding)
    if fmt.encoding == "G723":
        return _g723_framing(payload)[1]
    if spec is not None and spec.octets_per_sample:
        return len(payload) * 1000 / (spec.octets_per_sample * fmt.channels * fmt.sample_rate)
    return fmt.frame_ms


class RtpReorderBuffer[_T]:
    """Small RFC 3550 sequence reorder window with a bounded gap wait.

    The caller supplies monotonic time.  A missing packet delays later packets
    for at most ``max_delay``; after that the gap is counted and media moves on.
    No periodic polling task is required because ``next_deadline`` can be used
    as the timeout of the next queue read.
    """

    def __init__(
        self,
        *,
        max_delay: float = DEFAULT_REORDER_DELAY,
        max_packets: int = DEFAULT_REORDER_PACKETS,
    ) -> None:
        self.max_delay = max(0.0, float(max_delay))
        self.max_packets = max(2, int(max_packets))
        self.expected: int | None = None
        self._pending: dict[int, tuple[_T, float]] = {}
        self.duplicates = 0
        self.late = 0
        self.lost = 0
        self.reordered = 0
        self.max_depth = 0

    @staticmethod
    def _ahead(sequence: int, expected: int) -> int:
        return (int(sequence) - int(expected)) & 0xFFFF

    @property
    def next_deadline(self) -> float | None:
        if self.expected is None or not self._pending or self.expected in self._pending:
            return None
        return min(arrival for _item, arrival in self._pending.values()) + self.max_delay

    def push(self, sequence: int, item: _T, now: float) -> list[_T]:
        sequence &= 0xFFFF
        now = float(now)
        if self.expected is None:
            self.expected = sequence
        delta = self._ahead(sequence, self.expected)
        if delta >= 0x8000:
            self.late += 1
            return []
        if sequence in self._pending:
            self.duplicates += 1
            return []
        if delta:
            self.reordered += 1
        self._pending[sequence] = (item, now)
        self.max_depth = max(self.max_depth, len(self._pending))
        return self._drain(now, force=len(self._pending) > self.max_packets)

    def flush(self, now: float, *, force: bool = False) -> list[_T]:
        return self._drain(float(now), force=force)

    def _drain(self, now: float, *, force: bool) -> list[_T]:
        out: list[_T] = []
        while self.expected is not None and self._pending:
            current = self._pending.pop(self.expected, None)
            if current is not None:
                out.append(current[0])
                self.expected = next_sequence(self.expected)
                continue
            oldest = min(arrival for _item, arrival in self._pending.values())
            if not force and now - oldest < self.max_delay:
                break
            nearest = min(
                self._pending,
                key=lambda candidate: self._ahead(candidate, self.expected or 0),
            )
            skipped = self._ahead(nearest, self.expected)
            if skipped >= 0x8000:
                break
            self.lost += skipped
            self.expected = nearest
            force = len(self._pending) > self.max_packets
        return out

    def reset(self) -> None:
        self.expected = None
        self._pending.clear()


class RtpReceiveState:
    """Bound duplicate history and validate a source change with two packets.

    Callers validate the negotiated origin, payload mapping and media envelope
    before admission. Returning sources need fresh consecutive packets, checked
    against a bounded history rather than permanently banning a previous SSRC.
    """

    def __init__(self, *, window: int = 128) -> None:
        self.ssrc: int | None = None
        self.highest: int | None = None
        self._seen: set[int] = set()
        self._retired: dict[int, tuple[int | None, int | None, int | None]] = {}
        self._timestamp: int | None = None
        self._timestamp_rate: int | None = None
        self._source_floor: int | None = None
        self._candidate: tuple[int, int] | None = None
        self._restart: int | None = None
        self.window = window
        self.changed = False
        self.last_packet_valid = False

    def admit(self, packet: RtpPacket, *, clock_rate: int | None = None) -> bool:
        self.changed = False
        self.last_packet_valid = False
        if self.ssrc is None:
            self.ssrc = packet.ssrc
        elif packet.ssrc != self.ssrc:
            previous = self._retired.get(packet.ssrc)
            if previous is not None:
                highest, timestamp, previous_rate = previous
                if highest is not None and (packet.sequence - highest + 32768) % 65536 - 32768 <= 0:
                    return False
                if (timestamp is not None and previous_rate == clock_rate
                        and (packet.timestamp - timestamp + 0x80000000) % 0x100000000 - 0x80000000 < 0):
                    return False
            if self._candidate != (packet.ssrc, (packet.sequence - 1) & 65535):
                self._candidate = (packet.ssrc, packet.sequence)
                return False
            self._retired[self.ssrc] = (self.highest, self._timestamp, self._timestamp_rate)
            self._retired.pop(packet.ssrc, None)
            if len(self._retired) > 8:
                del self._retired[next(iter(self._retired))]
            self.ssrc = packet.ssrc
            self.highest = previous[0] if previous is not None else None
            self._source_floor = self.highest
            self._seen.clear()
            self._candidate = None
            self._restart = None
            self._timestamp = None
            self._timestamp_rate = None
            self.changed = True
        sequence = packet.sequence
        extended = sequence if self.highest is None else self.highest + (
            (sequence - self.highest + 32768) % 65536 - 32768)
        if self.highest is not None and abs(extended - self.highest) > 3000:
            if self._restart != sequence:
                self._restart = (sequence + 1) & 65535
                return False
            self.highest = extended
            self._seen.clear()
            self._restart = None
            self.changed = True
            self._source_floor = None
        if self._source_floor is not None and extended <= self._source_floor:
            return False
        # Source/header-valid arrivals include media duplicates and late packets.
        # They remain distinct from delivery admission for RFC 3550 accounting.
        self.last_packet_valid = True
        if extended in self._seen or (self.highest is not None and extended <= self.highest - self.window):
            return False
        if self.highest is None or extended > self.highest:
            self._timestamp = packet.timestamp
            self._timestamp_rate = clock_rate
            if self.highest is not None and extended == self.highest + 1:
                self._seen.discard(extended - self.window)
            elif self._seen:
                self._seen = {value for value in self._seen if value > extended - self.window}
            self.highest = extended
        self._seen.add(extended)
        return True

    @property
    def probation_ssrc(self) -> int | None:
        return self._candidate[0] if self._candidate is not None else None


def build_packet(packet: RtpPacket) -> bytes:
    if not 0 <= packet.payload_type <= 127:
        raise RtpError("RTP payload type out of range")
    if not 0 <= packet.sequence <= 0xFFFF:
        raise RtpError("RTP sequence out of range")
    if not 0 <= packet.timestamp <= 0xFFFFFFFF:
        raise RtpError("RTP timestamp out of range")
    if not 0 <= packet.ssrc <= 0xFFFFFFFF:
        raise RtpError("RTP SSRC out of range")
    if len(packet.payload) > MAX_RTP_PAYLOAD_BYTES:
        raise RtpError("RTP payload too large")
    b0 = RTP_VERSION << 6
    b1 = (0x80 if packet.marker else 0) | packet.payload_type
    return _RTP_HEADER.pack(b0, b1, packet.sequence, packet.timestamp, packet.ssrc) + packet.payload


def parse_packet(data: bytes) -> RtpPacket:
    if len(data) < RTP_HEADER_SIZE:
        raise RtpError("RTP packet too short")
    b0, b1, sequence, timestamp, ssrc = _RTP_HEADER.unpack_from(data)
    version = b0 >> 6
    if version != RTP_VERSION:
        raise RtpError(f"unsupported RTP version {version}")
    has_padding = bool(b0 & 0x20)
    has_extension = bool(b0 & 0x10)
    csrc_count = b0 & 0x0F
    off = RTP_HEADER_SIZE + csrc_count * 4
    if has_extension:
        if len(data) < off + 4:
            raise RtpError("RTP extension header truncated")
        ext_words = struct.unpack_from("!H", data, off + 2)[0]
        off += 4 + ext_words * 4
    if len(data) < off:
        raise RtpError("RTP CSRC/extension truncated")
    end = len(data)
    if has_padding:
        pad = data[-1]
        if pad == 0 or pad > len(data) - off:
            raise RtpError("invalid RTP padding")
        end -= pad
    payload = data[off:end]
    if len(payload) > MAX_RTP_RECEIVE_PAYLOAD_BYTES:
        raise RtpError("RTP payload too large")
    return RtpPacket(
        payload_type=b1 & 0x7F,
        marker=bool(b1 & 0x80),
        sequence=sequence,
        timestamp=timestamp,
        ssrc=ssrc,
        payload=payload,
    )


def next_sequence(sequence: int) -> int:
    return (int(sequence) + 1) & 0xFFFF


def next_timestamp(timestamp: int, samples_per_frame: int) -> int:
    return (int(timestamp) + int(samples_per_frame)) & 0xFFFFFFFF


def accepts_source_host(
    source_host: str, *, current_host: str, advertised_host: str = "", signaling_host: str = ""
) -> bool:
    """Allow only negotiated media or the authenticated signaling flow host."""
    return str(source_host) in {current_host, advertised_host, signaling_host}
