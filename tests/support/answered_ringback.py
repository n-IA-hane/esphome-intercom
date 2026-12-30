"""Verify progress already delivered to a listener before injecting speech."""

import asyncio

import numpy as np

from custom_components.voip_stack.core import rtp


def assert_italian_ringback(frame, *, network=False):
    """The first half of a 425 Hz burst fades in over ten milliseconds."""
    samples = np.frombuffer(frame, dtype=">i2" if network else "<i2").astype(np.float64)
    rate = 16000 if network else 48000
    assert len(samples) == rate // 50
    assert 1800 < max(abs(samples)) <= 2100
    phase = np.arange(len(samples)) * (2j * np.pi * 425 / rate)
    power = 2 * abs(samples @ np.exp(phase)) ** 2 / len(samples)
    assert power > 0.80 * (samples @ samples), "Unexpected audio during the ringing interval"


def check_document_progress(document):
    """Take only the frames that crossed the socket before the speech probe."""
    while not document.socket.audio.empty():
        frame = document.socket.audio.get_nowait()
        if any(frame):
            assert_italian_ringback(frame)


async def check_sip_progress(phone, sock):
    """Verify the actual final ACK, then examine only previously received UDP."""
    invite_id = phone.invites[-1].header("Call-ID")
    async with asyncio.timeout(1):
        while not any(msg.method == "ACK" and msg.header("Call-ID") == invite_id for msg in phone.requests):
            await asyncio.sleep(.001)
    while True:
        try:
            raw = sock.recv(4096)
        except BlockingIOError:
            return
        frame = rtp.parse_packet(raw).payload
        if any(frame):
            assert_italian_ringback(frame, network=True)
