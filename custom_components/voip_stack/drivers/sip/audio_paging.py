# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Live SIP paging on the application attachments' own media clock."""

import asyncio
from collections import deque

from ...core.audio_format import LOCAL_PCM_FORMAT
from ...core.audio_pcm import mix_pcm_frames


LIVE_FRAMES = 4
_PERIOD = LOCAL_PCM_FORMAT.frame_ms / 1000


def paging_port(media):
    """Return only the current worker binding for this exact application."""
    port = getattr(getattr(media, "audio_leg", None), "control", None)
    if (port is not None and port.live and port.attachment is not None
            and port.attachment.current and port.attachment.owner is media):
        return port
    return None


class AudioPage:
    """Fan out a single caller and mix independent replies back to that caller."""

    def __init__(self, source):
        self.source = source
        self.listeners = set()
        self.documents = set()
        self.replies = {}
        self.timer = None
        source.page = self

    def update(self, listeners, documents, two_way):
        for removed in self.listeners - listeners:
            self.detach(removed)
        self.listeners = listeners
        self.documents = set(documents)
        for output in listeners:
            output.page = self
        inputs = listeners | self.documents if two_way else set()
        self.replies = {key: self.replies.get(key, deque(maxlen=LIVE_FRAMES)) for key in inputs}

    def detach(self, output):
        if output.page is not self:
            return
        output.discard_output()
        output.page = None
        if output is self.source:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            for listener in tuple(self.listeners):
                self.detach(listener)
            self.replies.clear()
        else:
            self.listeners.discard(output)
            self.replies.pop(output, None)

    @staticmethod
    def _enqueue(output, frame):
        if output.port.route is not output or not output.can_send or output.closed.is_set():
            return
        # A slow listener must not hold up the caller or another recipient.
        queue = output.tx_queue
        if queue.qsize() >= LIVE_FRAMES:
            queue.get_nowait()
            queue.task_done()
        queue.put_nowait((frame, LOCAL_PCM_FORMAT))

    def receive(self, output, frame):
        """Only send caller samples to the host when it has document recipients."""
        if output is self.source:
            for listener in self.listeners:
                self._enqueue(listener, frame)
            return bool(self.documents)
        self.reply(output, frame)
        return False

    def reply(self, key, frame):
        if key not in self.replies or len(frame) != LOCAL_PCM_FORMAT.nominal_frame_bytes:
            return
        self.replies[key].append(frame)
        if self.timer is None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _PERIOD
            self.timer = loop.call_at(deadline, self._mix, loop, deadline)

    def _mix(self, loop, deadline):
        self.timer = None
        frames = []
        for key, queue in self.replies.items():
            if key in self.listeners and (key.port.route is not key or not key.can_receive):
                queue.clear()
            if queue:
                frames.append(queue.popleft())
        if frames:
            self._enqueue(self.source, mix_pcm_frames(frames))
            deadline = max(deadline + _PERIOD, loop.time() + _PERIOD / 2)
            self.timer = loop.call_at(deadline, self._mix, loop, deadline)
