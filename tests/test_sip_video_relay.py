from __future__ import annotations

from custom_components.voip_stack.ha.media import relay_codecs
from custom_components.voip_stack.ha.media.relay_codecs import RelayCodecs

import asyncio
import logging
from dataclasses import replace
import socket
import types
import unittest
from unittest import mock

import pytest

from custom_components.voip_stack.core import rtp, sdp, video_rtcp, video_rtp
from custom_components.voip_stack.drivers.sip import sip_video_relay
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream

pytestmark = [pytest.mark.ha, pytest.mark.usefixtures("socket_enabled")]

RtpVideoFormat = sdp.RtpVideoFormat
video_formats_passthrough_compatible = sdp.video_formats_passthrough_compatible
SipVideoRtpRelay = sip_video_relay.SipVideoRtpRelay
VideoRtpPeer = sip_video_relay.VideoRtpPeer
build_pli = video_rtcp.build_pli


class _Transport:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.closed = False

    def sendto(self, data: bytes, addr) -> None:
        self.sent.append((data, addr))

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed


def _attach(relay):
    """Install packet consumers when a unit test supplies fake transports."""
    for side in ("left", "right"):
        relay.media_stream(side).prepare_consumer(relay,
            lambda data, addr, side=side: relay.handle_rtp(side, data, addr),
            lambda data, addr, side=side: relay.handle_rtcp(side, data, addr)).commit()


async def _close_legs(relay):
    await asyncio.gather(*(relay.media_stream(side).close() for side in ("left", "right")))


def _format(
    payload_type: int, *, direction: str = "sendrecv", profile: str = "42e01f"
) -> RtpVideoFormat:
    return RtpVideoFormat(
        payload_type=payload_type,
        encoding="H264",
        profile_level_id=profile,
        packetization_mode=1,
        direction=direction,
    )


@pytest.mark.parametrize("outcome", ["commit", "rollback"])
def test_direction_update_keeps_unchanged_worker_and_never_duplicates_a_direction(outcome):
    async def scenario():
        left = VideoRtpPeer("127.0.0.1", 41000, 41001, RtpVideoFormat(payload_type=104, encoding="VP8"))
        right = VideoRtpPeer("127.0.0.1", 42000, 42001, RtpVideoFormat(payload_type=26, encoding="JPEG"))
        relay = SipVideoRtpRelay(left=left, right=right, left_stream=MediaStream(43000), right_stream=MediaStream(43002))
        relay.configure_transcoding(RelayCodecs(types.SimpleNamespace(data={})), "direction-owner")
        relay.started, relay._transcode_registered = True, True
        relay._maintain_nat = mock.Mock()
        alive = {side: set() for side in ("left", "right")}
        peak = {side: 0 for side in alive}
        starts, closes = [], []

        class Worker:
            ready = True
            def __init__(self, side):
                self.side = side
                alive[side].add(self)
                peak[side] = max(peak[side], len(alive[side]))
                starts.append(self)
            async def async_close(self):
                if self in alive[self.side]:
                    alive[self.side].remove(self)
                    closes.append(self)

        async def build(_loop, candidate_left, candidate_right, *, directions=None, **_kwargs):
            selected = relay.transcode_directions_for(candidate_left, candidate_right) if directions is None else set(directions)
            return sip_video_relay._TranscodeGeneration(selected, {side: Worker(side) for side in selected}, {}, {})

        relay._transcode = await build(None, left, right)
        original_generation = relay._transcode
        original_left = relay._transcode.transcoders["left"]
        original_right = relay._transcode.transcoders["right"]
        held_right = replace(right, video_format=replace(right.video_format, direction="recvonly"))
        with mock.patch.object(relay, "_build_transcode_generation", side_effect=build), \
             mock.patch.object(RelayCodecs, "register", new=mock.AsyncMock()), \
             mock.patch.object(RelayCodecs, "unregister", new=mock.AsyncMock()):
            try:
                relay.stage_peer_reconfiguration("right", held_right)
                commit, rollback = await relay.async_prepare_peer_generation(left=left, right=held_right)
                await (commit() if outcome == "commit" else rollback())
                assert peak == {"left": 1, "right": 1}
                assert relay._transcode is original_generation
                assert relay._transcode.transcoders["left"] is original_left
                if outcome == "rollback":
                    assert relay._transcode.transcoders["right"] is original_right
                    assert len(starts) == 2 and not closes
                    return
                assert relay._transcode.directions == {"left"}
                assert closes == [original_right] and len(starts) == 2
                relay.stage_peer_reconfiguration("right", right)
                commit, _rollback = await relay.async_prepare_peer_generation(left=left, right=right)
                await commit()
                assert relay._transcode is original_generation
                assert relay._transcode.transcoders["left"] is original_left
                assert relay._transcode.transcoders["right"] is not original_right
                assert peak == {"left": 1, "right": 1} and len(starts) == 3
            finally:
                await relay.stop()
        assert all(not workers for workers in alive.values())
    asyncio.run(scenario())


class SipVideoRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.left = VideoRtpPeer("10.0.0.1", 10000, 10001, _format(102))
        self.right = VideoRtpPeer("10.0.0.2", 20000, 20001, _format(110))
        self.relay = SipVideoRtpRelay(
            left=self.left,
            right=self.right,
            left_stream=MediaStream(30000),
            right_stream=MediaStream(30002),
        )
        self.right_rtp = _Transport()
        self.left_rtp = _Transport()
        self.right_rtcp = _Transport()
        self.left_rtcp = _Transport()
        self.relay._transports = {  # noqa: SLF001 - deterministic unit boundary.
            ("left", False): self.left_rtp,
            ("right", False): self.right_rtp,
            ("left", True): self.left_rtcp,
            ("right", True): self.right_rtcp,
        }
        _attach(self.relay)

    def test_sdp_direction_controls_remote_media_capabilities(self) -> None:
        expected = {
            "sendonly": (True, False),
            "recvonly": (False, True),
            "sendrecv": (True, True),
            "inactive": (False, False),
        }

        for direction, (can_send, can_receive) in expected.items():
            with self.subTest(direction=direction):
                video_format = _format(102, direction=direction)
                self.assertIs(
                    sip_video_relay.remote_can_send(video_format),
                    can_send,
                )
                self.assertIs(
                    sip_video_relay.remote_can_receive(video_format),
                    can_receive,
                )

        self.assertFalse(sip_video_relay.remote_can_send(None))
        self.assertFalse(sip_video_relay.remote_can_receive(None))
        self.assertFalse(
            sip_video_relay.remote_can_receive(
                _format(102, direction="sendrecv"),
                connection_held=True,
            )
        )

    def test_rewrites_only_leg_local_payload_type(self) -> None:
        packet = rtp.build_packet(
            rtp.RtpPacket(
                payload_type=102,
                sequence=7,
                timestamp=12345,
                ssrc=0x11223344,
                marker=True,
                payload=b"encoded-frame",
            )
        )

        self.relay.handle_rtp("left", packet, ("10.0.0.1", 10008))

        self.assertEqual(len(self.right_rtp.sent), 1)
        outgoing, destination = self.right_rtp.sent[0]
        self.assertEqual(destination, ("10.0.0.2", 20000))
        self.assertEqual(outgoing[:1], packet[:1])
        self.assertEqual(outgoing[2:], packet[2:])
        parsed = rtp.parse_packet(outgoing)
        self.assertEqual(parsed.payload_type, 110)
        self.assertTrue(parsed.marker)
        self.assertEqual(parsed.sequence, 7)
        self.assertEqual(parsed.timestamp, 12345)
        self.assertEqual(parsed.ssrc, 0x11223344)
        self.assertEqual(self.left.port, 10008)

    def test_secondary_pt_requires_compatible_receiver_before_latching(self):
        high = _format(106, profile="428028")
        self.left.recv_formats = (self.left.recv_format, high)
        packet = rtp.build_packet(rtp.RtpPacket(106, 1, 123, 1234, b"\x65picture", True))
        for incompatible in (
            _format(119, profile="42801f"), replace(high, payload_type=119, packetization_mode=0),
            replace(high, payload_type=119, direction="sendonly"),
            replace(high, payload_type=119, transport_profile="RTP/AVPF"),
        ):
            self.right.send_formats = (self.right.send_format, incompatible)
            self.relay.handle_rtp("left", packet, (self.left.host, 10005))
            self.assertEqual(self.left.port, 10000)
            self.assertIsNone(self.left.rx_ssrc)
            self.assertFalse(self.right_rtp.sent)
        self.right.send_formats += (replace(high, payload_type=120),)
        self.relay.handle_rtp("left", packet, (self.left.host, 10005))
        self.assertEqual(self.left.port, 10005)
        self.assertEqual(rtp.parse_packet(self.right_rtp.sent[0][0]).payload_type, 120)

    def test_keyframe_request_tracks_active_payload_not_late_packets(self):
        vp8 = RtpVideoFormat(104, encoding="VP8", rtcp_feedback=("nack pli",))
        self.left.recv_formats = (self.left.recv_format, vp8)
        self.right.send_formats = (self.right.send_format, replace(vp8, payload_type=116))
        target = self.left.host, self.left.port
        for pt, seq in ((102, 1), (104, 3), (102, 2)):
            raw = rtp.build_packet(rtp.RtpPacket(pt, seq, seq * 3000, 0x1234, b"encoded"))
            self.relay.handle_rtp("left", raw, target)
        self.assertTrue(self.relay.request_keyframe("left"))
        feedback = video_rtcp.parse_compound(self.left_rtcp.sent[-1][0])[-1]
        self.assertEqual((feedback.packet_type, feedback.fmt), (206, 1))
        self.relay.handle_rtp("left", rtp.build_packet(rtp.RtpPacket(102, 4, 12000, 0x1234, b"idr")), target)
        self.assertFalse(self.relay.request_keyframe("left"))

    def test_secondary_jpeg_enforces_geometry_without_starting_a_worker(self):
        jpeg = RtpVideoFormat(payload_type=26, encoding="JPEG")
        bounded = replace(jpeg, image_attributes=sdp.parse_imageattr(
            "26 recv [x=[8:8:320],y=[8:8:240]]")[1])
        self.left.recv_formats = (self.left.recv_format, jpeg)
        self.right.send_formats = (self.right.send_format, bounded)
        for seq, size in enumerate(((800, 600), (320, 240)), 1):
            self.relay.handle_rtp("left", _jpeg_wire_fragment(seq, seq * 3000, size=size),
                (self.left.host, self.left.port))
        self.assertEqual([rtp.parse_packet(raw).sequence for raw, _ in self.right_rtp.sent], [2])
        self.assertFalse(self.relay.transcoding)
        self.assertIsNone(self.relay._jpeg_geometry_task)

    def test_accepts_signaling_host_for_nat_media_but_rejects_other_hosts(self) -> None:
        self.left.host = "10.0.0.20"
        self.left.signaling_host = "198.51.100.20"
        packet = rtp.build_packet(
            rtp.RtpPacket(
                payload_type=102,
                sequence=7,
                timestamp=12345,
                ssrc=0x11223344,
                marker=True,
                payload=b"encoded-frame",
            )
        )

        self.relay.handle_rtp("left", packet, ("198.51.100.20", 10008))
        self.relay.handle_rtp("left", packet, ("203.0.113.20", 10008))

        self.assertEqual(len(self.right_rtp.sent), 1)
        self.assertEqual(self.left.host, "198.51.100.20")
        self.assertEqual(self.left.port, 10008)
        self.assertEqual(self.relay.dropped, 1)

    def test_explicit_rtcp_host_cannot_latch_the_rtp_leg(self) -> None:
        self.left.rtcp_host = "198.51.100.21"
        packet = rtp.build_packet(
            rtp.RtpPacket(
                payload_type=102,
                sequence=7,
                timestamp=12345,
                ssrc=0x11223344,
                marker=True,
                payload=b"encoded-frame",
            )
        )

        self.relay.handle_rtp("left", packet, ("198.51.100.21", 10008))

        self.assertFalse(self.right_rtp.sent)
        self.assertIsNone(self.left.rx_ssrc)
        self.assertEqual(self.left.host, "10.0.0.1")
        self.assertEqual(self.relay.dropped, 1)

    def test_rejects_unnegotiated_direction_and_ssrc_change(self) -> None:
        self.left.video_format = _format(102, direction="recvonly")
        packet = rtp.build_packet(rtp.RtpPacket(102, 1, 1, 1, b"x"))
        self.relay.handle_rtp("left", packet, ("10.0.0.1", 10000))
        self.assertFalse(self.right_rtp.sent)

        self.left.video_format = _format(102)
        self.relay.handle_rtp("left", packet, ("10.0.0.1", 10000))
        changed = rtp.build_packet(rtp.RtpPacket(102, 2, 2, 2, b"x"))
        self.relay.handle_rtp("left", changed, ("10.0.0.1", 10000))
        self.assertEqual(len(self.right_rtp.sent), 1)
        self.assertEqual(self.relay.dropped, 2)

    def test_forwards_valid_rtcp_feedback(self) -> None:
        pli = build_pli(1, 2)
        self.relay.handle_rtcp("right", pli, ("10.0.0.2", 20009))
        self.assertEqual(self.left_rtcp.sent, [(pli, ("10.0.0.1", 10001))])
        self.assertEqual(self.right.rtcp_port, 20009)

        self.relay.handle_rtcp("right", b"bad", ("10.0.0.2", 20009))
        self.assertEqual(self.relay.dropped, 1)

        # An unexpected source is an ordinary media drop, not an exception
        # escaping asyncio.DatagramProtocol.datagram_received().
        self.relay.handle_rtcp("right", pli, ("10.0.0.99", 20009))
        self.assertEqual(self.relay.dropped, 2)

    def test_rtcp_source_port_is_latched_after_first_valid_packet(self) -> None:
        pli = build_pli(1, 2)

        self.relay.handle_rtcp("right", pli, ("10.0.0.2", 20009))
        self.relay.handle_rtcp("right", pli, ("10.0.0.2", 20010))

        self.assertEqual(self.right.rtcp_source_port, 20009)
        self.assertEqual(self.left_rtcp.sent, [(pli, ("10.0.0.1", 10001))])
        self.assertEqual(self.relay.dropped, 1)

    def test_rtcp_feedback_must_target_observed_destination_ssrc(self) -> None:
        packet = rtp.build_packet(rtp.RtpPacket(102, 1, 1, 0x11223344, b"encoded"))
        self.relay.handle_rtp("left", packet, ("10.0.0.1", 10000))

        wrong = build_pli(1, 0x55667788)
        correct = build_pli(1, 0x11223344)
        self.relay.handle_rtcp("right", wrong, ("10.0.0.2", 20009))
        self.relay.handle_rtcp("right", correct, ("10.0.0.2", 20009))

        self.assertEqual(self.left_rtcp.sent, [(correct, ("10.0.0.1", 10001))])
        self.assertEqual(self.relay.dropped, 1)

    def test_transcoder_requests_negotiated_rtcp_fir_on_first_source_packet(
        self,
    ) -> None:
        self.right.local_video_format = RtpVideoFormat(
            payload_type=110,
            encoding="H264",
            transport_profile="RTP/AVP",
            rtcp_feedback=("ccm fir",),
        )
        self.relay._transcode.directions = {"right"}  # noqa: SLF001

        self.assertTrue(self.relay.arm_keyframe_request("right"))
        packet = rtp.build_packet(rtp.RtpPacket(110, 1, 1, 0x11223344, b"encoded"))
        self.relay.handle_rtp("right", packet, (self.right.host, self.right.port))

        self.assertEqual(len(self.right_rtcp.sent), 1)
        raw, destination = self.right_rtcp.sent[0]
        self.assertEqual(destination, (self.right.rtcp_host, self.right.rtcp_port))
        feedback = video_rtcp.parse_compound(raw)[-1]
        self.assertEqual((feedback.packet_type, feedback.fmt), (206, 4))
        self.assertTrue(self.relay.arm_keyframe_request("right"))
        self.relay.handle_rtp("right", packet, (self.right.host, self.right.port))
        self.assertEqual(len(self.right_rtcp.sent), 1)

    def test_avp_transcoder_does_not_emit_unnegotiated_rtcp_feedback(self) -> None:
        self.relay._transcode.directions = {"right"}  # noqa: SLF001

        self.assertFalse(self.relay.arm_keyframe_request("right"))

    def test_owned_transcoder_output_ends_startup_recovery_and_allows_explicit_rearm(self) -> None:
        self.right.local_video_format = replace(self.right.recv_format,
            rtcp_feedback=("ccm fir",))
        self.relay._transcode.directions = {"right"}  # The existing consumer owns decoding.
        self.right.rx_ssrc = 0x11223344
        self.assertTrue(self.relay.arm_keyframe_request("right"))
        with mock.patch.object(sip_video_relay, "monotonic", return_value=10.0):
            self.relay._send_armed_keyframe_request("right", self.right)
        self.assertEqual(len(self.right_rtcp.sent), 1)
        output = rtp.build_packet(rtp.RtpPacket(self.left.send_format.payload_type,
            1, 90000, 0xAA55, b"\x65\x88\x84", marker=True))
        self.relay.handle_transcoded_rtp("right", output)
        self.assertNotIn("right", self.relay._keyframe_requests)
        with mock.patch.object(sip_video_relay, "monotonic", return_value=11.0):
            self.relay._send_armed_keyframe_request("right", self.right)
            self.assertEqual(len(self.right_rtcp.sent), 1)
            self.assertTrue(self.relay.request_keyframe("right"))
        self.assertEqual(len(self.right_rtcp.sent), 2)

    def test_connection_hold_blocks_only_traffic_toward_held_leg(self) -> None:
        self.left.connection_held = True
        packet = rtp.build_packet(rtp.RtpPacket(110, 1, 1, 1, b"x"))
        pli = build_pli(1, 2)

        self.relay.handle_rtp("right", packet, (self.right.host, self.right.port))
        self.relay.handle_rtcp(
            "right",
            pli,
            (self.right.rtcp_host, self.right.rtcp_port),
        )
        self.assertFalse(self.left_rtp.sent)
        self.assertFalse(self.left_rtcp.sent)
        self.assertEqual(self.relay.drop_connection_hold, 2)

        from_left = rtp.build_packet(rtp.RtpPacket(102, 2, 2, 2, b"x"))
        self.relay.handle_rtp("left", from_left, (self.left.host, self.left.port))
        self.assertEqual(len(self.right_rtp.sent), 1)

    def test_rtcp_uses_separately_advertised_destination_address(self) -> None:
        self.left.rtcp_host = "198.51.100.10"
        pli = build_pli(1, 2)

        self.relay.handle_rtcp("right", pli, ("10.0.0.2", 20009))

        self.assertEqual(
            self.left_rtcp.sent,
            [(pli, ("198.51.100.10", 10001))],
        )
        self.assertEqual(self.right.rtcp_host, "10.0.0.2")

    def test_passthrough_compatibility_ignores_pt_and_direction(self) -> None:
        self.assertTrue(
            video_formats_passthrough_compatible(
                _format(102, direction="sendonly"),
                _format(110, direction="recvonly"),
            )
        )
        self.assertFalse(
            video_formats_passthrough_compatible(
                _format(102),
                _format(110, profile="64001f"),
            )
        )

    def test_peer_reconfiguration_is_staged_until_commit(self) -> None:
        replacement = VideoRtpPeer("10.0.0.9", 19000, 19001, _format(120))

        commit = self.relay.prepare_peer_reconfiguration("left", replacement)

        self.assertIs(self.relay.left, self.left)
        commit()
        self.assertIs(self.relay.left, replacement)
        self.assertIsNone(replacement.rx_ssrc)
        self.assertIsNone(replacement.rtcp_source_port)

    def test_stale_same_side_peer_reconfiguration_is_rejected(self) -> None:
        first = VideoRtpPeer("10.0.0.9", 19000, 19001, _format(120))
        second = VideoRtpPeer("10.0.0.10", 20000, 20001, _format(121))
        stale_commit = self.relay.prepare_peer_reconfiguration("left", first)

        self.relay.reconfigure_peer("left", second)

        with self.assertRaisesRegex(RuntimeError, "video relay peer changed"):
            stale_commit()
        self.assertIs(self.relay.left, second)

    def test_direction_reoffer_stages_in_band_headers_until_commit(self) -> None:
        self.right.video_format = _format(110, direction="recvonly")
        replacement = VideoRtpPeer(
            self.right.host,
            self.right.port,
            self.right.rtcp_port,
            _format(110, direction="sendrecv"),
        )
        commit, _rollback = self.relay.stage_peer_reconfiguration("right", replacement)
        packet = rtp.build_packet(
            rtp.RtpPacket(
                payload_type=110,
                sequence=1,
                timestamp=90_000,
                ssrc=123,
                marker=True,
                payload=b"sps-pps-idr",
            )
        )

        self.relay.handle_rtp("right", packet, (self.right.host, self.right.port))

        self.assertEqual(self.left_rtp.sent, [])
        self.assertEqual(self.relay.dropped, 0)
        commit()
        self.assertEqual(len(self.left_rtp.sent), 1)
        forwarded, target = self.left_rtp.sent[0]
        self.assertEqual(target, (self.left.host, self.left.port))
        self.assertEqual(rtp.parse_packet(forwarded).payload, b"sps-pps-idr")
        self.assertEqual(rtp.parse_packet(forwarded).payload_type, 102)

    def test_passthrough_generation_does_not_require_transcoder(self) -> None:
        self.relay.started = True
        replacement_left = VideoRtpPeer(
            self.left.host,
            self.left.port,
            self.left.rtcp_port,
            _format(102, direction="sendrecv"),
        )
        replacement_right = VideoRtpPeer(
            self.right.host,
            self.right.port,
            self.right.rtcp_port,
            _format(110, direction="sendrecv"),
        )
        self.relay.stage_peer_reconfiguration("left", replacement_left)
        self.relay.stage_peer_reconfiguration("right", replacement_right)

        commit, _rollback = asyncio.run(
            self.relay.async_prepare_peer_generation(
                left=replacement_left,
                right=replacement_right,
            )
        )

        self.assertIs(self.relay.left, self.left)
        self.assertIs(self.relay.right, self.right)
        asyncio.run(commit())
        self.assertIs(self.relay.left, replacement_left)
        self.assertIs(self.relay.right, replacement_right)
        self.assertFalse(self.relay.transcoding)
        self.assertIsNone(self.relay._codecs)  # noqa: SLF001

    def test_direction_change_preserves_transcoder_but_codec_change_does_not(self) -> None:
        self.relay.started = True
        self.left.video_format = RtpVideoFormat(payload_type=116, encoding="VP8")
        self.right.video_format = RtpVideoFormat(payload_type=26, encoding="JPEG")
        generation = self.relay._transcode
        generation.directions = {"left", "right"}
        replacement_left = replace(self.left)
        replacement_right = replace(
            self.right, video_format=replace(self.right.video_format, direction="recvonly"),
        )
        self.relay.stage_peer_reconfiguration("left", replacement_left)
        self.relay.stage_peer_reconfiguration("right", replacement_right)
        commit, _rollback = asyncio.run(self.relay.async_prepare_peer_generation(
            left=replacement_left, right=replacement_right,
        ))
        asyncio.run(commit())
        self.assertIs(self.relay._transcode, generation)
        self.assertIs(self.relay.right, replacement_right)
        changed = replace(
            replacement_right,
            video_format=replace(replacement_right.video_format, max_framerate=5),
        )
        self.relay.stage_peer_reconfiguration("right", changed)
        # Changed encoder limits must enter the full generation preparation.
        with self.assertRaisesRegex(RuntimeError, "transcoding is not configured"):
            asyncio.run(self.relay.async_prepare_peer_generation(
                left=replacement_left, right=changed,
            ))

    def test_receive_only_nat_uses_stun_and_timer_stops_with_relay(self) -> None:
        async def exercise():
            self.relay.started = True
            self.left.video_format = replace(self.left.video_format, direction="sendonly")
            self.relay._maintain_nat()
            packet, target = self.left_rtp.sent[-1]
            self.assertEqual(target, (self.left.host, self.left.port))
            self.assertEqual(len(packet), 20)
            self.assertEqual(packet[:8], bytes.fromhex("001100002112a442"))
            timer = self.relay._nat_timer
            self.relay._maintain_nat()
            self.assertTrue(timer.cancelled())
            timer = self.relay._nat_timer
            self.relay._close_resources()
            self.assertTrue(timer.cancelled())
            self.assertIsNone(self.relay._nat_timer)
        asyncio.run(exercise())


    def test_opposite_side_staged_reconfigurations_commit_independently(self) -> None:
        left = VideoRtpPeer("10.0.0.9", 19000, 19001, _format(120))
        right = VideoRtpPeer("10.0.0.10", 20000, 20001, _format(121))
        commit_left = self.relay.prepare_peer_reconfiguration("left", left)
        commit_right = self.relay.prepare_peer_reconfiguration("right", right)

        commit_left()
        commit_right()

        self.assertIs(self.relay.left, left)
        self.assertIs(self.relay.right, right)

    def test_vp8_receiver_limits_differ_while_rtp_relays_both_directions(self) -> None:
        self.left.video_format = RtpVideoFormat(
            payload_type=103,
            encoding="VP8",
            fmtp="max-fr=30;max-fs=3600",
        )
        self.right.video_format = RtpVideoFormat(
            payload_type=110,
            encoding="VP8",
            fmtp="max-fr=15;max-fs=1200",
        )
        self.assertTrue(
            video_formats_passthrough_compatible(
                self.left.video_format,
                self.right.video_format,
            )
        )

        left_packet = rtp.build_packet(rtp.RtpPacket(103, 1, 9000, 0x1111, b"left-vp8"))
        right_packet = rtp.build_packet(
            rtp.RtpPacket(110, 2, 18000, 0x2222, b"right-vp8")
        )
        self.relay.handle_rtp("left", left_packet, (self.left.host, self.left.port))
        self.relay.handle_rtp("right", right_packet, (self.right.host, self.right.port))

        self.assertEqual(rtp.parse_packet(self.right_rtp.sent[0][0]).payload_type, 110)
        self.assertEqual(rtp.parse_packet(self.left_rtp.sent[0][0]).payload_type, 103)

    def test_h264_bilateral_levels_are_enforced_per_relay_direction(self) -> None:
        # Caller offered Level 3.1 but was answered at Level 1.3 after the
        # destination selected Level 1.3.  The reverse stream still uses the
        # original Level 3.1 receive envelope on both SDP legs.
        self.left.video_format = _format(102, profile="42801f")
        self.left.local_video_format = _format(102, profile="42800d")
        self.right.video_format = _format(110, profile="42800d")
        self.right.local_video_format = _format(110, profile="42801f")

        toward_right = rtp.build_packet(
            rtp.RtpPacket(102, 1, 9000, 0x1111, b"low-level")
        )
        toward_left = rtp.build_packet(
            rtp.RtpPacket(110, 2, 18000, 0x2222, b"high-level")
        )

        self.relay.handle_rtp("left", toward_right, (self.left.host, self.left.port))
        self.relay.handle_rtp("right", toward_left, (self.right.host, self.right.port))

        self.assertEqual(len(self.right_rtp.sent), 1)
        self.assertEqual(len(self.left_rtp.sent), 1)
        self.assertEqual(
            rtp.parse_packet(self.right_rtp.sent[0][0]).payload_type,
            110,
        )
        self.assertEqual(
            rtp.parse_packet(self.left_rtp.sent[0][0]).payload_type,
            102,
        )
        snapshot = self.relay.snapshot()
        self.assertIn("profile-level-id=42800d", snapshot["left_recv_format"])
        self.assertIn("profile-level-id=42801f", snapshot["left_send_format"])

    def test_cross_codec_packets_are_delivered_to_directional_transcoder(self) -> None:
        jpeg = RtpVideoFormat(payload_type=26, encoding="JPEG")
        h264 = _format(105, profile="42c00c")
        self.left.video_format = jpeg
        self.left.local_video_format = jpeg
        self.right.video_format = h264
        self.right.local_video_format = h264
        self.relay.configure_transcoding(RelayCodecs(types.SimpleNamespace(data={})), "cross-codec")

        class Transcoder:
            def __init__(self) -> None:
                self.received: list[bytes] = []

            def send_rtp(self, data: bytes) -> None:
                self.received.append(data)

        left_transcoder = Transcoder()
        right_transcoder = Transcoder()
        self.relay._transcode.transcoders = {  # noqa: SLF001
            "left": left_transcoder,
            "right": right_transcoder,
        }
        left_packet = rtp.build_packet(rtp.RtpPacket(26, 1, 9000, 0x1111, b"jpeg"))
        right_packet = rtp.build_packet(rtp.RtpPacket(105, 2, 18000, 0x2222, b"h264"))

        self.relay.handle_rtp("left", left_packet, (self.left.host, self.left.port))
        self.relay.handle_rtp("right", right_packet, (self.right.host, self.right.port))

        # No direct RTP may be mixed into an active FFmpeg SSRC/RTCP path.
        self.left.recv_formats = (jpeg, h264)
        self.relay.handle_rtp("left", right_packet, (self.left.host, self.left.port))
        self.assertEqual(left_transcoder.received, [left_packet])
        self.assertEqual(right_transcoder.received, [right_packet])
        self.assertFalse(self.left_rtp.sent)
        self.assertFalse(self.right_rtp.sent)
        self.assertEqual(self.relay.transcoded_input_packets, 2)

    def test_cross_codec_recvonly_retains_later_send_authorization(self) -> None:
        """Only the active direction converts, retaining the same relay owner."""

        vp8 = RtpVideoFormat(
            payload_type=104,
            encoding="VP8",
            direction="recvonly",
        )
        jpeg = RtpVideoFormat(
            payload_type=26,
            encoding="JPEG",
            direction="sendonly",
        )
        self.left.video_format = vp8
        self.left.local_video_format = vp8
        self.right.video_format = jpeg
        self.right.local_video_format = jpeg

        owner = types.SimpleNamespace(data={})
        self.relay.configure_transcoding(RelayCodecs(owner), "direction-update")
        self.assertEqual(self.relay._transcode.directions, {"right"})
        self.assertIs(self.relay._codecs.hass, owner)
        next_left = replace(self.left, video_format=replace(vp8, direction="sendrecv"))
        next_right = replace(self.right, video_format=replace(jpeg, direction="sendrecv"))
        self.assertEqual(
            self.relay.transcode_directions_for(next_left, next_right),
            {"left", "right"},
        )

    def test_cross_codec_startup_packets_wait_for_ffmpeg_input(self) -> None:
        jpeg = RtpVideoFormat(payload_type=26, encoding="JPEG")
        h264 = _format(105, profile="42c00c")
        self.left.video_format = jpeg
        self.left.local_video_format = jpeg
        self.right.video_format = h264
        self.right.local_video_format = h264
        self.relay.configure_transcoding(RelayCodecs(types.SimpleNamespace(data={})), "cross-codec")

        class Transcoder:
            def __init__(self) -> None:
                self.ready = False
                self.received: list[bytes] = []

            def send_rtp(self, data: bytes) -> None:
                self.received.append(data)

        transcoder = Transcoder()
        self.relay._transcode.transcoders = {  # noqa: SLF001
            "right": transcoder
        }
        parameter_set = rtp.build_packet(
            rtp.RtpPacket(105, 1, 9000, 0x2222, b"sps-pps")
        )

        self.relay.handle_rtp(
            "right",
            parameter_set,
            (self.right.host, self.right.port),
        )

        self.assertEqual(transcoder.received, [])
        self.assertEqual(self.relay.transcode_startup_buffered, 1)
        self.assertEqual(self.relay.dropped, 0)
        transcoder.ready = True
        self.relay._flush_transcode_startup_rtp()  # noqa: SLF001
        self.assertEqual(transcoder.received, [parameter_set])
        self.assertEqual(self.relay.transcoded_input_packets, 1)
        self.assertEqual(self.relay.transcode_startup_dropped, 0)

    def test_packets_after_stop_do_not_pollute_media_drop_counter(self) -> None:
        self.relay._stop_requested = True  # noqa: SLF001
        packet = rtp.build_packet(rtp.RtpPacket(102, 1, 1, 1, b"late"))

        self.relay.handle_rtp("left", packet, (self.left.host, self.left.port))

        self.assertEqual(self.relay.dropped, 0)
        self.assertEqual(self.relay.ignored_after_stop, 1)

    def test_transcoded_h264_sps_keeps_clock_and_aggregate_boundaries(self) -> None:
        # A 320x240 Baseline encoder SPS with timing 1/40. The second SPS
        # describes the same frames with timing 1000/40000 (H.264 E.1).
        source = bytes.fromhex("6742c01fda0507ec05a810102a000003000200000300501e306540")
        expected = bytes.fromhex("6742c01fda0507ec05a810102a000007d0000138801e306540")
        pps = bytes.fromhex("000468ce3c80")
        self.right.video_format = _format(105, profile="42c01f")
        self.right.local_video_format = self.right.video_format

        def aggregate(sps):
            return b"\x18" + len(sps).to_bytes(2, "big") + sps + pps

        for seq, (payload, result) in enumerate((
            (source, expected), (aggregate(source), aggregate(expected)), (expected, expected),
            (aggregate(expected), aggregate(expected)), (source[:18], source[:18]),
            (b"\x7c\x87" + source, b"\x7c\x87" + source), (b"\x18\x00\x40" + source, b"\x18\x00\x40" + source),
        )):
            packet = rtp.RtpPacket(105, seq, 9000, 0x5566, payload, marker=True)
            self.relay.handle_transcoded_rtp("left", rtp.build_packet(packet))
            delivered = self.right_rtp.sent[-1][0]
            self.assertEqual(delivered, rtp.build_packet(replace(packet, payload=result)))
            self.assertLessEqual(len(result), len(payload))

    def test_transcoded_output_uses_advertised_relay_socket(self) -> None:
        jpeg = RtpVideoFormat(payload_type=26, encoding="JPEG")
        h264 = _format(105, profile="42c00c")
        self.left.video_format = jpeg
        self.left.local_video_format = jpeg
        self.right.video_format = h264
        self.right.local_video_format = h264
        self.relay.configure_transcoding(RelayCodecs(types.SimpleNamespace(data={})), "cross-codec")
        output = rtp.build_packet(rtp.RtpPacket(105, 1, 9000, 0x5566, b"encoded"))

        self.relay.handle_transcoded_rtp("left", output)

        self.assertEqual(
            self.right_rtp.sent, [(output, (self.right.host, self.right.port))]
        )
        self.assertEqual(self.relay.transcoded_output_packets, 1)
        self.assertEqual(self.relay.right_tx_packets, 1)

    def test_directional_contract_mismatch_drops_only_invalid_path(self) -> None:
        self.left.video_format = _format(102, profile="42800d")
        self.left.local_video_format = _format(102, profile="42800d")
        self.right.video_format = _format(110, profile="42800d")
        self.right.local_video_format = _format(110, profile="42801f")

        invalid_toward_left = rtp.build_packet(
            rtp.RtpPacket(110, 1, 9000, 0x1111, b"too-large")
        )
        valid_toward_right = rtp.build_packet(
            rtp.RtpPacket(102, 2, 18000, 0x2222, b"fits")
        )

        self.relay.handle_rtp(
            "right", invalid_toward_left, (self.right.host, self.right.port)
        )
        self.relay.handle_rtp(
            "left", valid_toward_right, (self.left.host, self.left.port)
        )

        self.assertFalse(self.left_rtp.sent)
        self.assertEqual(len(self.right_rtp.sent), 1)
        self.assertEqual(self.relay.dropped, 1)
        self.assertEqual(
            self.relay.snapshot()["rtp_drop_reasons"],
            {"directional RTP codec contracts are incompatible": 1},
        )


class SipVideoRelayLifecycleTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _relay(*, left_stream=None, right_stream=None):
        return SipVideoRtpRelay(
            left=VideoRtpPeer("10.0.0.1", 10000, 10001, _format(102)),
            right=VideoRtpPeer("10.0.0.2", 20000, 20001, _format(110)),
            left_stream=left_stream if left_stream is not None else MediaStream(30000),
            right_stream=right_stream if right_stream is not None else MediaStream(30002))

    async def test_failed_endpoint_creation_preserves_the_other_leg(self):
        sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(4)]
        # Supply sockets when their permanent owners are created, rather than
        # replacing those owners' descriptors behind the binding guard.
        relay = self._relay(
            left_stream=MediaStream(30000, rtp_socket=sockets[0], rtcp_socket=sockets[1]),
            right_stream=MediaStream(30002, rtp_socket=sockets[2], rtcp_socket=sockets[3]))
        loop = asyncio.get_running_loop()
        create = mock.AsyncMock(side_effect=OSError("bind failed"))
        with mock.patch.object(loop, "create_datagram_endpoint", new=create):
            with self.assertRaisesRegex(OSError, "bind failed"):
                await relay.start()
        create.assert_awaited_once()
        self.assertIs(create.await_args.kwargs["sock"], sockets[0])
        self.assertTrue(all(item.fileno() == -1 for item in sockets[:2]))
        self.assertTrue(all(item.fileno() >= 0 for item in sockets[2:]))
        self.assertIsNone(relay.media_stream("right").attachment)
        await _close_legs(relay)
        self.assertTrue(all(item.fileno() == -1 for item in sockets))

    @pytest.mark.fault
    async def test_stop_racing_start_preserves_the_stream_for_the_next_consumer(self):
        entered, release = asyncio.Event(), asyncio.Event()
        transports = []
        relay = self._relay()
        async def create_endpoint(*_args, **_kwargs):
            entered.set()
            await release.wait()
            transport = _Transport()
            transports.append(transport)
            return transport, object()
        loop = asyncio.get_running_loop()
        with mock.patch.object(loop, "create_datagram_endpoint", new=create_endpoint):
            start = asyncio.create_task(relay.start())
            await asyncio.wait_for(entered.wait(), 1)
            stopping = asyncio.create_task(relay.stop())
            release.set()
            await asyncio.wait_for(stopping, 1)
            await asyncio.gather(start, return_exceptions=True)
            await relay.media_stream("left").start()
            self.assertFalse(relay.started)
            self.assertIsNone(relay.media_stream("left").attachment)
            self.assertTrue(all(not item.closed for item in transports))
            await _close_legs(relay)
        self.assertTrue(all(item.closed for item in transports))

    @pytest.mark.fault
    async def test_cancelled_stop_waiters_cannot_interrupt_consumer_cleanup(self):
        relay = self._relay()
        entered, release = asyncio.Event(), asyncio.Event()
        original = relay._stop_transcoding
        async def stop_worker():
            entered.set()
            await release.wait()
            await original()
        relay._stop_transcoding = stop_worker
        first = asyncio.create_task(relay.stop())
        await entered.wait()
        second = asyncio.create_task(relay.stop())
        first.cancel()
        second.cancel()
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await relay.stop()
        self.assertFalse(relay.started)
        self.assertFalse(relay.media_stream("left").closed)
        await _close_legs(relay)

    async def test_concurrent_start_uses_one_endpoint_sequence(self):
        relay = self._relay()
        transports = []
        async def create_endpoint(*_args, **_kwargs):
            transport = _Transport()
            transports.append(transport)
            await asyncio.sleep(0)
            return transport, object()
        with mock.patch.object(asyncio.get_running_loop(), "create_datagram_endpoint", new=create_endpoint):
            await asyncio.gather(relay.start(), relay.start())
            self.assertEqual(len(transports), 4)
            await relay.stop()
            self.assertTrue(all(not item.closed for item in transports))
            await _close_legs(relay)
            self.assertTrue(all(item.closed for item in transports))

    async def test_prepare_leaves_previous_consumers_until_common_commit(self):
        relay = self._relay()
        previous = [relay.media_stream(side).prepare_consumer(object(), lambda *_args: None).commit()
                    for side in ("left", "right")]
        async def create_endpoint(*_args, **_kwargs):
            return _Transport(), object()
        with mock.patch.object(asyncio.get_running_loop(), "create_datagram_endpoint", new=create_endpoint):
            await relay.prepare()
            self.assertTrue(all(item.current for item in previous))
            relay.commit()
            self.assertTrue(all(not item.current for item in previous))
            await relay.stop()
            await _close_legs(relay)

    async def test_start_rejected_after_stop(self):
        relay = self._relay()
        await relay.stop()
        with self.assertRaisesRegex(RuntimeError, "already been stopped"):
            await relay.start()
        await _close_legs(relay)


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("failure", ["prepare_stale", "commit_stale", "cancel_rollback"])
def test_direction_addition_fences_owner_and_joins_new_worker_cleanup(failure):
    async def scenario():
        left = VideoRtpPeer("127.0.0.1", 41000, 41001,
            RtpVideoFormat(payload_type=104, encoding="VP8", direction="recvonly"))
        right = VideoRtpPeer("127.0.0.1", 42000, 42001,
            RtpVideoFormat(payload_type=26, encoding="JPEG"))
        relay = SipVideoRtpRelay(left=left, right=right, left_stream=MediaStream(43000), right_stream=MediaStream(43002))
        relay.configure_transcoding(RelayCodecs(types.SimpleNamespace(data={})), "direction-fence")
        relay.started, relay._transcode_registered = True, True
        relay._maintain_nat = mock.Mock()
        alive = {side: set() for side in ("left", "right")}
        entered, release = asyncio.Event(), asyncio.Event()
        newer_left = replace(left, port=41002)

        class Worker:
            ready = True
            def __init__(self, side):
                self.side = side
                alive[side].add(self)
                assert len(alive[side]) == 1
            async def async_close(self):
                if failure == "cancel_rollback" and self.side == "left":
                    entered.set()
                    await release.wait()
                alive[self.side].discard(self)

        original = sip_video_relay._TranscodeGeneration({"right"}, {"right": Worker("right")}, {}, {})
        relay._transcode = original
        retained = original.transcoders["right"]

        async def build(_loop, _left, _right, *, directions, **_kwargs):
            result = sip_video_relay._TranscodeGeneration(set(directions),
                {side: Worker(side) for side in directions}, {}, {})
            if failure == "prepare_stale":
                relay.reconfigure_peer("left", newer_left)
            return result

        async def no_slot(*_args):
            pass

        active_left = replace(left, video_format=replace(left.video_format, direction="sendrecv"))
        with mock.patch.object(relay, "_build_transcode_generation", side_effect=build), \
             mock.patch.object(RelayCodecs, "unregister", side_effect=no_slot):
            try:
                relay.stage_peer_reconfiguration("left", active_left)
                relay.stage_peer_reconfiguration("right", right)
                if failure == "prepare_stale":
                    with pytest.raises(RuntimeError, match="changed"):
                        await relay.async_prepare_peer_generation(left=active_left, right=right)
                else:
                    commit, rollback = await relay.async_prepare_peer_generation(left=active_left, right=right)
                    if failure == "commit_stale":
                        committing = asyncio.create_task(commit())
                        asyncio.get_running_loop().call_soon(relay.reconfigure_peer, "left", newer_left)
                        with pytest.raises(RuntimeError, match="changed"):
                            await committing
                    else:
                        rolling_back = asyncio.create_task(rollback())
                        await entered.wait()
                        rolling_back.cancel()
                        release.set()
                        with pytest.raises(asyncio.CancelledError):
                            await rolling_back
                assert relay._transcode is original
                assert original.transcoders == {"right": retained}
                assert alive == {"left": set(), "right": {retained}}
                assert not relay._staged_peers
                assert relay.left is (left if failure == "cancel_rollback" else newer_left)
            finally:
                release.set()
                await relay.stop()
        assert not alive["left"] and not alive["right"]
    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["commit", "rollback", "cancel_rollback", "concurrent_peer_update", "peer_update_before_commit", "new_failure", "restore_failure", "unsupported"])
