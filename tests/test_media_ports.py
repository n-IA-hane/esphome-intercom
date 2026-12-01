#!/usr/bin/env python3
"""RTP media port allocator tests."""

from __future__ import annotations

import asyncio
import importlib.util
import socket
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _install_ha_fakes() -> None:
    ha = sys.modules.get("homeassistant")
    if ha is not None and not hasattr(ha, "__path__"):
        ha.__path__ = []
    if "homeassistant.core" not in sys.modules:
        ha = types.ModuleType("homeassistant")
        ha.__path__ = []
        core = types.ModuleType("homeassistant.core")
        config_entries = types.ModuleType("homeassistant.config_entries")
        core.HomeAssistant = type("HomeAssistant", (), {})
        config_entries.ConfigEntry = type("ConfigEntry", (), {})
        config_entries.ConfigSubentry = type("ConfigSubentry", (), {})
        sys.modules["homeassistant"] = ha
        sys.modules["homeassistant.core"] = core
        sys.modules["homeassistant.config_entries"] = config_entries
    elif "homeassistant.config_entries" not in sys.modules:
        config_entries = types.ModuleType("homeassistant.config_entries")
        config_entries.ConfigEntry = type("ConfigEntry", (), {})
        config_entries.ConfigSubentry = type("ConfigSubentry", (), {})
        sys.modules["homeassistant.config_entries"] = config_entries


