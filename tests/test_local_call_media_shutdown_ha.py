"""Stopping application output releases blocked PCM work, retaining its leg."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from contextlib import aclosing
import socket
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core.sdp import RtpPcmFormat
from custom_components.voip_stack.ha.media.local_call_media import LOCAL_PCM_FORMAT
from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
from custom_components.voip_stack.ha.media.sip_bridge import acquire_leg_audio
from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


async def test_stop_releases_blocked_pcm_producer_and_drain_without_closing_sip_leg(lab):
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    reservation = reserve_rtp_ports(lab.hass)
    fmt = RtpPcmFormat(96, "L16", 16000, 1, 20)
    contract = LocalAudioContract("stopped-pcm-output", "127.0.0.1", peer.getsockname()[1], fmt, fmt)
    lab.calls.upsert(contract.call_id, state="in_call", owner="media_test", caller="app", callee="peer")
    audio_leg = acquire_leg_audio(lab.hass, contract, reservation.ports[0], reservation=reservation)
    media = bind_local_call_media(
        lab.hass, invite=contract, port=audio_leg, reservation=reservation,
        session_id=contract.call_id, leg_id=contract.call_id, on_complete=AsyncMock(),
    )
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
        assert stream.local_port in lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await media.stop()
        for task in (producer, drainer):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (producer, drainer) if task is not None), return_exceptions=True)
        await lab.calls.terminate_call_wait(contract.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_finished"))
        peer.close()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports


async def test_prompt_never_sends_to_a_rolled_back_peer(lab):
    from dataclasses import replace
    import select
    from custom_components.voip_stack.core.transactions import MutationJournal
    from custom_components.voip_stack.core import rtp
    from .sip_peer_sockets import bind_media_pair

    original, control = bind_media_pair()
    provisional, other_control = bind_media_pair()
    with original, control, provisional, other_control:
        lease = reserve_rtp_ports(lab.hass)
        fmt = RtpPcmFormat(96, "L16", 48000, 1, 10)
        contract = LocalAudioContract("prompt-rollback", "127.0.0.1", original.getsockname()[1], fmt, fmt)
        lab.calls.upsert(contract.call_id, state="in_call", owner="media_test", caller="app", callee="peer")
        leg = acquire_leg_audio(lab.hass, contract, lease.ports[0], reservation=lease)
        media = bind_local_call_media(lab.hass, invite=contract, port=leg, reservation=lease,
            session_id=contract.call_id, leg_id=contract.call_id, on_complete=AsyncMock())
        try:
            await media.start()
            async with asyncio.timeout(2):
                first = rtp.parse_packet(await lab.hass.loop.sock_recv(original, 4096))
                proposed = replace(contract, remote_rtp_port=provisional.getsockname()[1])
                with MutationJournal() as journal:
                    leg.prepare_media_update(proposed, reversible=True).commit()
                    assert not select.select([provisional], [], [], .08)[0]
                    journal.rollback()
                second = rtp.parse_packet(await lab.hass.loop.sock_recv(original, 4096))
                assert second.sequence == (first.sequence + 1) % 65536
                assert second.timestamp == (first.timestamp + 480) % 2**32
                with MutationJournal():
                    leg.prepare_media_update(proposed, reversible=True).commit()
                assert await lab.hass.loop.sock_recv(provisional, 4096)
        finally:
            await media.stop()
            await lab.calls.terminate_call_wait(contract.call_id,
                intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_finished"))
