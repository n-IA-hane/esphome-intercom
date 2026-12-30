# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One process for SIP audio. The private control socket is its lifetime."""

from __future__ import annotations

import asyncio
import gc
from dataclasses import asdict
import os
from importlib.util import find_spec
import socket
import sys

from ...core.rtp import AudioRtpSenderState
from ...pbx.bridge.application_pcm import ApplicationPcmAttachment
from .audio_media_leg import AudioMediaLeg
from .audio_conference import AudioConferences
from .audio_paging import AudioPage
from .audio_documents import Documents, DocumentLink
from .audio_process import serve
from .audio_recording import AudioRecordings
from .audio_wire import contract_from, pcm_fields, pcm_format, relay_fields
from .dialog_signaling import MediaStrategy
from .media_stream import MediaStream
from .sip_rtp_bridge import SipRtpRelay


class _Playback(ApplicationPcmAttachment):
    """Use the ordinary application clock, acknowledging actual consumption."""

    def __init__(self, port, wait):
        super().__init__(port.leg, port.leg.contract.call_id)
        self.port = port
        self.wait = wait
        self.tx_queue = asyncio.Queue(maxsize=2048)
        self.serial = self.consumed = 0
        self.page = None

    async def stop(self):
        if self.page is not None:
            self.page.detach(self)
        await super().stop()

    def initial_output_wait(self):
        return self.wait

    def make_signaling(self):
        return MediaStrategy()

    def _receive_pcm(self, frame, fmt):
        if self.port.input and (self.page is None or self.page.receive(self, frame)):
            self.port.pcm(frame, fmt)

    def _receive_dtmf(self, report):
        self.port.digit(report)

    def _release_remainder(self):
        if self._tx_remainder is None:
            return
        super()._release_remainder()
        if self.page is not None:
            return
        self.consumed += 1
        if self.tx_queue.empty() or self.consumed % 8 == 0:
            # Notify only after the tick has also emitted the last packet.
            asyncio.get_running_loop().call_soon(self.ack, self.serial, self.consumed)

    def ack(self, serial, consumed):
        if self._attachment is not None and self._attachment.current and serial == self.serial:
            self.port.event("played", serial, consumed, self.counters["tx_silence"])


class _Port:
    """A permanent socket pair. Route changes never replace the sender."""

    def __init__(self, key, leg, emit):
        self.key = key
        self.leg = leg
        self.emit = emit
        self.epoch = 0
        self.route = None
        self.input = False
        self.remove_observer = None
        self.recording = None
        self.last = None

    def event(self, op, *args, data=b""):
        self.emit(op, self.key, self.epoch, *args, data=data)

    def pcm(self, frame, fmt):
        self.event("pcm", pcm_fields(fmt), data=frame)

    def digit(self, report):
        if report.first:
            self.event("digit", asdict(report))

    def observe(self, active):
        if self.remove_observer is not None:
            self.remove_observer()
            self.remove_observer = None
        if active:
            self.remove_observer = self.leg.observe_pcm(
                lambda frame, fmt: self.event("tap", pcm_fields(fmt), data=frame),
                lambda error: self.event("decode_error", error))

    def snapshot(self):
        leg = self.leg
        counts = leg.counters
        relay = self.route if isinstance(self.route, SipRtpRelay) and self.route.left_media is leg else None
        current = (self.epoch, leg.last_peer_media, tuple(counts.values()), None if relay is None else (
            relay.forwarded, relay.dropped, relay.left_dtmf_tx_events, relay.right_dtmf_tx_events))
        if self.last == current:
            return
        self.last = current
        bridge = relay_fields(relay) if relay else None
        self.event("stats", counts, leg.remote_host, leg.remote_port, asdict(leg.sender),
                   leg.encoder.fmt.payload_type, leg.receiver.source_ssrc, bridge, leg.last_peer_media)


