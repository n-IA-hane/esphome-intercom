# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Capabilities: what one peer can send and receive, as stated by the peer itself.

A capability lists only combinations that exist. Packet times stay attached to the mapping they
were declared for and are never combined across rates or codecs. It carries no preference.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from ..sdp_types import RtpPcmFormat
from ..audio_format import AudioFormat

from ..rtp_capabilities import DirectionCapability
from ..rtp_payload_map import RtpMapping


def constrain_formats(
    formats: Iterable[RtpPcmFormat], declaration: Iterable[DirectionCapability],
) -> tuple[RtpPcmFormat, ...]:
    """Keep only exact mapping and packet-time combinations a fixed peer declared."""
    allowed = {item.mapping: item.times for item in declaration}
    return tuple(fmt for fmt in formats
        if (times := allowed.get((fmt.encoding, fmt.sample_rate, fmt.channels))) is not None
        and times.contains(fmt.frame_ms))


class AnswerOrder(StrEnum):
    """Precedence for the first outbound mapping of a bidirectional answer."""

    COMMON = "common"
    LOCAL = "local"
    PEER = "peer"
    PEER_IF_UNCONFIGURED = "peer_if_unconfigured"


@dataclass(frozen=True, slots=True)
class DirectionalAudioPreference:
    """Local PCM priorities, separate from a peer's capabilities.

    An adapter may supply a local profile. The engine can also combine a
    standard receiver preference with its own receive recommendation; that
    derivation never claims two native directions from a sendrecv SDP.
    """

    send_formats: tuple[AudioFormat, ...] = ()
    receive_formats: tuple[AudioFormat, ...] = ()
    source: Literal["local_profile", "receiver_policy"] = "local_profile"


@dataclass(frozen=True, slots=True)
class MediaCompatibility:
    """Normalized interoperation inputs; the engine never identifies a device.

    Optional mappings still require a supported codec and feasible geometry.
    Payload preferences cannot replace a live or retired dialog mapping.
    """

    optional_mappings: tuple[RtpMapping, ...] = ()
    payload_preferences: tuple[tuple[RtpMapping, int], ...] = ()
    answer_order: AnswerOrder = AnswerOrder.COMMON
    audio_preference: DirectionalAudioPreference | None = None
    # Transmit in the negotiated codec that the peer is heard using.
    match_received_codec: bool = False
