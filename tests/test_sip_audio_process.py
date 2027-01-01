"""Exercise the actual audio IPC and supervisor with a small handler in a child."""

import asyncio
import json
import os
from pathlib import Path
import select
import signal
import socket
import sys

import pytest

from custom_components.voip_stack.drivers.sip import audio_process


class _Handler:
    def __init__(self, emit):
        self.emit = emit
        self.count = 0
        self.retained = None

    async def handle(self, op, args, data, fds):
        if op == "echo":
            self.emit("echo", *args, data=data)
            return {"pid": os.getpid(), "count": self.count}
        if op == "count":
            assert args == [self.count]
            self.count += 1
        elif op == "write":
            for fd in fds:
                try:
                    assert not os.get_inheritable(fd)
                    os.write(fd, data)
                finally:
                    os.close(fd)
        elif op == "pause":
            self.retained = socket.socket(fileno=fds[0])
            self.retained.setblocking(False)
            self.retained.send(b"paused")
            return bool(await asyncio.get_running_loop().sock_recv(self.retained, 1))
        elif op == "burst":
            try:
                for index in range(args[0]):
                    self.emit("frame", index, data=data)
                os.write(fds[0], b"complete")
            finally:
                os.close(fds[0])
        else:
            raise ValueError("unsupported operation")

    async def close(self):
        if self.retained is not None:
            with self.retained:
                self.retained.send(b"closed")


if __name__ == "__main__":
    asyncio.run(audio_process.serve(int(sys.argv[1]), _Handler))


@pytest.fixture
async def worker(monkeypatch):
    monkeypatch.setattr(audio_process, "_WORKER", __name__)
    events, exits = [], []
    process = audio_process.AudioProcess(lambda *event: events.append(event), exits.append)
    try:
        yield process, events, exits
    finally:
        await process.close()


def _assert_reaped(pid):
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)


async def test_supervisor_reports_one_restart_then_retries_on_demand(caplog):
    from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine

    caplog.set_level("INFO", logger="custom_components.voip_stack")
    engine = AudioEngine(lambda _: None)
    try:
        await engine.start()
        original = engine.process.pid
        os.kill(original, signal.SIGKILL)
        async with asyncio.timeout(5):
            while engine.process is None or engine.process.pid in (None, original):
                await asyncio.sleep(.01)
        _assert_reaped(original)
        replacement = engine.process.pid
        os.kill(replacement, signal.SIGKILL)
        async with asyncio.timeout(5):
            while engine.process is not None:
                await asyncio.sleep(.01)
        _assert_reaped(replacement)
        assert all(await asyncio.gather(engine.admit(), engine.admit()))
        last = engine.process.pid
    finally:
        await engine.close()
    _assert_reaped(last)
    assert [r.getMessage() for r in caplog.records if r.name == "voip_stack"] == [
        f"PBX Audio engine ready | PID {original}",
        "PBX Audio engine lost -> Restarting",
        f"PBX Audio engine ready | PID {replacement}",
        "PBX Audio engine lost again -> Retry on next call",
        f"PBX Audio engine ready | PID {last}",
        "PBX Audio engine stopped",
    ]


@pytest.mark.parametrize("shutdown", [False, True])
async def test_call_timeout_and_cancellation_leave_startup_owned_by_the_engine(monkeypatch, shutdown):
    from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine

    engine = AudioEngine(lambda _: None)
    receive = audio_process.AudioProcess._receive
    ready = asyncio.Event()
    launches = []

    def delay_handshake(child, seq, *packet):
        if seq == -1:
            launches.append((child, child.pid, packet))
            ready.set()
        else:
            receive(child, seq, *packet)

    monkeypatch.setattr(audio_process.AudioProcess, "_receive", delay_handshake)
    first = asyncio.create_task(engine.admit())
    second = asyncio.create_task(engine.admit())
    try:
        await asyncio.sleep(0)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        await asyncio.wait_for(ready.wait(), 5)
        (child, pid, packet), = launches
        if shutdown:
            await engine.close()
        assert not await asyncio.wait_for(first, 3)
        if shutdown:
            assert engine.process is None and not await engine.admit()
        else:
            # The first INVITE has expired, but the worker still has time
            # to finish its own startup and serve the next call.
            assert child.pid == pid
            receive(child, -1, *packet)
            assert await engine.admit()
            assert engine.process.pid == pid and len(launches) == 1
            assert await engine.process.request("release", 5) is None
    finally:
        await engine.close()
        await asyncio.gather(first, second, return_exceptions=True)
    _assert_reaped(pid)


async def test_production_worker_starts_handles_release_and_closes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    events, exits = [], []
    signals = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
    process = audio_process.AudioProcess(lambda *event: events.append(event), exits.append)
    try:
        await process.start()
        pid = process.pid
        assert process.running and pid and pid != os.getpid()
        # A service unit may deliver these to the parent and child together.
        # The child must keep serving until the parent drains its resources.
        for signum, previous in signals.items():
            os.kill(pid, signum)
            assert await process.request("release", 5) is None
            assert signal.getsignal(signum) is previous
    finally:
        await process.close()
    assert not events and not exits and not process.running
    _assert_reaped(pid)


