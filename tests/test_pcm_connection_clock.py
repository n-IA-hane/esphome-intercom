"""The real connection clock retains independent media grids under timer jitter."""

import asyncio
from collections import Counter, deque
from fractions import Fraction
import struct

import pytest

from .support.module_loader import load_voip_stack_module

connection = load_voip_stack_module('pbx.bridge.pcm_connection')
formats = load_voip_stack_module('core.audio_format')
pcm = load_voip_stack_module('core.audio_pcm')
runtime = load_voip_stack_module('pbx.runtime.registry')
phases = load_voip_stack_module('pbx.call.phases')
from .support.reference_driver import PortDriver, ReferencePort  # noqa: E402


class ClockPort(ReferencePort):
    """Only capture/playback I/O; attachment and clock policy remain production."""

    def __init__(self, clock, *, browser):
        super().__init__()
        self.clock = clock
        self.input_format = formats.AudioFormat(48000 if browser else 16000, 's16le', 1,
            10 if browser else 20)
        self.output_format = formats.AudioFormat(16000 if browser else 48000, 's16le', 1,
            20 if browser else 10)
        self.burst_capture, self.paced_output = browser, not browser
        self.counters = Counter()
        self.pending = deque()
        self.converter = None
        self.sent, self.capture = [], []

    async def start(self):
        self.validate_binding()

    def prepare_consumer(self, owner, *, on_pcm, restored=None, **_io_options):
        prepared = super().prepare_consumer(owner,
            lambda data, _address: on_pcm(data, self.input_format))
        prepared.attachment.restored = restored
        return prepared

    def tick_pcm(self):
        pass

    @property
    def queued_pcm_frames(self):
        return len(self.pending)

    def reset_pcm_input(self):
        self.pending.clear()
        self.converter = None

    def queue_pcm(self, data, source_format):
        if self.converter is None or self.converter.src != source_format:
            self.converter = pcm.PcmFrameConverter(source_format, self.output_format)
        self.pending.extend(self.converter.convert(data, variable_input=True))
        return len(self.pending)

    def send_queued_pcm(self):
        data = self.pending.popleft()
        assert len(data) == self.output_format.nominal_frame_bytes
        self.sent.append((self.clock.now, data))
        if self.output_format.frame_ms == 10 and len(self.sent) == 400:
            self.clock.complete.set()
        return 1

    def capture_frame(self):
        data = struct.pack('<h', 1000 + len(self.capture)) * self.input_format.nominal_frame_samples
        self.capture.append(data)
        self.dispatch(data, None)


class CaptureTime:
    """A deterministic external timer and independently paced capture devices."""

    def __init__(self, *, jitter_ms=0, stall_ms=0):
        self.now = 0.0
        self.jitter = jitter_ms / 1000
        self.stall = stall_ms / 1000
        self.stalled_at = None
        self.complete, self.blocked = asyncio.Event(), asyncio.Event()
        self.ports = ()
        self.next_capture = {}

    def time(self):
        return self.now

    async def sleep(self, duration):
        if self.complete.is_set():
            await self.blocked.wait()
        deadline = self.now + max(0, duration)
        delay = self.jitter
        if self.stall and self.stalled_at is None and deadline >= .2 - 1e-10:
            delay += self.stall
            self.stalled_at = round(deadline + delay, 9)
        # Retain the requested monotonic deadline. Rounding down here would
        # create an artificial early-wake loop instead of the injected delay.
        self.now = deadline + delay
        for port in self.ports:
            while self.next_capture[port] <= self.now + 1e-10:
                port.capture_frame()
                self.next_capture[port] += Fraction(str(port.input_format.frame_ms)) / 1000
        await asyncio.sleep(0)

    def bind(self, ports):
        self.ports = ports
        self.next_capture = {port: Fraction(0) for port in ports}


class ClockAsyncio:
    def __init__(self, clock):
        self.clock = clock

    def get_running_loop(self):
        return self.clock

    async def sleep(self, duration):
        await self.clock.sleep(duration)

    def __getattr__(self, name):
        return getattr(asyncio, name)


