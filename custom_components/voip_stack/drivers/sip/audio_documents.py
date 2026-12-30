# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Media-side clock for a SIP participant connected to a browser or handset."""

from __future__ import annotations

import asyncio
import time
from collections import Counter, deque
from dataclasses import replace

from ...core import rtp
from ...core.media.bridge import payload_relay_compatible

from ...core.media.pcm_playout import PcmPlayout
from ...pbx.bridge.application_pcm import ApplicationPcmAttachment
from ...core.media.waiting_output import WaitingOutput
from .audio_wire import pcm_format
from .dialog_signaling import MediaStrategy


class DocumentLink(ApplicationPcmAttachment):
    """Keep the phone clock alive even when HA cannot supply browser PCM."""

    def __init__(self, documents, port, settings):
        super().__init__(port.leg, port.leg.contract.call_id)
        self.documents, self.port = documents, port
        self.key = settings["document"]
        self.receive_format = pcm_format(settings["receive"])
        self.playout = PcmPlayout(pcm_format(settings["send"]), Counter())
        self.committed = settings["committed"]
        self.gate = settings["direction"]
        self.packets = deque(maxlen=6)
        self.encoded = False
        self.wait_output = WaitingOutput()

    def select_wait(self, document, kind, country):
        previous = self.wait_output.target
        self.wait_output.stop()
        if not kind and previous is None:
            return
        if (kind == "ringback" and not document
                and self.wait_output.defer_for_voice(self.playout, lambda: self.select_wait(document, kind, country))):
            return
        if document or not kind and previous is self:
            self.documents.reset(self.key)
        else:
            self.direction(self.gate)
        if not kind:
            return
        def current():
            return self._attachment.current and not self.closed.is_set()
        if document:
            self.wait_output.start(self, kind, country, current=current,
                output_format=lambda: self.receive_format, send=self._speaker)
        elif self.audio_leg.can_send:
            self.wait_output.start(self.audio_leg, kind, country, current=current,
                output_format=lambda: self.audio_leg.output_format, send=self.audio_leg.send_pcm)

    async def prepare(self):
        await super().prepare()
        self._prepared.attachment.on_packet = self._packet
        return self

    def _packet(self, leg, packet, fmt, changed):
        peer = self.documents.active(self.key)
        if (self.wait_output.target is self or fmt.encoding != "OPUS" or not peer or not peer.adapter
                or self.gate not in ("sendonly", "sendrecv")):
            return False
        # The SIP receiver has already validated this exact payload. Its
        # duration can be smaller than the maximum in the incoming offer.
        duration = packet.audio_duration_ms(fmt)
        if self.wait_output.held is self:
            self.wait_output.remote_frame()
        return peer.encoded_output(packet.payload, replace(fmt, frame_ms=duration, max_frame_ms=duration))

    def encoded_input(self, payload, fmt, timestamp):
        target = self.audio_leg.encoder.fmt
        if (self.wait_output.target is self.audio_leg
                or not self._attachment.current or self.gate not in ("recvonly", "sendrecv")
                or len(payload) > rtp.MAX_RTP_PAYLOAD_BYTES or fmt.frame_ms != target.frame_ms
                or not payload_relay_compatible(fmt, target, payload_size=len(payload))):
            self.encoded = False
            self.packets.clear()
            return False
        if not self.encoded:
            self.playout.reconfigure(self.playout.audio_format)
            self.audio_leg.reset_pcm_input()
        self.encoded = True
        if self.wait_output.held is self.audio_leg:
            self.wait_output.remote_frame()
        self.packets.append((target, payload))
        if self.port.recording is not None:
            self.port.recording.document_opus(payload)
        return True

    async def start(self):
        await super().start()
        self.documents.links[self.key] = self
        self.documents.reset(self.key)
        return self

    def make_signaling(self):
        return MediaStrategy()

    def direction(self, direction):
        self.gate = direction
        self.encoded = False
        self.packets.clear()
        self.playout.reconfigure(self.playout.audio_format)
        self.playout.restart_prefill()
        self.audio_leg.reset_pcm_input()
        self.documents.reset(self.key)

    def microphone(self, frame, *, direct=False):
        if self.gate not in ("recvonly", "sendrecv") or not self._attachment.current:
            return
        if not direct and self.documents.active(self.key):
            return
        if len(frame) == self.playout.audio_format.nominal_frame_bytes:
            if self.wait_output.suppress(self.audio_leg, frame, self.playout.audio_format):
                return
            # A change in the remote WebRTC payload can resume ordinary PCM
            # without a new offer. Never suppress the new decoder's first frame.
            if self.encoded:
                self.packets.clear()
                self.encoded = False
            self.playout.append(frame)
            if self.port.recording is not None:
                self.port.recording.document(frame, self.playout.audio_format)

    def _emit_tick(self, fmt, ready):
        self.wait_output.on_playout_tick()
        if self.wait_output.target is self.audio_leg:
            return False
        if self.encoded:
            if not self.packets:
                return False
            target, payload = self.packets.popleft()
            if target == self.audio_leg.encoder.fmt:
                return self.audio_leg.send_payload(payload, target)
            self.encoded = False
            self.packets.clear()
        if not self.committed and not self.playout.frames and not self.playout.started:
            return False
        self.audio_leg.tick_pcm()
        playout = self.playout
        while not self.audio_leg.queued_pcm_frames:
            self.audio_leg.queue_pcm(playout.next_frame(playout.audio_format.sample_rate), playout.audio_format)
        return self.audio_leg.send_queued_pcm()

    def _receive_pcm(self, frame, fmt):
        if self.wait_output.suppress(self, frame, fmt, comfort=self.audio_leg.receiver.comfort_noise_active):
            return
        self._speaker(frame, fmt)

    def _speaker(self, frame, fmt):
        if self.gate in ("sendonly", "sendrecv"):
            peer = self.documents.active(self.key)
            if peer:
                peer.speaker(frame, fmt)
            else:
                self.port.pcm(frame, fmt)

    def _receive_dtmf(self, report):
        self.port.digit(report)

    async def stop(self):
        if self.documents.links.get(self.key) is self:
            self.documents.links.pop(self.key)
            self.documents.reset(self.key)
        await self.wait_output.close()
        await super().stop()