def _load_module(name: str):
    _install_ha_fakes()
    if "custom_components" not in sys.modules:
        root_pkg = types.ModuleType("custom_components")
        root_pkg.__path__ = [str(ROOT / "custom_components")]
        sys.modules["custom_components"] = root_pkg
    if PKG_NAME not in sys.modules:
        pkg = types.ModuleType(PKG_NAME)
        pkg.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = pkg
    full_name = f"{PKG_NAME}.{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(full_name, PKG_DIR / f"{name}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {full_name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


media_ports = _load_module("media_ports")


class FakeHass:
    def __init__(self) -> None:
        self.data = {
            "voip_stack": {
                "transport_config": {
                    "sip_port": 5060,
                    "rtp_port": 40000,
                    "advertise_host": "",
                }
            }
        }
        self.call_artifacts = types.SimpleNamespace(delayed_offer_ports=None)
        self.runtime = types.SimpleNamespace(
            next_rtp_port=0,
            rtp_port_pool={},
            sip=types.SimpleNamespace(
                artifacts_for=lambda _call_id: self.call_artifacts
            ),
        )


class MediaPortPoolTest(unittest.TestCase):
    def setUp(self):
        # This isolated allocator fixture must not replace the runtime getter
        # for every later test merely because pytest imported this module.
        runtime = patch.object(media_ports, "require_runtime_data", lambda hass: hass.runtime)
        runtime.start()
        self.addCleanup(runtime.stop)

    async def _assert_datagram_tos(self, sender, payload, expected_tos):
        """Observe the actual IP header after asyncio adopts the bound FD."""
        source_port = sender.getsockname()[1]
        source_fd = sender.fileno()
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            asyncio.DatagramProtocol, sock=sender,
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
                    receiver.recvmsg, 2048, 256,
                )
                tos = [value[0] for level, kind, value in ancillary
                       if level == socket.IPPROTO_IP and kind == socket.IP_TOS]
                self.assertEqual(packet, payload)
                self.assertEqual(source[1], source_port)
                self.assertEqual(tos, [expected_tos])
                self.assertEqual(
                    adopted.getsockopt(socket.IPPROTO_IP, socket.IP_TOS), expected_tos,
                )
        finally:
            transport.close()
            await asyncio.sleep(0)
        self.assertEqual(sender.fileno(), -1)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", source_port))

    def test_prebound_browser_audio_keeps_ef_on_wire_after_socket_adoption(self):
        payload = bytes.fromhex("80600001000000a000000001") + b"\x00" * 320
        asyncio.run(self._assert_datagram_tos(
            media_ports.bind_sip_rtp_socket(0), payload, 0xB8,
        ))

    def test_prebound_bridge_audio_keeps_ef_on_wire_after_socket_adoption(self):
        payload = bytes.fromhex("80600001000000a000000001") + b"\x00" * 320
        asyncio.run(self._assert_datagram_tos(
            media_ports.bind_sip_audio_socket(0), payload, 0xB8,
        ))

    def test_prebound_qos_failure_closes_socket_before_port_is_advertised(self):
        sock = Mock()
        sock.setsockopt.side_effect = [None, OSError("TOS unavailable")]
        with patch.object(media_ports.socket, "socket", return_value=sock):
            with self.assertRaisesRegex(OSError, "TOS unavailable"):
                media_ports.bind_sip_rtp_socket(40000, ip_tos=0x88)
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
                sockets = media_ports.bind_sip_video_sockets(port)
                break
            except OSError:
                continue
        else:
            self.fail("Could not reserve adjacent RTP/RTCP ports")
        try:
            for sender, payload in zip(sockets, (
                bytes.fromhex("801a00010000000100000001") + b"\x00" * 8,
                bytes.fromhex("80c9000100000001"),
            ), strict=True):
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
                asyncio.run(self._assert_datagram_tos(
                    media_ports.bind_sip_rtp_socket(0, ip_tos=0x88), payload, 0x88,
                ))

    @staticmethod
    def _audio_reservation():
        hass = FakeHass()
        probes = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        try:
            for probe in probes:
                probe.bind(("0.0.0.0", 0))
            ports = tuple(probe.getsockname()[1] for probe in probes)
        finally:
            for probe in probes:
                probe.close()
        hass.runtime.rtp_port_pool = {"used": set(ports)}
        return hass, media_ports.RtpPortReservation(hass, ports)

    def test_audio_prebind_retains_socket_identity_budget_and_exclusive_release(self):
        hass, owner = self._audio_reservation()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as default:
            receive_budget = default.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        try:
            owner.bind_audio_sockets()
            sockets = owner._audio_sockets
            owner.bind_audio_sockets()
            self.assertIs(owner._audio_sockets, sockets)
            paired_ports = tuple(value for port in owner.ports for value in (port, port + 1))
            for sock, port in zip(sockets, paired_ports, strict=True):
                self.assertFalse(sock.getblocking())
                self.assertEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF), receive_budget)
                self.assertEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR), 1)
                self.assertEqual(sock.getsockopt(socket.IPPROTO_IP, socket.IP_TOS), 0xB8)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    with self.assertRaises(OSError):
                        probe.bind(("0.0.0.0", port))
            owner.release()
            owner.release()
            self.assertTrue(all(sock.fileno() < 0 for sock in sockets))
            self.assertFalse(hass.runtime.rtp_port_pool["used"])
            for port in owner.ports:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.bind(("0.0.0.0", port))
        finally:
            owner.release()

    def test_audio_prebind_failure_closes_first_socket_and_releases_pair(self):
        hass, owner = self._audio_reservation()
        opened = []
        binder = media_ports.bind_sip_audio_socket

        def bind(port, **kwargs):
            sock = binder(port, **kwargs)
            opened.append(sock)
            return sock

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
            occupied.bind(("0.0.0.0", owner.ports[1]))
            with patch.object(media_ports, "bind_sip_audio_socket", bind):
                with self.assertRaises(OSError):
                    owner.bind_audio_sockets()
            self.assertEqual(len(opened), 2)
            self.assertTrue(all(sock.fileno() < 0 for sock in opened))
            self.assertTrue(owner.released)
            self.assertFalse(hass.runtime.rtp_port_pool["used"])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("0.0.0.0", owner.ports[0]))

    def test_releasing_unpublished_inventory_preserves_an_independent_lease(self):
        hass, owner = self._audio_reservation()
        owner.bind_audio_sockets()
        sockets = owner._audio_sockets
        ports = owner.ports
        claims = [media_ports.RtpPortLease.acquire(hass, port) for port in ports]
        owner.release()
        self.assertTrue(all(sock.fileno() < 0 for sock in sockets))
        self.assertEqual(hass.runtime.rtp_port_pool["used"], set(ports))
        media_ports.release_sip_rtp_port_pair(hass, ports)
        self.assertEqual(hass.runtime.rtp_port_pool["used"], set(ports))
        for claim in claims:
            claim.release()
        self.assertFalse(hass.runtime.rtp_port_pool["used"])

    def test_released_generation_drops_queued_packets_before_same_port_redial(self):
        hass, first = self._audio_reservation()
        second = None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
            try:
                first.bind_audio_sockets()
                peer.sendto(b"old-generation", ("127.0.0.1", first.ports[0]))
                self.assertEqual(first._audio_sockets[0].recv(4096, socket.MSG_PEEK), b"old-generation")
                old_sockets = first._audio_sockets
                first.release()
                first.release()
                self.assertTrue(all(sock.fileno() < 0 for sock in old_sockets))
                hass.runtime.rtp_port_pool["used"].update(first.ports)
                second = media_ports.RtpPortReservation(hass, first.ports)
                second.bind_audio_sockets()
                with self.assertRaises(BlockingIOError):
                    second._audio_sockets[0].recv(4096)
                peer.sendto(b"current-generation", ("127.0.0.1", second.ports[0]))
                self.assertEqual(second._audio_sockets[0].recv(4096), b"current-generation")
                with self.assertRaises(BlockingIOError):
                    second._audio_sockets[0].recv(4096)
            finally:
                first.release()
                if second is not None:
                    second.release()
                self.assertFalse(hass.runtime.rtp_port_pool["used"])

    def test_partial_audio_handoff_preserves_spare_and_exact_first_datagram(self):
        hass, owner = self._audio_reservation()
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
            self.assertFalse(hass.runtime.rtp_port_pool["used"])

    def test_initial_promotion_keeps_exact_fd_packet_and_pool(self):
        hass, reservation = self._audio_reservation()
        streams = []
        try:
            reservation.bind_audio_sockets()
            sockets = reservation._audio_sockets
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
                peer.sendto(b"before-connect", ("127.0.0.1", reservation.ports[0]))
            streams = [media_ports.acquire_media_stream(hass, port, reservation=reservation)
                       for port in reservation.ports]
            reservation.release()
            self.assertTrue(all(sock.fileno() >= 0 for sock in sockets))
            self.assertEqual(hass.runtime.rtp_port_pool["used"], set(reservation.ports))
            self.assertIs(streams[0].rtp_socket, sockets[0])
            self.assertEqual(streams[0].rtp_socket.recv(4096), b"before-connect")
            self.assertIs(media_ports.acquire_media_stream(hass, streams[0].local_port), streams[0])
            for stream in streams:
                stream.discard_unstarted()
                stream.discard_unstarted()
            self.assertTrue(all(sock.fileno() < 0 for sock in sockets))
            self.assertFalse(hass.runtime.rtp_port_pool["used"])
        finally:
            reservation.release()
            for stream in streams:
                stream.discard_unstarted()

    def test_published_leg_retains_only_its_pair_and_releases_unused_spare(self):
        hass, reservation = self._audio_reservation()
        stream = None
        try:
            reservation.bind_audio_sockets()
            source, spare = reservation.ports
            unused = reservation.audio_socket(spare)
            stream = media_ports.acquire_media_stream(hass, source, reservation=reservation)
            reservation.release()
            self.assertEqual(hass.runtime.rtp_port_pool["used"], {source})
            self.assertGreaterEqual(stream.rtp_socket.fileno(), 0)
            self.assertLess(unused.fileno(), 0)
        finally:
            reservation.release()
            if stream is not None:
                stream.discard_unstarted()

    def test_promoted_rtcp_pair_keeps_exact_fds_and_queued_packet(self):
        hass, staged = self._audio_reservation()
        stream = None
        try:
            staged.bind_audio_sockets()
            keep = staged.ports[1]
            data, control = staged.audio_socket(keep), staged.audio_socket(keep + 1)
            fds = data.fileno(), control.fileno()
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
                peer.sendto(b"queued-control", ("127.0.0.1", keep + 1))
            stream = media_ports.acquire_media_stream(hass, keep, reservation=staged,
                rtp_socket=data, rtcp_socket=control)
            staged.release()
            self.assertEqual((data.fileno(), control.fileno()), fds)
            self.assertIs(stream.rtp_socket, data)
            self.assertIs(stream.rtcp_socket, control)
            self.assertEqual(control.recv(4096), b"queued-control")
            self.assertEqual(hass.runtime.rtp_port_pool["used"], {keep})
        finally:
            if stream is not None:
                stream.discard_unstarted()
            staged.release()
            self.assertFalse(hass.runtime.rtp_port_pool["used"])

    def test_invalid_initial_allocation_keeps_all_existing_ownership(self):
        hass, staged = self._audio_reservation()
        try:
            staged.bind_audio_sockets()
            sockets = staged._audio_sockets
            used = set(hass.runtime.rtp_port_pool["used"])
            with self.assertRaises(RuntimeError):
                media_ports.acquire_media_stream(hass, 39000, reservation=staged)
            self.assertFalse(staged.released)
            self.assertEqual(hass.runtime.rtp_port_pool["used"], used)
            self.assertIs(staged._audio_sockets, sockets)
            self.assertTrue(all(sock.fileno() >= 0 for sock in sockets))
        finally:
            staged.release()

    def test_existing_leg_rejects_replacement_socket_without_mutation(self):
        hass, staged = self._audio_reservation()
        stream = None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as replacement:
            replacement.bind(("127.0.0.1", 0))
            try:
                staged.bind_audio_sockets()
                stream = media_ports.acquire_media_stream(hass, staged.ports[0], reservation=staged)
                original = stream.rtp_socket
                with self.assertRaises(RuntimeError):
                    media_ports.acquire_media_stream(hass, stream.local_port, rtp_socket=replacement)
                self.assertIs(stream.rtp_socket, original)
                self.assertGreaterEqual(original.fileno(), 0)
                self.assertGreaterEqual(replacement.fileno(), 0)
            finally:
                staged.release()
                if stream is not None:
                    stream.discard_unstarted()

    def test_retired_initial_inventory_cannot_release_live_legs_or_new_neighbors(self):
        hass = FakeHass()
        first = media_ports.RtpPortReservation(hass, (40000, 40002))
        second = media_ports.RtpPortReservation(hass, (40004, 40006))
        streams = [media_ports.acquire_media_stream(hass, port, reservation=reservation)
                   for reservation, port in ((first, 40000), (second, 40006))]
        try:
            first.release()
            second.release()
            self.assertEqual(hass.runtime.rtp_port_pool["used"], {40000, 40006})
            neighbor = media_ports.RtpPortReservation(hass, (40002, 40004))
            for stream in streams:
                stream.discard_unstarted()
            first.release()
            second.release()
            self.assertEqual(hass.runtime.rtp_port_pool["used"], {40002, 40004})
            neighbor.release()
            self.assertFalse(hass.runtime.rtp_port_pool["used"])
        finally:
            for stream in streams:
                stream.discard_unstarted()
            first.release()
            second.release()

    def test_released_inventory_cannot_create_new_leg(self):
        hass = FakeHass()
        owner = media_ports.RtpPortReservation(hass, (40000, 40002))
        owner.release()
        with self.assertRaises(RuntimeError):
            media_ports.acquire_media_stream(hass, 40000, reservation=owner)
        self.assertFalse(hass.runtime.rtp_port_pool["used"])

    def test_single_allocator_uses_base_when_available(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            self.assertEqual(media_ports.allocate_sip_rtp_port(hass), 40000)
            self.assertEqual(hass.runtime.next_rtp_port, 40002)

    def test_single_allocator_raises_when_no_port_is_available(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=False):
            with self.assertRaises(RuntimeError):
                media_ports.allocate_sip_rtp_port(hass)

    def test_pair_allocator_wraps_and_reuses_released_ports(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "RTP_RELAY_POOL_WIDTH", 4), patch.object(media_ports, "rtp_port_available", return_value=True):
            self.assertEqual(media_ports.allocate_sip_rtp_port_pair(hass), (40002, 40004))
            with self.assertRaises(RuntimeError):
                media_ports.allocate_sip_rtp_port_pair(hass)
            media_ports.release_sip_rtp_port_pair(hass, (40002, 40004))
            self.assertEqual(media_ports.allocate_sip_rtp_port_pair(hass), (40002, 40004))

    def test_pair_allocator_skips_in_use_and_unavailable_ports(self) -> None:
        hass = FakeHass()

        def available(port: int) -> bool:
            return int(port) not in {40002, 40004}

        with patch.object(media_ports, "rtp_port_available", side_effect=available):
            self.assertEqual(media_ports.allocate_sip_rtp_port_pair(hass), (40006, 40008))

    def test_pair_release_is_idempotent(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            ports = media_ports.allocate_sip_rtp_port_pair(hass)
            media_ports.release_sip_rtp_port_pair(hass, ports)
            media_ports.release_sip_rtp_port_pair(hass, ports)
            self.assertEqual(hass.runtime.rtp_port_pool["used"], set())

    def test_initial_inventory_release_does_not_release_promoted_leg(self):
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = media_ports.RtpPortReservation.allocate(hass)
            self.assertEqual(hass.runtime.rtp_port_pool["used"], set(reservation.ports))
            leg = media_ports.acquire_media_stream(hass, reservation.ports[0], reservation=reservation)
            reservation.release()
            reservation.release()
            self.assertEqual(hass.runtime.rtp_port_pool["used"], {leg.local_port})
            media_ports.release_sip_rtp_port_pair(hass, reservation.ports)
            self.assertEqual(hass.runtime.rtp_port_pool["used"], {leg.local_port})
            leg.discard_unstarted()
            self.assertEqual(hass.runtime.rtp_port_pool["used"], set())

    def test_delayed_offer_reservation_transfers_once(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = media_ports.reserve_delayed_offer_ports(
                hass, hass.runtime.sip, "call-1"
            )
            self.assertIs(hass.call_artifacts.delayed_offer_ports, reservation)
            self.assertIs(
                media_ports.take_delayed_offer_ports(hass.runtime.sip, "call-1"),
                reservation,
            )
            self.assertIsNone(
                media_ports.take_delayed_offer_ports(hass.runtime.sip, "call-1")
            )
            reservation.release()
            self.assertEqual(hass.runtime.rtp_port_pool["used"], set())

    def test_release_media_reservation_releases_runtime_metadata(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = media_ports.RtpPortReservation.allocate(hass)
            item = {"rtp_reservation": reservation}
            self.assertEqual(hass.runtime.rtp_port_pool["used"], set(reservation.ports))
            media_ports.release_media_reservation(item)
            media_ports.release_media_reservation(item)
            self.assertEqual(hass.runtime.rtp_port_pool["used"], set())

    def test_release_media_reservation_releases_separate_video_reservation(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            audio = media_ports.RtpPortReservation.allocate(hass)
            video = media_ports.RtpPortReservation.allocate(hass)
            item = {
                "rtp_reservation": audio,
                "video_rtp_reservation": video,
            }
            media_ports.release_media_reservation(item)
            media_ports.release_media_reservation(item)
            self.assertEqual(
                hass.runtime.rtp_port_pool["used"], set()
            )

    def test_release_video_media_preserves_audio_bridge_ownership(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            audio = media_ports.RtpPortReservation.allocate(hass)
            video = media_ports.RtpPortReservation.allocate(hass)
            rtp_socket = Mock()
            rtcp_socket = Mock()
            item = {
                "rtp_reservation": audio,
                "video_rtp_reservation": video,
                "video_rtp_socket": rtp_socket,
                "video_rtcp_socket": rtcp_socket,
            }

            media_ports.release_video_media_reservation(item)
            media_ports.release_video_media_reservation(item)

            rtp_socket.close.assert_called_once_with()
            rtcp_socket.close.assert_called_once_with()
            self.assertEqual(
                hass.runtime.rtp_port_pool["used"],
                set(audio.ports),
            )
            self.assertIn("rtp_reservation", item)
            self.assertNotIn("video_rtp_reservation", item)
            media_ports.release_media_reservation(item)
            self.assertEqual(
                hass.runtime.rtp_port_pool["used"], set()
            )

    def test_bound_video_socket_is_nonblocking_and_closed_with_reservation(self) -> None:
        hass = FakeHass()
        with patch.object(media_ports, "rtp_port_available", return_value=True):
            reservation = media_ports.RtpPortReservation.allocate(hass)
            sock = media_ports.bind_sip_rtp_socket(0)
            self.assertFalse(sock.getblocking())
            self.assertGreaterEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF), 1024 * 1024)
            rtcp_sock = media_ports.bind_sip_rtp_socket(0)
            item = {
                "rtp_reservation": reservation,
                "video_rtp_socket": sock,
                "video_rtcp_socket": rtcp_sock,
            }
            media_ports.release_media_reservation(item)
            self.assertEqual(sock.fileno(), -1)
            self.assertEqual(rtcp_sock.fileno(), -1)
            self.assertNotIn("video_rtp_socket", item)
            self.assertNotIn("video_rtcp_socket", item)
            self.assertEqual(hass.runtime.rtp_port_pool["used"], set())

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
            rtp_socket, rtcp_socket = media_ports.bind_sip_video_sockets(base)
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
            media_ports,
            "bind_sip_rtp_socket",
            side_effect=[first, OSError("RTCP busy")],
        ):
            with self.assertRaisesRegex(OSError, "RTCP busy"):
                media_ports.bind_sip_video_sockets(40000)
        first.close.assert_called_once_with()
        second.close.assert_not_called()

    def test_video_media_reservation_retries_after_busy_rtcp_port(self) -> None:
        first = Mock(ports=(40002, 40004))
        second = Mock(ports=(40006, 40008))
        rtp_socket = Mock()
        rtcp_socket = Mock()
        with patch.object(
            media_ports.RtpPortReservation,
            "allocate",
            side_effect=[first, second],
        ), patch.object(
            media_ports,
            "bind_sip_video_sockets",
            side_effect=[OSError("RTCP busy"), (rtp_socket, rtcp_socket)],
        ) as bind:
            reservation, bound_rtp, bound_rtcp = media_ports.reserve_sip_video_media(
                FakeHass(), attempts=2
            )

        first.release.assert_called_once_with()
        second.release.assert_not_called()
        self.assertIs(reservation, second)
        self.assertIs(bound_rtp, rtp_socket)
        self.assertIs(bound_rtcp, rtcp_socket)
        self.assertEqual([item.args[0] for item in bind.call_args_list], [40004, 40008])

    def test_failed_new_video_leg_allocation_keeps_existing_leg_pair(self):
        hass, inventory = self._audio_reservation()
        inventory.bind_audio_sockets(ports=(inventory.ports[0],))
        live = media_ports.acquire_media_stream(hass, inventory.ports[0], reservation=inventory)
        inventory.release()
        fds = live.rtp_socket.fileno(), live.rtcp_socket.fileno()
        failed, retry = Mock(ports=(40002, 40004)), Mock(ports=(40006, 40008))
        rtp_socket, rtcp_socket = Mock(), Mock()
        try:
            with patch.object(media_ports.RtpPortReservation, "allocate", side_effect=[failed, retry]), patch.object(
                    media_ports, "bind_sip_video_sockets", side_effect=[OSError("new RTCP busy"),
                    (rtp_socket, rtcp_socket)]):
                reservation, data, control = media_ports.reserve_sip_video_media(hass, attempts=2)
            self.assertIs(reservation, retry)
            self.assertIs(data, rtp_socket)
            self.assertIs(control, rtcp_socket)
            failed.release.assert_called_once_with()
            retry.release.assert_not_called()
            self.assertEqual((live.rtp_socket.fileno(), live.rtcp_socket.fileno()), fds)
            self.assertEqual(hass.runtime.rtp_port_pool["used"], {live.local_port})
        finally:
            live.discard_unstarted()


if __name__ == "__main__":
    unittest.main()
