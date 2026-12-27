# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Run rooms with SIP participants on the permanent RTP ports' own loop."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import time

from ...core.media.conference import CONFERENCE_FORMAT, CONFERENCE_TICK_S, ConferenceMixer
from ...core.task_runtime import create_deferred_task


@dataclass(slots=True)
class _Link:
    leg: object
    epoch: int
    document: bool
    dropped: int = 0
    suppressed: int = 0


class ConferenceControl:
    """Keep local membership and document leases fenced to a worker room."""

    def __init__(self):
        self.process = self.keys = self.room = None
        self.links: dict[int, _Link] = {}

    def bind(self, port):
        """Allocate a fresh identifier without sharing names or account data."""
        if self.process is not port.process:
            self.process, self.keys = port.process, port.engine.keys
            self.room = next(self.keys)
            self.links.clear()
        return self.room

    def _publish(self):
        self.process.post("conference", self.room, "members", [
            (key, link.epoch, link.leg.media.can_send)
            for key, link in self.links.items() if link.document])

    def sync(self, legs):
        """Keep exactly one clock. Browser-only rooms use the local clock."""
        if self.process is None:
            return False
        previous = self.links
        self.links = {}
        for leg in legs.values():
            if leg.attachment is None or not leg.attachment.current:
                continue
            port = getattr(leg.media, "control", None)
            if port is not None:
                if port.process is self.process and port.live:
                    old = previous.get(port.key)
                    self.links[port.key] = (old if old and old.leg is leg and old.epoch == port.epoch
                        else _Link(leg, port.epoch, False))
                continue
            key = next((key for key, link in previous.items() if link.leg is leg), None)
            if key is None:
                self.links[next(self.keys)] = _Link(leg, 1, True)
            else:
                self.links[key] = previous[key]
        if not any(not link.document for link in self.links.values()):
            self.links.clear()
            self.process = self.room = None
            return False
        if self.process.running:
            self._publish()
            # A room may already have document input when the first SIP call
            # joins. Transfer each buffered quantum once before the next tick.
            for link in self.links.values():
                if link.document:
                    while link.leg.in_fifo:
                        self.input(link.leg, link.leg.in_fifo.pop(0))
        return True

    def input(self, leg, pcm):
        if self.process is None:
            return False
        for key, link in self.links.items():
            if link.document and link.leg is leg:
                if (self.process.running and leg.attachment is not None
                        and leg.attachment.current and leg.media.can_receive):
                    try:
                        self.process.post("conference", self.room, "input", key, link.epoch, data=pcm)
                    except (BufferError, ConnectionError):
                        leg.dropped_frames += 1
                return True
        return False

    def reset(self, leg):
        for link in self.links.values():
            if link.document and link.leg is leg:
                link.epoch += 1
                if self.process.running:
                    self._publish()
                return

    def output(self, room, key, epoch, sent, dropped, suppressed, *, data):
        link = self.links.get(key)
        if room != self.room or link is None or link.epoch != epoch:
            return
        leg = link.leg
        if leg.attachment is None or not leg.attachment.current:
            if link.document:
                del self.links[key]
                if self.process.running:
                    self._publish()
            return
        leg.dropped_frames += dropped - link.dropped
        leg.tx_suppressed += suppressed - link.suppressed
        link.dropped, link.suppressed = dropped, suppressed
        if data and link.document:
            # Never replay a stalled browser's old conversation as a burst.
            if time.monotonic() - sent > 3 * CONFERENCE_TICK_S:
                leg.dropped_frames += 1
            elif leg.media.can_send:
                leg.media.send_pcm(data, CONFERENCE_FORMAT)


@dataclass(slots=True)
class _Member:
    room: _Room
    call_id: int
    media: object
    epoch: int
    port: object | None = None
    attachment: object | None = None
    in_fifo: list[bytes] = field(default_factory=list)
    dropped_frames: int = 0
    tx_suppressed: int = 0
    reported: tuple[int, int] = (0, 0)
    next_report: float = 0

    def detach(self):
        self.attachment.detach()
        if self.room.legs.get(self.call_id) is self:
            del self.room.legs[self.call_id]
            if not any(member.port is not None for member in self.room.legs.values()):
                self.room.close()


