# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""A prepared change to one installed media contract, before protocol publication."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..media_address import MediaEndpoint
from ..sdp_types import RtpVideoFormat


class MediaUpdateRefusal(StrEnum):
    """Technical reason an existing participation cannot install a proposal."""

    UNKNOWN_PARTICIPATION = "unknown_participation"
    MISSING_ATTACHMENT = "missing_attachment"
    STALE_ATTACHMENT = "stale_attachment"
    NEGOTIATION_PENDING = "negotiation_pending"
    UNSUPPORTED_FORMAT = "unsupported_format"
    UNAVAILABLE_TRANSPORT = "unavailable_transport"
    PEER_REFUSED = "peer_refused"
    PREPARATION_FAILED = "preparation_failed"


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedMediaUpdate[Contract]:
    """The selected contract and obligations of the exact media owner.

    Physical installation may suspend. Publishing the accepted revision is a
    required synchronous mutation after signaling installs its description.
    Observer notification and retiring the preceding attachment are separate.
    """

    contract: Contract
    commit: Callable[[], Awaitable[None]]
    commit_accepted: Callable[[Contract], None]
    rollback: Callable[[], Coroutine[Any, Any, None]]
    validate: Callable[[], None] | None = None
    finalize: Callable[[], Awaitable[None]] | None = None
    on_committed: Callable[[Contract], None] | None = None
    answer_description: str = ""
    endpoints: Mapping[str, MediaEndpoint] | None = None
    video_format: RtpVideoFormat | None = None
    video_port: int | None = None

    def __post_init__(self) -> None:
        if not callable(self.commit) or not callable(self.commit_accepted) or not callable(self.rollback):
            raise TypeError("A prepared media change requires install, publish and rollback callbacks")


type MediaUpdateResult[Contract] = PreparedMediaUpdate[Contract] | MediaUpdateRefusal