async def run_connection(monkeypatch, *, jitter_ms=0, stall_ms=0):
    clock = CaptureTime(jitter_ms=jitter_ms, stall_ms=stall_ms)
    ports = (ClockPort(clock, browser=True), ClockPort(clock, browser=False))
    # This fixture qualifies two independently paced output grids.
    for port in ports:
        port.paced_output = True
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert('clock-contract', state='in_call')
    for name, port in zip(('capture', 'packet'), ports, strict=True):
        registry.observe_leg(session.call_id, name, kind=phases.LegKind.SIP, role=name,
            state='in_call')
        leg = session.legs[name]
        driver = leg.bind_driver(PortDriver(registry, session, leg))
        driver.port = port
        registry.attach_leg_media(session.call_id, name, 'audio', port)
    pair = connection.PcmDuplexConnection(session, *ports)
    clock.bind(ports)
    with monkeypatch.context() as timing:
        # Replace only the timer boundary; execute the actual owner coroutine,
        # real media attachments, PCM converter and captured-input playout.
        timing.setattr(connection, 'asyncio', ClockAsyncio(clock))
        try:
            await pair.prepare()
            pair.commit(commit_owner=lambda relay: registry.attach_relay(session.call_id, relay))
            for _ in range(pair._playout[ports[1]].target_frames):
                ports[0].capture_frame()
            ports[1].capture_frame()
            await asyncio.wait_for(clock.complete.wait(), 2)
        finally:
            await pair.stop()
            await registry.shutdown()
    assert pair._clock_task.done()
    assert not pair.connected
    assert not registry.sessions and not registry.relays_snapshot()
    assert not session.tasks and not session.cleanup_tasks
    assert all(port.closed and port.closes == 1 and port.attachment is None for port in ports)
    return clock, pair, ports


async def test_subquantum_timer_jitter_preserves_duplex_grids_and_all_captured_pcm(monkeypatch):
    clock, pair, ports = await run_connection(monkeypatch, jitter_ms=6)
    assert len(ports[1].sent) == 400
    for port in ports:
        period = port.output_format.frame_ms / 1000
        lateness = [stamp - index * period for index, (stamp, _frame) in enumerate(port.sent)]
        assert min(lateness) >= -1e-9 and max(lateness) <= .006 + 1e-9
        source = ports[1] if port is ports[0] else ports[0]
        assert [frame for _stamp, frame in port.sent] == source.capture[:len(port.sent)]
    counters = pair.snapshot()['right']
    assert counters.get('tx_playout_late_discard', 0) == 0
    assert counters.get('tx_playout_plc', 0) == 0
    assert pair._playout[ports[1]].target_frames == 6
    assert pair._playout[ports[1]].max_frames == 20
    assert clock.now < 4.01


@pytest.mark.parametrize('stall_ms, next_times', [(73, (.28, .28)), (80, (.30, .29))])
async def test_large_stall_uses_first_future_grid_tick_without_burst_and_tears_down(
    monkeypatch, stall_ms, next_times,
):
    clock, pair, ports = await run_connection(monkeypatch, stall_ms=stall_ms)
    assert clock.stalled_at == pytest.approx(.2 + stall_ms / 1000)
    for port, expected_next in zip(ports, next_times, strict=True):
        times = [stamp for stamp, _frame in port.sent]
        late = next(index for index, stamp in enumerate(times) if stamp >= clock.stalled_at - 1e-9)
        assert times[late] == pytest.approx(clock.stalled_at)
        assert times[late + 1] == pytest.approx(expected_next)
        assert times[late + 1] > times[late] + .001
        period = port.output_format.frame_ms / 1000
        assert all(abs(stamp / period - round(stamp / period)) < 1e-7
            for stamp in times[late + 1:])
        assert all(b > a for a, b in zip(times, times[1:]))
    assert pair.snapshot()['right'].get('tx_playout_late_discard', 0) == 0
    assert pair.snapshot()['right'].get('tx_playout_plc', 0) == 0
    assert clock.now < 4.1