class AudioWorker:
    """Apply ordered control messages on the same loop that owns all UDP I/O."""

    def __init__(self, emit):
        self.emit = emit
        self.ports: dict[int, _Port] = {}
        self.conferences = AudioConferences(emit)
        self.recordings = AudioRecordings(emit)
        self.documents = Documents(emit)
        self.timer = None

    def report(self):
        self.timer = None
        if self.ports:
            for port in self.ports.values():
                port.snapshot()
            self.timer = asyncio.get_running_loop().call_later(.25, self.report)

    async def open(self, fds, key, fields, sender, internal_peer, reporting, nat_traversal=False):
        sockets = []
        try:
            while fds:
                sockets.append(socket.socket(fileno=fds[0]))
                fds.pop(0)
            if key in self.ports or len(sockets) != 2:
                raise ValueError("Invalid audio allocation")
            rtp, rtcp = sockets
            stream = MediaStream(rtp.getsockname()[1], rtp_socket=rtp, rtcp_socket=rtcp)
            leg = AudioMediaLeg(contract_from(fields), stream, sender=AudioRtpSenderState(**sender),
                                internal_peer=internal_peer)
            leg.nat_traversal = nat_traversal
            try:
                await leg.start(reporting=reporting)
            except BaseException:
                await leg.close()
                raise
            self.ports[key] = _Port(key, leg, self.emit)
            if self.timer is None:
                self.report()
        except BaseException:
            for sock in sockets:
                sock.close()
            raise
        finally:
            for fd in fds:
                os.close(fd)

    async def retire(self, route):
        if route is None:
            return
        # An immediate BYE from the referring party retires only its half
        # of the call. The other attachment can still clock transfer audio.
        if (isinstance(route, SipRtpRelay)
                and (route.left_media.stream.quiesced or route.right_media.stream.quiesced)
                and any(port.route is route and port.leg.attachment is not None
                    and port.leg.attachment.owner is route for port in self.ports.values())):
            return
        for port in self.ports.values():
            if port.route is route:
                port.route = None
        if isinstance(route, (SipRtpRelay, ApplicationPcmAttachment)):
            await route.stop()
        else:
            route.detach()

    async def connect(self, role, endpoints, settings):
        ports = [self.ports[item[0]] for item in endpoints]
        old = [p.route for p in ports if p.route is not None]
        if any(p.epoch >= epoch for p, (_, epoch, _) in zip(ports, endpoints, strict=True)):
            return
        # Construct all revisions before changing either live stream.
        revisions = []
        try:
            for port, (_, _, fields) in zip(ports, endpoints, strict=True):
                if fields:
                    revisions.append(port.leg.prepare_media_update(contract_from(fields)))
            for revision in revisions:
                revision.commit()
        finally:
            for revision in revisions:
                if not revision.applied:
                    revision.discard()
        for port, (_, epoch, _) in zip(ports, endpoints, strict=True):
            self.recordings.release(port)
            port.epoch = epoch
            port.input = False
        first = ports[0]
        if role == "relay":
            def digit(side, value, transport):
                first.event("key", side, value, transport)

            async def fallback(side, value, duration):
                first.event("info", side, value, duration)
                return True

            route = SipRtpRelay(left_media=first.leg, right_media=ports[1].leg,
                on_dtmf=digit, on_dtmf_fallback=fallback if settings["info"] else None,
                on_media_route_changed=lambda name: first.event("route", name),
                on_media_processing_changed=lambda: first.event("processing", relay_fields(route)))
            await route.start()
        elif role == "prompt":
            first.input = settings["input"]
            route = _Playback(first, settings["wait"])
            await route.start()
        elif role == "document":
            route = DocumentLink(self.documents, first, settings)
            await route.start()
        elif role == "conference":
            route = self.conferences.attach(first, settings)
        elif role == "pcm":
            def progress_pcm(frame, fmt):
                if not first.leg.receiver.comfort_noise_active:
                    first.pcm(frame, fmt)
            route = first.leg.prepare_consumer(first,
                on_pcm=progress_pcm if settings.get("progress") else first.pcm,
                on_dtmf=first.digit, native_pcm=settings["native"],
                variable_pcm=settings["variable"], pcm_format=pcm_format(settings["format"]),
                on_discontinuity=lambda: first.event("gap")).commit()
        elif role == "idle":
            route = None
        else:
            raise ValueError("Unknown audio connection")
        for port in ports:
            port.route = route
        for index, previous in enumerate(old):
            if index == 0 or previous is not old[0]:
                await self.retire(previous)

    async def release(self, key):
        port = self.ports.pop(key, None)
        if port is not None:
            self.recordings.release(port)
            port.observe(False)
            try:
                await self.retire(port.route)
            finally:
                await port.leg.close()
            return port.leg.counters

    async def handle(self, op, args, data, fds):
        if op == "open":
            return await self.open(fds, *args)
        if fds:
            for fd in fds:
                os.close(fd)
            raise ValueError("Unexpected descriptors")
        if op == "release":
            return await self.release(*args)
        if op == "connect":
            return await self.connect(*args)
        if op == "recording":
            return self.recordings.command(self.ports, args)
        if op == "rtc":
            return await self.documents.command(*args, data=data)
        if op == "conference":
            return self.conferences.command(args, data)
        key, epoch, *values = args
        port = self.ports.get(key)
        if port is None or port.epoch != epoch:
            return
        leg = port.leg
        if op == "revise":
            leg.prepare_media_update(contract_from(values[0])).commit()
        elif op == "waiting":
            other, kind, country = values
            route = port.route
            if isinstance(route, SipRtpRelay):
                route.select_wait(port.leg if kind else None, kind, country)
            elif isinstance(route, DocumentLink):
                route.select_wait(other, kind, country)
        elif op == "waiting_pcm" and isinstance(port.route, (SipRtpRelay, DocumentLink)):
            port.route.wait_output.feed(data)
        elif op == "reports":
            leg.enable_reports()
        elif op == "observe":
            port.observe(values[0])
        elif op == "input":
            port.input = values[0]
        elif op == "page" and isinstance(port.route, _Playback):
            source = port.route
            if not values:
                if source.page is not None and source.page.source is source:
                    source.page.detach(source)
                return
            members, documents, two_way = values
            page = source.page or AudioPage(source)
            if page.source is not source:
                raise ValueError("A paging recipient cannot be its source")
            listeners = set()
            for number, revision in members:
                target = self.ports.get(number)
                if (target is not None and target.epoch == revision and target is not port
                        and isinstance(target.route, _Playback) and target.route.page in (None, page)):
                    listeners.add(target.route)
            page.update(listeners, documents, two_way)
        elif op == "page_reply" and isinstance(port.route, _Playback):
            page = port.route.page
            if page is not None and page.source is port.route:
                page.reply(values[0], data)
        elif op == "quiesce":
            leg.quiesce()
        elif op == "microphone" and isinstance(port.route, DocumentLink):
            if asyncio.get_running_loop().time() - values[0] < .12:
                port.route.microphone(data)
        elif op == "direction" and isinstance(port.route, DocumentLink):
            port.route.direction(values[0])
        elif op == "pcm":
            leg.send_pcm(data, pcm_format(values[0]))
        elif op == "digit":
            number, digit, duration, maximum = values
            task = leg.schedule_dtmf(digit, duration_ms=duration,
                maximum_duration_ms=maximum, connection=leg.attachment)
            if task is None:
                port.event("digit_done", number, False)
            else:
                def finished(done):
                    self.emit("digit_done", key, epoch, number,
                              not done.cancelled() and done.exception() is None and bool(done.result()))
                task.add_done_callback(finished)
        elif op == "discard" and isinstance(port.route, _Playback):
            port.route.discard_output()
            port.route.serial = values[0]
            port.route.consumed = 0
        elif op == "play" and isinstance(port.route, _Playback):
            serial, fmt = values
            if serial == port.route.serial:
                port.route.tx_queue.put_nowait((data, pcm_format(fmt)))
        else:
            raise ValueError(f"Unexpected audio command {op}")

    async def close(self):
        if self.timer is not None:
            self.timer.cancel()
        await asyncio.gather(*(self.release(key) for key in tuple(self.ports)))
        await self.conferences.close()
        await self.documents.close()


if __name__ == "__main__":
    # Load optional wheels before acknowledging readiness, never while a
    # telephone is depending on a 10 ms deadline. No HA imports in this process.
    if find_spec("aiortc") is not None:
        from . import audio_peer as audio_peer
    # Only module objects exist here. Leave cyclic collection enabled for
    # every call, transport and task created after this point.
    gc.collect()
    gc.freeze()
    asyncio.run(serve(int(sys.argv[1]), AudioWorker))
