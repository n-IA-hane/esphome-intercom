# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Supervise the audio interpreter and its private, ordered Unix socket.

Each packet carries one JSON line [request number, operation, value] and
optional binary audio. Zero denotes a post or event, -1 the startup handshake.
Only requests can transfer descriptors. The sender retains its originals.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from functools import cache
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import socket
import sys

from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task

_LOGGER = logging.getLogger(__name__)
_WORKER = "custom_components.voip_stack.drivers.sip.audio_worker"
_CHILD_FD = "_VOIP_STACK_AUDIO_WORKER_FD"
# Increment on incompatible changes to commands, events or their payloads.
AUDIO_PROTOCOL_VERSION = "2"
_MISMATCH = ("The VoIP Stack audio worker protocol or build differs from the loaded integration. "
             "Restart Home Assistant to load matching versions.")
_START_SECONDS = 10
_STOP_SECONDS = 2
_MAX_PACKET = 128 * 1024
_MAX_FDS = 8
_BATCH = 16
# A stalled parent must not stall RTP. Bound both byte-heavy PCM traffic and
# bursts of tiny events, and keep file descriptor pressure independent of both.
_QUEUE_BYTES = 8 * 1024 * 1024
_QUEUE_PACKETS = 4096
_QUEUE_FDS = 128
_MAX_REQUESTS = 256


class AudioVersionMismatch(ConnectionError):
    """The loaded parent and the new interpreter cannot exchange media commands."""


