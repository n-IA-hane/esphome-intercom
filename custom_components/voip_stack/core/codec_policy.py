# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Codec allowlists applied to one SIP leg, without changing RTP mappings."""

from dataclasses import dataclass

from .rtp_codecs import CODECS

DEFAULT_AUDIO_CODECS = ("OPUS", "G722", "PCMA", "PCMU", "L16", "L24", "PCM")
BASELINE_AUDIO_CODECS = ("OPUS", "G722", "PCMA", "PCMU")
AUDIO_CODECS = DEFAULT_AUDIO_CODECS + tuple(name for name in CODECS if name not in DEFAULT_AUDIO_CODECS)
VIDEO_CODECS = ("H264", "VP8", "JPEG", "H263", "H263P", "H265")


def normalize_codecs(value, supported, *, allow_empty=False):
    """Read an unordered allowlist, including legacy enabled/disabled rows."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("Select codecs from the supported list")
    enabled_codecs, seen = [], set()
    for item in value:
        legacy = isinstance(item, str)
        if legacy:
            codec, enabled = item.strip().upper(), True
        elif isinstance(item, dict) and isinstance(item.get("codec"), str) and isinstance(item.get("enabled", True), bool):
            codec, enabled = item["codec"].strip().upper(), item.get("enabled", True)
        else:
            raise ValueError("Select codecs from the supported list")
        if codec not in supported:
            raise ValueError("Select codecs from the supported list")
        if codec in seen:
            if legacy:
                continue
            raise ValueError("Select each codec only once")
        seen.add(codec)
        if enabled:
            enabled_codecs.append(codec)
    result = tuple(enabled_codecs)
    if not result and not allow_empty:
        raise ValueError("Select at least one supported audio codec" if not allow_empty else "Select supported video codecs")
    if not allow_empty and all(CODECS.get(item) is not None and CODECS[item].auxiliary for item in result):
        raise ValueError("Select at least one supported primary audio codec")
    return result


def available_audio_codecs():
    """Names with the current backend's RTP implementation in both directions."""
    from .codec_capabilities import codec_available
    return tuple(name for name in AUDIO_CODECS if codec_available(name) and codec_available(name, receive=True))


def available_video_codecs():
    """Video encodings the RTP relay can carry; conversion is checked per route."""
    return VIDEO_CODECS


@dataclass(frozen=True, slots=True)
class CodecPolicy:
    """Unordered codec filters; None keeps automatic selection."""

    audio: tuple[str, ...] | None = None
    video: tuple[str, ...] | None = None

    def audio_formats(self, formats):
        allowed = self.audio if self.audio is not None else AUDIO_CODECS
        return tuple(item for item in formats if item.encoding.upper() in allowed)

    def video_formats(self, formats):
        return tuple(item for item in formats if self.video is None or item.encoding.upper() in self.video)

    @classmethod
    def from_config(cls, config):
        values = {}
        for media, supported in (("audio", AUDIO_CODECS), ("video", VIDEO_CODECS)):
            raw = config.get("trunk_" + media + "_codecs")
            if raw is None:
                values[media] = DEFAULT_AUDIO_CODECS if media == "audio" else None
            else:
                allowed = normalize_codecs(raw, supported, allow_empty=media == "video")
                # Runtime filters have canonical equality. Stored selections
                # retain their original order without assigning a preference.
                values[media] = tuple(codec for codec in supported if codec in allowed)
        return cls(**values)
