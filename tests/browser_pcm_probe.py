"""Independent continuous PCM probes for real browser/SIP media boundaries."""

import asyncio
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType

from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
from custom_components.voip_stack.core import rtp


async def verify_pcm_only(state):
    """Fresh independent sample markers prove both browser/SIP PCM paths."""
    tx = state.boundary.json[0]['tx_format'].split(':')
    count = round(int(tx[0]) * float(tx[3]) / 1000)
    receive_format = state.client.dialog.recv_format.audio_format
    rx_count = receive_format.nominal_frame_samples
    # Queues can be drained while a converter or jitter buffer still holds
    # earlier PCM. Use a new, widely separated marker on every invocation so
    # that an old frame cannot prove the current route works.
    revision = state.pcm_probe_revision = getattr(state, 'pcm_probe_revision', 0) + 1
    browser_sample, peer_sample = -2345 - 128 * revision, 1234 + 128 * revision
    assert -32768 <= browser_sample < 0 < peer_sample <= 32767
    browser_frame = encode_audio_frame(struct.pack(f'<{count}h', *([browser_sample] * count)))
    peer_payload = struct.pack(f'!{rx_count}h', *([peer_sample] * rx_count))
    loop = asyncio.get_running_loop()
    while not state.boundary.audio.empty():
        state.boundary.audio.get_nowait()
    while not state.peer.phone.audio.empty():
        state.peer.phone.audio.get_nowait()

    async def browser_capture():
        deadline = loop.time()
        while True:
            state.boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=browser_frame))
            deadline += float(tx[3]) / 1000
            await asyncio.sleep(max(0, deadline - loop.time()))

    async def peer_capture():
        deadline = loop.time()
        while True:
            packet = rtp.RtpPacket(state.peer.phone.payload_type, state.media_sequence,
                state.media_sequence * rx_count, 0x1111, peer_payload)
            state.peer.phone.rtp_socket.sendto(rtp.build_packet(packet),
                (state.client.local_ip, state.client.dialog.local_rtp_port))
            state.media_sequence += 1
            deadline += receive_format.frame_ms / 1000
            await asyncio.sleep(max(0, deadline - loop.time()))

    async def browser_received():
        while True:
            raw = decode_audio_frame(await state.boundary.audio.get())
            values = struct.unpack(f'<{len(raw)//2}h', raw)
            if values and abs(sum(values)/len(values) - peer_sample) < 20:
                return

    async def peer_received():
        while True:
            raw, _ = await state.peer.phone.audio.get()
            packet = rtp.parse_packet(raw)
            values = struct.unpack(f'!{len(packet.payload)//2}h', packet.payload)
            if values and abs(sum(values)/len(values) - browser_sample) < 20:
                return

    # Keep both independently clocked sources alive until their PCM is seen.
    # A finite 80 ms burst paced by relative sleeps can finish during repeated
    # PLC recovery under load, so no complete RTP frame reaches steady level.
    async with asyncio.timeout(2):
        async with asyncio.TaskGroup() as tasks:
            producers = [tasks.create_task(browser_capture()), tasks.create_task(peer_capture())]
            try:
                await asyncio.gather(tasks.create_task(browser_received()), tasks.create_task(peer_received()))
            finally:
                for producer in producers:
                    producer.cancel()