def test_changed_video_contract_stops_old_before_start_and_restores_exclusively(outcome):
    async def scenario():
        left = VideoRtpPeer("127.0.0.1", 41000, 41001, RtpVideoFormat(payload_type=104, encoding="VP8"))
        right = VideoRtpPeer("127.0.0.1", 42000, 42001, RtpVideoFormat(payload_type=26, encoding="JPEG"))
        # Only this peer's receiver constraint changes; its sent RTP contract
        # remains the independently negotiated local_video_format.
        right.local_video_format = right.video_format
        relay = SipVideoRtpRelay(left=left, right=right, left_stream=MediaStream(43000), right_stream=MediaStream(43002))
        relay.configure_transcoding(RelayCodecs(types.SimpleNamespace(data={})), "exclusive-codec-owner")
        relay.started, relay._transcode_registered = True, True
        relay._maintain_nat = mock.Mock()
        alive = {side: set() for side in ("left", "right")}
        peak = {side: 0 for side in alive}
        events = []
        close_entered, allow_close = asyncio.Event(), asyncio.Event()

        class Worker:
            ready = True
            def __init__(self, side, target):
                self.side, self.target = side, target
                alive[side].add(self)
                peak[side] = max(peak[side], len(alive[side]))
                events.append(("start", side, self))
            async def async_close(self):
                async def close():
                    if self in alive[self.side]:
                        if outcome == "cancel_rollback" and self.target.max_framerate == 7:
                            close_entered.set()
                            await allow_close.wait()
                        alive[self.side].remove(self)
                        events.append(("stop", self.side, self))
                # The actual FFmpeg driver also finishes owned cleanup before
                # propagating cancellation to the generation caller.
                await sip_video_relay.async_wait_for_cleanup(asyncio.create_task(close()))

        async def build(_loop, new_left, new_right, *, suffix="", directions=None):
            if outcome in {"new_failure", "restore_failure"} and suffix == "-reoffer":
                raise RuntimeError("injected new encoder failure")
            if outcome == "restore_failure" and suffix == "-restore":
                raise RuntimeError("injected previous encoder failure")
            selected = relay.transcode_directions_for(new_left, new_right) if directions is None else set(directions)
            return sip_video_relay._TranscodeGeneration(selected, {
                side: Worker(side, (new_right if side == "left" else new_left).send_format)
                for side in selected}, {}, {})

        relay._transcode = await build(None, left, right)
        original = relay._transcode
        old_left, old_right = original.transcoders["left"], original.transcoders["right"]
        changed = replace(right, video_format=replace(right.video_format, max_framerate=7))
        if outcome == "unsupported":
            changed = replace(right, video_format=replace(right.video_format, encoding="H265"))
        with mock.patch.object(relay, "_build_transcode_generation", side_effect=build), \
             mock.patch.object(RelayCodecs, "register", new=mock.AsyncMock()), \
             mock.patch.object(RelayCodecs, "unregister", new=mock.AsyncMock()):
            try:
                relay.stage_peer_reconfiguration("right", changed)
                if outcome == "unsupported":
                    with pytest.raises(ValueError, match="unsupported"):
                        await relay.async_prepare_peer_generation(left=left, right=changed)
                    assert all(kind == "start" for kind, _side, _worker in events)
                elif outcome == "restore_failure":
                    with pytest.raises(sip_video_relay.VideoTranscodeRestoreError):
                        await relay.async_prepare_peer_generation(left=left, right=changed)
                    assert not alive["left"] and alive["right"] == {old_right}
                elif outcome == "new_failure":
                    with pytest.raises(RuntimeError, match="injected new encoder failure"):
                        await relay.async_prepare_peer_generation(left=left, right=changed)
                    assert relay._transcode.transcoders["left"].target == right.send_format
                else:
                    commit, rollback = await relay.async_prepare_peer_generation(left=left, right=changed)
                    if outcome == "concurrent_peer_update":
                        # The existing UAS path commits an independent source
                        # RTP tuple through this same public peer primitive.
                        newer_left = replace(left, port=41002)
                        relay.reconfigure_peer("left", newer_left)
                    if outcome == "peer_update_before_commit":
                        newer_left = replace(left, port=41002)
                        committing = asyncio.create_task(commit())
                        asyncio.get_running_loop().call_soon(relay.reconfigure_peer, "left", newer_left)
                        with pytest.raises(RuntimeError, match="changed"):
                            await committing
                    elif outcome == "cancel_rollback":
                        cancelling = asyncio.create_task(rollback())
                        await close_entered.wait()
                        cancelling.cancel()
                        allow_close.set()
                        with pytest.raises(asyncio.CancelledError):
                            await cancelling
                    else:
                        await (commit() if outcome == "commit" else rollback())
                    expected = changed if outcome == "commit" else right
                    assert relay.right is expected
                    assert relay._transcode.transcoders["left"].target == expected.send_format
                    if outcome in {"concurrent_peer_update", "peer_update_before_commit"}:
                        assert relay.left is newer_left
                assert peak == {"left": 1, "right": 1}
                assert relay._transcode is original and relay._transcode.transcoders["right"] is old_right
                if outcome not in {"unsupported", "restore_failure"}:
                    replacement = next(worker for kind, side, worker in events
                        if kind == "start" and side == "left" and worker is not old_left)
                    assert events.index(("stop", "left", old_left)) < events.index(("start", "left", replacement))
            finally:
                await relay.stop()
        assert all(not workers for workers in alive.values())
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["preparing", "ready", "cancel"])
async def test_owner_joins_provisional_generation(phase):
    from custom_components.voip_stack.drivers.ws.runtime import BrowserMediaRuntime

    runtime = types.SimpleNamespace(media=BrowserMediaRuntime())
    hass = types.SimpleNamespace()
    left = sip_video_relay.VideoRtpPeer("127.0.0.1", 41000, 41001,
        RtpVideoFormat(payload_type=104, encoding="VP8"))
    right = sip_video_relay.VideoRtpPeer("127.0.0.1", 42000, 42001,
        RtpVideoFormat(payload_type=104, encoding="VP8"))
    changed = sip_video_relay.VideoRtpPeer("127.0.0.1", 42000, 42001,
        RtpVideoFormat(payload_type=26, encoding="JPEG"))
    _released = []
    relay = sip_video_relay.SipVideoRtpRelay(left=left, right=right,
        left_stream=MediaStream(43000), right_stream=MediaStream(43002))
    relay.configure_transcoding(RelayCodecs(hass), "owned-preparation")
    relay.started = True
    relay._maintain_nat = mock.Mock()
    entered, build_release = asyncio.Event(), asyncio.Event()
    close_entered, close_release = asyncio.Event(), asyncio.Event()
    alive, workers = set(), []

    class Worker:
        ready = True
        def __init__(self):
            self.close_calls = 0
            alive.add(self)
            workers.append(self)
        async def async_close(self):
            self.close_calls += 1
            close_entered.set()
            if phase == "cancel":
                await close_release.wait()
            alive.discard(self)

    async def build(_loop, _left, _right, *, directions, **_kwargs):
        generation = sip_video_relay._TranscodeGeneration(set(directions),
            {side: Worker() for side in directions}, {}, {})
        entered.set()
        try:
            if phase != "ready":
                await build_release.wait()
            return generation
        except BaseException:
            # The real builder owns partial resources until it returns them.
            await relay._close_transcode_generation(generation)
            raise

    preparation = stopping = None
    rollback = None
    with mock.patch.object(relay_codecs, "require_runtime_data", return_value=runtime), \
         mock.patch.object(relay, "_build_transcode_generation", side_effect=build):
        try:
            relay.stage_peer_reconfiguration("left", left)
            relay.stage_peer_reconfiguration("right", changed)
            preparation = asyncio.create_task(relay.async_prepare_peer_generation(left=left, right=changed))
            await asyncio.wait_for(entered.wait(), 1)
            assert len(alive) == 2 and len(runtime.media.transcoders) == 1
            if phase == "ready":
                _commit, rollback = await preparation
            if phase == "cancel":
                preparation.cancel()
                await asyncio.wait_for(close_entered.wait(), 1)
            runtime.media.shutdown.set()
            stopping = asyncio.create_task(runtime.media.close_transcoders())
            if phase == "cancel":
                for _ in range(12):
                    await asyncio.sleep(0)
                assert not stopping.done() and runtime.media.transcoders
                preparation.cancel()
                stopping.cancel()
                await asyncio.sleep(0)
                assert alive
                close_release.set()
                build_release.set()
                results = await asyncio.gather(preparation, stopping, return_exceptions=True)
                assert all(isinstance(result, asyncio.CancelledError) for result in results)
            else:
                await asyncio.wait_for(stopping, 1)
            assert not alive and not runtime.media.transcoders
            assert all(task.done() for task in getattr(relay, "_preparation_tasks", ()))
            if rollback is not None:
                await rollback()
            assert all(worker.close_calls == 1 for worker in workers)
            assert not relay.media_stream("left").closed and not relay.media_stream("right").closed
        finally:
            build_release.set()
            close_release.set()
            if preparation is not None:
                result = (await asyncio.gather(preparation, return_exceptions=True))[0]
                if isinstance(result, tuple):
                    await result[1]()
            if stopping is not None:
                await asyncio.gather(stopping, return_exceptions=True)
            await relay.stop()
    assert not alive