@cache
def _installation():
    """Pin the loaded generation across worker restarts and on-disk updates."""
    source = Path(__file__).resolve()
    manifest = source.parents[2] / "manifest.json"
    version = json.loads(manifest.read_text(encoding="utf-8"))["version"]
    # Different development builds can have the same manifest version. Only
    # fingerprint the two ends of this protocol and their shared definitions.
    digest = hashlib.sha256()
    for path in sorted(source.parent.glob("audio_*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return str(source.parents[4]), version, digest.hexdigest()


def _identity():
    root, version, build = _installation()
    return root, {"protocol": AUDIO_PROTOCOL_VERSION, "integration": version, "build": build}


def _close_fds(fds):
    for fd in fds:
        with suppress(OSError):
            os.close(fd)


class _Channel:
    """Write immediately when possible and service overflow on writability."""

    def __init__(self, sock, receive):
        self.loop = asyncio.get_running_loop()
        self.sock, self.receive = sock, receive
        sock.set_inheritable(False)
        sock.setblocking(False)
        self.closed = self.loop.create_future()
        self.queue = deque()
        self.queued_bytes = self.queued_fds = 0
        self.resume()

    def resume(self):
        self.paused = False
        self.loop.add_reader(self.sock, self._read)

    def pause(self):
        self.paused = True
        self.loop.remove_reader(self.sock)

    def close(self, reason="Audio channel closed"):
        if self.closed.done():
            return
        self.closed.set_result(reason)
        self.loop.remove_reader(self.sock)
        self.loop.remove_writer(self.sock)
        self.sock.close()
        while self.queue:
            _close_fds(self.queue.popleft()[1])

    def _read(self):
        # Yield to the existing media timers between bursts of commands.
        for _ in range(_BATCH):
            try:
                packet, fds, flags, _ = socket.recv_fds(self.sock, _MAX_PACKET, _MAX_FDS)
            except BlockingIOError:
                return
            except OSError as error:
                self.close(str(error))
                return
            if not packet or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
                _close_fds(fds)
                self.close("Truncated audio message" if packet else "Audio channel EOF")
                return
            try:
                for fd in fds:
                    os.set_inheritable(fd, False)
                header, separator, data = packet.partition(b"\n")
                seq, op, value = json.loads(header)
                if not separator or not isinstance(seq, int) or not isinstance(op, str):
                    raise ValueError("Invalid audio message")
                self.receive(seq, op, value, data, fds)
            except Exception:
                _close_fds(fds)
                self.close("Invalid audio message")
                return
            if self.closed.done() or self.paused:
                return

    def _write(self, packet, fds):
        try:
            size = socket.send_fds(self.sock, [packet], fds) if fds else self.sock.send(packet)
        except BlockingIOError:
            return False
        if size != len(packet):
            raise ConnectionError("Incomplete audio message")
        return True

    def send(self, seq, op, value, data=b"", fds=()):
        if self.closed.done():
            raise ConnectionError(self.closed.result())
        packet = json.dumps((seq, op, value), separators=(",", ":"), allow_nan=False).encode() + b"\n" + data
        if len(packet) > _MAX_PACKET or len(fds) > _MAX_FDS:
            raise ValueError("Audio message exceeds the packet limit")
        if not self.queue and self._write(packet, fds):
            return
        if (len(self.queue) >= _QUEUE_PACKETS or self.queued_bytes + len(packet) > _QUEUE_BYTES
                or self.queued_fds + len(fds) > _QUEUE_FDS):
            raise BufferError("Audio channel queue is full")
        # A cancelled request can release its descriptors before the next write.
        copies = []
        try:
            for fd in fds:
                copies.append(os.dup(fd))
            if not self.queue:
                self.loop.add_writer(self.sock, self._flush)
        except BaseException:
            _close_fds(copies)
            raise
        self.queue.append((packet, copies))
        self.queued_bytes += len(packet)
        self.queued_fds += len(copies)

    def _flush(self):
        for _ in range(_BATCH):
            packet, fds = self.queue[0]
            try:
                if not self._write(packet, fds):
                    return
            except OSError as error:
                self.close(str(error))
                return
            self.queue.popleft()
            self.queued_bytes -= len(packet)
            self.queued_fds -= len(fds)
            _close_fds(fds)
            if not self.queue:
                self.loop.remove_writer(self.sock)
                return


class AudioProcess:
    """One runtime-owned subprocess. Concurrent starters join the same launch."""

    def __init__(self, on_event: Callable[[str, list, bytes], None], on_exit: Callable[[str], None]):
        self._on_event, self._on_exit = on_event, on_exit
        self._process = self._supervisor = self._ready = self._channel = None
        self._closing = self._started = False
        self._incompatible = False
        self._starters = self._sequence = 0
        self._pending = {}

    @property
    def running(self) -> bool:
        return (not self._closing and self._channel is not None and not self._channel.closed.done()
                and self._process.returncode is None and self._ready.done() and not self._ready.result())

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None and self._process.returncode is None else None

    async def start(self) -> None:
        if self._closing:
            raise ConnectionError("Audio worker is closing")
        if self._supervisor is None:
            self._ready = asyncio.get_running_loop().create_future()
            self._supervisor = create_deferred_task(self._supervise(), name="voip-audio-process")
        self._starters += 1
        try:
            reason = await asyncio.shield(self._ready)
            if self._incompatible:
                raise AudioVersionMismatch(_MISMATCH)
            if not self.running:
                raise ConnectionError(reason or "Audio worker stopped during startup")
            self._started = True
        except asyncio.CancelledError:
            if self._starters == 1 and not self._started:
                await self.close()
            raise
        finally:
            self._starters -= 1

    async def close(self) -> None:
        self._closing = True
        if self._channel is not None:
            self._channel.close()
        if self._supervisor is not None:
            await async_wait_for_cleanup(self._supervisor)

    def post(self, op: str, *args, data: bytes = b"") -> None:
        """Report local send failures here and remote failures as post_error events."""
        if not self.running:
            raise ConnectionError("Audio worker is unavailable")
        self._channel.send(0, op, args, data)

    def submit(self, op: str, *args, data: bytes = b"", fds=()):
        """Send synchronously in commit order, receiving an asynchronous receipt."""
        if not self.running:
            raise ConnectionError("Audio worker is unavailable")
        if len(self._pending) >= _MAX_REQUESTS:
            raise BufferError("Too many outstanding audio requests")
        self._sequence += 1
        seq = self._sequence
        future = self._pending[seq] = asyncio.get_running_loop().create_future()
        try:
            self._channel.send(seq, op, args, data, fds)
        except BaseException:
            self._pending.pop(seq, None)
            raise
        future.add_done_callback(lambda _future: self._pending.pop(seq, None))
        return future

    async def request(self, op: str, *args, data: bytes = b"", fds=()):
        return await self.submit(op, *args, data=data, fds=fds)

    def _receive(self, seq, op, value, data, fds):
        if fds:
            raise ValueError("Unexpected descriptors from audio worker")
        if not self._ready.done():
            if seq != -1 or op != "ready" or value != self._identity or data:
                self._incompatible = True
                self._channel.close(_MISMATCH)
            else:
                self._ready.set_result("")
        elif seq == 0:
            if op == "post_error":
                _LOGGER.warning("Audio worker post %s failed (%s)", value[0], value[1])
            try:
                self._on_event(op, value, data)
            except Exception:
                _LOGGER.exception("Audio worker event callback failed")
        elif (future := self._pending.get(seq)) is not None and not future.done():
            if op == "error":
                future.set_exception(RuntimeError(f"{value[0]}: {value[1]}"))
            else:
                future.set_result(value)

    async def _supervise(self):
        reason = "Audio worker closed"
        monitor = None
        try:
            if self._closing:
                return
            async with asyncio.timeout(_START_SECONDS):
                root, self._identity = await asyncio.to_thread(_identity)
                if self._closing:
                    return
                paths = [root, *sys.path, *os.environ.get("PYTHONPATH", "").split(os.pathsep)]
                pythonpath = os.pathsep.join(dict.fromkeys(path for path in paths if isinstance(path, str) and path))
                parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                try:
                    with child:
                        fd = child.fileno()
                        self._process = await asyncio.create_subprocess_exec(
                            sys.executable, "-B", "-m", _WORKER, str(fd), pass_fds=(fd,),
                            cwd=root, env={**os.environ, "PYTHONPATH": pythonpath, _CHILD_FD: str(fd)},
                            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL)
                    monitor = create_deferred_task(self._process.wait(), name="voip-audio-exit")
                    self._channel = _Channel(parent, self._receive)
                except BaseException:
                    parent.close()
                    raise
                if self._closing:
                    return
                stopped = (monitor, self._channel.closed)
                await asyncio.wait((*stopped, self._ready), return_when=asyncio.FIRST_COMPLETED)
            await asyncio.wait(stopped, return_when=asyncio.FIRST_COMPLETED)
            reason = (f"Audio worker exited ({monitor.result()})" if monitor.done()
                      else self._channel.closed.result())
        except TimeoutError:
            reason = "Audio worker startup timed out"
        except Exception as error:
            reason = f"Audio worker failed ({type(error).__name__}): {error}"
        finally:
            if self._incompatible:
                reason = _MISMATCH
            if self._channel is not None:
                self._channel.close()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionError(reason))
            if monitor is not None:
                try:
                    async with asyncio.timeout(_STOP_SECONDS):
                        await asyncio.shield(monitor)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        self._process.kill()
                    await monitor
            if not self._ready.done():
                self._ready.set_result(reason)
            if not self._closing:
                try:
                    self._on_exit(reason)
                except Exception:
                    _LOGGER.exception("Audio worker exit callback failed")


async def serve(fd: int, factory) -> None:
    """Dispatch in order. A handler owns its descriptors from handle() onward."""
    if os.environ.get(_CHILD_FD) == str(fd):
        # A service manager can signal every process in the HA unit together.
        # Keep serving until HA closes its socket, including on parent death.
        # The supervisor still enforces a finite close with SIGKILL.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    incoming = asyncio.Queue(maxsize=_BATCH)

    def receive(seq, op, args, data, fds):
        if seq < 0 or not isinstance(args, list) or not seq and fds:
            raise ValueError("Invalid audio command")
        incoming.put_nowait((seq, op, args, data, fds))
        if incoming.full():
            channel.pause()

    def emit(op, *args, data=b""):
        if not channel.closed.done():
            channel.send(0, op, args, data)

    async def dispatch():
        while True:
            seq, op, args, data, fds = await incoming.get()
            # A single read can fill the queue while get() is suspended.
            if channel.paused:
                channel.resume()
            try:
                result = await handler.handle(op, args, data, fds)
                if seq:
                    channel.send(seq, "ok", result)
            except Exception as error:
                detail = type(error).__name__, str(error)[:512]
                if seq:
                    channel.send(seq, "error", detail)
                else:
                    emit("post_error", op, *detail)

    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET, fileno=fd) as sock:
        channel = _Channel(sock, receive)
        handler = task = None
        try:
            handler = factory(emit)
            channel.send(-1, "ready", _identity()[1])
            task = create_deferred_task(dispatch(), name="voip-audio-commands")
            await asyncio.wait((task, channel.closed), return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                task.result()
        finally:
            channel.close()
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            while not incoming.empty():
                _close_fds(incoming.get_nowait()[-1])
            if handler is not None:
                await handler.close()
