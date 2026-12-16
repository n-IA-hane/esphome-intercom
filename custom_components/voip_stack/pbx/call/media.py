# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Permanent media ownership and accepted facts of one participation.

Directions describe the accepted local and remote contracts independently.
They neither change the Call phase nor imply that a document owns a Call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task


type MediaIdentity = str | tuple[str, str]


class MediaStreamOwner(Protocol):
    """The physical lifetime owned by a Leg, independent of its media backend."""

    @property
    def closed(self) -> bool: ...
    def quiesce(self) -> None: ...
    async def close(self) -> None: ...


@runtime_checkable
class AttachedMediaStream(Protocol):
    """A stream can expose the exact consumer bound to this transport."""

    @property
    def attachment(self) -> object | None: ...


class MediaLeg:
    """One permanent media owner attached to a CallLeg, never to its route."""

    def __init__(
        self, identity: MediaIdentity, *, on_close: Callable[[MediaLeg], None] | None = None
    ) -> None:
        self.identity = identity
        self.on_close = on_close
        self.audio: MediaStreamOwner | None = None
        self.video: MediaStreamOwner | None = None
        self.closed = False
        self._close_task: asyncio.Task[None] | None = None

    @property
    def audio_attachment(self) -> object | None:
        """Identify the accepted consumer independently of SIP or document frames."""
        return self.audio.attachment if isinstance(self.audio, AttachedMediaStream) else None

    def attach_stream(self, kind: str, stream: MediaStreamOwner) -> None:
        """Admit an exact physical owner without replacing an attached stream."""
        if self.closed or kind not in {"audio", "video"}:
            raise RuntimeError("The media leg cannot acquire this stream")
        current = self.audio if kind == "audio" else self.video
        if current is not None and current is not stream:
            raise RuntimeError("A live media leg cannot replace its transport")
        if kind == "audio":
            self.audio = stream
        else:
            self.video = stream

    def quiesce(self) -> None:
        """Revoke media delivery while the exact physical owners remain retained."""
        for stream in (self.audio, self.video):
            if stream is not None:
                stream.quiesce()

    async def close(self, _reason: str = "") -> None:
        """Drain both captured stream owners once, retaining every cleanup failure."""
        if self._close_task is None:
            self.closed = True
            self._close_task = create_deferred_task(self._close(), name="voip-media-leg-close")
        await async_wait_for_cleanup(self._close_task)

    async def _close(self) -> None:
        results = await asyncio.gather(
            *(stream.close() for stream in (self.audio, self.video) if stream is not None),
            return_exceptions=True,
        )
        if self.on_close is not None:
            self.on_close(self)
        errors = [value for value in results if isinstance(value, BaseException)]
        if errors:
            raise BaseExceptionGroup("Media leg cleanup failed", errors)


class MediaDirection(StrEnum):
    """Closed set of admitted media directions, independent of a protocol."""

    SEND_RECEIVE = "sendrecv"
    SEND = "sendonly"
    RECEIVE = "recvonly"
    INACTIVE = "inactive"

    @property
    def sends(self) -> bool:
        """Whether this side may transmit under its accepted contract."""
        return self in {MediaDirection.SEND_RECEIVE, MediaDirection.SEND}

    @property
    def receives(self) -> bool:
        """Whether this side may receive under its accepted contract."""
        return self in {MediaDirection.SEND_RECEIVE, MediaDirection.RECEIVE}


@dataclass(frozen=True, slots=True)
class AcceptedMediaFlow:
    """Two independently negotiated directions and a remote connection hold."""

    local: MediaDirection
    remote: MediaDirection
    remote_connection_held: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.local, MediaDirection):
            raise TypeError("A local media direction requires MediaDirection")
        if not isinstance(self.remote, MediaDirection):
            raise TypeError("A remote media direction requires MediaDirection")

    @property
    def local_held(self) -> bool:
        """Whether the local participant has an accepted holding direction."""
        return not self.local.receives or self.remote_connection_held

    @property
    def remote_held(self) -> bool:
        """Whether the remote participant has an accepted holding direction."""
        return not self.remote.receives or self.remote_connection_held


@dataclass(frozen=True, slots=True)
class AcceptedLegMedia:
    """Accepted facts for one Leg; media workers retain their physical state.

    A local hold intention is distinct from a direction constrained by another
    participant. ``None`` means that this accepted revision carried no new
    local hold command. Format tokens are immutable descriptions supplied by
    the driver, not inputs to codec selection in the PBX.
    """

    audio: AcceptedMediaFlow
    video: AcceptedMediaFlow | None = None
    local_hold_requested: bool | None = None
    audio_send_format: str = ""
    audio_receive_format: str = ""
    video_send_format: str = ""
    video_receive_format: str = ""
    codec_details: tuple[str, ...] = ()

    @property
    def locally_held(self) -> bool:
        """Read the accepted local flow, without inferring an intention."""
        return self.audio.local_held

    @property
    def remotely_held(self) -> bool:
        """Read the accepted remote flow for the participant's endpoint view."""
        return self.audio.remote_held
