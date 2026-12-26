#!/usr/bin/env python3
"""RTP media port allocator tests."""

from __future__ import annotations

import asyncio
import socket
import unittest
from unittest.mock import Mock, patch


from custom_components.voip_stack.core.media import ports as media_ports
from custom_components.voip_stack.core.media import sockets as media_sockets
from custom_components.voip_stack.drivers.sip.streams import PermanentMediaStreams
from custom_components.voip_stack.drivers.sip.delayed_offer import (
    reserve_delayed_offer_ports,
    take_delayed_offer_ports,
)
from custom_components.voip_stack.core.utilities.media_reservation import (
    release_media_reservation,
    release_video_media_reservation,
)
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry


class AllocationFixture:
    """Compose the actual pool and permanent stream table without a host."""

    def __init__(self) -> None:
        self.streams = PermanentMediaStreams()
        self.pool = self.streams.pool
        self.bounds = media_ports.RtpPortRange(40002, 40402)


class MediaPortPoolTest(unittest.TestCase):
    async def _assert_datagram_tos(self, sender, payload, expected_tos):
        """Observe the actual IP header after asyncio adopts the bound FD."""
        source_port = sender.getsockname()[1]
        source_fd = sender.fileno()
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            asyncio.DatagramProtocol,
            sock=sender,
        )
        try:
            adopted = transport.get_extra_info("socket")
            self.assertEqual(adopted.fileno(), source_fd)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.setsockopt(socket.IPPROTO_IP, socket.IP_RECVTOS, 1)
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(1)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    with self.assertRaises(OSError):
                        probe.bind(("0.0.0.0", source_port))
                transport.sendto(payload, receiver.getsockname())
                packet, ancillary, _, source = await asyncio.to_thread(
                    receiver.recvmsg,
                    2048,
                    256,
                )
                tos = [
                    value[0]
                    for level, kind, value in ancillary
                    if level == socket.IPPROTO_IP and kind == socket.IP_TOS
                ]
                self.assertEqual(packet, payload)
                self.assertEqual(source[1], source_port)
                self.assertEqual(tos, [expected_tos])
                self.assertEqual(
                    adopted.getsockopt(socket.IPPROTO_IP, socket.IP_TOS),
                    expected_tos,
                )
        finally:
            transport.close()
            await asyncio.sleep(0)
        self.assertEqual(sender.fileno(), -1)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", source_port))

    def test_prebound_browser_audio_keeps_ef_on_wire_after_socket_adoption(self):
        payload = bytes.fromhex("80600001000000a000000001") + b"\x00" * 320
        asyncio.run(
            self._assert_datagram_tos(
                media_sockets.bind_sip_rtp_socket(0),
                payload,
                0xB8,
            )
        )

    def test_prebound_bridge_audio_keeps_ef_on_wire_after_socket_adoption(self):
        payload = bytes.fromhex("80600001000000a000000001") + b"\x00" * 320
        asyncio.run(
            self._assert_datagram_tos(
                media_sockets.bind_sip_audio_socket(0),
                payload,
                0xB8,
            )
        )

    def test_prebound_qos_failure_closes_socket_before_port_is_advertised(self):
        sock = Mock()
        sock.setsockopt.side_effect = [None, OSError("TOS unavailable")]
        with patch.object(media_ports.socket, "socket", return_value=sock):
            with self.assertRaisesRegex(OSError, "TOS unavailable"):
                media_sockets.bind_sip_rtp_socket(40000, ip_tos=0x88)
        sock.bind.assert_not_called()
        sock.close.assert_called_once_with()

    def test_prebound_video_rtp_and_rtcp_keep_af41_on_wire_after_socket_adoption(self):
        for _ in range(32):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            if port >= 65535:
                continue
            try:
                sockets = media_sockets.bind_sip_video_sockets(port)
                break
            except OSError:
                continue
        else:
            self.fail("Could not reserve adjacent RTP/RTCP ports")
        try:
            for sender, payload in zip(
                sockets,
                (
                    bytes.fromhex("801a00010000000100000001") + b"\x00" * 8,
                    bytes.fromhex("80c9000100000001"),
                ),
                strict=True,
            ):
                with self.subTest(port=sender.getsockname()[1]):
                    asyncio.run(self._assert_datagram_tos(sender, payload, 0x88))
        finally:
            for sender in sockets:
                sender.close()

    def test_video_leg_rtp_and_rtcp_keep_the_same_af41_on_wire(self):
        for payload in (
            bytes.fromhex("801a00010000000100000001") + b"\x00" * 8,
            bytes.fromhex("80c9000100000001"),
        ):
            with self.subTest(rtcp=payload[1] == 201):
                asyncio.run(
                    self._assert_datagram_tos(
                        media_sockets.bind_sip_rtp_socket(0, ip_tos=0x88),
                        payload,
                        0x88,
                    )
                )

    @staticmethod
    def _audio_reservation():
        lab = AllocationFixture()
        probes = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        try:
            for probe in probes:
                probe.bind(("0.0.0.0", 0))
            ports = tuple(probe.getsockname()[1] for probe in probes)
        finally:
            for probe in probes:
                probe.close()
        return lab, lab.pool.admit(ports)

    def test_audio_prebind_retains_socket_identity_budget_and_exclusive_release(self):
        lab, owner = self._audio_reservation()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as default:
            receive_budget = default.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        try:
            owner.bind_audio_sockets()
            sockets = owner._audio_sockets
            owner.bind_audio_sockets()
            self.assertIs(owner._audio_sockets, sockets)
            paired_ports = tuple(
                value for port in owner.ports for value in (port, port + 1)
            )
            for sock, port in zip(sockets, paired_ports, strict=True):
                self.assertFalse(sock.getblocking())
                self.assertEqual(
                    sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF), receive_budget
                )
                self.assertEqual(
                    sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR), 1
                )
                self.assertEqual(
                    sock.getsockopt(socket.IPPROTO_IP, socket.IP_TOS), 0xB8
                )
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    with self.assertRaises(OSError):
                        probe.bind(("0.0.0.0", port))
            owner.release()
            owner.release()
            self.assertTrue(all(sock.fileno() < 0 for sock in sockets))
            self.assertFalse(lab.pool.snapshot().used_ports)
            for port in owner.ports:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.bind(("0.0.0.0", port))
        finally:
            owner.release()

    def test_audio_prebind_failure_closes_first_socket_and_releases_pair(self):
        lab, owner = self._audio_reservation()
        opened = []
        binder = media_sockets.bind_sip_audio_socket

        def bind(port, **kwargs):
            sock = binder(port, **kwargs)
            opened.append(sock)
            return sock

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
            occupied.bind(("0.0.0.0", owner.ports[1]))
            with patch.object(media_sockets, "bind_sip_audio_socket", bind):
                with self.assertRaises(OSError):
                    owner.bind_audio_sockets()
            self.assertEqual(len(opened), 2)
            self.assertTrue(all(sock.fileno() < 0 for sock in opened))
            self.assertTrue(owner.released)
            self.assertFalse(lab.pool.snapshot().used_ports)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("0.0.0.0", owner.ports[0]))

    def test_releasing_unpublished_inventory_preserves_an_independent_lease(self):
        lab, owner = self._audio_reservation()
        owner.bind_audio_sockets()
        sockets = owner._audio_sockets
        ports = owner.ports
        claims = [lab.pool.retain(port) for port in ports]
        owner.release()
        self.assertTrue(all(sock.fileno() < 0 for sock in sockets))
        self.assertEqual(lab.pool.snapshot().used_ports, set(ports))
        owner.release()
        self.assertEqual(lab.pool.snapshot().used_ports, set(ports))
        for claim in claims:
            claim.release()
        self.assertFalse(lab.pool.snapshot().used_ports)

    def test_released_generation_drops_queued_packets_before_same_port_redial(self):
        lab, first = self._audio_reservation()
        second = None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
            try:
                first.bind_audio_sockets()
                peer.sendto(b"old-generation", ("127.0.0.1", first.ports[0]))
                self.assertEqual(
                    first._audio_sockets[0].recv(4096, socket.MSG_PEEK),
                    b"old-generation",
                )
                old_sockets = first._audio_sockets
                first.release()
                first.release()
                self.assertTrue(all(sock.fileno() < 0 for sock in old_sockets))
                second = lab.pool.admit(first.ports)
                second.bind_audio_sockets()
                with self.assertRaises(BlockingIOError):
                    second._audio_sockets[0].recv(4096)
                peer.sendto(b"current-generation", ("127.0.0.1", second.ports[0]))
                self.assertEqual(
                    second._audio_sockets[0].recv(4096), b"current-generation"
                )
                with self.assertRaises(BlockingIOError):
                    second._audio_sockets[0].recv(4096)
            finally:
                first.release()
                if second is not None:
                    second.release()
                self.assertFalse(lab.pool.snapshot().used_ports)

    def test_partial_audio_handoff_preserves_spare_and_exact_first_datagram(self):
        lab, owner = self._audio_reservation()
        taken = None
        try:
            owner.bind_audio_sockets(ports=(owner.ports[0],))
            source = owner.audio_socket(owner.ports[0])
            source_fd = source.fileno()
            owner.bind_audio_sockets()
            self.assertIs(owner.audio_socket(owner.ports[0]), source)
            self.assertEqual(source.fileno(), source_fd)
            spare = owner.audio_socket(owner.ports[1])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
                peer.sendto(b"first-owned-datagram", ("127.0.0.1", owner.ports[0]))
            taken = owner.take_audio_socket(owner.ports[0])
            self.assertIs(taken, source)
            self.assertEqual(taken.recv(4096), b"first-owned-datagram")
            with self.assertRaises(BlockingIOError):
                taken.recv(4096)
            self.assertIs(owner.audio_socket(owner.ports[1]), spare)
            owner.release()
            self.assertLess(spare.fileno(), 0)
            self.assertEqual(taken.fileno(), source_fd)
        finally:
            if taken is not None:
                taken.close()
            owner.release()
            self.assertFalse(lab.pool.snapshot().used_ports)

    def test_initial_promotion_keeps_exact_fd_packet_and_pool(self):
        lab, reservation = self._audio_reservation()
        streams = []
        try:
            reservation.bind_audio_sockets()
            sockets = reservation._audio_sockets
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
                peer.sendto(b"before-connect", ("127.0.0.1", reservation.ports[0]))
            streams = [
                lab.streams.acquire(port, reservation=reservation)
                for port in reservation.ports
            ]
            reservation.release()
            self.assertTrue(all(sock.fileno() >= 0 for sock in sockets))
            self.assertEqual(lab.pool.snapshot().used_ports, set(reservation.ports))
            self.assertIs(streams[0].rtp_socket, sockets[0])
            self.assertEqual(streams[0].rtp_socket.recv(4096), b"before-connect")
            self.assertIs(lab.streams.acquire(streams[0].local_port), streams[0])
            for stream in streams:
                stream.discard_unstarted()
                stream.discard_unstarted()
            self.assertTrue(all(sock.fileno() < 0 for sock in sockets))
            self.assertFalse(lab.pool.snapshot().used_ports)
        finally:
            reservation.release()
            for stream in streams:
                stream.discard_unstarted()

    def test_published_leg_retains_only_its_pair_and_releases_unused_spare(self):
        lab, reservation = self._audio_reservation()
        stream = None
        try:
            reservation.bind_audio_sockets()
            source, spare = reservation.ports
            unused = reservation.audio_socket(spare)
            stream = lab.streams.acquire(source, reservation=reservation)
            reservation.release()
            self.assertEqual(lab.pool.snapshot().used_ports, {source})
            self.assertGreaterEqual(stream.rtp_socket.fileno(), 0)
            self.assertLess(unused.fileno(), 0)
        finally:
            reservation.release()
            if stream is not None:
                stream.discard_unstarted()

    def test_promoted_rtcp_pair_keeps_exact_fds_and_queued_packet(self):
        lab, staged = self._audio_reservation()
        stream = None
        try:
            staged.bind_audio_sockets()
            keep = staged.ports[1]
            data, control = staged.audio_socket(keep), staged.audio_socket(keep + 1)
            fds = data.fileno(), control.fileno()
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
                peer.sendto(b"queued-control", ("127.0.0.1", keep + 1))
            stream = lab.streams.acquire(
                keep, reservation=staged, rtp_socket=data, rtcp_socket=control
            )
            staged.release()
            self.assertEqual((data.fileno(), control.fileno()), fds)
            self.assertIs(stream.rtp_socket, data)
            self.assertIs(stream.rtcp_socket, control)
            self.assertEqual(control.recv(4096), b"queued-control")
            self.assertEqual(lab.pool.snapshot().used_ports, {keep})
        finally:
            if stream is not None:
                stream.discard_unstarted()
            staged.release()
            self.assertFalse(lab.pool.snapshot().used_ports)

    def test_invalid_initial_allocation_keeps_all_existing_ownership(self):
        lab, staged = self._audio_reservation()
        try:
            staged.bind_audio_sockets()
            sockets = staged._audio_sockets
            used = set(lab.pool.snapshot().used_ports)
            with self.assertRaises(RuntimeError):
                lab.streams.acquire(39000, reservation=staged)
            self.assertFalse(staged.released)
            self.assertEqual(lab.pool.snapshot().used_ports, used)
            self.assertIs(staged._audio_sockets, sockets)
            self.assertTrue(all(sock.fileno() >= 0 for sock in sockets))
        finally:
            staged.release()

    def test_existing_leg_rejects_replacement_socket_without_mutation(self):
        lab, staged = self._audio_reservation()
        stream = None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as replacement:
            replacement.bind(("127.0.0.1", 0))
            try:
                staged.bind_audio_sockets()
                stream = lab.streams.acquire(staged.ports[0], reservation=staged)
                original = stream.rtp_socket
                with self.assertRaises(RuntimeError):
                    lab.streams.acquire(stream.local_port, rtp_socket=replacement)
                self.assertIs(stream.rtp_socket, original)
                self.assertGreaterEqual(original.fileno(), 0)
                self.assertGreaterEqual(replacement.fileno(), 0)
            finally:
                staged.release()
                if stream is not None:
                    stream.discard_unstarted()

    def test_retired_initial_inventory_cannot_release_live_legs_or_new_neighbors(self):
        lab = AllocationFixture()
        first = lab.pool.admit((40000, 40002))
        second = lab.pool.admit((40004, 40006))
        streams = [
            lab.streams.acquire(port, reservation=reservation)
            for reservation, port in ((first, 40000), (second, 40006))
        ]
        try:
            first.release()
            second.release()
            self.assertEqual(lab.pool.snapshot().used_ports, {40000, 40006})
            neighbor = lab.pool.admit((40002, 40004))
            for stream in streams:
                stream.discard_unstarted()
            first.release()
            second.release()
            self.assertEqual(lab.pool.snapshot().used_ports, {40002, 40004})
            neighbor.release()
            self.assertFalse(lab.pool.snapshot().used_ports)
        finally:
            for stream in streams:
                stream.discard_unstarted()
            first.release()
            second.release()

    def test_released_inventory_cannot_create_new_leg(self):
        lab = AllocationFixture()
        owner = lab.pool.admit((40000, 40002))
        owner.release()
        with self.assertRaises(RuntimeError):
            lab.streams.acquire(40000, reservation=owner)
        self.assertFalse(lab.pool.snapshot().used_ports)

    def test_single_media_allocation_reserves_from_the_shared_relay_pool(self) -> None:
        lab = AllocationFixture()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = lab.pool.reserve(lab.bounds, count=1)
            self.assertEqual(reservation.ports, (40002,))
            self.assertEqual(lab.pool.snapshot().used_ports, {40002})
            self.assertEqual(lab.pool.snapshot().next_port, 40004)
            reservation.release()
            self.assertFalse(lab.pool.snapshot().used_ports)

    def test_single_allocator_raises_when_no_port_is_available(self) -> None:
        lab = AllocationFixture()
        with patch.object(media_ports, "rtp_port_available", return_value=False):
            with self.assertRaises(RuntimeError):
                lab.pool.reserve(lab.bounds, count=1)

    def test_pair_allocator_wraps_and_reuses_released_ports(self) -> None:
        lab = AllocationFixture()
        bounds = media_ports.RtpPortRange(40002, 40006)
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            first = lab.pool.reserve(bounds)
            self.assertEqual(first.ports, (40002, 40004))
            with self.assertRaises(RuntimeError):
                lab.pool.reserve(bounds)
            first.release()
            replacement = lab.pool.reserve(bounds)
            self.assertEqual(replacement.ports, (40002, 40004))
            replacement.release()

    def test_pair_allocator_skips_in_use_and_unavailable_ports(self) -> None:
        lab = AllocationFixture()

        def available(port: int) -> bool:
            return int(port) not in {40002, 40004}

        with patch.object(media_ports, "rtp_port_available", side_effect=available):
            reservation = lab.pool.reserve(lab.bounds)
            self.assertEqual(reservation.ports, (40006, 40008))
            reservation.release()

    def test_pair_release_is_idempotent(self) -> None:
        lab = AllocationFixture()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = lab.pool.reserve(lab.bounds)
            reservation.release()
            reservation.release()
            self.assertEqual(lab.pool.snapshot().used_ports, set())

    def test_initial_inventory_release_does_not_release_promoted_leg(self):
        lab = AllocationFixture()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = lab.pool.reserve(lab.bounds)
            self.assertEqual(lab.pool.snapshot().used_ports, set(reservation.ports))
            leg = lab.streams.acquire(reservation.ports[0], reservation=reservation)
            reservation.release()
            reservation.release()
            self.assertEqual(lab.pool.snapshot().used_ports, {leg.local_port})
            reservation.release()
            self.assertEqual(lab.pool.snapshot().used_ports, {leg.local_port})
            leg.discard_unstarted()
            self.assertEqual(lab.pool.snapshot().used_ports, set())

    def test_delayed_offer_reservation_transfers_once(self) -> None:
        lab = AllocationFixture()
        registry = CallRegistry(allow_dark_sessions=True)
        session = registry.upsert("call-1", state="ringing", owner="router")
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = reserve_delayed_offer_ports(
                lab.pool, lab.bounds, registry, session.call_id
            )
            self.assertIs(session.artifacts.delayed_offer_ports, reservation)
            self.assertIs(
                take_delayed_offer_ports(registry, session.call_id),
                reservation,
            )
            self.assertIsNone(take_delayed_offer_ports(registry, session.call_id))
            reservation.release()
            self.assertEqual(lab.pool.snapshot().used_ports, set())

    def test_release_media_reservation_releases_runtime_metadata(self) -> None:
        lab = AllocationFixture()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = lab.pool.reserve(lab.bounds)
            item = {"rtp_reservation": reservation}
            self.assertEqual(lab.pool.snapshot().used_ports, set(reservation.ports))
            release_media_reservation(item)
            release_media_reservation(item)
            self.assertEqual(lab.pool.snapshot().used_ports, set())

    def test_release_media_reservation_releases_separate_video_reservation(
        self,
    ) -> None:
        lab = AllocationFixture()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            audio = lab.pool.reserve(lab.bounds)
            video = lab.pool.reserve(lab.bounds)
            item = {
                "rtp_reservation": audio,
                "video_rtp_reservation": video,
            }
            release_media_reservation(item)
            release_media_reservation(item)
            self.assertEqual(lab.pool.snapshot().used_ports, set())

    def test_release_video_media_preserves_audio_bridge_ownership(self) -> None:
        lab = AllocationFixture()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            audio = lab.pool.reserve(lab.bounds)
            video = lab.pool.reserve(lab.bounds)
            rtp_socket = Mock()
            rtcp_socket = Mock()
            item = {
                "rtp_reservation": audio,
                "video_rtp_reservation": video,
                "video_rtp_socket": rtp_socket,
                "video_rtcp_socket": rtcp_socket,
            }

            release_video_media_reservation(item)
            release_video_media_reservation(item)

            rtp_socket.close.assert_called_once_with()
            rtcp_socket.close.assert_called_once_with()
            self.assertEqual(
                lab.pool.snapshot().used_ports,
                set(audio.ports),
            )
            self.assertIn("rtp_reservation", item)
            self.assertNotIn("video_rtp_reservation", item)
            release_media_reservation(item)
            self.assertEqual(lab.pool.snapshot().used_ports, set())

    def test_bound_video_socket_is_nonblocking_and_closed_with_reservation(
        self,
    ) -> None:
        lab = AllocationFixture()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = lab.pool.reserve(lab.bounds)
            sock = media_sockets.bind_sip_rtp_socket(0)
            self.assertFalse(sock.getblocking())
            self.assertGreaterEqual(
                sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF), 1024 * 1024
            )
            rtcp_sock = media_sockets.bind_sip_rtp_socket(0)
            item = {
                "rtp_reservation": reservation,
                "video_rtp_socket": sock,
                "video_rtcp_socket": rtcp_sock,
            }
            release_media_reservation(item)
            self.assertEqual(sock.fileno(), -1)
            self.assertEqual(rtcp_sock.fileno(), -1)
            self.assertNotIn("video_rtp_socket", item)
            self.assertNotIn("video_rtcp_socket", item)
            self.assertEqual(lab.pool.snapshot().used_ports, set())

    def test_bind_video_sockets_reserves_adjacent_rtp_and_rtcp_ports(self) -> None:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.bind(("127.0.0.1", 0))
            base = int(probe.getsockname()[1])
        finally:
            probe.close()
        if base >= 65535:
            self.skipTest("no adjacent UDP port available")

        rtp_socket = rtcp_socket = None
        try:
            rtp_socket, rtcp_socket = media_sockets.bind_sip_video_sockets(base)
            self.assertEqual(rtp_socket.getsockname()[1], base)
            self.assertEqual(rtcp_socket.getsockname()[1], base + 1)
            self.assertFalse(rtp_socket.getblocking())
            self.assertFalse(rtcp_socket.getblocking())
        except OSError:
            self.skipTest("adjacent UDP port became unavailable")
        finally:
            if rtp_socket is not None:
                rtp_socket.close()
            if rtcp_socket is not None:
                rtcp_socket.close()

    def test_bind_video_sockets_closes_rtp_when_rtcp_bind_fails(self) -> None:
        first = Mock()
        second = Mock()
        with patch.object(
            media_sockets,
            "bind_sip_rtp_socket",
            side_effect=[first, OSError("RTCP busy")],
        ):
            with self.assertRaisesRegex(OSError, "RTCP busy"):
                media_sockets.bind_sip_video_sockets(40000)
        first.close.assert_called_once_with()
        second.close.assert_not_called()

    def test_video_media_reservation_retries_after_busy_rtcp_port(self) -> None:
        first = Mock(ports=(40002, 40004))
        second = Mock(ports=(40006, 40008))
        rtp_socket = Mock()
        rtcp_socket = Mock()
        lab = AllocationFixture()
        with (
            patch.object(
                lab.pool,
                "reserve",
                side_effect=[first, second],
            ),
            patch.object(
                media_sockets,
                "bind_sip_video_sockets",
                side_effect=[OSError("RTCP busy"), (rtp_socket, rtcp_socket)],
            ) as bind,
        ):
            reservation, bound_rtp, bound_rtcp = lab.pool.reserve_video(
                lab.bounds, attempts=2
            )

        first.release.assert_called_once_with()
        second.release.assert_not_called()
        self.assertIs(reservation, second)
        self.assertIs(bound_rtp, rtp_socket)
        self.assertIs(bound_rtcp, rtcp_socket)
        self.assertEqual([item.args[0] for item in bind.call_args_list], [40004, 40008])

    def test_failed_new_video_leg_allocation_keeps_existing_leg_pair(self):
        lab, inventory = self._audio_reservation()
        inventory.bind_audio_sockets(ports=(inventory.ports[0],))
        live = lab.streams.acquire(inventory.ports[0], reservation=inventory)
        inventory.release()
        fds = live.rtp_socket.fileno(), live.rtcp_socket.fileno()
        failed, retry = Mock(ports=(40002, 40004)), Mock(ports=(40006, 40008))
        rtp_socket, rtcp_socket = Mock(), Mock()
        try:
            with (
                patch.object(lab.pool, "reserve", side_effect=[failed, retry]),
                patch.object(
                    media_sockets,
                    "bind_sip_video_sockets",
                    side_effect=[OSError("new RTCP busy"), (rtp_socket, rtcp_socket)],
                ),
            ):
                reservation, data, control = lab.pool.reserve_video(
                    lab.bounds, attempts=2
                )
            self.assertIs(reservation, retry)
            self.assertIs(data, rtp_socket)
            self.assertIs(control, rtcp_socket)
            failed.release.assert_called_once_with()
            retry.release.assert_not_called()
            self.assertEqual((live.rtp_socket.fileno(), live.rtcp_socket.fileno()), fds)
            self.assertEqual(lab.pool.snapshot().used_ports, {live.local_port})
        finally:
            live.discard_unstarted()


