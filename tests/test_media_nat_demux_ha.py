"""Late STUN responses cannot evict media or masquerade as RTP loss."""

from custom_components.voip_stack.drivers.sip.media_stream import MediaStream

import asyncio
import struct

import pytest

from custom_components.voip_stack.ha.web.audio_ws_view import _rx_queue_frame_limit
from custom_components.voip_stack.ha.web.video_ws_view import _RtpVideoProtocol, _ByteBudgetQueue
from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay as SipRtpRelay, RtpPeer
from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay, VideoRtpPeer
from custom_components.voip_stack.core.audio_format import AudioFormat, PcmFormat
from custom_components.voip_stack.core.sdp import RtpVideoFormat
from custom_components.voip_stack.core import rtp
from .permanent_media_support import make_audio_leg, make_memory_relay, close_relay

pytestmark = pytest.mark.ha
STUN = struct.pack("!HHI", 0x0101, 0, 0x2112A442) + bytes(range(12))


@pytest.mark.parametrize("frame_ms,expected", [(2.5, 16), (13.5, 12), (15, 11), (32, 5), (40, 4)])
def test_audio_receive_queue_preserves_fractional_packet_duration(frame_ms, expected):
    # The browser queues decoded PCM from its permanent leg, not raw RTP.
    # Preserve the same quantitative jitter budget at fractional packet times.
    limit = _rx_queue_frame_limit(frame_ms)
    assert limit == expected and type(limit) is int
    queue = asyncio.Queue(maxsize=limit)
    for index in range(expected):
        queue.put_nowait(index)
    assert queue.full()
    with pytest.raises(asyncio.QueueFull):
        queue.put_nowait(expected)
    assert [queue.get_nowait() for _ in range(expected)] == list(range(expected))


async def test_late_stun_does_not_evict_audio_or_video_queue(socket_enabled):
    queue = asyncio.Queue(maxsize=1)
    fmt = AudioFormat(16000, PcmFormat.S16LE, 1, 20)
    audio = make_audio_leg(RtpPeer("192.168.1.1", 1234, 96, fmt))
    try:
        audio.connect_pcm("browser", lambda pcm, _fmt: queue.put_nowait(pcm), fmt)
        audio.receive_rtp(rtp.build_packet(rtp.RtpPacket(96, 1, 0, 123,
            struct.pack('!h', 1234) * 320)), ("192.168.1.1", 1234))
        assert queue.qsize() == 1
        before = dict(audio.counters)
        audio.receive_rtp(STUN, ("198.51.100.1", 3478))
        assert queue.get_nowait() == struct.pack('<h', 1234) * 320
        assert dict(audio.counters) == before
    finally:
        await audio.close()
    original = (b"existing media", ("192.168.1.1", 1234))
    video_queue = _ByteBudgetQueue(maxsize=1, max_bytes=100, item_size=lambda item: len(item[0]))
    video_queue.put_nowait(original)
    video = _RtpVideoProtocol(video_queue, source_allowed=lambda _host: False, min_datagram_bytes=12)
    video.datagram_received(STUN, ("198.51.100.1", 3478))
    assert video_queue.get_nowait() is original and video.dropped_packets == 0


async def test_late_stun_does_not_change_relay_source_or_drop_count():
    fmt = AudioFormat(16000, PcmFormat.S16LE, 1, 20)
    audio = make_memory_relay(RtpPeer("192.168.1.1", 1234, 96, fmt),
                        RtpPeer("192.168.1.2", 1236, 96, fmt))
    before = dict(audio.right_media.counters)
    audio.right_media.receive_rtp(STUN, ("198.51.100.1", 3478))
    assert dict(audio.right_media.counters) == before
    assert audio.right.rx_ssrc is None and audio.right.host == "192.168.1.2"
    video = SipVideoRtpRelay(left=VideoRtpPeer("192.168.1.1", 1234, 1235, RtpVideoFormat(26, "JPEG")),
                            right=VideoRtpPeer("192.168.1.2", 1236, 1237, RtpVideoFormat(26, "JPEG")),
                            left_stream=MediaStream(41004), right_stream=MediaStream(41006))
    video.handle_rtp("right", STUN, ("198.51.100.1", 3478))
    video.handle_rtcp("right", STUN, ("198.51.100.1", 3478))
    assert video.dropped == 0 and video.right.rx_ssrc is None and video.right.host == "192.168.1.2"
    # Invalid ordinary UDP remains a rejection; this is not a blanket counter reset.
    audio.right_media.receive_rtp(b"not media", ("198.51.100.1", 3478))
    video.handle_rtp("right", b"not media", ("198.51.100.1", 3478))
    assert audio.right_media.counters["drop_addr"] == 1 and video.dropped == 1
    await close_relay(audio)
    await video.stop()
