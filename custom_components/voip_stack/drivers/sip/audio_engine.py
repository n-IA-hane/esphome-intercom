# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Signal-side control of permanent audio ports in the integration's media process."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict
import itertools
import logging

from ...core.dtmf import RtpDtmfReport, telephone_event_code
from ...core.task_runtime import create_deferred_task
from ...core.trace import call_progress, trace_call
from ...core.transactions import after_commit
from ...pbx.bridge.application_pcm import ApplicationPcmAttachment
from ...pbx.bridge.pcm_connection import PcmDuplexConnection
from .audio_process import AudioProcess, AudioVersionMismatch
from .audio_wire import describe, pcm_fields, pcm_format, update_relay
from .sip_rtp_bridge import SipRtpRelay

_LOGGER = logging.getLogger(__name__)


class AudioEngine:
    """One child per loaded PBX. A lost generation cannot address its successor."""

    def __init__(self, fail):
        self.fail = fail
        self.process = None
        self.ports = {}
        self.keys = itertools.count(1)
        self.documents = {}
        self.recordings = {}
        self._start = asyncio.Lock()
        self.closed = False
        self._restart = None
        self._last_failure = 0.0
        self._incompatible = False

    def document_key(self, frame):
        if frame.audio_key is None:
            frame.audio_key = next(self.keys)
        return frame.audio_key

    def commit(self, ports, op, *args):
        """A rejected route must never leave HA reporting a silent live call."""
        def reject(reason):
            affected = [p.leg for p, epoch in tokens if p.live and p.epoch == epoch]
            if affected and not self.closed:
                _LOGGER.error("SIP audio %s rejected for %s participant(s): %s", op, len(affected), reason)
                self.fail(affected)

        def completed(receipt):
            if not receipt.cancelled() and (error := receipt.exception()) is not None:
                reject(error)

        tokens = [(p, p.epoch) for p in ports]
        try:
            ports[0].process.submit(op, *args).add_done_callback(completed)
        except (RuntimeError, ValueError, OSError, BufferError) as error:
            asyncio.get_running_loop().call_soon(reject, error)

    async def start(self):
        async with self._start:
            if self.closed:
                raise RuntimeError("Audio engine has shut down")
            if self._incompatible:
                raise AudioVersionMismatch("Restart Home Assistant to load matching audio components")
            if self.process is not None:
                if self.process.running:
                    return
                previous = self.process
                self.lost(previous, "control socket closed", restart=False)
                await previous.close()
            child = AudioProcess(self.event, lambda reason: self.lost(child, reason))
            try:
                await child.start()
            except AudioVersionMismatch:
                self._incompatible = True
                await child.close()
                raise
            except BaseException:
                await child.close()
                raise
            self.process = child
            call_progress(_LOGGER, 0, "Audio engine ready | PID %s", child.pid)

    async def admit(self):
        """Share the in-flight restart; never run one restart per waiting caller."""
        if self.closed or self._incompatible:
            return False
        if self.process is not None and self.process.running:
            return True
        try:
            async with asyncio.timeout(2):
                if self._restart is not None and not self._restart.done():
                    await asyncio.shield(self._restart)
                else:
                    await self.start()
        except (TimeoutError, RuntimeError, OSError):
            _LOGGER.warning("Audio engine unavailable -> SIP 503 | Service unavailable")
            return False
        return not self.closed and self.process is not None and self.process.running

    async def close(self):
        self.closed = True
        for tap in tuple(self.recordings.values()):
            tap.end("capture_error")
        if self._restart is not None:
            self._restart.cancel()
            await asyncio.gather(self._restart, return_exceptions=True)
        async with self._start:
            if self.process is not None:
                await self.process.close()
                self.process = None
                call_progress(_LOGGER, 0, "Audio engine stopped")

    def lost(self, child, reason, *, restart=True):
        if self.closed or child is not self.process:
            return
        _LOGGER.error("VoIP Stack audio engine stopped unexpectedly: %s", reason)
        self.process = None
        affected = tuple(self.ports.values())
        for tap in tuple(self.recordings.values()):
            tap.end("capture_error")
        self.ports.clear()
        for port in affected:
            port.invalidate()
        self.fail([port.leg for port in affected])
        for document in tuple(self.documents.values()):
            document.failed()
        # One immediate recovery. A process that repeatedly dies on startup
        # must not create a respawn loop when nobody is calling.
        now = asyncio.get_running_loop().time()
        if restart:
            if not self._last_failure or now - self._last_failure > 10:
                call_progress(_LOGGER, 0, "Audio engine lost -> Restarting")
                self._restart = create_deferred_task(self._recover(), name="voip-audio-restart")
            else:
                call_progress(_LOGGER, 0, "Audio engine lost again -> Retry on next call")
        self._last_failure = now

    async def _recover(self):
        try:
            await self.start()
        except Exception:
            _LOGGER.exception("Audio engine restart failed. The next call will retry startup")

    async def open(self, leg):
        await self.start()
        port = AudioControl(self, next(self.keys), leg)
        self.ports[port.key] = port
        leg.control = port
        stream = leg.stream
        try:
            await port.process.request("open", port.key, describe(leg.contract),
                asdict(leg.sender), leg.internal_peer, leg._reports_started, leg.nat_traversal,
                fds=(stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()))
        except BaseException:
            await port.close()
            raise
        if stream.closed or stream.quiesced or not port.live:
            await port.close()
            raise ConnectionError("SIP media released during worker admission")
        stream.add_resource("audio-control", port, port.close)
        if leg.receiver.has_pcm_observers:
            port.post("observe", True)
        port.changed()

    def event(self, op, args, data):
        if op == "recording":
            if tap := self.recordings.get(args[0]):
                tap.event(*args[1:], data=data)
            return
        if op == "rtc":
            if peer := self.documents.get(args[0]):
                peer.event(*args[1:], data=data)
            return
        if op == "post_error":
            _LOGGER.error("Audio engine rejected a command: %s", args)
            return
        key, epoch, *values = args
        port = self.ports.get(key)
        if port is not None and port.epoch == epoch and not port.leg.closed:
            port.event(op, values, data)


