"""Stopping application output releases blocked PCM work, retaining its leg."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from contextlib import aclosing
import socket
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core.sdp import RtpPcmFormat
from custom_components.voip_stack.local_call_media import LocalAudioContract, LocalCallMedia, LOCAL_PCM_FORMAT
from custom_components.voip_stack.media_ports import RtpPortReservation
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


async def test_stop_releases_blocked_pcm_producer_and_drain_without_closing_sip_leg(lab):
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    reservation = RtpPortReservation.allocate(lab.hass)
    fmt = RtpPcmFormat(96, "L16", 16000, 1, 20)
    contract = LocalAudioContract("stopped-pcm-output", "127.0.0.1", peer.getsockname()[1], fmt, fmt)
    lab.calls.upsert(contract.call_id, state="in_call", owner="media_test", caller="app", callee="peer")
    media = LocalCallMedia(lab.hass, invite=contract, local_rtp_port=reservation.ports[0],
        reservation=reservation, on_complete=AsyncMock())
    started = asyncio.Event()
    finished = asyncio.Event()

    async def source():
        started.set()
        try:
            # More than a second of source PCM blocks against the real paced
            # sender. Stop must wake this producer as well as a concurrent drain.
            yield b"\x31\x12" * (LOCAL_PCM_FORMAT.nominal_frame_samples * 100)
        finally:
            finished.set()

    async def play():
        async with aclosing(source()) as chunks:
            await media.play_pcm_stream(chunks)

    producer = drainer = None
    stream = media.audio_leg.stream
    try:
        await media.start()
        descriptors = (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno())
        lease = stream.lease
        producer = asyncio.create_task(play())
        await asyncio.wait_for(started.wait(), 1)
        async with asyncio.timeout(1):
            while not media.tx_queue.full():
                await asyncio.sleep(0)
        assert not producer.done()
        drainer = asyncio.create_task(media.drain_output())
        await asyncio.sleep(0)
        assert not drainer.done()

        await media.stop()
        results = await asyncio.wait_for(asyncio.gather(producer, drainer, return_exceptions=True), 1)
        assert isinstance(results[0], ConnectionError), results
        assert isinstance(results[1], RuntimeError), results
        await asyncio.wait_for(media.tx_queue.join(), 1)
        await asyncio.wait_for(finished.wait(), 1)
        assert media.tx_queue.empty() and media.closed.is_set()
        assert media._tx_task.done() and not media._attachment.current
        # Stop belongs to this consumer, not to the underlying SIP media owner.
        assert not stream.closed and stream.lease is lease
        assert (stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) == descriptors
        stream.validate_binding(require_bound=True)
        assert stream.local_port in lab.runtime.rtp_port_pool["used"]
    finally:
        await media.stop()
        for task in (producer, drainer):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (producer, drainer) if task is not None), return_exceptions=True)
        await lab.calls.terminate_call_wait(contract.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_finished"))
        peer.close()
        assert not lab.runtime.rtp_port_pool["used"]
