# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Governed SIP/TCP writes with explicit backpressure."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from ...core import sip
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from .sip_capture import capture_io

_LOGGER = logging.getLogger(__name__)


async def read_sip_stream_message(
    reader: asyncio.StreamReader,
    *,
    writer: asyncio.StreamWriter | None = None,
    first_byte_timeout: float | None = None,
    frame_timeout: float | None = 10.0,
) -> bytes | None:
    """Read one bounded SIP record from a TCP stream."""

    try:
        if first_byte_timeout is None:
            first = await reader.readexactly(1)
        else:
            async with asyncio.timeout(max(0.001, float(first_byte_timeout))):
                first = await reader.readexactly(1)
    except (TimeoutError, asyncio.IncompleteReadError):
        return None

    if first == b"\r":
        try:
            async with asyncio.timeout(frame_timeout):
                second = await reader.readexactly(1)
        except (TimeoutError, asyncio.IncompleteReadError):
            return None
        return b"\r\n" if second == b"\n" else None

    async def _read_remainder() -> bytes | None:
        try:
            head = first + await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return None
        if len(head) > sip.MAX_SIP_MESSAGE_BYTES:
            raise sip.SipMessageTooLarge(head[:sip.MAX_SIP_MESSAGE_BYTES], 513)
        try:
            text = head.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return None
        content_length = 0
        content_length_seen = False
        for line in text.split("\r\n")[1:]:
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            if key.strip().lower() not in {"content-length", "l"}:
                continue
            if content_length_seen:
                return None
            content_length_seen = True
            try:
                content_length = int(value.strip())
            except ValueError:
                return None
        if content_length < 0:
            return None
        if content_length > sip.MAX_SIP_BODY_BYTES:
            raise sip.SipMessageTooLarge(head, 413)
        if len(head) + content_length > sip.MAX_SIP_MESSAGE_BYTES:
            raise sip.SipMessageTooLarge(head, 513)
        try:
            body = await reader.readexactly(content_length) if content_length else b""
        except asyncio.IncompleteReadError:
            return None
        raw = head + body
        if writer is not None:
            capture_io(raw, writer, tcp=True)
        return raw

    try:
        if frame_timeout is None:
            return await _read_remainder()
        async with asyncio.timeout(max(0.001, float(frame_timeout))):
            return await _read_remainder()
    except TimeoutError:
        return None


class SipTcpWriter:
    """Single-owner async writer for a SIP/TCP connection."""

    def __init__(self, writer: asyncio.StreamWriter, *, label: str, max_queue: int = 64,
                 reader: asyncio.StreamReader | None = None) -> None:
        self.writer = writer
        self.reader = reader
        self.label = label
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=max(1, int(max_queue)))
        self._stop_task: asyncio.Task[None] | None = None
        self.task = create_deferred_task(self._run(), name=f"voip-sip-tcp-writer-{label}")

    def is_writable(self) -> bool:
        return (self._stop_task is None and not self.writer.is_closing() and not self.task.done()
                and (self.reader is None or not self.reader.at_eof()))

    def send_nowait(self, data: bytes) -> bool:
        if not self.is_writable():
            return False
        try:
            self.queue.put_nowait(data)
            return True
        except asyncio.QueueFull:
            _LOGGER.warning("SIP TCP TX queue full for %s; dropping message", self.label)
            return False

    async def send(self, data: bytes) -> bool:
        if not self.is_writable():
            return False
        put_task = create_deferred_task(self.queue.put(data), name=f"voip-sip-tcp-enqueue-{self.label}")
        try:
            done, _ = await asyncio.wait({put_task, self.task}, return_when=asyncio.FIRST_COMPLETED)
            return put_task in done and self._stop_task is None and not self.task.done()
        finally:
            if not put_task.done():
                put_task.cancel()
            await async_wait_for_cleanup(asyncio.gather(put_task, return_exceptions=True))

    async def close(self) -> None:
        if self._stop_task is None:
            self._stop_task = create_deferred_task(self._close(), name=f"voip-sip-tcp-writer-close-{self.label}")
        await async_wait_for_cleanup(self._stop_task)

    async def _close(self) -> None:
        while not self.task.done():
            try:
                self.queue.put_nowait(None)
                break
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    self.queue.get_nowait()
        try:
            await asyncio.wait_for(self.task, timeout=1.0)
        except asyncio.TimeoutError:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task

    async def _run(self) -> None:
        while True:
            data = await self.queue.get()
            if data is None:
                return
            try:
                self.writer.write(data)
                capture_io(data, self.writer, tcp=True, outgoing=True)
                await self.writer.drain()
            except (ConnectionError, RuntimeError, OSError) as err:
                _LOGGER.debug("SIP TCP write failed for %s: %s", self.label, err)
                return
