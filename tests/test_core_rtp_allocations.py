"""Allocator ownership with real core objects and memory-only physical ports."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import socket
import subprocess
import sys
import textwrap
from types import MappingProxyType, SimpleNamespace

import pytest

from custom_components.voip_stack.core.media import ports as allocations
from custom_components.voip_stack.core.media.ports import RtpPortPool, RtpPortRange
from custom_components.voip_stack.drivers.sip import streams as stream_module
from custom_components.voip_stack.drivers.sip.streams import PermanentMediaStreams


@pytest.fixture(autouse=True)
def memory_only(monkeypatch):
    """Fail immediately if one of these cases attempts a native socket."""

    def forbidden(*args, **kwargs):
        raise AssertionError("This allocator selection must use memory-only ports")

    monkeypatch.setattr(socket, "socket", forbidden)


@dataclass
class MemoryDatagram:
    """A bound socket identity with observable exact close cardinality."""

    port: int
    close_count: int = 0

    def getsockname(self):
        return ("127.0.0.1", self.port)

    def fileno(self):
        return -1 if self.close_count else self.port + 100000

    def close(self):
        self.close_count += 1


@pytest.mark.parametrize("old_first", [True, False])
def test_old_lease_releases_only_its_issuing_pool_after_runtime_replacement(old_first):
    host = SimpleNamespace(pool=RtpPortPool())
    old_pool = host.pool
    old = old_pool.retain(40002)
    host.pool = RtpPortPool()
    successor_pool = host.pool
    successor = successor_pool.retain(40002)
    assert old.pool is old_pool and successor.pool is successor_pool
    first, second = (old, successor) if old_first else (successor, old)
    first.release()
    first.release()
    assert not first.pool.snapshot().used_ports
    assert second.pool.snapshot().used_ports == {40002}
    assert second.pool.snapshot().lease_counts == {40002: 1}
    second.release()
    assert not old_pool.snapshot().used_ports
    assert not successor_pool.snapshot().used_ports


def test_inventory_and_permanent_lease_retire_independently_and_snapshots_are_frozen():
    pool = RtpPortPool()
    inventory = pool.admit((40002, 40004))
    permanent = pool.retain(40002)
    before = pool.snapshot()
    assert before.lease_counts == {40002: 2, 40004: 1}
    with pytest.raises(TypeError):
        before.lease_counts[40002] = 0
    inventory.release()
    inventory.release()
    assert pool.snapshot().used_ports == {40002}
    assert pool.snapshot().lease_counts == {40002: 1}
    assert before.used_ports == {40002, 40004}
    assert before.lease_counts == {40002: 2, 40004: 1}
    permanent.release()
    assert pool.snapshot().lease_counts == {}


@pytest.mark.parametrize("ports", [(40002, 40002), (40002, 0), (40002, 65535)])
def test_invalid_inventory_cannot_leave_a_partial_claim(ports):
    pool = RtpPortPool()
    neighboring = pool.retain(40006)
    before = pool.snapshot()
    with pytest.raises(ValueError):
        pool.admit(ports)
    assert pool.snapshot() == before
    neighboring.release()


def test_frame_only_inventory_does_not_claim_an_rtp_port():
    pool = RtpPortPool()
    empty = pool.admit(())
    assert empty.ports == () and not empty.released
    assert not pool.snapshot().used_ports
    empty.release()
    assert empty.released and not pool.snapshot().lease_counts


def test_bounded_allocation_wraps_without_releasing_another_inventory():
    pool = RtpPortPool(port_available=lambda port: True)
    bounds = RtpPortRange(40002, 40010)
    first = pool.reserve(bounds)
    second = pool.reserve(bounds)
    assert first.ports == (40002, 40004)
    assert second.ports == (40006, 40008)
    with pytest.raises(RuntimeError, match="exhausted"):
        pool.reserve(bounds)
    first.release()
    replacement = pool.reserve(bounds)
    assert replacement.ports == first.ports
    first.release()
    assert pool.snapshot().lease_counts == {40002: 1, 40004: 1, 40006: 1, 40008: 1}
    second.release()
    replacement.release()
    assert not pool.snapshot().used_ports


def test_one_pair_skips_occupied_rtcp_and_preserves_range_change_claims():
    probes = []

    def available(port):
        probes.append(port)
        return port != 40002

    pool = RtpPortPool(port_available=available)
    first = pool.reserve(RtpPortRange(40002, 40008), count=1)
    assert probes == [40002, 40004] and first.ports == (40004,)
    assert pool.snapshot().next_port == 40006
    second = pool.reserve(RtpPortRange(41002, 41008), count=1)
    assert pool.snapshot().used_ports == {40004, second.ports[0]}
    first.release()
    assert pool.snapshot().used_ports == set(second.ports)
    second.release()


def test_old_reservation_uses_only_its_captured_live_pair_table(monkeypatch):
    old_streams = {}
    successor_streams = {40002: SimpleNamespace(local_port=40002, closed=False)}
    old_pool = RtpPortPool(MappingProxyType(old_streams))
    successor_pool = RtpPortPool(MappingProxyType(successor_streams))
    old = old_pool.admit((40002,))
    successor = successor_pool.retain(40002)
    opened = []

    def bind(port):
        opened.append(MemoryDatagram(port))
        return opened[-1]

    monkeypatch.setattr(allocations.media_sockets, "bind_sip_audio_socket", bind)
    old.bind_audio_sockets()
    assert [sock.port for sock in opened] == [40002, 40003]
    old.release()
    assert [sock.close_count for sock in opened] == [1, 1]
    assert successor_pool.snapshot().lease_counts == {40002: 1}
    assert successor_pool.owns_bound_port(40003)
    successor.release()


def test_partial_binding_failure_retires_exact_inventory_once(monkeypatch):
    pool = RtpPortPool()
    neighbor = pool.retain(40006)
    inventory = pool.admit((40002, 40004))
    opened = []

    def bind(port):
        if port == 40004:
            raise OSError("captured bind failure")
        opened.append(MemoryDatagram(port))
        return opened[-1]

    monkeypatch.setattr(allocations.media_sockets, "bind_sip_audio_socket", bind)
    with pytest.raises(OSError, match="captured bind failure"):
        inventory.bind_audio_sockets()
    inventory.release()
    assert inventory.released and [sock.close_count for sock in opened] == [1, 1]
    assert pool.snapshot().lease_counts == {40006: 1}
    neighbor.release()


def test_socket_cleanup_error_remains_visible_after_other_resources_retire(monkeypatch):
    pool = RtpPortPool()
    inventory = pool.admit((40002,))
    opened = []

    class FailedClose(MemoryDatagram):
        def close(self):
            super().close()
            raise OSError("exact socket cleanup failed")

    def bind(port):
        owner = FailedClose(port) if port == 40002 else MemoryDatagram(port)
        opened.append(owner)
        return owner

    monkeypatch.setattr(allocations.media_sockets, "bind_sip_audio_socket", bind)
    inventory.bind_audio_sockets()
    with pytest.raises(OSError, match="exact socket cleanup failed"):
        inventory.release()
    assert [sock.close_count for sock in opened] == [1, 1]
    assert not pool.snapshot().used_ports and inventory.released
    inventory.release()
    assert [sock.close_count for sock in opened] == [1, 1]


def test_foreign_pool_inventory_cannot_resolve_a_current_stream():
    old, current = PermanentMediaStreams(), PermanentMediaStreams()
    retired_inventory = old.pool.admit((40002,))
    current_inventory = current.pool.admit((40002,))
    stream = current.acquire(40002, reservation=current_inventory)
    retired_inventory.release()
    before = current.pool.snapshot()
    with pytest.raises(RuntimeError, match="another port pool"):
        current.acquire(40002, reservation=retired_inventory)
    assert current.snapshot()[40002] is stream
    assert current.pool.snapshot() == before
    current_inventory.release()
    stream.discard_unstarted()
    assert not current.pool.snapshot().used_ports


@pytest.mark.parametrize("failed_channel", ["rtp", "rtcp"])
def test_failed_media_stream_binding_releases_only_its_new_lease(failed_channel):
    streams = PermanentMediaStreams()
    shared = streams.pool.admit((40002,))
    before = streams.pool.snapshot()
    failure = OSError("captured socket address unavailable")

    class FailedAddress(MemoryDatagram):
        def getsockname(self):
            raise failure

    rtp = (FailedAddress if failed_channel == "rtp" else MemoryDatagram)(40002)
    rtcp = (FailedAddress if failed_channel == "rtcp" else MemoryDatagram)(40003)
    with pytest.raises(OSError) as caught:
        streams.acquire(40002, rtp_socket=rtp, rtcp_socket=rtcp)
    assert caught.value is failure
    assert streams.pool.snapshot() == before
    assert not streams.snapshot()
    assert rtp.close_count == rtcp.close_count == 0

    successor = streams.acquire(40002)
    assert streams.pool.snapshot().lease_counts == {40002: 2}
    shared.release()
    shared.release()
    assert streams.snapshot()[40002] is successor
    assert streams.pool.snapshot().lease_counts == {40002: 1}
    successor.discard_unstarted()
    assert not streams.pool.snapshot().used_ports


@pytest.mark.parametrize("failed_channel", ["rtp", "rtcp"])
def test_failed_stream_construction_keeps_initial_socket_inventory(
    monkeypatch, failed_channel
):
    streams = PermanentMediaStreams()
    inventory = streams.pool.admit((40002, 40004))
    shared = streams.pool.retain(40002)
    failure = OSError("constructor could not inspect the reserved socket")

    class ControlledDatagram(MemoryDatagram):
        fail_address = False

        def getsockname(self):
            if self.fail_address:
                raise failure
            return super().getsockname()

    sockets = {port: ControlledDatagram(port) for port in (40002, 40003, 40004, 40005)}
    monkeypatch.setattr(
        allocations.media_sockets, "bind_sip_audio_socket", sockets.__getitem__
    )
    inventory.bind_audio_sockets()
    before = streams.pool.snapshot()
    identities = {port: sock.fileno() for port, sock in sockets.items()}
    real_stream = stream_module.MediaStream

    def initialize_with_address_failure(*args, **kwargs):
        controlled = kwargs[failed_channel + "_socket"]
        controlled.fail_address = True
        try:
            return real_stream(*args, **kwargs)
        finally:
            controlled.fail_address = False

    with monkeypatch.context() as construction:
        construction.setattr(
            stream_module, "MediaStream", initialize_with_address_failure
        )
        with pytest.raises(OSError) as caught:
            streams.acquire(40002, reservation=inventory)
    assert caught.value is failure
    assert streams.pool.snapshot() == before
    assert not streams.snapshot()
    for port, sock in sockets.items():
        assert inventory.audio_socket(port) is sock
        assert sock.fileno() == identities[port] and sock.close_count == 0

    successor = streams.acquire(40002, reservation=inventory)
    assert successor.rtp_socket is sockets[40002]
    assert successor.rtcp_socket is sockets[40003]
    assert inventory.audio_socket(40002) is None
    assert inventory.audio_socket(40003) is None
    inventory.release()
    shared.release()
    inventory.release()
    assert streams.snapshot()[40002] is successor
    assert streams.pool.snapshot().lease_counts == {40002: 1}
    assert [sock.close_count for sock in sockets.values()] == [0, 0, 1, 1]
    successor.discard_unstarted()
    assert [sock.close_count for sock in sockets.values()] == [1, 1, 1, 1]
    assert not streams.snapshot() and not streams.pool.snapshot().used_ports


def test_same_pool_live_stream_survives_retired_staging_inventory():
    streams = PermanentMediaStreams()
    staging = streams.pool.admit((40002, 40004))
    stream = streams.acquire(40002, reservation=staging)
    staging.release()
    assert streams.acquire(40002, reservation=staging) is stream
    assert streams.pool.snapshot().lease_counts == {40002: 1}
    with pytest.raises(RuntimeError, match="no longer owns"):
        streams.acquire(40004, reservation=staging)
    stream.discard_unstarted()
    assert not streams.snapshot() and not streams.pool.snapshot().used_ports


def test_late_registry_retirement_cannot_remove_same_port_successor():
    streams = PermanentMediaStreams()
    old = streams.acquire(40002)
    captured_retirement = old.resources["registry"][1]
    old.discard_unstarted()
    successor = streams.acquire(40002)
    captured_retirement()
    old.discard_unstarted()
    assert streams.snapshot()[40002] is successor
    assert streams.pool.snapshot().lease_counts == {40002: 1}
    successor.discard_unstarted()
    assert not streams.snapshot()


def test_socket_promotion_keeps_identity_until_exact_stream_retirement(monkeypatch):
    streams = PermanentMediaStreams()
    inventory = streams.pool.admit((40002, 40004))
    opened = []

    def bind(port):
        opened.append(MemoryDatagram(port))
        return opened[-1]

    monkeypatch.setattr(allocations.media_sockets, "bind_sip_audio_socket", bind)
    inventory.bind_audio_sockets()
    rtp, rtcp = inventory.audio_socket(40002), inventory.audio_socket(40003)
    stream = streams.acquire(40002, reservation=inventory)
    assert stream.rtp_socket is rtp and stream.rtcp_socket is rtcp
    assert inventory.take_audio_socket(40002) is None
    inventory.release()
    assert [sock.close_count for sock in opened] == [0, 0, 1, 1]
    assert streams.pool.snapshot().used_ports == {40002}
    stream.discard_unstarted()
    assert [sock.close_count for sock in opened] == [1, 1, 1, 1]
    assert not streams.pool.snapshot().used_ports


def test_allocator_ordinary_import_and_memory_retirement_reject_host_dependencies():
    source = textwrap.dedent("""
        import importlib.abc
        from pathlib import Path
        import socket
        import sys

        class NoHost(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if (fullname == 'homeassistant' or fullname.startswith('homeassistant.')
                    or fullname == 'custom_components.voip_stack.ha'
                    or fullname.startswith('custom_components.voip_stack.ha.')):
                    raise AssertionError('Host import: ' + fullname)

        def no_socket(event, args):
            if event == 'socket.__new__':
                raise AssertionError('Memory-only allocator test opened a socket')

        sys.meta_path.insert(0, NoHost())
        sys.addaudithook(no_socket)
        import custom_components.voip_stack as package
        expected = Path('custom_components/voip_stack/__init__.py').resolve()
        assert Path(package.__file__).resolve() == expected
        from custom_components.voip_stack.core.media.ports import (
            RtpPortPool, RtpPortRange,
        )
        from custom_components.voip_stack.drivers.sip.streams import (
            PermanentMediaStreams,
        )
        assert 'tests.support.module_loader' not in sys.modules
        pool = RtpPortPool(port_available=lambda port: True)
        inventory = pool.reserve(RtpPortRange(40002, 40010))
        lease = pool.retain(inventory.ports[0])
        inventory.release()
        assert pool.snapshot().used_ports == {lease.port}
        lease.release()
        streams = PermanentMediaStreams()
        stream = streams.acquire(40002)
        stream.discard_unstarted()
        assert not pool.snapshot().used_ports and not streams.snapshot()
        assert not any(
            name == 'homeassistant' or name.startswith('homeassistant.')
            for name in sys.modules
        )
        print('ordinary imports and exact memory retirement: no HA, no sockets')
    """)
    result = subprocess.run(
        [sys.executable, "-c", source],
        cwd=Path(__file__).resolve().parents[1],
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no HA, no sockets" in result.stdout
