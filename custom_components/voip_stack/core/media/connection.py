# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Choose audio and optional video backends from the two permanent media ports."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable


class PortMedia(StrEnum):
    PCM = "pcm"
    RTP = "rtp"
    DOCUMENT = "document"


@runtime_checkable
class HasNativeMedia(Protocol):
    @property
    def native_media(self) -> PortMedia: ...


@dataclass(frozen=True, slots=True)
class PacketSide[Participant]:
    """The packet endpoint, its peer, and their fixed orientation on a PCM connection."""

    side: Literal["left", "right"]
    participant: Participant
    peer: Participant
    has_document_peer: bool

    def select[T](self, left: T, right: T) -> T:
        return left if self.side == "left" else right


@dataclass(frozen=True, slots=True)
class ConnectionMediaPlan:
    left: PortMedia
    right: PortMedia

    @classmethod
    def capture(cls, left: object, right: object) -> ConnectionMediaPlan:
        return cls(left.native_media if isinstance(left, HasNativeMedia) else PortMedia.PCM,
                   right.native_media if isinstance(right, HasNativeMedia) else PortMedia.PCM)

    def prepare_audio[Participant, Result](
        self, left: Participant, right: Participant, *, packet_pair: Callable[[], Result],
        pcm: Callable[[PacketSide[Participant] | None], Result],
    ) -> Result:
        if self.left is PortMedia.RTP and self.right is PortMedia.RTP:
            return packet_pair()
        if self.left is PortMedia.RTP:
            return pcm(PacketSide("left", left, right, self.right is PortMedia.DOCUMENT))
        if self.right is PortMedia.RTP:
            return pcm(PacketSide("right", right, left, self.left is PortMedia.DOCUMENT))
        return pcm(None)

    def optional_video[Participant, Result](
        self, left: Participant, right: Participant, *,
        documents: Callable[[Participant, Participant], Result],
        document_to_packet: Callable[[Participant, Participant], Result],
    ) -> Result | None:
        if self.left is PortMedia.DOCUMENT and self.right is PortMedia.DOCUMENT:
            return documents(left, right)
        if self.left is PortMedia.DOCUMENT and self.right is PortMedia.RTP:
            return document_to_packet(left, right)
        if self.right is PortMedia.DOCUMENT and self.left is PortMedia.RTP:
            return document_to_packet(right, left)
        return None