@unittest.skipUnless(socket.has_dualstack_ipv6(), "Dual-stack UDP requires IPv6")
class DualStackMediaTest(unittest.IsolatedAsyncioTestCase):
    async def test_reserved_audio_and_video_exchange_both_families_on_same_pair(self):
        streams = PermanentMediaStreams(dual_stack=True)
        bounds = media_ports.RtpPortRange(42800, 43000)
        reservation, video, control = streams.pool.reserve_video(bounds)
        self.addCleanup(reservation.release)
        audio_port, video_port = reservation.ports
        reservation.bind_audio_sockets(ports=(audio_port,))
        for port, rtp_sock, rtcp_sock, qos in (
            (video_port, video, control, 0x88),
            (audio_port, reservation.audio_socket(audio_port),
             reservation.audio_socket(audio_port + 1), 0xB8),
        ):
            stream = streams.acquire(port, reservation=reservation,
                                     rtp_socket=rtp_sock, rtcp_socket=rtcp_sock)
            self.addAsyncCleanup(stream.close)
            events = asyncio.Queue()
            stream.prepare_consumer(
                self, lambda data, peer: events.put_nowait(("rtp", data, peer)),
                lambda data, peer: events.put_nowait(("rtcp", data, peer)),
            ).commit()
            await stream.start()
            for channel, sock, send in (("rtp", rtp_sock, stream.send_rtp),
                                        ("rtcp", rtcp_sock, stream.send_rtcp)):
                self.assertEqual(sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_TCLASS), qos)
                self.assertEqual(sock.getsockopt(socket.IPPROTO_IP, socket.IP_TOS), qos)
                for family, host in ((socket.AF_INET6, "::1"), (socket.AF_INET, "127.0.0.1")):
                    with socket.socket(family, socket.SOCK_DGRAM) as peer:
                        peer.setblocking(False)
                        peer.bind((host, 0))
                        local = (host, sock.getsockname()[1])
                        remote = peer.getsockname()[:2]
                        peer.sendto(b"in", local)
                        self.assertEqual(await asyncio.wait_for(events.get(), 1),
                                         (channel, b"in", remote))
                        self.assertTrue(send(b"out", remote))
                        data, source = await asyncio.wait_for(
                            asyncio.get_running_loop().sock_recvfrom(peer, 256), 1)
                        self.assertEqual((data, source[:2]), (b"out", local))
            await stream.close()
        reservation.release()
        self.assertFalse(streams.pool.snapshot().used_ports)
        self.assertFalse(streams.snapshot())

    async def test_ipv6_only_port_conflict_is_skipped_before_advertising(self):
        streams = PermanentMediaStreams(dual_stack=True)
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as busy:
            busy.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            busy.bind(("::1", 0))
            base = busy.getsockname()[1] & ~1
            self.assertFalse(media_ports.rtp_port_available(base, dual_stack=True))
            reservation = streams.pool.reserve(media_ports.RtpPortRange(base, base + 64), count=1)
            self.addCleanup(reservation.release)
            self.assertNotEqual(reservation.ports, (base,))
            stream = streams.acquire(reservation.ports[0], reservation=reservation)
            self.addAsyncCleanup(stream.close)
            await stream.start()
            self.assertEqual(stream.rtp_socket.family, socket.AF_INET6)
            self.assertEqual(stream.rtcp_socket.family, socket.AF_INET6)


if __name__ == "__main__":
    unittest.main()