def _jpeg_wire_fragment(sequence, timestamp, *, size=(800, 800), offset=0, marker=True, length=32):
    # RFC2435 fixed header, implicit Q50 tables; no production parser is copied.
    payload = (b"\x00" + int(offset).to_bytes(3, "big")
               + bytes((0, 50, (size[0] + 7) // 8, (size[1] + 7) // 8))
               + b"\x11" * length)
    return rtp.build_packet(rtp.RtpPacket(26, sequence, timestamp, 0x11223344, payload, marker))


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel", "bye", "reoffer", "overflow", "coalesce"])
async def test_runtime_jpeg_geometry_preparation_is_owned(outcome):
    bounded = RtpVideoFormat(payload_type=26, encoding="JPEG",
        image_attributes=sdp.parse_imageattr("26 recv [x=[8:8:320],y=[8:8:240]]")[1])
    # The two RTP directions are independent: retain right H264->VP8 while
    # left JPEG->JPEG is activated only by the admitted oversized header.
    left = VideoRtpPeer("127.0.0.1", 41000, 41001,
                       RtpVideoFormat(payload_type=104, encoding="VP8"),
                       local_video_format=RtpVideoFormat(payload_type=26, encoding="JPEG"))
    right = VideoRtpPeer("127.0.0.1", 42000, 42001, bounded,
                        local_video_format=_format(105))
    if outcome == "coalesce":
        left.video_format = bounded
        right.local_video_format = RtpVideoFormat(payload_type=26, encoding="JPEG")
    relay = SipVideoRtpRelay(left=left, right=right, left_stream=MediaStream(43000), right_stream=MediaStream(43002))
    relay.configure_transcoding(RelayCodecs(types.SimpleNamespace(data={})), "runtime-jpeg-owner")
    relay.started, relay._transcode_registered = True, True
    relay._maintain_nat = mock.Mock()
    left_output, right_output = _Transport(), _Transport()
    relay._transports = {("left", False): left_output, ("right", False): right_output}
    _attach(relay)
    entered, release = asyncio.Event(), asyncio.Event()
    workers, builds, alive = [], [], set()

    class Worker:
        ready = True
        def __init__(self, side):
            self.side, self.close_calls, self.received = side, 0, []
            workers.append(self)
            alive.add(self)
        def send_rtp(self, raw):
            self.received.append(raw)
        async def async_close(self):
            self.close_calls += 1
            alive.discard(self)

    retained = Worker("right") if outcome != "coalesce" else None
    retained_transport = _Transport() if retained is not None else None
    relay._transcode = sip_video_relay._TranscodeGeneration(
        {"right"} if retained is not None else set(),
        {"right": retained} if retained is not None else {},
        {("right", False): retained_transport} if retained is not None else {}, {})
    original_identity = (relay.left, relay.right, relay.left_port, relay.right_port)

    async def build(_loop, _left, _right, *, directions=None, **_kwargs):
        selected = (relay.transcode_directions_for(_left, _right)
                    if directions is None else set(directions))
        builds.append(selected)
        generation = sip_video_relay._TranscodeGeneration(
            selected, {side: Worker(side) for side in selected},
            {(side, False): _Transport() for side in selected}, {})
        entered.set()
        try:
            await release.wait()
            if outcome == "failure":
                raise RuntimeError("owned converter startup failed")
            return generation
        except BaseException:
            # A builder retains partial resources until its actual return.
            await relay._close_transcode_generation(generation)
            raise

    with mock.patch.object(relay, "_build_transcode_generation", side_effect=build), \
         mock.patch.object(RelayCodecs, "register", new=mock.AsyncMock()), \
         mock.patch.object(RelayCodecs, "unregister", new=mock.AsyncMock()):
        try:
            # Spoofed hosts and unnegotiated PTs cannot allocate a converter.
            bad = _jpeg_wire_fragment(1, 9000, marker=outcome != "overflow",
                                      size=(400, 704) if outcome == "coalesce" else (800, 800))
            relay.handle_rtp("left", bad, ("198.51.100.77", left.port))
            relay.handle_rtp("left", bytes((bad[0], 27)) + bad[2:], (left.host, left.port))
            assert not builds and relay._jpeg_geometry_task is None
            relay.handle_rtp("left", bad, (left.host, left.port))
            await asyncio.wait_for(entered.wait(), 1)
            task = relay._jpeg_geometry_task
            assert task is not None and task in relay._preparation_tasks
            assert not relay.processing_known_from("left")
            assert not right_output.sent
            if retained is not None:
                assert relay._transcode.transcoders["right"] is retained and retained.close_calls == 0
            if outcome == "coalesce":
                relay.handle_rtp("left", _jpeg_wire_fragment(2, 18000), (left.host, left.port))
                opposite = [
                    _jpeg_wire_fragment(1, 9000, size=(320, 240)),
                    _jpeg_wire_fragment(2, 18000, size=(240, 240)),
                ]
                for raw in opposite:
                    relay.handle_rtp("right", raw, (right.host, right.port))
                assert left_output.sent == [(raw, (left.host, left.port)) for raw in opposite]
                assert relay._jpeg_geometry_task is task
                assert builds == [{"left"}]
            if outcome == "cancel":
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                assert not relay.transcodes_from("left") and not relay.processing_known_from("left")
                assert not right_output.sent
            elif outcome == "bye":
                await relay.stop()
            elif outcome == "reoffer":
                changed = replace(right, video_format=replace(bounded,
                    image_attributes=sdp.parse_imageattr("26 recv [x=[8:8:800],y=[8:8:800]]")[1]))
                relay.stage_peer_reconfiguration("right", changed)
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                assert all(worker.close_calls == 1 for worker in workers if worker.side == "left")
                commit, _rollback = await relay.async_prepare_peer_generation(left=left, right=changed)
                await commit()
                assert relay.right is changed and not relay.transcodes_from("left")
            else:
                if outcome == "overflow":
                    for index in range(2, sip_video_relay._TRANSCODE_STARTUP_MAX_PACKETS + 4):
                        relay.handle_rtp("left", _jpeg_wire_fragment(index, 9000,
                            offset=(index - 1) * 32, marker=False), (left.host, left.port))
                    assert relay._transcode_startup_bytes["left"] <= sip_video_relay._TRANSCODE_STARTUP_MAX_BYTES
                    assert len(relay._transcode_startup_rtp["left"]) <= sip_video_relay._TRANSCODE_STARTUP_MAX_PACKETS
                    assert relay.transcode_startup_dropped > 0
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                if outcome == "failure":
                    assert not relay.transcodes_from("left") and not relay.processing_known_from("left")
                    assert not right_output.sent
                else:
                    assert relay.transcodes_from("left")
                    if outcome != "overflow":
                        assert relay.processing_known_from("left")
                    added = relay._transcode.transcoders["left"]
                    if outcome == "coalesce":
                        assert builds == [{"left"}]
                        assert len([worker for worker in workers if worker.side == "left"]) == 1
                        assert added.close_calls == 0
                    if outcome == "overflow":
                        assert not added.received
                        relay.handle_rtp("left", _jpeg_wire_fragment(100, 9000, offset=999),
                                         (left.host, left.port))
                        assert not added.received
                        fresh = _jpeg_wire_fragment(101, 18000)
                        relay.handle_rtp("left", fresh, (left.host, left.port))
                        assert added.received == [fresh]
                        assert relay.processing_known_from("left")
                    else:
                        old_transport = relay._transcode.transports[("left", False)]
                        stale = sip_video_relay._TranscodedOutputProtocol(relay, "left")
                        stale.connection_made(old_transport)
                        relay.handle_rtp("left", _jpeg_wire_fragment(3, 27000, size=(320, 240)),
                                         (left.host, left.port))
                        shrinking = relay._jpeg_geometry_task
                        assert shrinking is not None
                        await asyncio.gather(shrinking, return_exceptions=True)
                        assert not relay.transcodes_from("left") and added.close_calls == 1
                        count = len(right_output.sent)
                        stale.datagram_received(_jpeg_wire_fragment(4, 27000, size=(240, 240)),
                                                ("127.0.0.1", 9))
                        assert len(right_output.sent) == count
            if outcome != "bye":
                assert relay.started
                if retained is not None:
                    assert relay._transcode.transcoders["right"] is retained
                    assert relay._transcode.transports[("right", False)] is retained_transport
                    assert retained.close_calls == 0 and not retained_transport.closed
                else:
                    assert not relay.transcodes_from("right")
                assert (relay.left, relay.left_port, relay.right_port) == (
                    original_identity[0], original_identity[2], original_identity[3])
        finally:
            release.set()
            await relay.stop()
    assert not alive and all(worker.close_calls == 1 for worker in workers)
    assert not relay._preparation_tasks and relay._jpeg_geometry_task is None
    assert not relay._provisional_transcodes



async def test_compatible_jpeg_fragments_remain_raw_when_reordered():
    import io
    from PIL import Image

    jpeg = RtpVideoFormat(payload_type=26, encoding="JPEG")
    bounded = replace(jpeg,
        image_attributes=sdp.parse_imageattr("26 recv [x=[8:8:320],y=[8:8:240]]")[1])
    left = VideoRtpPeer("127.0.0.1", 41000, 41001, jpeg)
    right = VideoRtpPeer("127.0.0.1", 42000, 42001, bounded)
    relay = SipVideoRtpRelay(left=left, right=right, left_stream=MediaStream(43000), right_stream=MediaStream(43002))
    relay.configure_transcoding(RelayCodecs(types.SimpleNamespace(data={})), "jpeg-compatible-reordering")
    relay.started = True
    relay._maintain_nat = mock.Mock()
    output = _Transport()
    relay._transports = {("right", False): output}
    _attach(relay)
    output_image = io.BytesIO()
    Image.new("RGB", (320, 240), "red").save(output_image, "JPEG", quality=50, optimize=False)
    current = video_rtp.packetize_jpeg(output_image.getvalue(), payload_type=26,
        sequence=100, timestamp=18000, ssrc=0x11223344, max_payload=200)
    old = video_rtp.packetize_jpeg(output_image.getvalue(), payload_type=26,
        sequence=100 - len(current), timestamp=9000, ssrc=0x11223344, max_payload=200)
    assert len(current) >= 2
    packets = [rtp.build_packet(packet)
               for packet in [current[1], current[0], *current[2:], *old]]
    with mock.patch.object(relay, "_build_transcode_generation", new=mock.AsyncMock()) as build:
        try:
            for raw in packets:
                relay.handle_rtp("left", raw, (left.host, left.port))
            assert output.sent == [(raw, (right.host, right.port)) for raw in packets]
            assert relay.forwarded == len(packets) and relay.dropped == 0
            assert not relay.transcoding and relay._jpeg_geometry_task is None
            assert not relay._transcode_startup_rtp["left"]
            build.assert_not_awaited()
        finally:
            await relay.stop()


async def test_direct_multi_payload_relay_tracks_both_sdp_legs_on_real_udp():
    """Each leg owns independent RX/TX PTs, including through a live re-offer."""
    from .sip_peer_sockets import bind_media_pair

    loop = asyncio.get_running_loop()
    host = "127.0.0.1"
    local = [bind_media_pair() for _ in range(2)]
    remote = [bind_media_pair() for _ in range(2)]
    streams = [MediaStream(sock.getsockname()[1], rtp_socket=sock, rtcp_socket=control)
               for sock, control in local]

    def peer(i, tx_h264, tx_vp8, rx_h264, rx_vp8):
        tx, rx = _format(tx_h264), _format(rx_h264)
        return VideoRtpPeer(host, remote[i][0].getsockname()[1], remote[i][1].getsockname()[1],
            tx, local_video_format=rx, recv_formats=(rx, RtpVideoFormat(rx_vp8, encoding="VP8")),
            send_formats=(tx, RtpVideoFormat(tx_vp8, encoding="VP8")))

    left, right = peer(0, 100, 101, 102, 104), peer(1, 110, 116, 105, 117)
    relay = SipVideoRtpRelay(left=left, right=right, left_stream=streams[0], right_stream=streams[1])

    async def send(i, pt, seq, payload, *, marker=True):
        packet = rtp.RtpPacket(pt, seq, 3000 * seq, 0x11223344 + i, payload, marker)
        await loop.sock_sendto(remote[i][0], rtp.build_packet(packet), (host, streams[i].local_port))
        return packet

    async def receive(sock):
        async with asyncio.timeout(1):
            while True:
                data, address = await loop.sock_recvfrom(sock, 2048)
                if not sip_video_relay.is_stun_message(data):
                    return data, address

    async def expect(i, packet, pt):
        data, address = await receive(remote[1-i][0])
        assert address == (host, streams[1-i].local_port)
        assert rtp.parse_packet(data) == replace(packet, payload_type=pt)

    try:
        await relay.start()
        for i, h264, vp8, out_h264, out_vp8 in ((0, 102, 104, 110, 116), (1, 105, 117, 100, 101)):
            # An incomplete FU-A does not change how subsequent PTs map.
            for seq, (pt, output, payload, marker) in enumerate((
                (h264, out_h264, b"\x65first", True),
                (h264, out_h264, b"\x7c\x85start", False),
                (vp8, out_vp8, b"\x10\x00vp8", True),
                (h264, out_h264, b"\x65next", True),
            ), 1):
                packet = await send(i, pt, seq, payload, marker=marker)
                await expect(i, packet, output)
            await send(i, out_vp8, 5, b"\x10\x00wrong-leg")
            await send(i, vp8, 3, b"\x10\x00duplicate")
            await expect(i, await send(i, vp8, 6, b"\x10\x00again"), out_vp8)
            feedback = build_pli(55, 0x11223344 + i)
            await loop.sock_sendto(remote[1-i][1], feedback, (host, streams[1-i].local_port + 1))
            assert (await receive(remote[i][1]))[0] == feedback
        assert relay.forwarded == 10 and relay.dropped == 4 and not relay.transcoding

        # A re-INVITE removes only the remote receive mapping. Its send
        # direction remains active, including RTP staged before commit.
        updated = replace(right, send_formats=())
        relay.stage_peer_reconfiguration("right", updated)
        packet = await send(1, 117, 7, b"\x10\x00staged")
        async with asyncio.timeout(1):
            while not relay._staged_peers["right"].packets:
                await asyncio.sleep(.001)
        commit, _rollback = await relay.async_prepare_peer_generation(left=left, right=updated)
        await commit()
        await expect(1, packet, 101)
        await send(0, 104, 7, b"\x10\x00withdrawn")
        await expect(0, await send(0, 102, 8, b"\x65valid"), 110)
        relay.reconfigure_peer("right", replace(updated, recv_formats=()))
        await send(1, 117, 8, b"\x10\x00withdrawn")
        await expect(1, await send(1, 105, 9, b"\x65valid"), 100)
        assert relay.forwarded == 13 and relay.dropped == 6 and relay.rtcp_forwarded == 2
        await relay.stop()
        assert all(stream.attachment is None and not stream.closed for stream in streams)
    finally:
        await relay.stop()
        await _close_legs(relay)
        for pair in remote:
            for sock in pair:
                sock.close()
    assert all(sock.fileno() < 0 for pair in local for sock in pair)


def test_direct_mapping_rechecks_primary_and_alternatives_on_same_peer():
    left = VideoRtpPeer("127.0.0.1", 41000, 41001, _format(102, profile="428028"))
    right = VideoRtpPeer("127.0.0.1", 42000, 42001, _format(110, profile="42801f"))
    relay = SipVideoRtpRelay(left=left, right=right, left_stream=MediaStream(43000), right_stream=MediaStream(43002))
    right.send_formats = (replace(left.recv_format, payload_type=120),)
    with mock.patch.object(sip_video_relay, "_passthrough_mapping", wraps=sip_video_relay._passthrough_mapping) as choose:
        for _ in range(10):
            assert relay._direct_format("left", left.recv_format, right).payload_type == 120
        assert choose.call_count == 1
        right.send_formats = ()
        with pytest.raises(ValueError):
            relay._direct_format("left", left.recv_format, right)
        right.video_format = _format(110, profile="428028")
        assert relay._direct_format("left", left.recv_format, right).payload_type == 110
        with pytest.raises(ValueError):
            relay._direct_format("left", replace(left.recv_format, packetization_mode=0), right)

@pytest.mark.parametrize("direction,held,received,expected", [
    ("sendonly", False, 0, True), ("sendonly", True, 0, False),
    ("recvonly", False, 0, False), ("inactive", False, 0, False),
    ("sendonly", False, 1, False),
])
async def test_video_relay_reports_only_expected_missing_rtp(direction, held, received, expected, caplog):
    relay = SipVideoRelayLifecycleTests._relay()
    relay.left.video_format = _format(102, direction=direction)
    relay.left.connection_held = held
    relay.right.video_format = _format(110, direction="recvonly")
    relay.left_rx_packets = received
    relay.call_generation = 42
    relay.started = True
    with caplog.at_level(logging.INFO, logger=sip_video_relay.__name__):
        await relay.stop()
        await relay.stop()
    await _close_legs(relay)
    missing = [row for row in caplog.messages if "No incoming RTP accepted" in row]
    assert len(missing) == int(expected)
    if expected:
        assert missing[0].startswith("[042] Video relay ended | No incoming RTP accepted from left (H264)")
