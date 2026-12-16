# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Directional codec and packet-time evidence declared by a peer."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from math import isfinite
from typing import SupportsFloat, SupportsIndex

from .packet_time import PacketTimes
from .rtp_codecs import CODECS
from .rtp_payload_map import RtpMapping


@dataclass(frozen=True, slots=True)
class DirectionCapability:
    """One mapping in one direction with the packet times declared for it."""

    mapping: RtpMapping
    times: PacketTimes


@dataclass(frozen=True, slots=True)
class PeerEvidence:
    """Capabilities declared on one current SIP Contact and transport flow.

    ``sends`` is what the peer transmits, ``receives`` what it accepts. ``complete`` is true only
    when the declaration is known to be whole, current and specific to the contact binding in
    use; only an explicitly exhaustive declaration may narrow an offer. OPTIONS can rank.
    """

    sends: tuple[DirectionCapability, ...] = ()
    receives: tuple[DirectionCapability, ...] = ()
    complete: bool = False
    send_geometry_complete: bool = False
    receive_geometry_complete: bool = False

    @classmethod
    def from_tokens(cls, sends: list[str], receives: list[str], *, complete: bool) -> PeerEvidence:
        """Build from ``ENCODING/clock/channels/packet_ms`` tokens, one list per direction."""
        try:
            return cls(sends=_group(sends), receives=_group(receives), complete=complete)
        except (TypeError, ValueError):
            # A malformed declaration cannot remove formats from an offer.
            return cls(complete=False)

    @classmethod
    def from_options(cls, capabilities: Mapping[str, object]) -> PeerEvidence:
        """Separate standard codec geometry from unknown transmitter quanta."""
        try:
            sends = _group(capabilities.get("sip_audio_tx_formats", ()))
            receives = _group(capabilities.get("sip_audio_rx_formats", ()))
            raw_maximum = capabilities.get("sip_audio_receiver_maxptime", 0) or 0
            if not isinstance(raw_maximum, (str, bytes, bytearray, SupportsFloat, SupportsIndex)):
                return cls()
            maximum = float(raw_maximum)
            if not isfinite(maximum) or maximum < 0 or maximum > 1000:
                return cls()
            return cls(
                sends=tuple(replace(item, times=PacketTimes()) for item in sends),
                receives=tuple(replace(item, times=PacketTimes(maximum_ms=maximum or 1000)) for item in receives),
            )
        except (TypeError, ValueError):
            return cls()


def _group(tokens: object) -> tuple[DirectionCapability, ...]:
    """Group tokens by mapping, keeping the first appearance order and every declared time."""
    times: dict[RtpMapping, list[float]] = {}
    if not isinstance(tokens, Iterable) or isinstance(tokens, (str, bytes)):
        raise ValueError("Invalid directional audio declaration")
    for token in tokens:
        if not isinstance(token, str):
            raise ValueError("Invalid directional audio declaration")
        parts = [part.strip() for part in token.split("/")]
        if len(parts) not in {3, 4}:
            raise ValueError("Invalid directional audio declaration")
        try:
            mapping = (parts[0].upper(), int(parts[1]), int(parts[2]))
            packet_ms = float(parts[3]) if len(parts) == 4 else None
        except ValueError:
            raise ValueError("Invalid directional audio declaration") from None
        if (mapping[0] not in CODECS or mapping[1] <= 0 or mapping[2] not in (1, 2)
                or (packet_ms is not None and (not isfinite(packet_ms) or not 0 < packet_ms <= 1000))):
            raise ValueError("Invalid directional audio declaration")
        declared = times.setdefault(mapping, [])
        if packet_ms is not None and packet_ms not in declared:
            declared.append(packet_ms)
    return tuple(
        DirectionCapability(mapping, PacketTimes(explicit=tuple(int(ms) if ms.is_integer() else ms for ms in declared)))
        for mapping, declared in times.items()
    )
