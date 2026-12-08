#!/usr/bin/env python3
"""Call-scoped runtime diagnostics tests."""

from __future__ import annotations

from types import SimpleNamespace
import unittest

from tests.support.module_loader import load_voip_stack_module


class _Task:
    def __init__(self, done: bool) -> None:
        self._done = done

    def done(self) -> bool:
        return self._done


class RuntimeDiagnosticsTest(unittest.TestCase):
    def test_snapshot_combines_registry_media_ports_owners_and_tasks(self) -> None:
        diagnostics = load_voip_stack_module("ha.diagnostics.runtime_diagnostics")
        registry = load_voip_stack_module("pbx.runtime.registry").CallRegistry()
        registry.activate()
        registry.create_session("call-1")
        self.assertFalse(diagnostics.runtime_resource_snapshot(registry)["call_scoped_quiescent"])
        from custom_components.voip_stack.core.media.ports import RtpPortPool

        pool = RtpPortPool()
        reservation = pool.admit((40002, 40004))
        self.addCleanup(reservation.release)
        sessions = {"audio": {"call-1": object()}, "video": {"call-1": object()}}
        owners = {"audio": {"phone|call-1": object()}, "video": {}}
        media = SimpleNamespace(
            sessions_for=lambda channel: sessions[channel],
            owners_for=lambda channel: owners[channel],
            identity_locks={"phone|call-1": object()},
            transcoders={},
        )

        snapshot = diagnostics.runtime_resource_snapshot(
            registry,
            detailed=True,
            browser_media=media,
            rtp_port_pool=pool,
            call_artifacts=SimpleNamespace(
                named_task_count=lambda name: 1,
            ),
            runtime_tasks={_Task(False), _Task(True)},
        )

        counts = snapshot["resource_counts"]
        self.assertEqual(counts["sessions"], 1)
        self.assertEqual(counts["active_audio_sessions"], 1)
        self.assertEqual(counts["active_video_sessions"], 1)
        self.assertEqual(counts["audio_ws_owners"], 1)
        self.assertEqual(counts["video_ws_owners"], 0)
        self.assertEqual(counts["media_identity_locks"], 1)
        self.assertEqual(counts["allocated_rtp_ports"], 2)
        self.assertEqual(counts["forward_tasks"], 1)
        self.assertEqual(counts["call_deadlines"], 1)
        self.assertEqual(counts["runtime_tasks"], 1)
        self.assertFalse(snapshot["call_scoped_quiescent"])
        self.assertEqual(snapshot["allocated_rtp_ports"], [40002, 40004])
        self.assertEqual(snapshot["call_ids"]["registry"], ["call-1"])
        self.assertEqual(snapshot["call_ids"]["audio_sessions"], ["call-1"])

    def test_idle_snapshot_is_call_scoped_quiescent(self) -> None:
        diagnostics = load_voip_stack_module("ha.diagnostics.runtime_diagnostics")

        snapshot = diagnostics.runtime_resource_snapshot(None)

        self.assertTrue(snapshot["call_scoped_quiescent"])
        self.assertEqual(snapshot["resource_counts"]["allocated_rtp_ports"], 0)


if __name__ == "__main__":
    unittest.main()