class AudioControl:
    """Keep SIP identity and commit tokens local, never mirror an RTP queue."""

    def __init__(self, engine, key, leg):
        self.engine, self.key, self.leg = engine, key, leg
        self.process = engine.process
        self.epoch = 0
        self.revision = leg.media_generation
        self.attachment = None
        self.live = True
        self.digits = {}
        self.playback = None

    def post(self, op, *args, data=b""):
        if self.live:
            self.process.post(op, self.key, self.epoch, *args, data=data)

    def invalidate(self):
        self.live = False
        if self.playback is not None:
            self.playback.clear()
            self.playback = None
        for waiter in self.digits.values():
            if not waiter.done():
                waiter.set_result(False)
        self.digits.clear()

    async def close(self):
        if self.engine.ports.pop(self.key, None) is not None:
            self.invalidate()
            if self.process.running:
                # Use final counts, not a periodic snapshot taken before the last RTP arrived.
                counts = await self.process.request("release", self.key)
                if counts is not None:
                    leg = self.leg
                    leg.counters.update(counts)
                    if (leg.nat_traversal and leg.contract.local_audio_direction == "sendrecv"
                            and not leg.contract.remote_audio_connection_held
                            and leg.tx_packets > counts.get("rtp_startup", 0) and not leg.rx_packets):
                        trace_call(_LOGGER, leg.contract.call_id,
                            "Trunk audio | UDP %s sent %s RTP packets and received none | "
                            "Check the advertised media address and NAT port mapping",
                            leg.local_port, leg.tx_packets, level=logging.INFO)

    def changed(self):
        after_commit(self.publish)

    def _revision(self):
        if self.leg.media_generation == self.revision:
            return None
        self.revision = self.leg.media_generation
        return describe(self.leg.contract)

    def _bind(self):
        if self.playback is not None:
            self.playback.clear()
            self.playback = None
        for waiter in self.digits.values():
            if not waiter.done():
                waiter.set_result(False)
        self.epoch += 1
        self.attachment = self.leg.attachment
        return self.key, self.epoch, self._revision()

    def publish(self):
        if not self.live or self.leg.closed:
            return
        token = self.leg.attachment
        if token is self.attachment:
            if fields := self._revision():
                self.engine.commit([self], "revise", self.key, self.epoch, fields)
            return
        owner = token.owner if token else None
        settings = {}
        if isinstance(owner, SipRtpRelay):
            peers = [owner.left_media.control, owner.right_media.control]
            if any(not p or p.leg.attachment is None or p.leg.attachment.owner is not owner for p in peers):
                return
            keys = [p._bind() for p in peers]
            role = "relay"
            settings["info"] = owner.on_dtmf_fallback is not None
        else:
            peers = [self]
            keys = [self._bind()]
            if token is None or token.awaiting_consumer:
                role = "idle"
            elif (conference := getattr(owner, "conference", None)) is not None:
                role = "conference"
                settings["room"] = conference.bind(self)
            elif isinstance(owner, PcmDuplexConnection):
                role = "document"
                peer = owner.opposite(self.leg)
                settings.update(document=self.engine.document_key(peer), receive=pcm_fields(peer.output_format),
                    send=pcm_fields(peer.input_format), direction=peer.direction,
                    committed=not owner._provisional or owner.session.answer_committed)
            elif isinstance(owner, ApplicationPcmAttachment):
                role = "prompt"
                self.playback = _PlaybackWindow(self, owner)
                settings.update(wait=owner.initial_output_wait(), input=owner._accepting_input)
            else:
                from .progress import SipOfferProgress
                role = "pcm"
                settings.update(progress=isinstance(owner, SipOfferProgress),
                    native=token.native_pcm, variable=token.variable_pcm,
                    format=pcm_fields(token.pcm_format))
        self.engine.commit(peers, "connect", role, keys, settings)

    def microphone(self, frame):
        self.post("microphone", asyncio.get_running_loop().time(), data=frame)

    def discontinuity(self, peer):
        self.post("direction", peer.direction)

    async def play(self, application):
        window = self.playback
        if window is not None and window.application is application:
            await window.pump()

    def discard(self, application):
        if self.playback is not None and self.playback.application is application:
            self.playback.clear()
            self.post("discard", self.playback.serial)

    def input(self, application, active):
        if self.playback is not None and self.playback.application is application:
            self.post("input", active)

    def schedule_digit(self, digit, duration, connection, fallback, maximum):
        async def send():
            async with self.leg._dtmf_lock:
                if not self.live or connection is not None and not connection.current:
                    return False
                fmt = self.leg.outgoing_dtmf_format()
                if fmt is None or telephone_event_code(digit) not in fmt.events:
                    return bool(fallback and await fallback(digit, duration_ms=duration))
                number = next(self.engine.keys)
                waiter = self.digits[number] = asyncio.get_running_loop().create_future()
                try:
                    self.post("digit", number, digit, duration, maximum)
                    return await waiter
                finally:
                    self.digits.pop(number, None)
        return create_deferred_task(send(), name=f"voip-audio-digit:{self.key}")

    def event(self, op, values, data):
        leg = self.leg
        token = self.attachment
        if op == "digit_done":
            waiter = self.digits.get(values[0])
            if waiter is not None and not waiter.done():
                waiter.set_result(values[1])
            return
        if op == "stats":
            counts, leg.remote_host, leg.remote_port, sender, payload, source, bridge, leg.last_peer_media = values
            leg.counters.update(counts)
            for name, value in sender.items():
                setattr(leg.sender, name, value)
            leg.receiver.receive_state.ssrc = source
            if payload != leg.encoder.fmt.payload_type and (fmt := next(
                    (item for item in leg.encoder.send_formats if item.payload_type == payload), None)):
                leg.encoder.follow_received(fmt, native_input=True)
            if bridge and token is not None and isinstance(token.owner, SipRtpRelay):
                update_relay(token.owner, bridge)
            return
        if op == "tap":
            leg.receiver.deliver_observers(data, pcm_format(values[0]))
            return
        if op == "decode_error":
            leg._decode_error(RuntimeError(values[0]))
            return
        if token is None or not token.current:
            return
        owner = token.owner
        if op == "mixed":
            owner.conference.output(*values, data=data)
        elif op == "pcm" and token.on_pcm:
            token.on_pcm(data, pcm_format(values[0]))
        elif op == "played" and self.playback:
            self.playback.played(*values)
        elif op == "gap" and token.on_discontinuity:
            token.on_discontinuity()
        elif op == "digit":
            token.deliver_dtmf(RtpDtmfReport(**values[0]))
        elif op == "key" and owner.on_dtmf:
            owner.on_dtmf(*values)
        elif op == "info" and owner.on_dtmf_fallback:
            task = create_deferred_task(owner._send_dtmf_fallback(*values), name="voip-audio-info")
            owner._dtmf_tasks.add(task)
            task.add_done_callback(owner._dtmf_tasks.discard)
        elif op == "route" and owner.on_media_route_changed:
            owner.on_media_route_changed(*values)
        elif op == "processing":
            update_relay(owner, values[0])
            if owner.on_media_processing_changed:
                owner.on_media_processing_changed()