@pytest.mark.parametrize("field", ["protocol", "integration", "build"])
async def test_mixed_installation_rejected_before_publication(worker, monkeypatch, field):
    process, events, exits = worker
    root, identity = audio_process._identity()
    identity[field] = "stale"
    monkeypatch.setattr(audio_process, "_identity", lambda: (root, identity))
    failures = await asyncio.gather(process.start(), process.start(), return_exceptions=True)
    assert all(isinstance(exc, audio_process.AudioVersionMismatch) for exc in failures)
    assert all("Restart Home Assistant" in str(exc) for exc in failures)
    assert not events and len(exits) == 1
    assert process.pid is None and not process.running
    with pytest.raises(ConnectionError):
        process.post("count", 0)


async def test_worker_exits_on_control_eof_without_shutdown_command_or_supervisor():
    # Drop the parent's endpoint exactly as the kernel does on parent death.
    # No supervisor is present to kill the child or interpret a timeout.
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with parent, child:
        fd = child.fileno()
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-m", audio_process._WORKER, str(fd), pass_fds=(fd,),
            cwd=audio_process._installation()[0], env={**os.environ, audio_process._CHILD_FD: str(fd)})
        try:
            child.close()
            parent.setblocking(False)
            async with asyncio.timeout(5):
                packet = await asyncio.get_running_loop().sock_recv(parent, 1024)
                assert json.loads(packet)[:2] == [-1, "ready"]
                parent.close()
                assert await process.wait() == 0
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


async def test_shutdown_kills_a_stuck_worker_without_unexpected_exit(worker, monkeypatch):
    process, _events, exits = worker
    monkeypatch.setattr(audio_process, "_STOP_SECONDS", .1)
    await process.start()
    pid = process.pid
    os.kill(pid, signal.SIGSTOP)
    async with asyncio.timeout(2):
        await process.close()
    assert not exits and not process.running
    assert process._process.returncode == -signal.SIGKILL
    _assert_reaped(pid)


async def test_one_process_ordered_commands_binary_and_descriptor_ownership(worker, monkeypatch, tmp_path):
    process, events, exits = worker
    monkeypatch.chdir(tmp_path)
    assert not process.running and process.pid is None
    await asyncio.gather(process.start(), process.start())
    pid = process.pid
    assert process.running and pid and pid != os.getpid()
    await process.start()
    data = b"\x00\n\xff\x00"
    process.post("count", 0)
    result = await process.request("echo", "a\nb", {"nested": True}, data=data)
    assert result == {"pid": pid, "count": 1}
    assert events == [("echo", ["a\nb", {"nested": True}], data)]
    reader, writer = socket.socketpair()
    with reader, writer:
        await process.request("write", data=data, fds=(writer.fileno(),))
        writer.sendall(b"x")
        writer.close()
        reader.settimeout(1)
        assert reader.recv(64) == data + b"x"
        assert not reader.recv(1)
    await asyncio.gather(process.close(), process.close())
    assert not exits and not process.running and process.pid is None
    _assert_reaped(pid)
    with pytest.raises(ConnectionError):
        process.post("count", 1)


async def test_post_error_and_request_error_do_not_break_later_commands(worker, caplog):
    process, events, exits = worker
    await process.start()
    process.post("invalid")
    with pytest.raises(RuntimeError, match="ValueError.*unsupported operation"):
        await process.request("invalid")
    assert events == [("post_error", ["invalid", "ValueError", "unsupported operation"], b"")]
    assert "post invalid failed" in caplog.text
    with pytest.raises(ValueError, match="packet limit"):
        await process.request("echo", data=bytes(audio_process._MAX_PACKET))
    assert (await process.request("echo"))["pid"] == process.pid
    assert not exits


async def test_worker_can_send_pcm_and_continue_while_parent_loop_is_blocked(worker):
    process, events, exits = worker
    await process.start()
    reader, writer = socket.socketpair()
    with reader, writer:
        # Two seconds of uncompressed stereo in both directions. Hold the
        # parent loop until the worker has independently emitted every frame.
        pcm = bytes(range(256)) * 15
        request = asyncio.create_task(process.request("burst", 200, data=pcm, fds=(writer.fileno(),)))
        await asyncio.sleep(0)
        assert select.select([reader], [], [], 3)[0]
        assert reader.recv(32) == b"complete"
        assert not events
        await request
    assert events == [("frame", [index], pcm) for index in range(200)]
    assert not exits


