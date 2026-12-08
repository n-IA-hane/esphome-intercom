"""Standards-based DTMF translation at the SIP RTP bridge boundary."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from dataclasses import replace

from .permanent_media_support import close_relay, make_memory_relay


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"
CORE_MODULES = {"audio_format", "rtp"}


def _load(name: str):
    if "custom_components" not in sys.modules:
        package = types.ModuleType("custom_components")
        package.__path__ = [str(ROOT / "custom_components")]
        sys.modules["custom_components"] = package
    if PKG_NAME not in sys.modules:
        package = types.ModuleType(PKG_NAME)
        package.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = package
    is_core = name in CORE_MODULES
    if is_core and f"{PKG_NAME}.core" not in sys.modules:
        core_pkg = types.ModuleType(f"{PKG_NAME}.core")
        core_pkg.__path__ = [str(PKG_DIR / "core")]
        sys.modules[f"{PKG_NAME}.core"] = core_pkg
    full_name = f"{PKG_NAME}.{'core.' if is_core else ''}{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    path = PKG_DIR / ("core" if is_core else "") / Path(*name.split(".")).with_suffix(".py")
    spec = importlib.util.spec_from_file_location(full_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


audio_format = _load("audio_format")
rtp = _load("rtp")
dtmf = _load("core.dtmf")
sip_rtp_bridge = _load("drivers.sip.sip_rtp_bridge")


class AudioRtpSenderStateTest(unittest.TestCase):
    def test_source_identity_and_clock_are_mutable_across_handoffs(self) -> None:
        source = rtp.AudioRtpSenderState.create(ssrc=0x12345678)
        source.sequence = rtp.next_sequence(0xFFFF)
        source.timestamp = rtp.next_timestamp(0xFFFFFF00, 256)

        self.assertEqual(source.ssrc, 0x12345678)
        self.assertEqual(source.sequence, 0)
        self.assertEqual(source.timestamp, 0)


class _Transport:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.closed = False

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sent.append((data, addr))

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed


class SipRtpDtmfTest(unittest.IsolatedAsyncioTestCase):
    async def test_delayed_first_info_digit_uses_separate_inter_digit_timeout(
        self,
    ) -> None:
        from .support.module_loader import load_voip_stack_module
        runtime = load_voip_stack_module('pbx.runtime.registry')
        keypad = load_voip_stack_module('pbx.call.dtmf')
        registry = runtime.CallRegistry(allow_dark_sessions=True)
        session = registry.upsert("input", state="ringing")
        application = types.SimpleNamespace(session=session)
        session.control.bind_application(application)
        acquisition = session.dtmf_input.acquire(application, source=keypad.DtmfSource.CALLER)
        result = asyncio.create_task(acquisition.collect(keypad.DigitPolicy(
            maximum=32, first_digit_timeout=.3, inter_digit_timeout=.03, complete_on_pause=True)))

        # Model the caller listening to an IVR prompt. This is deliberately
        # later than the inter-digit timeout and would fail with the former
        # single deadline started at INVITE time.
        await asyncio.sleep(0.15)
        for digit in "1666":
            session.dtmf_input.feed(digit, source=keypad.DtmfSource.CALLER, application=application)
            await asyncio.sleep(0.005)

        self.assertEqual(await result, keypad.DigitCollection("1666", keypad.DigitCompletion.PAUSE))
        acquisition.close()

    def _relay(
        self,
        *,
        audio_rate: int = 8000,
        events: frozenset[int] = frozenset(range(16)),
    ):
        audio = audio_format.AudioFormat(audio_rate, "s16le", 1, 20)
        left = sip_rtp_bridge.RtpPeer(
            "192.0.2.10",
            40000,
            96,
            audio,
            dtmf_payload_type=101,
            dtmf_clock_rate=8000,
        )
        right = sip_rtp_bridge.RtpPeer(
            "192.0.2.20",
            41000,
            97,
            audio,
            dtmf_payload_type=110,
            dtmf_clock_rate=8000,
            dtmf_events=events,
            sequence=100,
            timestamp=1000,
            ssrc=0x1111,
            dtmf_sequence=200,
            dtmf_timestamp=2000,
            dtmf_ssrc=0x2222,
        )
        return make_memory_relay(left, right, transports=(_Transport(), _Transport()))

    async def test_legacy_info_ingress_originates_negotiated_rfc4733(self) -> None:
        relay = self._relay()
        self.assertTrue(relay.relay_dtmf("left", "5", duration_ms=40))
        await asyncio.sleep(0.16)

        transport = relay.right_transport
        assert isinstance(transport, _Transport)
        packets = [rtp.parse_packet(raw) for raw, _addr in transport.sent]
        self.assertEqual(len(packets), 4)
        self.assertEqual({packet.payload_type for packet in packets}, {110})
        self.assertEqual({packet.ssrc for packet in packets}, {0x1111})
        self.assertEqual([packet.sequence for packet in packets], list(range(100, 104)))
        self.assertEqual({packet.timestamp for packet in packets}, {1000})
        self.assertTrue(packets[0].marker)
        self.assertEqual(sum(bool(packet.payload[1] & 0x80) for packet in packets), 3)
        self.assertEqual(relay.right_dtmf_tx_events, 1)
        await close_relay(relay)

    async def test_destination_fmtp_restriction_is_enforced(self) -> None:
        relay = self._relay(events=frozenset({1}))
        self.assertFalse(relay.relay_dtmf("left", "2"))
        self.assertEqual(relay._dtmf_tasks, set())
        await close_relay(relay)

    async def test_missing_rfc4733_schedules_dialog_fallback(self) -> None:
        relay = self._relay()
        relay.right_media.prepare_media_update(replace(relay.right_media.contract,
            dtmf_payload_type=None, recv_dtmf_formats=(), send_dtmf_formats=(),
            dtmf_direction=None)).commit()
        fallback: list[tuple[str, str]] = []

        async def send_info(side: str, digit: str, _duration_ms: int) -> bool:
            fallback.append((side, digit))
            return True

        relay.on_dtmf_fallback = send_info
        self.assertFalse(relay.relay_dtmf("left", "0"))
        await asyncio.sleep(0)
        self.assertEqual(fallback, [("left", "0")])
        await close_relay(relay)

    async def test_outbound_event_uses_answer_payload_not_receive_payload(self) -> None:
        relay = self._relay()
        outgoing = sip_rtp_bridge.RtpDtmfFormat(121, 16000, frozenset({5}))
        relay.right_media.prepare_media_update(replace(relay.right_media.contract,
            send_dtmf_formats=(outgoing,), dtmf_direction=replace(
                relay.right_media.contract.dtmf_direction, send=outgoing))).commit()

        self.assertTrue(relay.relay_dtmf("left", "5", duration_ms=40))
        await asyncio.sleep(0.16)

        transport = relay.right_transport
        assert isinstance(transport, _Transport)
        packets = [rtp.parse_packet(raw) for raw, _addr in transport.sent]
        self.assertEqual({packet.payload_type for packet in packets}, {121})
        self.assertEqual(relay.right.dtmf_payload_type, 110)
        await close_relay(relay)

    async def test_different_clock_uses_a_separate_rtp_source(self) -> None:
        relay = self._relay(audio_rate=16000)
        incoming = rtp.build_packet(
            rtp.RtpPacket(
                payload_type=101,
                sequence=1,
                timestamp=800,
                ssrc=0x3333,
                payload=bytes((3, 0, 0, 80)),
                marker=True,
            )
        )
        relay.left_media.stream.receive(incoming, ("192.0.2.10", 40000))
        await asyncio.sleep(0)

        transport = relay.right_transport
        assert isinstance(transport, _Transport)
        generated = rtp.parse_packet(transport.sent[0][0])
        self.assertEqual(generated.payload_type, 110)
        self.assertEqual(generated.ssrc, 0x2222)
        self.assertEqual(generated.sequence, 200)
        self.assertIsNone(relay.left.rx_ssrc)
        await close_relay(relay)


if __name__ == "__main__":
    unittest.main()
