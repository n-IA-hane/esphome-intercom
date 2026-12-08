"""Behavioral tests for outbound dial-attempt resource ownership."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import types
import unittest


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _load_outbound_attempts():
    full_name = f"{PKG_NAME}.drivers.sip.outbound_attempts"
    dependency_names = (
        "custom_components",
        PKG_NAME,
        f"{PKG_NAME}.drivers.sip.session_cleanup",
        f"{PKG_NAME}.drivers.sip.sip_client",
        f"{PKG_NAME}.drivers.sip.sip_video_relay",
        full_name,
    )
    missing = object()
    previous = {name: sys.modules.get(name, missing) for name in dependency_names}
    try:
        if "custom_components" not in sys.modules:
            root_package = types.ModuleType("custom_components")
            root_package.__path__ = [str(ROOT / "custom_components")]
            sys.modules["custom_components"] = root_package
        if PKG_NAME not in sys.modules:
            package = types.ModuleType(PKG_NAME)
            package.__path__ = [str(PKG_DIR)]
            sys.modules[PKG_NAME] = package

        cleanup = types.ModuleType(f"{PKG_NAME}.drivers.sip.session_cleanup")
        cleanup.async_cleanup_sip_runtime = None

        async def _wait_for_cleanup(task):
            return await task

        cleanup.async_wait_for_cleanup = _wait_for_cleanup
        sys.modules[cleanup.__name__] = cleanup
        sip_client = types.ModuleType(f"{PKG_NAME}.drivers.sip.sip_client")
        sip_client.SipCallClient = type("SipCallClient", (), {})
        sys.modules[sip_client.__name__] = sip_client
        video_relay = types.ModuleType(f"{PKG_NAME}.drivers.sip.sip_video_relay")
        video_relay.SipVideoRtpRelay = type("SipVideoRtpRelay", (), {})
        sys.modules[video_relay.__name__] = video_relay

        spec = importlib.util.spec_from_file_location(
            full_name,
            PKG_DIR / "drivers/sip/outbound_attempts.py",
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {full_name}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        for name, original in previous.items():
            if original is missing:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


outbound_attempts = _load_outbound_attempts()


class _Ports:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def release(self) -> None:
        self.events.append("ports")


class _Relay:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def stop(self) -> None:
        self.events.append("video")


class OutboundAttemptsTest(unittest.IsolatedAsyncioTestCase):
    async def test_client_signaling_closes_before_port_release(self) -> None:
        events: list[str] = []

        async def cleanup(**kwargs) -> None:
            events.append(f"signaling:{kwargs['terminate_client']}")

        outbound_attempts.async_cleanup_sip_runtime = cleanup
        client = SimpleNamespace(dialog_ids=SimpleNamespace(call_id="call-1"))

        leg = outbound_attempts.OutboundLeg(
            member="Desk", uri=object(), client=client, ports=_Ports(events),
        )
        await outbound_attempts.async_close_outbound_leg(
            leg, bye_or_cancel=True,
        )

        self.assertEqual(events, ["signaling:True", "ports"])

    async def test_leg_failure_still_stops_video_and_releases_ports(self) -> None:
        events: list[str] = []

        async def cleanup(**_kwargs) -> None:
            events.append("signaling")
            raise RuntimeError("failed signaling cleanup")

        outbound_attempts.async_cleanup_sip_runtime = cleanup
        leg = outbound_attempts.OutboundLeg(
            member="Desk",
            uri=object(),
            client=SimpleNamespace(dialog_ids=SimpleNamespace(call_id="call-2")),
            ports=_Ports(events),
            video_relay=_Relay(events),
        )

        with self.assertRaises(RuntimeError):
            await outbound_attempts.async_close_outbound_leg(
                leg,
                bye_or_cancel=True,
            )

        self.assertEqual(events, ["signaling", "video", "ports"])
        self.assertIsNone(leg.video_relay)

    async def test_offer_consumer_retires_before_signaling_video_and_ports(self) -> None:
        events: list[str] = []

        async def retire_offer() -> None:
            events.append("offer")

        async def cleanup(**kwargs) -> None:
            events.append(f"signaling:{kwargs['terminate_client']}")

        outbound_attempts.async_cleanup_sip_runtime = cleanup
        leg = outbound_attempts.OutboundLeg(
            member="Lost candidate",
            uri=object(),
            client=SimpleNamespace(dialog_ids=SimpleNamespace(call_id="call-3")),
            ports=_Ports(events),
            video_relay=_Relay(events),
            offer_progress=SimpleNamespace(close=retire_offer),
        )

        await outbound_attempts.async_close_outbound_leg(leg, bye_or_cancel=True)

        self.assertEqual(events, ["offer", "signaling:True", "video", "ports"])
        self.assertIsNone(leg.offer_progress)
        self.assertIsNone(leg.video_relay)

    async def test_dial_tasks_are_cancelled_and_joined(self) -> None:
        started = asyncio.Event()
        joined = asyncio.Event()

        async def pending() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                joined.set()

        task = asyncio.create_task(pending())
        await started.wait()
        await outbound_attempts.async_cleanup_outbound_attempts([task], [])

        self.assertTrue(task.cancelled())
        self.assertTrue(joined.is_set())


if __name__ == "__main__":
    unittest.main()
