# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Runtime capability probes for optional HA-side SIP codecs."""

from __future__ import annotations

from functools import lru_cache
import logging

_LOGGER = logging.getLogger(__name__)


def supports_dahua_pcm(user_agent: str | None) -> bool:
    """Return whether a peer identifies the Dahua UAC media profile.

    Dahua door stations advertise an unregistered ``PCM/16000`` RTP encoding
    whose samples are signed 16-bit little-endian.  Keep this vendor profile
    narrow so standard ``L16`` peers retain RFC 3551 network byte order.
    """

    return str(user_agent or "").strip().casefold().startswith("dahua uac/")


@lru_cache(maxsize=64)
def _probe_codec_available(name: str, receive: bool) -> bool:
    """Probe the actual adapter in one direction, including two live packets."""
    from .rtp_codecs import CODECS

    spec = CODECS.get(name)
    if spec is None:
        return False
    if name in {"L16", "L24", "PCMA", "PCMU", "PCM"}:
        return True
    adapter: RtpPayloadDecoder | RtpPayloadEncoder | None = None
    try:
        from .rtp_payload import RtpPayloadDecoder, RtpPayloadEncoder
        from .sdp_types import RtpPcmFormat

        rate = spec.conventional_clock_rate or spec.static_clock_rate or spec.decoded_rate or 8000
        channels = spec.conventional_channels if spec.conventional_clock_rate else 1
        fmt = RtpPcmFormat(96, name, rate, channels, spec.assumed_packet_ms or 20)
        if receive:
            decoder = RtpPayloadDecoder(fmt)
            adapter = decoder
            if name == "OPUS":
                payload = b"\xf8\xff\xfe"  # An independently specified Opus silence packet.
            elif name == "G723":
                payload = bytes([2, 0, 0, 0])  # RFC-tagged SID, independent of the encoder.
            elif name == "CN":
                payload = bytes([64])
            else:
                if spec.octets_per_sample is None:
                    return False
                payload = bytes(round(rate * fmt.frame_ms / 1000 * spec.octets_per_sample))
            expected = fmt.audio_format.nominal_frame_bytes
            return all(len(decoder.decode(payload)) == expected for _ in range(2))
        encoder = RtpPayloadEncoder(fmt)
        adapter = encoder
        pcm = bytes(fmt.audio_format.nominal_frame_bytes)
        return all(bool(encoder.encode(pcm)) for _ in range(2))
    except Exception as err:
        _LOGGER.debug(
            "Optional SIP codec unavailable encoding=%s direction=%s (%s)",
            name, "receive" if receive else "send", type(err).__name__,
        )
        return False
    finally:
        if adapter is not None:
            adapter.close()


class _CodecAvailability:
    """Expose one directional probe, independent of positional or keyword spelling."""

    cache_clear = staticmethod(_probe_codec_available.cache_clear)
    cache_info = staticmethod(_probe_codec_available.cache_info)
    cache_parameters = staticmethod(_probe_codec_available.cache_parameters)

    def __call__(self, name: str, *, receive: bool = False) -> bool:
        return _probe_codec_available(name, receive)


codec_available = _CodecAvailability()


class _CommonSipCodecs:
    """Project the existing directional cache without introducing another result store."""

    cache_clear = staticmethod(_probe_codec_available.cache_clear)

    def __call__(self) -> frozenset[str]:
        from .rtp_codecs import CODECS

        return frozenset(name for name, spec in CODECS.items()
                         if (spec.pyav_encoder or spec.pyav_decoder or spec.auxiliary)
                         and codec_available(name) and codec_available(name, receive=True))


common_sip_codecs = _CommonSipCodecs()


def codec_directions(name: str) -> dict[str, bool]:
    """Expose the two independently probed capabilities without another store."""
    return {"send": codec_available(name), "receive": codec_available(name, receive=True)}


def preload_codec_capabilities() -> None:
    """Fill the existing directional cache from an executor before loop users.

    Probe both directions independently: an absent encoder must not leave the
    decoder's first library lookup to a later SDP or configuration request.
    """
    from .rtp_codecs import CODECS

    for name in CODECS:
        codec_available(name)
        codec_available(name, receive=True)