async def test_complete_read_batches_resume_after_an_idle_handler():
    # One shared loop guarantees the entire burst is waiting for the first
    # read, even when the child normally wakes between two individual posts.
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with parent:
        parent.setblocking(False)
        task = asyncio.create_task(audio_process.serve(child.detach(), _Handler))
        receive = asyncio.get_running_loop().sock_recv
        try:
            seq, op, identity = json.loads(await receive(parent, 1024))
            assert (seq, op) == (-1, "ready")
            manifest = Path(audio_process.__file__).resolve().parents[2] / "manifest.json"
            assert identity["integration"] == json.loads(manifest.read_text())["version"]
            assert identity["protocol"] == audio_process.AUDIO_PROTOCOL_VERSION
            assert len(identity["build"]) == 64
            await asyncio.sleep(0)
            for index in range(50):
                parent.send(json.dumps([0, "count", [index]]).encode() + b"\n")
            parent.send(b'[1,"echo",[]]\n')
            async with asyncio.timeout(1):
                assert json.loads(await receive(parent, 1024)) == [0, "echo", []]
                result = json.loads(await receive(parent, 1024))
                assert result[2]["count"] == 50
        finally:
            parent.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_backpressure_retains_order_and_queued_descriptors_after_cancellation(worker, monkeypatch):
    process, events, exits = worker
    await process.start()
    reader, writer = socket.socketpair()
    with reader, writer:
        reader.setblocking(False)
        receive = asyncio.get_running_loop().sock_recv
        pending = asyncio.create_task(process.request("pause", fds=(writer.fileno(),)))
        assert await receive(reader, 32) == b"paused"
        # Fill the kernel socket and the small application queue while the
        # handler is busy. Rejected posts never enter the sequence.
        monkeypatch.setattr(audio_process, "_QUEUE_PACKETS", 8)
        with pytest.raises(BufferError):
            for count in range(256):
                process.post("count", count, data=bytes(32768))
        monkeypatch.setattr(audio_process, "_QUEUE_PACKETS", 10)
        copied = asyncio.create_task(process.request("write", data=b"copy", fds=(writer.fileno(),)))
        await asyncio.sleep(0)
        copied.cancel()
        with pytest.raises(asyncio.CancelledError):
            await copied
        writer.close()
        reader.send(b"go")
        assert await pending
        assert await receive(reader, 32) == b"copy"
        assert (await process.request("echo"))["count"] == count
        await process.close()
        assert await receive(reader, 32) == b"closed"
    assert events == [("echo", [], b"")] and not exits


@pytest.mark.parametrize("crash", [False, True])
async def test_inflight_requests_settle_on_shutdown_and_worker_death(worker, crash):
    process, _events, exits = worker
    await process.start()
    pid = process.pid
    reader, writer = socket.socketpair()
    with reader, writer:
        reader.setblocking(False)
        receive = asyncio.get_running_loop().sock_recv
        first = asyncio.create_task(process.request("pause", fds=(writer.fileno(),)))
        assert await receive(reader, 32) == b"paused"
        second = asyncio.create_task(process.request("echo"))
        await asyncio.sleep(0)
        if crash:
            os.kill(pid, signal.SIGKILL)
            async with asyncio.timeout(3):
                while not exits:
                    await asyncio.sleep(.01)
        await process.close()
        assert all(isinstance(exc, ConnectionError) for exc in
                   await asyncio.gather(first, second, return_exceptions=True))
        if not crash:
            assert await receive(reader, 32) == b"closed"
    assert len(exits) == int(crash)
    assert not process.running and process.pid is None
    _assert_reaped(pid)


async def test_startup_timeout_reaps_unresponsive_child(worker, monkeypatch):
    process, _events, exits = worker
    spawn = asyncio.create_subprocess_exec
    children = []

    async def unresponsive(*args, **kwargs):
        child = await spawn(sys.executable, "-c", "import time; time.sleep(20)", **kwargs)
        children.append(child.pid)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unresponsive)
    monkeypatch.setattr(audio_process, "_START_SECONDS", .3)
    monkeypatch.setattr(audio_process, "_STOP_SECONDS", .1)
    with pytest.raises(ConnectionError, match="timed out"):
        await process.start()
    assert len(exits) == len(children) == 1
    _assert_reaped(children[0])


@pytest.mark.parametrize("concurrent", [False, True])
async def test_cancelling_a_starter_keeps_only_a_shared_launch(worker, monkeypatch, concurrent):
    process, _events, exits = worker
    spawn = asyncio.create_subprocess_exec
    created = asyncio.Event()
    release = asyncio.Event()
    children = []

    async def delayed(*args, **kwargs):
        child = await spawn(*args, **kwargs)
        children.append(child.pid)
        created.set()
        await release.wait()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
    first = asyncio.create_task(process.start())
    await created.wait()
    if concurrent:
        second = asyncio.create_task(process.start())
        await asyncio.sleep(0)
    first.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert len(children) == 1 and not exits
    if concurrent:
        await second
        assert process.running and process.pid == children[0]
        await process.close()
    assert not process.running
    _assert_reaped(children[0])