class _PlaybackWindow:
    """Send available voice immediately, bounded by duration, not a startup delay."""

    def __init__(self, port, application):
        self.port = port
        self.application = application
        self.serial = self.done = 0
        self.milliseconds = 0
        self.pending = deque()
        self.space = asyncio.Event()

    async def pump(self):
        queue = self.application.tx_queue
        while self.port.playback is self and not self.application.closed.is_set():
            if self.milliseconds >= 2500 or len(self.pending) >= 1024:
                self.space.clear()
                await self.space.wait()
                continue
            try:
                frame, fmt = await queue.get()
            except asyncio.QueueShutDown:
                return
            if self.port.playback is not self:
                queue.task_done()
                return
            self.port.post("play", self.serial, pcm_fields(fmt), data=frame)
            self.pending.append(fmt.frame_ms)
            self.milliseconds += fmt.frame_ms

    def played(self, serial, count, silence):
        if serial != self.serial:
            return
        self.application.counters["tx_silence"] = silence
        if playback := self.application.output_playback.active:
            playback.observe_playout(silence)
        self.application._last_output_deadline = (asyncio.get_running_loop().time()
            + self.port.leg.output_format.frame_ms / 1000)
        while self.done < count and self.pending:
            self.milliseconds -= self.pending.popleft()
            self.application.tx_queue.task_done()
            self.done += 1
        self.space.set()

    def clear(self):
        self.serial += 1
        self.done = self.milliseconds = 0
        while self.pending:
            self.pending.popleft()
            self.application.tx_queue.task_done()
        self.space.set()
