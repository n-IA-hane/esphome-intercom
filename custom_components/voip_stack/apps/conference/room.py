"""Conference room memberships and their paced N-1 PCM mixer."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import time
from typing import Protocol, TYPE_CHECKING, runtime_checkable

import numpy as np

from ...core.audio_format import AudioFormat, LOCAL_PCM_FORMAT
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from ...core.transactions import on_rollback, preserve
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from . import Conference, ConferenceMemberFacts, ConferenceMembership

if TYPE_CHECKING:
    from ...pbx.application import ApplicationCall
    from ...pbx.bridge.media_leg import MediaConnection, PcmAudioPort
    from ...pbx.call.control import CallControl
    from ...pbx.call.session import CallSession

_LOGGER = logging.getLogger(__name__)

CONFERENCE_FORMAT = LOCAL_PCM_FORMAT
CONFERENCE_FRAME_BYTES = CONFERENCE_FORMAT.nominal_frame_bytes
CONFERENCE_TICK_S = CONFERENCE_FORMAT.frame_ms / 1000.0
MAX_CONFERENCE_LEGS = 8
_CONFERENCE_SILENCE = b"\x00" * CONFERENCE_FRAME_BYTES


def _silence() -> bytes:
    return _CONFERENCE_SILENCE


def mix_frames(frames: list[bytes]) -> list[bytes]:
    """Return an N-1 mix for each input 16 kHz s16le mono frame."""
    if not frames:
        return []
    normalized = [frame if len(frame) == CONFERENCE_FRAME_BYTES else _silence() for frame in frames]
    decoded = np.stack([np.frombuffer(frame, dtype="<i2") for frame in normalized]).astype(np.int32)
    mixed = decoded.sum(axis=0, dtype=np.int32)[None, :] - decoded
    peaks = np.maximum(mixed.max(axis=1), -mixed.min(axis=1) - 1)
    outputs: list[bytes] = []
    for row, peak in zip(mixed, peaks, strict=True):
        if peak > 32767:
            row = (row.astype(np.int64) * 32767) // int(peak)
        outputs.append(np.clip(row, -32768, 32767).astype("<i2").tobytes())
    return outputs


@runtime_checkable
class _ReportsDroppedFrames(Protocol):
    """Some permanent PCM ports count dropped input before it reaches the mixer."""
    @property
    def dropped_frames(self) -> int: ...


class MixerAttachment(Protocol):
    """The exact consumer accepted by a permanent PCM port."""
    @property
    def current(self) -> bool: ...
    def detach(self) -> bool: ...


@dataclass(slots=True)
class ConferenceLeg:
    """A mixer membership; its participant retains the PCM/RTP transport."""

    call_id: str
    caller: str
    role: str
    media: PcmAudioPort
    control: CallControl
    endpoint_id: str = ""
    attachment: MixerAttachment | None = None
    connection: MediaConnection | None = None
    call: ApplicationCall | None = None
    in_fifo: list[bytes] = field(default_factory=list)
    dropped_frames: int = 0
    tx_suppressed: int = 0

    @property
    def session(self) -> CallSession:
        return self.control.session

    @property
    def rx_packets(self) -> int:
        return self.media.rx_packets

    @property
    def tx_packets(self) -> int:
        return self.media.tx_packets

    @property
    def can_receive(self) -> bool:
        return self.media.can_receive

    @property
    def can_send(self) -> bool:
        return self.media.can_send

    @property
    def connection_held(self) -> bool:
        return self.media.connection_held

    @property
    def rx_suppressed(self) -> int:
        return self.media.rx_suppressed


class RoomMembership:
    __slots__ = ("__room", "__leg", "facts")

    def __init__(self, room: ConferenceRoom, leg: ConferenceLeg) -> None:
        self.__room, self.__leg = room, leg
        self.facts = ConferenceMemberFacts(leg.call_id, leg.session.generation, leg.caller)

    async def dispose(self, reason: TerminalReason) -> None:
        await self.__room._dispose_leg(self.__leg, reason=reason)


class ConferenceRoom(ABC):
    """One active room; each admitted call owns its independent membership."""

    def __init__(self, *, name: str) -> None:
        self.name = name
        self.legs: dict[str, ConferenceLeg] = {}
        self._task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._closed = False
        self.policy = Conference(self, MAX_CONFERENCE_LEGS)


    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def count(self) -> int:
        return len(self.legs)

    def contains(self, call_id: str) -> bool:
        return call_id in self.legs

    def take_members(self) -> tuple[RoomMembership, ...]:
        """Close admission and capture this room's remaining memberships."""
        self._closed = True
        members = tuple(RoomMembership(self, leg) for leg in self.legs.values())
        self.legs.clear()
        return members

    def started(self, call_id: str) -> None:
        self._fire("conference_started", call_id, count=1)

    def joined(self, call_id: str, caller: str) -> None:
        self._fire("conference_participant_joined", call_id, caller=caller, count=self.count)

    def left(self, member: ConferenceMembership, reason: TerminalReason) -> None:
        facts = member.facts
        self._fire("conference_participant_left", facts.call_id, generation=facts.generation,
                   caller=facts.caller, count=self.count, reason=reason)

    def ended(self, reason: TerminalReason) -> None:
        self._fire("conference_ended", "", count=0, reason=reason)
        self.retire_room()

    async def _stop_mixer(self, origin: asyncio.Task[object] | None) -> None:
        task = self._task
        if task is not None and task is not origin and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._task = None

    @abstractmethod
    def prepare_member(self, leg: ConferenceLeg, on_pcm: Callable[[bytes, AudioFormat], None],
                       on_discontinuity: Callable[[], None]) -> tuple[MixerAttachment, MediaConnection]:
        """Validate this member's Call and prepare its existing PCM consumer."""

    @abstractmethod
    def _fire(self, event: str, call_id: str, *, generation: int | None = None, **extra: object) -> None:
        """Publish the occurrence with the captured membership generation."""

    @abstractmethod
    def retire_room(self) -> None:
        """Release only this room from its hosting directory."""

    def start_mixer(self) -> None:
        if self._task is None or self._task.done():
            self._task = create_deferred_task(self._mix_loop(), name=f"voip-conference-mixer-{self.name}")

    def _connect_member(self, leg: ConferenceLeg) -> None:
        """Publish the new membership before delivering its first buffered frame."""
        attachment, connection = self.prepare_member(leg,
            lambda pcm, _format: self._receive_pcm(leg, pcm),
            lambda: self._clear_input(leg))
        previous = self.legs.get(leg.call_id)
        preserve(leg, "attachment", "connection")
        def restore_member() -> None:
            if self.legs.get(leg.call_id) is leg:
                if previous is None:
                    self.legs.pop(leg.call_id, None)
                else:
                    self.legs[leg.call_id] = previous
        try:
            connection.commit(flush=False)
            leg.attachment = attachment
            leg.connection = connection
            self.legs[leg.call_id] = leg
            on_rollback(restore_member)
            connection.flush()
        except BaseException:
            connection.rollback()
            if self.legs.get(leg.call_id) is leg:
                if previous is None:
                    self.legs.pop(leg.call_id, None)
                else:
                    self.legs[leg.call_id] = previous
            raise


    def _clear_input(self, leg: ConferenceLeg) -> None:
        leg.dropped_frames += len(leg.in_fifo)
        leg.in_fifo.clear()

    def _receive_pcm(self, leg: ConferenceLeg, pcm: bytes) -> None:
        if self.legs.get(leg.call_id) is not leg or self._closed:
            return
        if len(leg.in_fifo) >= 3:
            leg.in_fifo.pop(0)
            leg.dropped_frames += 1
        leg.in_fifo.append(pcm)

    async def leave(self, call_id: str, reason: TerminalReason = TerminalReason.REMOTE_HANGUP,
                    *, control: CallControl | None = None) -> bool:
        leg = self.legs.get(call_id)
        if leg is None or (control is not None and leg.control is not control):
            return False
        self.legs.pop(call_id)
        origin = asyncio.current_task()
        cleanup = leg.session.create_cleanup_task(
            self._finish_leave(leg, reason=reason, origin=origin),
            name=f"voip-conference-leave-{self.name}-{call_id}",
        )
        # A service-call or shutdown waiter may be cancelled repeatedly, but
        # ownership has already left the room. Complete teardown first so the
        # detached leg cannot become unreachable.
        await async_wait_for_cleanup(cleanup)
        return True

    async def _finish_leave(
        self,
        leg: ConferenceLeg,
        *,
        reason: TerminalReason,
        origin: asyncio.Task[object] | None,
    ) -> None:
        await self.policy.member_left(RoomMembership(self, leg), reason,
            lambda: self.close(reason=reason, _origin=origin))

    async def close(
        self,
        reason: TerminalReason = TerminalReason.COMPLETED,
        *,
        _origin: asyncio.Task[object] | None = None,
    ) -> None:
        origin = _origin or asyncio.current_task()
        if self._close_task is None:
            self._close_task = create_deferred_task(
                self._close(reason=reason, origin=origin),
                name=f"voip-conference-close-{self.name}",
            )
        elif origin is self._task:
            # An existing closer joins the mixer; its final tick must return.
            return
        await async_wait_for_cleanup(self._close_task)

    async def _close(
        self,
        *,
        reason: TerminalReason,
        origin: asyncio.Task[object] | None,
    ) -> None:
        await self.policy.close(reason, lambda: self._stop_mixer(origin))

    async def _dispose_leg(self, leg: ConferenceLeg, *, reason: TerminalReason) -> None:
        # Removing a connection never closes its transport. The authoritative
        # signaling lifetime drains codecs, sockets and leases after signaling.
        if leg.attachment is not None:
            leg.attachment.detach()
            leg.attachment = None
        self._clear_input(leg)
        if leg.call is None:
            raise RuntimeError("The conference membership has no committed Call capability")
        await leg.call.terminate(TerminationIntent(reason, TerminationInitiator.RUNTIME,
            detail="idle" if reason is TerminalReason.COMPLETED else ""))

    def _input_frame(self, leg: ConferenceLeg) -> bytes:
        """The media engine supplies CN on the mixer's existing pacing tick."""
        if leg.attachment is None or not leg.attachment.current:
            self._clear_input(leg)
            return _silence()
        if not leg.in_fifo:
            leg.media.tick_pcm()
        return leg.in_fifo.pop(0) if leg.in_fifo else _silence()

    async def _mix_loop(self) -> None:
        next_deadline = time.monotonic()
        try:
            while self.legs:
                now = time.monotonic()
                if now < next_deadline:
                    await asyncio.sleep(next_deadline - now)
                else:
                    await asyncio.sleep(0)
                    if now - next_deadline > CONFERENCE_TICK_S:
                        # Never replay missed mixer ticks as a burst. Late audio
                        # is less useful than current audio in a live room.
                        next_deadline = now
                next_deadline += CONFERENCE_TICK_S
                leg_items = list(self.legs.items())
                input_frames = [self._input_frame(leg) for _call_id, leg in leg_items]
                for (_call_id, leg), mixed in zip(leg_items, mix_frames(input_frames), strict=True):
                    if leg.attachment is not None and leg.attachment.current:
                        if not leg.media.can_send:
                            leg.tx_suppressed += 1
                        try:
                            leg.media.send_pcm(mixed, CONFERENCE_FORMAT)
                        except Exception as err:
                            leg.dropped_frames += 1
                            _LOGGER.debug("Conference media send failed room=%s call_id=%s: %s",
                                self.name, leg.call_id, err)
        except asyncio.CancelledError:
            raise
        finally:
            if not self._closed and not self.legs:
                await self.close(reason=TerminalReason.COMPLETED)

    def snapshot(self) -> dict[str, object]:
        return {
            "name": self.name,
            "legs": len(self.legs),
            "leg_stats": {
                call_id: {
                    "caller": leg.caller,
                    "role": leg.role,
                    "rx_packets": leg.rx_packets,
                    "tx_packets": leg.tx_packets,
                    "dropped_frames": leg.dropped_frames + (leg.media.dropped_frames
                        if isinstance(leg.media, _ReportsDroppedFrames) else 0),
                    "can_receive": leg.can_receive,
                    "can_send": leg.can_send,
                    "connection_held": leg.connection_held,
                    "rx_suppressed": leg.rx_suppressed,
                    "tx_suppressed": leg.tx_suppressed,
                }
                for call_id, leg in self.legs.items()
            },
        }