class _Document:
    """Only document PCM crosses the channel. The browser owns its WebSocket."""

    def __init__(self, room, key, can_send):
        self.room, self.key = room, key
        self.can_send = can_send

    @property
    def current(self):
        member = self.room.legs.get(self.key)
        return member is not None and member.media is self

    def tick_pcm(self):
        """Only network sources have comfort noise to advance here."""

    def send_pcm(self, frame, _format):
        if self.can_send:
            self.room.output(self.room.legs[self.key], frame)


class _Room(ConferenceMixer[int]):
    def __init__(self, owner, key):
        self.owner, self.name = owner, key
        self.legs: dict[int, _Member] = {}
        self._closed = False
        self.task = None

    def output(self, member, data):
        # A current SIP port fences each return event to its exact connection.
        for source in self.legs.values():
            if (source.port is not None and source.epoch == source.port.epoch
                    and source.attachment.current):
                try:
                    self.owner.emit("mixed", source.port.key, source.epoch, self.name,
                        member.call_id, member.epoch, time.monotonic(),
                        member.dropped_frames, member.tx_suppressed, data=data)
                except (BufferError, ConnectionError):
                    # Preserve the SIP conversation when the document cannot
                    # drain the channel. Report the drop on its next frame.
                    if data:
                        member.dropped_frames += 1
                else:
                    member.reported = member.dropped_frames, member.tx_suppressed
                return

    def _input_frame(self, leg):
        if (leg.reported != (leg.dropped_frames, leg.tx_suppressed)
                and time.monotonic() >= leg.next_report):
            leg.next_report = time.monotonic() + .25
            self.output(leg, b"")
        return super()._input_frame(leg)

    def documents(self, descriptors):
        current = {key for key, _epoch, _send in descriptors}
        for key, member in tuple(self.legs.items()):
            if member.port is None and key not in current:
                del self.legs[key]
        for key, epoch, can_send in descriptors:
            member = self.legs.get(key)
            if member is None:
                media = _Document(self, key, can_send)
                self.legs[key] = _Member(self, key, media, epoch, attachment=media)
            elif member.port is None and member.epoch != epoch:
                self._clear_input(member)
                member.epoch = epoch
                member.media.can_send = can_send

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.owner.rooms.pop(self.name, None)
        for member in self.legs.values():
            if member.port is not None:
                member.attachment.detach()
        self.legs.clear()
        if self.task is not None:
            self.task.cancel()


class AudioConferences:
    """Worker-side attachment registry. Each room has a single mix clock."""

    def __init__(self, emit):
        self.emit = emit
        self.rooms = {}
        self.tasks = set()

    def attach(self, port, settings):
        key = settings["room"]
        room = self.rooms.get(key) or _Room(self, key)
        member = _Member(room, port.key, port.leg, port.epoch, port)
        prepared = port.leg.prepare_consumer(member, pcm_format=CONFERENCE_FORMAT,
            on_pcm=lambda pcm, _fmt: room._receive_pcm(member, pcm),
            on_discontinuity=lambda: room._clear_input(member), on_dtmf=port.digit)
        member.attachment = prepared.commit(flush=False)
        room.legs[port.key] = member
        self.rooms[key] = room
        prepared.finish()
        port.leg.flush_pending()
        if room.task is None:
            room.task = create_deferred_task(room._mix_loop(), name=f"voip-sip-conference-{key}")
            self.tasks.add(room.task)
            room.task.add_done_callback(self.tasks.discard)
        return member

    def command(self, args, data):
        key, action, *values = args
        room = self.rooms.get(key)
        if room is None:
            return
        if action == "members":
            room.documents(values[0])
        elif action == "input":
            member = room.legs.get(values[0])
            if member is not None and member.port is None and member.epoch == values[1]:
                room._receive_pcm(member, data)
        else:
            raise ValueError("Invalid conference command")

    async def close(self):
        for room in tuple(self.rooms.values()):
            room.close()
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
