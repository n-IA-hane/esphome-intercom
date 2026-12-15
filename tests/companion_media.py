"""The same measured two-way media assertion for both Companion protocols."""

import asyncio
from fractions import Fraction

import aiortc as rtc
from av import AudioFrame, AudioResampler
import numpy as np

from custom_components.voip_stack.core import rtp


def tone(freq, rate, count, offset):
    index = np.arange(count) + offset
    return (9000 * np.sin(2 * np.pi * freq * index / rate)).astype("int16")


def frequency(pcm, rate):
    samples = np.asarray(pcm, dtype=float)
    spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
    assert np.mean(samples**2) > 250 * 250
    return int(round(np.argmax(spectrum) * rate / len(samples)))


class Microphone(rtc.AudioStreamTrack):
    sample = 0

    async def recv(self):
        await asyncio.sleep(0.02)
        frame = AudioFrame(format="s16", layout="mono", samples=960)
        frame.planes[0].update(tone(650, 48000, 960, self.sample).tobytes())
        frame.sample_rate = 48000
        frame.time_base = Fraction(1, 48000)
        frame.pts = self.sample
        self.sample += 960
        return frame


async def assert_duplex(
    lab, peer, connection, audio_in, audio_out, target, record_property
):
    """Decode and measure the opposite peer's tone on both legs."""
    assert audio_in.encoding == audio_out.encoding == "L16"
    samples = audio_in.audio_format.nominal_frame_samples

    async def sip_microphone():
        sequence = 1
        while True:
            wave = tone(
                950, audio_in.audio_format.sample_rate, samples, sequence * samples
            )
            packet = rtp.RtpPacket(
                payload_type=audio_in.payload_type,
                sequence=sequence,
                timestamp=sequence * samples,
                ssrc=9287,
                marker=False,
                payload=wave.astype(">i2").tobytes(),
            )
            await lab.hass.loop.sock_sendto(
                peer.rtp_socket, rtp.build_packet(packet), target
            )
            sequence += 1
            await asyncio.sleep(audio_in.audio_format.frame_ms / 1000)

    async def sip_speaker():
        rate = audio_out.audio_format.sample_rate
        pcm = bytearray()
        while len(pcm) < rate * 2:
            packet = rtp.parse_packet((await peer.audio.get())[0])
            if packet.payload_type == audio_out.payload_type:
                pcm.extend(packet.payload)
        return frequency(np.frombuffer(pcm, dtype=">i2")[-rate // 2 :], rate)

    async def rtc_speaker():
        track = connection.getReceivers()[0].track
        resample = AudioResampler(format="s16", layout="mono", rate=48000)
        pcm = bytearray()
        while len(pcm) < 96000:
            for frame in resample.resample(await track.recv()):
                pcm.extend(bytes(frame.planes[0])[: frame.samples * 2])
        return frequency(np.frombuffer(pcm, dtype="<i2")[-24000:], 48000)

    async with asyncio.timeout(7), asyncio.TaskGroup() as group:
        sending = group.create_task(sip_microphone())
        at_sip, at_rtc = await asyncio.gather(
            group.create_task(sip_speaker()), group.create_task(rtc_speaker())
        )
        sending.cancel()
    record_property("webrtc_to_sip_hz", at_sip)
    record_property("sip_to_webrtc_hz", at_rtc)
    assert abs(at_sip - 650) <= 5 and abs(at_rtc - 950) <= 5, (at_sip, at_rtc)
