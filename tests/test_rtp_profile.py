#!/usr/bin/env python3
"""RTP packet, codec and DTMF contracts."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from .permanent_media_support import make_memory_relay, close_relay, MemoryDatagramTransport
from custom_components.voip_stack.core.rtp_payload import RtpPayloadEncoder
from unittest import mock

from .voip_phase1_support import (
    audio_format,
    dtmf,
    rtp,
    sdp,
    sip_rtp_bridge,
    unittest,
)


class PermanentRelayFixture:
    def make_relay(self, *args, **kwargs):
        relay = make_memory_relay(*args, **kwargs)
        if isinstance(self, unittest.IsolatedAsyncioTestCase):
            self.addAsyncCleanup(close_relay, relay)
        else:
            self.addCleanup(lambda: asyncio.run(close_relay(relay)))
        return relay


class RtpProfileTest(PermanentRelayFixture, unittest.TestCase):
    def test_rtp_packet_round_trip(self) -> None:
        packet = rtp.RtpPacket(
            payload_type=96,
            marker=True,
            sequence=65535,
            timestamp=0xFFFFFFF0,
            ssrc=0x12345678,
            payload=b"\x00\x01\x02\x03",
        )
        raw = rtp.build_packet(packet)
        parsed = rtp.parse_packet(raw)
        self.assertEqual(parsed, packet)
        self.assertEqual(rtp.next_sequence(packet.sequence), 0)
        self.assertEqual(rtp.next_timestamp(packet.timestamp, 32), 16)

    def test_rejects_bad_rtp_version(self) -> None:
        raw = bytearray(rtp.build_packet(rtp.RtpPacket(96, 1, 2, 3, b"x")))
        raw[0] = 0
        with self.assertRaises(rtp.RtpError):
            rtp.parse_packet(bytes(raw))

    def test_receiver_accepts_standard_mtu_payload_larger_than_tx_budget(self) -> None:
        packet = rtp.RtpPacket(96, 1, 2, 3, b"x" * rtp.MAX_RTP_PAYLOAD_BYTES)
        raw = rtp.build_packet(packet) + (b"y" * 60)
        parsed = rtp.parse_packet(raw)
        self.assertEqual(len(parsed.payload), rtp.MAX_RTP_PAYLOAD_BYTES + 60)
        with self.assertRaises(rtp.RtpError):
            rtp.build_packet(rtp.RtpPacket(96, 1, 2, 3, parsed.payload))

    def test_audio_receive_payload_limit_accepts_boundary_and_rejects_oversized(
        self,
    ) -> None:
        fmt = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20, max_frame_ms=20)
        limit = rtp.audio_payload_size_limit(fmt)

        self.assertEqual(limit, 160)
        rtp.validate_audio_payload_size(b"x" * limit, fmt)
        with self.assertRaisesRegex(rtp.RtpError, r"161 bytes; max is 160"):
            rtp.validate_audio_payload_size(b"x" * (limit + 1), fmt)

    def test_opus_receive_payload_limit_is_ptime_aware_and_hard_capped(self) -> None:
        opus_20_ms = sdp.RtpPcmFormat(98, "OPUS", 48000, 2, 20, max_frame_ms=20)
        opus_120_ms = sdp.RtpPcmFormat(98, "OPUS", 48000, 2, 120, max_frame_ms=120)

        self.assertEqual(rtp.audio_payload_size_limit(opus_20_ms), 8 * 1277)
        self.assertEqual(
            rtp.audio_payload_size_limit(opus_120_ms),
            rtp.MAX_AUDIO_RTP_PAYLOAD_BYTES,
        )

    def test_g722_receive_limit_uses_the_rtp_octet_clock(self) -> None:
        fmt = sdp.RtpPcmFormat(9, "G722", 8000, 1, 20, max_frame_ms=20)

        self.assertEqual(rtp.audio_payload_size_limit(fmt), 160)

    def test_dahua_pcm_receive_limit_accepts_exact_twenty_ms_frame(self) -> None:
        fmt = sdp.RtpPcmFormat(97, "PCM", 16000, 1, 20, max_frame_ms=20)

        self.assertEqual(rtp.audio_payload_size_limit(fmt), 640)
        rtp.validate_audio_payload_size(bytes(640), fmt)
        with self.assertRaisesRegex(rtp.RtpError, r"642 bytes; max is 640"):
            rtp.validate_audio_payload_size(bytes(642), fmt)

    def test_rfc4733_decoder_emits_one_event_per_press(self) -> None:
        decoder = dtmf.RtpDtmfDecoder(101)

        def event(sequence: int, timestamp: int, code: int, *, ssrc: int = 0x1234, ended: bool = False) -> bytes:
            return rtp.build_packet(
                rtp.RtpPacket(
                    payload_type=101,
                    sequence=sequence,
                    timestamp=timestamp,
                    ssrc=ssrc,
                    payload=bytes((code, 0x80 if ended else 0x00, 0, 160)),
                )
            )

        self.assertEqual(decoder.decode(event(1, 1000, 1)), "1")
        self.assertEqual(decoder.decode(event(2, 1000, 1, ended=True)), "")
        self.assertEqual(decoder.decode(event(3, 2000, 10)), "*")
        self.assertEqual(decoder.decode(event(4, 3000, 12)), "A")
        self.assertEqual(decoder.decode(event(5, 4000, 2, ssrc=0x9999)), "")

    def test_legacy_sip_info_accepts_digit_and_event_code_forms(self) -> None:
        self.assertEqual(dtmf.parse_sip_info_digit("application/dtmf-relay", b"Signal=1\r\nDuration=160"), "1")
        self.assertEqual(dtmf.parse_sip_info_digit("application/dtmf-relay", b"Signal=10\r\nDuration=160"), "*")
        self.assertEqual(dtmf.parse_sip_info_digit("application/dtmf", b"#"), "#")

    def test_legacy_sip_info_body_is_bounded_and_round_trips(self) -> None:
        body = dtmf.build_sip_info_dtmf_body("#", duration_ms=1)
        self.assertEqual(body, b"Signal=#\r\nDuration=40\r\n")
        self.assertEqual(
            dtmf.parse_sip_info_digit("application/dtmf-relay", body),
            "#",
        )
        with self.assertRaisesRegex(ValueError, "unsupported DTMF digit"):
            dtmf.build_sip_info_dtmf_body("X")

    def test_rfc4733_payload_encodes_event_end_volume_and_duration(self) -> None:
        self.assertEqual(
            dtmf.build_telephone_event_payload("#", duration=1280, end=True),
            bytes((11, 0x8A, 0x05, 0x00)),
        )
        self.assertEqual(dtmf.telephone_event_code("d"), 15)
        self.assertIsNone(dtmf.telephone_event_code("x"))
        with self.assertRaisesRegex(ValueError, "duration"):
            dtmf.build_telephone_event_payload("1", duration=0)

    def test_relay_follows_same_ssrc_nat_port_rebind(self) -> None:
        class FakeTransport(MemoryDatagramTransport):
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.sent: list[tuple[bytes, tuple[str, int]]] = []

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

        fmt = audio_format.AudioFormat(16000, "s16le", 1, 16)
        left = sip_rtp_bridge.RtpPeer("192.0.2.10", 40000, 96, fmt)
        right = sip_rtp_bridge.RtpPeer("192.0.2.20", 41000, 96, fmt)
        relay = self.make_relay(left=left, right=right, left_port=42000, right_port=42002)
        output = FakeTransport()
        relay.right_media.stream.rtp_transport = output  # type: ignore[assignment]

        def packet(ssrc: int, sequence: int) -> bytes:
            return rtp.build_packet(
                rtp.RtpPacket(
                    payload_type=96,
                    sequence=sequence,
                    timestamp=sequence * fmt.nominal_frame_bytes // 2,
                    ssrc=ssrc,
                    payload=b"\0" * fmt.nominal_frame_bytes,
                )
            )

        relay.left_media.stream.receive(packet(0x1234, 1), (left.host, 45000))
        self.assertEqual(relay.left.port, 45000)
        relay.left_media.stream.receive(packet(0x1234, 2), (left.host, 45002))
        self.assertEqual(relay.left.port, 45002)
        relay.left_media.stream.receive(packet(0x1234, 2), (left.host, 45004))
        self.assertEqual(relay.left.port, 45002)
        relay.left_media.stream.receive(packet(0x9999, 3), (left.host, 45006))
        self.assertEqual(relay.left.port, 45002)
        self.assertEqual(len(output.sent), 2)

    def test_debug_snapshot_reports_only_required_audio_transcoding(self) -> None:
        opus = sdp.RtpPcmFormat(106, "OPUS", 48000, 2, 20)
        pcm = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        left = sip_rtp_bridge.RtpPeer(
            "192.0.2.10",
            40000,
            106,
            opus.audio_format,
            rtp_format=opus,
            send_rtp_format=opus,
        )
        right = sip_rtp_bridge.RtpPeer(
            "192.0.2.20",
            41000,
            96,
            pcm.audio_format,
            rtp_format=pcm,
            send_rtp_format=pcm,
        )
        relay = self.make_relay(left=left, right=right, debug=True)
        encoders = [relay.left_encoder, relay.right_encoder]
        for encoder in encoders:
            encoder.close = mock.Mock(wraps=encoder.close)
        self.assertEqual(
            relay.snapshot()["audio_transcoding"],
            [
                "left_to_right: OPUS/48000/2/20 -> L16/16000/1/20",
                "right_to_left: L16/16000/1/20 -> OPUS/48000/2/20",
            ],
        )
        for encoder in encoders:
            encoder.close.assert_not_called()
        asyncio.run(relay.stop())
        for encoder in encoders:
            encoder.close.assert_not_called()
        asyncio.run(close_relay(relay))
        for encoder in encoders:
            encoder.close.assert_called_once_with()

        compatible = self.make_relay(
            left=left, right=left, left_port=42004, right_port=42006, debug=True
        )
        self.assertNotIn("audio_transcoding", compatible.snapshot())
        asyncio.run(compatible.stop())

    def test_compatible_opus_relay_preserves_payload_and_rewrites_header(self) -> None:
        class FakeTransport(MemoryDatagramTransport):
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.sent: list[tuple[bytes, tuple[str, int]]] = []

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

        left_format = sdp.RtpPcmFormat(106, "OPUS", 48000, 2, 20)
        right_format = sdp.RtpPcmFormat(111, "OPUS", 48000, 2, 20)
        left = sip_rtp_bridge.RtpPeer(
            "192.0.2.10",
            40000,
            106,
            left_format.audio_format,
            rtp_format=left_format,
            send_rtp_format=left_format,
        )
        right = sip_rtp_bridge.RtpPeer(
            "192.0.2.20",
            41000,
            111,
            right_format.audio_format,
            rtp_format=right_format,
            send_rtp_format=right_format,
        )
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
            debug=True,
        )
        output = FakeTransport()
        relay.right_media.stream.rtp_transport = output  # type: ignore[assignment]
        source_payload = b"\xf8\xff\xfe"
        source = rtp.RtpPacket(
            payload_type=106,
            marker=True,
            sequence=27,
            timestamp=123456,
            ssrc=0x10203040,
            payload=source_payload,
        )

        relay.left_media.stream.receive(rtp.build_packet(source),
            (left.host, left.port),
        )

        self.assertEqual(len(output.sent), 1)
        forwarded = rtp.parse_packet(output.sent[0][0])
        self.assertEqual(forwarded.payload, source_payload)
        self.assertEqual(forwarded.payload_type, 111)
        self.assertEqual(forwarded.ssrc, right.ssrc)
        self.assertEqual(forwarded.marker, source.marker)
        self.assertNotEqual(forwarded.sequence, source.sequence)
        self.assertEqual(
            relay.snapshot()["left_to_right_audio_path"],
            "payload_relay",
        )

    def test_relay_accepts_authenticated_signaling_host_for_nat_media(self) -> None:
        class FakeTransport(MemoryDatagramTransport):
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.sent: list[tuple[bytes, tuple[str, int]]] = []

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        left = sip_rtp_bridge.RtpPeer(
            "10.0.0.20",
            40000,
            96,
            fmt,
            signaling_host="198.51.100.20",
        )
        right = sip_rtp_bridge.RtpPeer("192.0.2.20", 41000, 96, fmt)
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
        )
        output = FakeTransport()
        return_output = FakeTransport()
        relay.right_media.stream.rtp_transport = output  # type: ignore[assignment]
        relay.left_media.stream.rtp_transport = return_output  # type: ignore[assignment]
        packet = rtp.build_packet(
            rtp.RtpPacket(
                payload_type=96,
                sequence=1,
                timestamp=1,
                ssrc=0x1234,
                payload=b"\0" * fmt.nominal_frame_bytes,
            )
        )

        relay.left_media.stream.receive(packet, ("198.51.100.20", 45000))
        relay.left_media.stream.receive(packet, ("203.0.113.20", 45000))
        relay.right_media.stream.receive(packet, (right.host, right.port))

        self.assertEqual(relay.left.host, "198.51.100.20")
        self.assertEqual(relay.left.port, 45000)
        self.assertEqual(len(output.sent), 1)
        self.assertEqual(return_output.sent[-1][1], ("198.51.100.20", 45000))
        self.assertEqual(relay.left_media.counters["drop_addr"], 1)

    def test_relay_enforces_negotiated_audio_direction(self) -> None:
        class FakeTransport(MemoryDatagramTransport):
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.sent: list[tuple[bytes, tuple[str, int]]] = []

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        left = sip_rtp_bridge.RtpPeer(
            "192.0.2.10", 40000, 96, fmt, can_send=False, can_receive=True
        )
        right = sip_rtp_bridge.RtpPeer(
            "192.0.2.20", 41000, 96, fmt, can_send=True, can_receive=True
        )
        relay = self.make_relay(
            left=left, right=right, left_port=42000, right_port=42002
        )
        output = FakeTransport()
        relay.right_media.stream.rtp_transport = output  # type: ignore[assignment]
        packet = rtp.build_packet(
            rtp.RtpPacket(
                payload_type=96,
                sequence=1,
                timestamp=1,
                ssrc=1,
                payload=b"\0" * fmt.nominal_frame_bytes,
            )
        )

        relay.left_media.stream.receive(packet, (left.host, left.port))
        self.assertEqual(output.sent, [])
        relay.left_media.prepare_media_update(replace(relay.left_media.contract, local_audio_direction="sendrecv")).commit()
        relay.right_media.prepare_media_update(replace(relay.right_media.contract, local_audio_direction="recvonly")).commit()
        relay.left_media.stream.receive(packet, (left.host, left.port))
        self.assertEqual(output.sent, [])
        relay.right_media.prepare_media_update(replace(relay.right_media.contract, local_audio_direction="sendrecv")).commit()
        packet = rtp.build_packet(replace(rtp.parse_packet(packet), sequence=2, timestamp=321))
        relay.left_media.stream.receive(packet, (left.host, left.port))
        self.assertEqual(len(output.sent), 1)

    def test_relay_connection_hold_blocks_only_traffic_toward_held_leg(self) -> None:
        class FakeTransport(MemoryDatagramTransport):
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.sent: list[tuple[bytes, tuple[str, int]]] = []

            def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
                self.sent.append((data, addr))

        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        left = sip_rtp_bridge.RtpPeer(
            "192.0.2.10",
            40000,
            96,
            fmt,
            connection_held=True,
        )
        right = sip_rtp_bridge.RtpPeer("192.0.2.20", 41000, 96, fmt)
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
        )
        toward_left = FakeTransport()
        toward_right = FakeTransport()
        relay.left_media.stream.rtp_transport = toward_left  # type: ignore[assignment]
        relay.right_media.stream.rtp_transport = toward_right  # type: ignore[assignment]
        packet = rtp.build_packet(
            rtp.RtpPacket(
                payload_type=96,
                sequence=1,
                timestamp=1,
                ssrc=1,
                payload=b"\0" * fmt.nominal_frame_bytes,
            )
        )

        relay.right_media.stream.receive(packet, (right.host, right.port))
        self.assertEqual(toward_left.sent, [])
        self.assertEqual(relay.left_media.counters["tx_suppressed"], 1)
        relay.left_media.stream.receive(packet, (left.host, left.port))
        self.assertEqual(len(toward_right.sent), 1)

    def test_relay_reconfiguration_is_prepared_before_atomic_commit(self) -> None:
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        left = sip_rtp_bridge.RtpPeer("192.0.2.10", 40000, 96, fmt)
        right = sip_rtp_bridge.RtpPeer("192.0.2.20", 41000, 96, fmt)
        right.sequence = 100
        right.timestamp = 200
        right.ssrc = 300
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
        )
        updated = sip_rtp_bridge.RtpPeer(
            "198.51.100.20",
            43000,
            97,
            fmt,
            send_payload_type=98,
            send_audio_format=fmt,
            can_send=False,
            can_receive=True,
        )

        commit = relay.prepare_peer_reconfiguration("right", updated)
        self.assertEqual(relay.right.port, right.port)
        self.assertEqual(relay.right.port, 41000)
        # Model media continuing while the final SIP response is sent.
        relay.right_media.sender.sequence = 101
        relay.right_media.sender.timestamp = 520
        commit()

        self.assertIs(relay.right, updated)
        self.assertEqual((updated.host, updated.port), ("198.51.100.20", 43000))
        self.assertEqual((updated.sequence, updated.timestamp, updated.ssrc), (101, 520, 300))
        self.assertFalse(updated.can_send)
        self.assertTrue(updated.can_receive)

    def test_relay_preserves_codec_state_for_unchanged_audio_contract(self) -> None:
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 16)
        left = sip_rtp_bridge.RtpPeer("192.0.2.10", 40000, 96, fmt)
        right = sip_rtp_bridge.RtpPeer("192.0.2.20", 41000, 96, fmt)
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
        )
        codec_state = (
            relay.left_media.sender,
            relay.right_media.sender,
            relay.left_decoder,
            relay.right_decoder,
            relay.left_encoder,
            relay.right_encoder,
        )
        updated = sip_rtp_bridge.RtpPeer(
            "198.51.100.10",
            43000,
            96,
            fmt,
            can_send=False,
        )

        relay.reconfigure_peer("left", updated)

        self.assertIs(relay.left, updated)
        self.assertEqual((updated.host, updated.port), ("198.51.100.10", 43000))
        self.assertFalse(updated.can_send)
        self.assertEqual(
            codec_state,
            (
                relay.left_media.sender,
                relay.right_media.sender,
                relay.left_decoder,
                relay.right_decoder,
                relay.left_encoder,
                relay.right_encoder,
            ),
        )

    def test_opposite_relay_reconfigurations_do_not_overwrite_each_other(self) -> None:
        fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
        left = sip_rtp_bridge.RtpPeer("192.0.2.10", 40000, 96, fmt)
        right = sip_rtp_bridge.RtpPeer("192.0.2.20", 41000, 96, fmt)
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
        )
        updated_left = sip_rtp_bridge.RtpPeer("198.51.100.10", 43000, 96, fmt)
        updated_right = sip_rtp_bridge.RtpPeer("198.51.100.20", 43002, 96, fmt)

        commit_left = relay.prepare_peer_reconfiguration("left", updated_left)
        commit_right = relay.prepare_peer_reconfiguration("right", updated_right)
        commit_left()
        commit_right()

        self.assertIs(relay.left, updated_left)
        self.assertIs(relay.right, updated_right)
        self.assertEqual(relay.left.host, "198.51.100.10")
        self.assertEqual(relay.right.host, "198.51.100.20")


class RtpPacketizationTest(PermanentRelayFixture, unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _packet(
        fmt: sdp.RtpPcmFormat,
        sequence: int,
        payload: bytes,
    ) -> bytes:
        return rtp.build_packet(
            rtp.RtpPacket(
                payload_type=fmt.payload_type,
                sequence=sequence,
                timestamp=sequence * fmt.rtp_timestamp_step,
                ssrc=1234,
                payload=payload,
            )
        )

    async def test_shorter_source_frames_are_accumulated_without_pacer(self) -> None:
        loop = asyncio.get_running_loop()

        class TimedTransport(MemoryDatagramTransport):
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.sent: list[tuple[float, bytes]] = []

            def sendto(self, data: bytes, _addr: tuple[str, int]) -> None:
                self.sent.append((loop.time(), data))

            def close(self) -> None:
                pass

        pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
        l16 = sdp.RtpPcmFormat(96, "L16", 16000, 1, 10)
        left = sip_rtp_bridge.RtpPeer(
            "192.0.2.10",
            40000,
            pcma.payload_type,
            pcma.audio_format,
            rtp_format=pcma,
            send_rtp_format=pcma,
        )
        right = sip_rtp_bridge.RtpPeer(
            "192.0.2.20",
            41000,
            l16.payload_type,
            l16.audio_format,
            rtp_format=l16,
            send_rtp_format=l16,
        )
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
        )
        output = TimedTransport()
        relay.left_media.stream.rtp_transport = output  # type: ignore[assignment]

        for sequence in range(2):
            relay.right_media.stream.receive(self._packet(
                    l16,
                    sequence,
                    bytes(l16.audio_format.nominal_frame_bytes),
                ),
                (right.host, right.port),
            )

            # No await occurs between feeding input and checking output, so
            # deferred/paced delivery cannot satisfy this assertion. Host CPU
            # contention must not turn this into a wall-clock benchmark.
            self.assertEqual(len(output.sent), sequence)

        self.assertEqual(len(rtp.parse_packet(output.sent[0][1]).payload), 160)
        await relay.stop()

    async def test_split_source_frame_preserves_rtp_timestamp_clock(self) -> None:
        loop = asyncio.get_running_loop()

        class TimedTransport(MemoryDatagramTransport):
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.sent: list[tuple[float, bytes]] = []

            def sendto(self, data: bytes, _addr: tuple[str, int]) -> None:
                self.sent.append((loop.time(), data))

            def close(self) -> None:
                pass

        pcma = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
        l16 = sdp.RtpPcmFormat(96, "L16", 16000, 1, 10)
        left = sip_rtp_bridge.RtpPeer(
            "192.0.2.10",
            40000,
            pcma.payload_type,
            pcma.audio_format,
            rtp_format=pcma,
            send_rtp_format=pcma,
        )
        right = sip_rtp_bridge.RtpPeer(
            "192.0.2.20",
            41000,
            l16.payload_type,
            l16.audio_format,
            rtp_format=l16,
            send_rtp_format=l16,
        )
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
        )
        output = TimedTransport()
        relay.right_media.stream.rtp_transport = output  # type: ignore[assignment]
        payload = RtpPayloadEncoder(pcma).encode(
            bytes(pcma.audio_format.nominal_frame_bytes)
        )

        relay.left_media.stream.receive(self._packet(pcma, 0, payload),
            (left.host, left.port),
        )
        self.assertEqual(len(output.sent), 1)
        async with asyncio.timeout(1):
            while len(output.sent) < 2:
                await asyncio.sleep(.001)
        await relay.stop()

        self.assertEqual(len(output.sent), 2)
        self.assertGreaterEqual(output.sent[1][0] - output.sent[0][0], 0.007)
        packets = [rtp.parse_packet(raw) for _at, raw in output.sent]
        self.assertEqual(
            [
                (packets[index].timestamp - packets[index - 1].timestamp)
                & 0xFFFFFFFF
                for index in range(1, len(packets))
            ],
            [l16.rtp_timestamp_step],
        )

    async def test_split_source_burst_preserves_every_rtp_frame(self) -> None:
        class Transport(MemoryDatagramTransport):
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.sent: list[bytes] = []

            def sendto(self, data: bytes, _addr: tuple[str, int]) -> None:
                self.sent.append(data)

            def close(self) -> None:
                pass

        source = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
        l16 = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)
        left = sip_rtp_bridge.RtpPeer(
            "192.0.2.10",
            40000,
            source.payload_type,
            source.audio_format,
            rtp_format=source,
            send_rtp_format=source,
        )
        right = sip_rtp_bridge.RtpPeer(
            "192.0.2.20",
            41000,
            l16.payload_type,
            l16.audio_format,
            rtp_format=l16,
            send_rtp_format=l16,
        )
        relay = self.make_relay(
            left=left,
            right=right,
            left_port=42000,
            right_port=42002,
        )
        # Cross the 16-bit RTP sequence boundary on every run.
        relay.right_media.sender.sequence = 65520
        output = Transport()
        relay.right_media.stream.rtp_transport = output  # type: ignore[assignment]
        encoder = RtpPayloadEncoder(source)
        payload = encoder.encode(bytes(source.audio_format.nominal_frame_bytes))

        # Reproduce the 383 ms scheduler pause from the real capture. Incoming
        # datagrams are delivered as one burst when the HA loop resumes.
        for sequence in range(20):
            relay.left_media.stream.receive(self._packet(source, sequence, payload),
                (left.host, left.port),
            )
        async with asyncio.timeout(1):
            while len(output.sent) < 40:
                await asyncio.sleep(.001)
        await relay.stop()

        self.assertEqual(len(output.sent), 40)
        packets = [rtp.parse_packet(raw) for raw in output.sent]
        self.assertEqual(
            [packet.sequence for packet in packets],
            [(65520 + index) & 0xFFFF for index in range(40)],
        )
        self.assertEqual(
            [
                (packets[index].timestamp - packets[index - 1].timestamp)
                & 0xFFFFFFFF
                for index in range(1, len(packets))
            ],
            [l16.rtp_timestamp_step] * 39,
        )
