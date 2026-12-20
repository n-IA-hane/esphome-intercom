# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Media a participation can exchange at its PBX ports.

These are source-relative capabilities. Sending means source to PBX; receiving
means PBX to source. They describe PCM and encoded frames without manufacturing
an RTP address, payload mapping, or SDP offer for a native frame participant.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TYPE_CHECKING

from ...core.audio_format import AudioFormat

if TYPE_CHECKING:
    from ...core.sdp_types import RtpVideoFormat


class VideoFrameCapability(Protocol):
    @property
    def encoding(self) -> str: ...
    @property
    def clock_rate(self) -> int: ...


class VideoOfferCapability(Protocol):
    """Plan an egress offer from an already negotiated encoded source.

    This capability carries format constraints, not authority to negotiate or
    allocate media. The technical egress adapter consumes it; PBX routing only
    carries it with the source's other capabilities. Native frame sources omit
    it and retain their own actual encoder/decoder capability declaration.
    """

    @property
    def direction(self) -> str: ...

    def formats(
        self,
        *,
        target_codec: str | None,
        enable_transcoding: bool,
        prefer_constrained_baseline: bool | None = None,
    ) -> tuple[RtpVideoFormat, ...]: ...


@dataclass(frozen=True, slots=True)
class SourceMediaCapabilities:
    audio_send: tuple[AudioFormat, ...]
    audio_receive: tuple[AudioFormat, ...]
    video_send: tuple[VideoFrameCapability, ...] = ()
    video_receive: tuple[VideoFrameCapability, ...] = ()
    video_offer: VideoOfferCapability | None = None

    def __post_init__(self) -> None:
        for audio_formats in (self.audio_send, self.audio_receive):
            if not isinstance(audio_formats, tuple) or not all(isinstance(item, AudioFormat) for item in audio_formats):
                raise TypeError("Source audio capabilities must contain PCM/codec AudioFormat values")
        for video_formats in (self.video_send, self.video_receive):
            if not isinstance(video_formats, tuple) or not all(
                    bool(item.encoding) and item.clock_rate > 0 for item in video_formats):
                raise TypeError("Source video capabilities must contain encoded frame formats")

    @property
    def video_direction(self) -> str:
        if self.video_offer is not None:
            return self.video_offer.direction
        if self.video_send and self.video_receive:
            return "sendrecv"
        if self.video_send:
            return "sendonly"
        if self.video_receive:
            return "recvonly"
        return "inactive"