class Documents:
    def __init__(self, emit):
        self.emit = emit
        self.links = {}
        self.peers = {}

    def reset(self, key):
        if peer := self.active(key):
            peer.reset()

    def active(self, key):
        peer = self.peers.get(key)
        return peer if peer and peer.active else None

    def opposite(self, peer):
        if peer.other is None or peer.key in self.links or peer.other in self.links:
            return None
        other = self.active(peer.other)
        if other is not None and other.other == peer.key:
            return other
        return None

    async def command(self, op, key, ticket, *args, data):
        peer = self.peers.get(key)
        if op == "open":
            from .audio_peer import Peer

            if peer:
                await peer.close()
            ice, source, target, offer = args
            peer = self.peers[key] = Peer(self, key, ticket, ice, pcm_format(source), pcm_format(target))
            peer.start(peer.negotiate, offer)
            return
        if not peer or peer.ticket != ticket:
            return False
        if op == "close":
            del self.peers[key]
            if link := self.links.get(key):
                link.direction(link.gate)
            await peer.close()
        elif op == "candidate":
            if peer.candidates >= 48:
                raise ValueError("Too many ICE candidates")
            peer.candidates += 1
            peer.start(peer.candidate, args[0])
        elif op == "activate":
            if not peer.connected or peer.failed:
                return False
            peer.active = True
            if link := self.links.get(key):
                link.direction(link.gate)
        elif op == "route":
            peer.other, peer.direction = args
            peer.reset()
        elif op == "revoke":
            peer.active = False
            peer.reset()
            if link := self.links.get(key):
                link.direction(link.gate)
        elif op == "speaker":
            if key not in self.links and self.opposite(peer) is None and time.monotonic() - args[0] < .12:
                peer.speaker(data, peer.target)
        else:
            raise ValueError("Unknown WebRTC command")
        return True

    async def close(self):
        await asyncio.gather(*(peer.close() for peer in self.peers.values()))
        self.peers.clear()
