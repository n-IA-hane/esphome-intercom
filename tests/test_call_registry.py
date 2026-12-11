#!/usr/bin/env python3
"""Authoritative call registry and automation event context tests."""

from __future__ import annotations


from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from custom_components.voip_stack.pbx.call.pending_route import PendingRoute
from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.support.module_loader import load_voip_stack_module as _load_occurrence_view
from tests.support.module_loader import load_voip_stack_module as _load_registry_view
from tests.support.module_loader import load_voip_stack_module as _load_sip_adapter
from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from
import asyncio
import importlib.util
import sys
import types
import unittest
from unittest import mock
from pathlib import Path


call_occurrence = _load_occurrence_view("ha.presentation.call_occurrence")


registry_snapshot = _load_registry_view("ha.diagnostics.registry_snapshot")


sip_calls = _load_sip_adapter("drivers.sip.calls")


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _load_module(name: str):
    if "custom_components" not in sys.modules:
        root_pkg = types.ModuleType("custom_components")
        root_pkg.__path__ = [str(ROOT / "custom_components")]
        sys.modules["custom_components"] = root_pkg
    if PKG_NAME not in sys.modules:
        pkg = types.ModuleType(PKG_NAME)
        pkg.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = pkg
    full_name = f"{PKG_NAME}.{name}"
    spec = importlib.util.spec_from_file_location(full_name, PKG_DIR.joinpath(*name.split(".")).with_suffix(".py"))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {full_name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


call_registry = _load_module('pbx.call.registry')
automation_routing = _load_module("ha.automation.automation_routing")
pbx_runtime = _load_module('pbx.runtime.registry')


def _registry():
    registry = pbx_runtime.CallRegistry(allow_dark_sessions=True)
    registry.capture_source_identity = (
        lambda call_id, source: sip_calls.remember_invite_identity(registry, call_id, source)
    )
    registry.capture_terminal_presentation = call_occurrence.capture_terminal_presentation
    return registry


def _attach_driver_lifetime(registry, identity, task):
    """Use the production permanent-driver boundary for a controlled watcher."""
    from tests.support.participant_lifetime import LifetimeDriver

    client = sip_calls.sip_client_for(registry, identity)
    leg = sip_calls.client_leg_for(registry, client) if client is not None else None
    session = registry.get_session(registry.resolve_session_id(
        leg.leg_id if leg is not None else identity))
    leg = leg or session.legs[identity]
    if leg.driver is None:
        driver = LifetimeDriver(registry, session, leg)
        driver.watcher = task
        leg.bind_driver(driver)
    else:
        leg.driver.watcher = task
    session.own_task(task, name=f"leg_lifetime:{leg.leg_id}")


def _answer_web_leg(registry, session, leg, *, owner):
    from custom_components.voip_stack.drivers.ws.web_participation_driver import WebLegDriver

    class Source:
        call = types.SimpleNamespace(caller_endpoint_id=leg.endpoint_id, caller_media_owner_id=leg.media_client_id)

        def __init__(self):
            self.leg, self.session = leg, session
        invite = types.SimpleNamespace(caller=session.caller)

        def connected(self, connected_party, route_kind):
            assert connected_party == session.callee and route_kind == owner

    driver = leg.bind_driver(WebLegDriver(None, registry, session, leg))
    driver.bind_source(Source())
    asyncio.run(driver.answer(connected_party=session.callee, route_kind=owner))


def _observed_event_fields(registry, call_id, state):
    registry.observe_external_state(call_id, state)
    return call_occurrence.event_fields(registry, call_id, state)


class _EndpointRegistryStub:
    def __init__(self, *, browser_endpoints=()) -> None:
        self.active: dict[str, str] = {}
        self.releases: list[tuple[str, str]] = []
        self.browser_endpoints = frozenset(browser_endpoints)

    def get(self, endpoint_id: str):
        return types.SimpleNamespace(active_call_id=self.active.get(endpoint_id, ""),
                                     supports_ha_client=endpoint_id in self.browser_endpoints)

    def claim_call(self, endpoint_id: str, call_id: str) -> None:
        active_call_id = self.active.get(endpoint_id, "")
        if active_call_id and active_call_id != call_id:
            raise ValueError(f"{endpoint_id} is busy")
        self.active[endpoint_id] = call_id

    def release_call(self, endpoint_id: str, call_id: str, *, remaining_call_id: str = "") -> bool:
        if self.active.get(endpoint_id) != call_id:
            return False
        if remaining_call_id:
            self.active[endpoint_id] = remaining_call_id
        else:
            self.active.pop(endpoint_id)
        self.releases.append((endpoint_id, call_id))
        return True

    def adopt_transport_call(self, endpoint_id: str, call_id: str) -> None:
        active_call_id = self.active.get(endpoint_id, "")
        if active_call_id and not active_call_id.startswith("physical:"):
            raise ValueError(f"{endpoint_id} is busy")
        self.active[endpoint_id] = call_id


class CallRegistryEventContextTest(unittest.TestCase):
    def test_info_call_trace_names_parties_once_and_keeps_one_line(self) -> None:
        pbx_trace = _load_module("ha.diagnostics.pbx_trace")
        transactions = importlib.import_module(f"{PKG_NAME}.core.transactions")
        registry = _registry()
        trace = pbx_trace.CallStateTrace(registry)
        try:
            with self.assertLogs(pbx_trace._LOGGER, level="INFO") as events:
                for state in ("calling", "calling"):
                    registry.upsert("call123", state=state, caller="Test",
                                    callee="sip:430:private@pbx.invalid")
                with self.assertRaisesRegex(RuntimeError, "publication rejected"):
                    with transactions.MutationJournal():
                        registry.upsert("call123", state="in_call", callee="Rolled back")
                        raise RuntimeError("publication rejected")
                registry.upsert("call123", state="in_call")
        finally:
            trace.close()
        self.assertEqual(trace.states, {})
        self.assertEqual([item.getMessage() for item in events.records], [
            "PBX | Call from Test to 430: calling [call_id=call123]",
            "PBX | Call from Test to 430: answered [call_id=call123]",
        ])

    def test_physical_observation_is_adopted_by_materialised_call(self) -> None:
        registry = _registry()
        _observed_event_fields(registry, "physical:esp", "calling")
        registry.upsert("sip-call", state="connecting")

        assert registry.adopt_event_observation("physical:esp", "sip-call") is True
        assert "physical:esp" not in registry.sessions
        assert registry.resolve_session_id("physical:esp") == "sip-call"
        assert registry.event_context("physical:esp") is registry.event_context("sip-call")

    def test_bridge_index_resolves_either_leg(self) -> None:
        registry = _registry()
        registry.upsert("source", state="in_call")
        sip_calls.attach_sip_client(registry, "source", "destination", object(), state="in_call")
        registry.set_bridge_link("source", "destination")

        self.assertEqual(registry.bridge_for("source"), ("source", "destination"))
        self.assertEqual(registry.bridge_for("destination"), ("source", "destination"))

    def test_close_leg_settles_watcher_and_client_without_ending_source(self) -> None:
        async def exercise() -> None:
            registry = _registry()
            registry.activate()
            registry.upsert("source", state="ringing", owner="router")
            client = types.SimpleNamespace(
                terminate=mock.AsyncMock(),
                close=mock.AsyncMock(),
            )
            registry.add_leg(
                "source",
                "destination",
                kind=LegKind.SIP, role="callee",
                state="ringing",
            )
            sip_calls.attach_sip_client(registry, "source", "destination", client)
            watcher = asyncio.create_task(asyncio.Event().wait())
            _attach_driver_lifetime(registry, "destination", watcher)

            closed = await registry.close_leg(
                "source",
                "destination",
                reason="cancelled",
            )

            self.assertTrue(closed)
            self.assertTrue(watcher.cancelled())
            client.terminate.assert_awaited_once()
            client.close.assert_awaited_once()
            self.assertIn("source", registry.sessions)
            self.assertNotIn("destination", sip_calls.sip_clients_snapshot(registry))

        asyncio.run(exercise())

    def test_closing_participant_detaches_its_media_before_reuse(self) -> None:
        async def exercise():
            registry = _registry()
            session = registry.upsert("call", state="in_call")
            started, release = asyncio.Event(), asyncio.Event()

            async def close_signaling(_reason):
                started.set()
                await release.wait()

            def stream():
                return types.SimpleNamespace(quiesce=mock.Mock(), close=mock.AsyncMock())

            previous = registry.add_leg("call", "peer", kind=LegKind.SIP, role="callee")
            previous.closer = close_signaling
            old_audio, new_audio = stream(), stream()
            old_media = registry.attach_leg_media("call", "peer", "audio", old_audio)
            closing = asyncio.create_task(registry.close_leg("call", previous, reason="withdrawn"))
            try:
                await asyncio.wait_for(started.wait(), 1)
                successor = registry.add_leg("call", "peer", kind=LegKind.SIP, role="callee")
                new_media = registry.attach_leg_media("call", "peer", "audio", new_audio)
                self.assertIsNot(old_media, new_media)
                self.assertIs(successor.media, new_media)
                self.assertTrue(any(item.value is previous for item in session.resources))
                old_audio.close.assert_not_awaited()
                release.set()
                self.assertTrue(await asyncio.wait_for(closing, 1))
                old_audio.close.assert_awaited_once()
                new_audio.close.assert_not_awaited()
                self.assertIs(registry.get_leg_media("call", "peer"), new_media)
                self.assertFalse(any(item.value is previous for item in session.resources))
            finally:
                release.set()
                await closing
                await registry.terminate_call_wait("call",
                    intent=legacy_intent_for(registry.terminate_call_wait, "local_hangup"))
            new_audio.close.assert_awaited_once()

        asyncio.run(exercise())

    def test_attached_sip_clients_use_shared_refer_policy_with_exact_source(self) -> None:
        async def exercise() -> None:
            registry = _registry()
            registry.upsert("source", state="in_call", owner="bridge")
            source = types.SimpleNamespace(
                dialog=object(),
                on_refer=None,
                refer=mock.AsyncMock(),
                terminate=mock.AsyncMock(),
                close=mock.AsyncMock(),
            )
            destination = types.SimpleNamespace(
                dialog=object(),
                on_refer=None,
                refer=mock.AsyncMock(return_value=types.SimpleNamespace(status=200)),
                terminate=mock.AsyncMock(),
                close=mock.AsyncMock(),
            )
            sip_calls.attach_sip_client(registry, "source", "source", source, role="caller")
            sip_calls.attach_sip_client(registry,
                "source", "destination", destination, role="callee"
            )
            target = object()
            registry.refer_call = mock.AsyncMock(return_value=200)
            status = await source.on_refer(target)
            self.assertEqual(status, 200)
            registry.refer_call.assert_awaited_once_with("source", target, source_client=source)
            destination.refer.assert_not_awaited()
            source.refer.assert_not_awaited()
            from custom_components.voip_stack.pbx.call.phases import LegPhase

            registry.sessions["source"].legs["source"].phase = LegPhase.CLOSING
            self.assertEqual(await source.on_refer(target), 481)
            self.assertEqual(registry.refer_call.await_count, 1)

        asyncio.run(exercise())

    def test_delayed_leg_close_preserves_replacement_generation_leg_and_control(self) -> None:
        async def exercise(replacement):
            from custom_components.voip_stack.pbx.call.session import SessionHandoff

            registry = _registry()
            registry.activate()
            session = registry.upsert("source", state="in_call", owner="bridge")
            client = types.SimpleNamespace(dialog_ids=types.SimpleNamespace(call_id="destination"),
                dialog=object(), terminate=mock.AsyncMock(), close=mock.AsyncMock())
            sip_calls.attach_sip_client(registry, session.call_id, "destination", client, state="in_call")
            original_leg = sip_calls.client_leg_for(registry, client)
            self.assertIsNotNone(original_leg)
            started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def watch():
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    draining.set()
                    await release.wait()

            watcher = asyncio.create_task(watch())
            _attach_driver_lifetime(registry, original_leg.leg_id, watcher)
            await started.wait()
            closing = asyncio.create_task(registry.close_leg(session.call_id,
                original_leg.leg_id, reason="cancelled"))
            try:
                await asyncio.wait_for(draining.wait(), 1)
                if replacement == "control":
                    with SessionHandoff(registry, session):
                        session.install_application_control(types.SimpleNamespace(session=session))
                        session.state_changed()
                    successor, successor_leg, successor_client = session, original_leg, client
                else:
                    if replacement == "generation":
                        await registry.terminate_call_wait(session.call_id,
                            intent=legacy_intent_for(registry.terminate_call_wait, "local_hangup"))
                        successor = registry.upsert(session.call_id, state="in_call", owner="bridge")
                        self.assertNotEqual(successor.generation, session.generation)
                    else:
                        successor = session
                        self.assertIs(registry.remove_leg(session.call_id, original_leg.leg_id), original_leg)
                    successor_client = types.SimpleNamespace(dialog_ids=types.SimpleNamespace(call_id="destination"),
                        dialog=object(), terminate=mock.AsyncMock(), close=mock.AsyncMock())
                    sip_calls.attach_sip_client(registry, successor.call_id, original_leg.leg_id,
                        successor_client, state="in_call")
                    successor_leg = sip_calls.client_leg_for(registry, successor_client)
                    self.assertFalse(registry.observe_leg(successor.call_id, original_leg,
                        role="callee", state="busy", generation=successor.generation))
                    self.assertFalse(await registry.close_leg(successor.call_id, original_leg,
                        reason="cancelled"))
                authority = successor.control
                release.set()
                self.assertFalse(await asyncio.wait_for(closing, 1))
                self.assertIs(registry.get_session(successor.call_id), successor)
                self.assertIs(successor.control, authority)
                self.assertIs(successor.legs[successor_leg.leg_id], successor_leg)
                self.assertIs(sip_calls.client_leg_for(registry, successor_client), successor_leg)
                self.assertFalse(successor_leg.closed)
                successor_client.terminate.assert_not_awaited()
                successor_client.close.assert_not_awaited()
            finally:
                release.set()
                if not watcher.done():
                    watcher.cancel()
                await asyncio.gather(closing, watcher, return_exceptions=True)
                if not any(original_leg is leg for current in registry.sessions.values()
                           for leg in current.legs.values()):
                    await original_leg.close("test_cleanup")
                await registry.shutdown()

        for replacement in ("generation", "leg", "control"):
            with self.subTest(replacement=replacement):
                asyncio.run(exercise(replacement))

    def test_self_call_keeps_distinct_media_and_closes_only_the_selected_signaling_leg(self) -> None:
        async def exercise() -> None:
            from tests.permanent_media_support import sip_leg_ports
            from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver

            registry = _registry()
            registry.activate()
            session = registry.upsert("self-call", state="in_call", owner="queue")
            from tests.accepted_sip_test_inputs import accepted_sip_client, AudioMediaLeg, MediaStream
            client = accepted_sip_client("self-call")
            async def peer_acknowledges_bye():
                client.dialog = None
                return "remote_hangup"

            client.terminate = mock.AsyncMock(side_effect=peer_acknowledges_bye)
            client.close = mock.AsyncMock(wraps=client.close)
            client.wait_for_dialog_termination = mock.AsyncMock(side_effect=asyncio.Event().wait)
            sip_calls.attach_sip_client(registry, session.call_id, "uac:self-call", client, role='browser_phone')
            outgoing = sip_calls.client_leg_for(registry, client)
            driver = outgoing.bind_driver(SipLegDriver(sip_leg_ports(registry), registry, session, outgoing,
                local_ip=lambda: "127.0.0.1", incoming_invite=lambda _identity: None))
            registry.add_leg(session.call_id, "self-call", kind=LegKind.SIP, role="caller", state="in_call")
            incoming = session.legs["self-call"]
            streams = [AudioMediaLeg(client.dialog, MediaStream(client.dialog.local_rtp_port)),
                       types.SimpleNamespace(quiesce=mock.Mock(), close=mock.AsyncMock())]
            streams[0].close = mock.AsyncMock(wraps=streams[0].close)
            owners = [registry.attach_leg_media(session.call_id, leg.leg_id, "audio", stream)
                      for leg, stream in zip((outgoing, incoming), streams)]
            self.assertIsNot(owners[0], owners[1])
            self.assertIs(client.audio_media, streams[0])
            self.assertIsNone(incoming.dialog)
            self.assertEqual(outgoing.sip_call_id, incoming.sip_call_id)
            self.assertIs(sip_calls.sip_client_for(registry, "self-call"), client)
            self.assertIs(sip_calls.sip_client_for(registry, outgoing.leg_id), client)
            self.assertIsNone(sip_calls.client_leg_for(registry, types.SimpleNamespace(dialog_ids=client.dialog_ids)))
            # A watcher reattachment carries the wire ID, retaining the exact
            # UAC object and never assigning its client to the incoming leg.
            sip_calls.attach_sip_client(registry, session.call_id, "self-call", client, role='browser_phone')
            self.assertIs(sip_calls.client_leg_for(registry, client), outgoing)
            self.assertIsNone(incoming.dialog)
            from custom_components.voip_stack.pbx.call.session import SessionHandoff
            goal = registry.upsert("transfer-goal", state="in_call", owner="bridge")
            with self.assertRaisesRegex(RuntimeError, "publication failed"):
                with SessionHandoff(registry, session, goal) as handoff:
                    migration = driver.prepare_reparent(goal)
                    migration.preserve(handoff)
                    registry.remove_leg(session.call_id, outgoing.leg_id)
                    goal.add_leg(outgoing)
                    migration.publish()
                    registry.add_leg(goal.call_id, outgoing.leg_id, kind=LegKind.SIP, role="caller",
                        state="in_call", sip_call_id=outgoing.sip_call_id)
                    sip_calls.attach_sip_client(registry, goal.call_id, outgoing.leg_id, client, role="caller")
                    self.assertEqual(registry.resolve_session_id("self-call"), session.call_id)
                    self.assertEqual(registry.resolve_session_id(outgoing.leg_id), goal.call_id)
                    self.assertIs(sip_calls.client_leg_for(registry, client), outgoing)
                    self.assertIs(sip_calls.client_leg_for(registry, client, call_id=goal.call_id), outgoing)
                    self.assertIsNone(sip_calls.client_leg_for(registry, client, call_id=session.call_id))
                    self.assertIs(sip_calls.sip_client_for(registry, "self-call"), client)
                    self.assertIs(session.legs["self-call"], incoming)
                    moved_watcher = driver.ensure_watcher()
                    self.assertIs(goal.named_tasks[f"leg_lifetime:{outgoing.leg_id}"], moved_watcher)
                    self.assertNotIn(f"leg_lifetime:{outgoing.leg_id}", session.named_tasks)
                    raise RuntimeError("publication failed")
            await asyncio.gather(moved_watcher, return_exceptions=True)
            self.assertTrue(moved_watcher.cancelled())
            self.assertIs(sip_calls.client_leg_for(registry, client, call_id=session.call_id), outgoing)
            self.assertIsNone(sip_calls.client_leg_for(registry, client, call_id=goal.call_id))
            self.assertIs(session.legs["self-call"], incoming)
            self.assertIs(sip_calls.sip_client_for(registry, "self-call"), client)
            self.assertIs(client.audio_media, streams[0])
            watcher = driver.ensure_watcher()
            await registry.close_leg(session.call_id, incoming.leg_id, reason="incoming_ended")
            self.assertFalse(watcher.done())
            self.assertTrue(owners[1].closed)
            self.assertFalse(owners[0].closed)
            self.assertIs(sip_calls.sip_client_for(registry, "self-call"), client)
            await registry.close_leg(session.call_id, outgoing.leg_id, reason="outgoing_ended")
            self.assertTrue(watcher.cancelled())
            self.assertIsNone(sip_calls.client_leg_for(registry, client))
            self.assertIsNone(sip_calls.sip_client_for(registry, "self-call"))
            client.terminate.assert_awaited_once()
            client.close.assert_awaited_once()
            self.assertTrue(all(owner.closed for owner in owners))
            for stream in streams:
                stream.close.assert_awaited_once()
            self.assertFalse(registry.media_legs)
            self.assertTrue(session.live)
            await registry.shutdown()

        asyncio.run(exercise())

    def test_terminal_bridge_cleanup_recognizes_its_current_watcher(self) -> None:
        async def exercise() -> None:
            registry = _registry()
            registry.activate()
            registry.upsert("source", state="remote_ringing", owner="bridge")
            registry.add_leg(
                "source",
                "destination",
                kind=LegKind.SIP, role="callee",
                state="remote_ringing",
            )
            registry.set_bridge_link("source", "destination")
            watcher = asyncio.current_task()
            self.assertIsNotNone(watcher)
            _attach_driver_lifetime(registry, "destination", watcher)

            session = await registry.terminate_call_wait(
                "source",
                intent=legacy_intent_for(registry.terminate_call_wait, "temporarily_unavailable"),
            )

            self.assertIsNotNone(session)
            self.assertTrue(session.termination_started.is_set())
            self.assertNotIn(watcher, session.tasks)
            self.assertNotIn("source", registry.sessions)

        asyncio.run(exercise())

    def test_owned_lifecycle_cancellation_cannot_wait_on_its_cleanup(self) -> None:
        async def exercise() -> None:
            registry = _registry()
            registry.activate()
            registry.upsert("source", state="in_call", owner="bridge")
            started = asyncio.Event()
            cancellation_settled = asyncio.Event()

            async def lifecycle() -> None:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await registry.terminate_call_wait(
                        "source",
                        intent=legacy_intent_for(registry.terminate_call_wait, "cancelled"),
                    )
                    cancellation_settled.set()
                    raise

            task = asyncio.create_task(lifecycle())
            registry.own_task("source", task, name="bridge-lifecycle")
            await started.wait()

            await asyncio.wait_for(
                registry.terminate_call_wait("source", intent=legacy_intent_for(registry.terminate_call_wait, "local_hangup")),
                timeout=1,
            )

            self.assertTrue(cancellation_settled.is_set())
            self.assertTrue(task.cancelled())
            self.assertNotIn("source", registry.sessions)

        asyncio.run(exercise())

    def test_active_count_filters_terminal_and_browser_phone_sessions(self) -> None:
        registry = _registry()

        terminal_first = registry.upsert("terminal-first", state="ringing", owner="bridge")
        terminal_first.claim_termination(legacy_intent_from(pbx_runtime.TerminationIntent, "idle"))
        registry.upsert("active-physical", state="in_call", owner="bridge")
        registry.upsert("active-physical-2", state="calling", owner="router")
        registry.upsert("active-browser", state="ringing", owner='browser_phone')
        browser = registry.add_leg(
            "active-browser",
            "browser-leg",
            kind=LegKind.BROWSER, role='browser_phone',
            state="ringing",
        )
        terminal_last = registry.upsert("terminal-last", state="ringing", owner="bridge")
        terminal_last.claim_termination(legacy_intent_from(pbx_runtime.TerminationIntent, "busy"))

        self.assertEqual(registry.active_count(), 3)
        self.assertEqual(registry.active_count(include_browser_phone=False), 2)
        registry.observe_leg("active-browser", browser, role="callee", state="in_call")
        self.assertIs(browser.kind, LegKind.BROWSER)
        self.assertEqual(browser.sip_call_id, "")
        with self.assertRaisesRegex(ValueError, "cannot change kind"):
            registry.observe_leg("active-browser", browser.leg_id, kind=LegKind.SIP, role="callee")
        self.assertEqual(registry.active_count(include_browser_phone=False), 2)
        registry.remove_leg("active-browser", "browser-leg")
        self.assertEqual(registry.active_count(include_browser_phone=False), 3)

    def test_event_v2_origin_is_transport_stable(self) -> None:
        self.assertEqual(
            automation_routing.canonical_call_origin("trunk", "ring_group"),
            "trunk",
        )
        self.assertEqual(
            automation_routing.canonical_call_origin("remote", "trunk"),
            "trunk",
        )
        self.assertEqual(
            automation_routing.canonical_call_origin("self", "direct"),
            "extension",
        )

    def test_snapshot_exposes_every_owned_runtime_resource(self) -> None:
        async def exercise() -> None:
            registry = _registry()
            registry.bind_endpoint_registry(_EndpointRegistryStub())
            registry.upsert("call-1", state="in_call", owner="bridge")
            registry.add_leg("call-1", "source", kind=LegKind.SIP, role="caller", state="in_call")
            registry.add_leg("call-1", "destination", kind=LegKind.SIP, role="callee", state="in_call")
            PendingRoute().publish(registry, "call-1")
            registry.set_pending_invite("call-1", object())
            registry.attach_media("call-1", {}, provisional=True)
            registry.attach_media("call-1", {})
            sip_calls.attach_sip_client(registry, "call-1", "destination", object())
            watcher = asyncio.create_task(asyncio.Event().wait())
            _attach_driver_lifetime(registry, "destination", watcher)
            try:
                registry.attach_relay("call-1", object())
                registry.set_bridge_link("call-1", "destination")
                registry.claim_endpoint("call-1", "office", role="source")
                registry.claim_endpoint("call-1", "kitchen", role="destination")

                self.assertEqual(
                    registry_snapshot.snapshot(registry)["resource_counts"],
                    {
                        "sessions": 1,
                        "legs": 2,
                        "pending_routes": 1,
                        "pending_invites": 1,
                        "preanswered": 1,
                        "softphone_media": 1,
                        "sip_clients": 1,
                        "client_watchers": 1,
                        "relays": 1,
                        "bridges": 1,
                        "endpoint_claims": 2,
                    },
                )

                with self.assertRaisesRegex(RuntimeError, "before PBX shutdown"):
                    registry.clear_runtime()
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

        asyncio.run(exercise())

    def test_only_one_terminal_observer_owns_teardown(self) -> None:
        registry = _registry()
        registry.upsert("source", state="in_call", owner="bridge")
        registry.add_leg("source", "destination", kind=LegKind.SIP, role="callee", state="in_call")

        self.assertTrue(
            registry.begin_termination(
                "destination", legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
            )
        )
        self.assertFalse(
            registry.begin_termination(
                "source", legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
            )
        )
        asyncio.run(registry.terminate_call_wait("source", intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup")))
        self.assertFalse(
            registry.begin_termination(
                "destination", legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
            )
        )

    def test_async_generation_stops_owning_call_at_begin_termination(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="in_call", owner="bridge")

        self.assertTrue(registry.is_generation_current("call-1", session.generation))
        self.assertTrue(
            registry.begin_termination(
                "call-1", legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
            )
        )
        self.assertEqual(registry.sessions["call-1"].phase.value, "terminating")
        self.assertFalse(registry.is_generation_current("call-1", session.generation))

    def test_stale_generation_cannot_register_or_resurrect_participation(self) -> None:
        registry = _registry()
        session = registry.upsert("source", state="ringing", owner="router")
        client = object()

        self.assertTrue(
            registry.begin_termination(
                "source", legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
            )
        )
        asyncio.run(registry.terminate_call_wait("source", intent=legacy_intent_for(registry.terminate_call_wait, "cancelled")))

        attached = registry.observe_leg("source", "late-destination", kind=LegKind.SIP, role="callee",
            bind_signaling=SipClientBinding(client), state="connecting", generation=session.generation)

        self.assertFalse(attached)
        self.assertNotIn("source", registry.sessions)
        self.assertNotIn("source", registry.bridge_links_snapshot())
        self.assertNotIn("late-destination", sip_calls.sip_clients_snapshot(registry))
        self.assertNotIn("late-destination", registry.leg_index)

    def test_wrong_generation_rejects_participation_before_mutating_indexes(self) -> None:
        registry = _registry()
        session = registry.upsert("source", state="ringing", owner="router")

        attached = registry.observe_leg("source", "destination", kind=LegKind.SIP, role="callee",
            bind_signaling=SipClientBinding(object()), state="connecting", generation=session.generation + 1)

        self.assertFalse(attached)
        self.assertEqual(registry.bridge_links_snapshot(), {})
        self.assertEqual(sip_calls.sip_clients_snapshot(registry), {})
        self.assertEqual(session.legs, {})

    def test_sequence_advances_only_for_canonical_state_changes(self) -> None:
        registry = _registry()

        first = _observed_event_fields(registry, "call-1", "ringing")
        duplicate = _observed_event_fields(registry, "call-1", "ringing")
        answered = _observed_event_fields(registry, "call-1", "in_call")

        self.assertEqual(first["sequence"], 1)
        self.assertEqual(first["previous_state"], "")
        self.assertEqual(duplicate, first)
        self.assertEqual(answered["sequence"], 2)
        self.assertEqual(answered["previous_state"], "ringing")

    def test_event_context_is_owned_by_the_call_generation(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="ringing")

        _observed_event_fields(registry, "call-1", "ringing")

        self.assertIs(registry.event_context("call-1"), session.event_context)

    def test_upsert_promotes_event_observation_to_authoritative_call(self) -> None:
        registry = _registry()
        _observed_event_fields(registry, "call-1", "route_requested")

        session = registry.upsert(
            "call-1",
            state="ringing",
            owner='browser_phone',
        )
        _observed_event_fields(registry, "call-1", "cancelled")

        self.assertIs(registry.sessions["call-1"], session)
        self.assertNotIn("event_only", session.metadata)

    def test_external_event_lifecycle_retires_without_phantom_active_call(self) -> None:
        registry = _registry()

        first = _observed_event_fields(registry, "physical:esp", "ringing")
        terminal = _observed_event_fields(registry, "physical:esp", "idle")
        self.assertEqual(registry.active_count(), 0)
        second = _observed_event_fields(registry, "physical:esp", "ringing")

        self.assertEqual(registry.active_count(), 0)
        self.assertGreater(second["generation"], first["generation"])
        self.assertEqual(terminal["sequence"], 2)
        self.assertEqual(second["sequence"], 1)

    def test_terminal_event_reports_connected_call_duration(self) -> None:
        registry = _registry()

        with mock.patch(
            'custom_components.voip_stack.pbx.call.registry.time.monotonic',
            side_effect=(100.0, 145.4),
        ):
            _observed_event_fields(registry, "call-1", "in_call")
            ended = _observed_event_fields(registry, "call-1", "idle")

        self.assertEqual(ended["duration_seconds"], 45)

    def test_connection_clock_survives_hold_and_resume(self) -> None:
        registry = _registry()
        first = registry.upsert("shared", state="ringing", owner="bridge")
        self.assertEqual(first.event_context.connected_at_epoch, 0.0)

        with mock.patch(
            'custom_components.voip_stack.pbx.call.registry.time.monotonic',
            return_value=100.0,
        ), mock.patch(
            'custom_components.voip_stack.pbx.call.registry.time.time',
            return_value=1_795_314_700.0,
        ) as wall_clock:
            registry.upsert("shared", state="in_call")
            for state in ("held", "in_call", "in_call"):
                registry.upsert("shared", state=state)
                self.assertEqual(first.event_context.connected_at, 100.0)
                self.assertEqual(first.event_context.connected_at_epoch, 1_795_314_700.0)
            self.assertEqual(wall_clock.call_count, 1)

    def test_terminal_duration_is_frozen_and_resets_for_reused_physical_id(
        self,
    ) -> None:
        registry = _registry()

        with mock.patch(
            'custom_components.voip_stack.pbx.call.registry.time.monotonic',
            side_effect=(100.0, 145.4, 200.0, 207.2),
        ), mock.patch(
            'custom_components.voip_stack.pbx.call.registry.time.time',
            side_effect=(1_795_314_700.0, 1_795_314_800.0),
        ):
            _observed_event_fields(registry, "physical:esp", "in_call")
            original_context = registry.event_context("physical:esp")
            first = _observed_event_fields(registry, "physical:esp", "idle")
            duplicate = _observed_event_fields(registry, "physical:esp", "idle")
            _observed_event_fields(registry, "physical:esp", "ringing")
            current_context = registry.event_context("physical:esp")
            self.assertEqual(current_context.connected_at_epoch, 0.0)
            _observed_event_fields(registry, "physical:esp", "in_call")
            second = _observed_event_fields(registry, "physical:esp", "idle")

        self.assertEqual(first["duration_seconds"], 45)
        self.assertEqual(duplicate["duration_seconds"], 45)
        self.assertEqual(second["duration_seconds"], 7)
        self.assertIsNot(original_context, current_context)
        self.assertEqual(original_context.connected_at_epoch, 1_795_314_700.0)
        self.assertEqual(current_context.connected_at_epoch, 1_795_314_800.0)

    def test_terminal_summary_claim_is_once_per_lifecycle(self) -> None:
        registry = _registry()

        _observed_event_fields(registry, "call-1", "ringing")
        self.assertTrue(registry.claim_terminal_summary("call-1"))
        self.assertFalse(registry.claim_terminal_summary("call-1"))
        _observed_event_fields(registry, "call-1", "idle")
        _observed_event_fields(registry, "call-1", "ringing")

        self.assertTrue(registry.claim_terminal_summary("call-1"))

    def test_unanswered_terminal_event_has_no_call_duration(self) -> None:
        registry = _registry()

        _observed_event_fields(registry, "call-1", "ringing")
        ended = _observed_event_fields(registry, "call-1", "idle")

        self.assertNotIn("duration_seconds", ended)

    def test_event_schema_v2_exposes_generation_phase_and_call_origin(self) -> None:
        registry = _registry()
        session = registry.upsert(
            "call-1",
            state="connecting",
            owner="router",
            ingress="trunk",
            origin="trunk",
        )

        fields = _observed_event_fields(registry, "call-1", "connecting")

        self.assertEqual(fields["schema_version"], 2)
        self.assertEqual(fields["generation"], session.generation)
        self.assertEqual(fields["pbx_phase"], "connecting")
        self.assertEqual(fields["ingress"], "trunk")
        self.assertEqual(fields["origin"], "trunk")

    def test_participant_attachment_preserves_transport_provenance(self) -> None:
        registry = _registry()

        registry.upsert("source", state="connecting", ingress="trunk", origin="trunk")
        sip_calls.attach_sip_client(registry, "source", "destination", object(), state="connecting")

        fields = _observed_event_fields(registry, "source", "connecting")
        self.assertEqual(fields["ingress"], "trunk")
        self.assertEqual(fields["origin"], "trunk")

    def test_route_history_is_bounded_and_returned_with_events(self) -> None:
        registry = _registry()
        _observed_event_fields(registry, "call-1", "route_requested")
        for index in range(10):
            registry.record_route(
                "call-1",
                action="forward",
                destination=str(index),
            )

        event = _observed_event_fields(registry, "call-1", "connecting")
        self.assertEqual(len(event["route_history"]), 8)
        self.assertEqual(event["route_history"][0]["destination"], "2")
        self.assertEqual(event["route_history"][-1]["destination"], "9")

    def test_leg_id_resolves_to_source_event_context(self) -> None:
        registry = _registry()
        registry.upsert("source", state="ringing")
        sip_calls.attach_sip_client(registry, "source", "destination", object(), state="ringing")
        _observed_event_fields(registry, "source", "ringing")

        self.assertIs(
            registry.event_context("destination"),
            registry.event_context("source"),
        )

    def test_leg_transition_advances_canonical_context_before_publication(self) -> None:
        registry = _registry()
        with registry.state_operation():
            registry.upsert("source", state="ringing")
            sip_calls.attach_sip_client(registry, "source", "destination", object(), state="ringing")
        _observed_event_fields(registry, "source", "ringing")

        registry.transition("source", state="in_call")
        fields = _observed_event_fields(registry, "destination", "in_call")

        self.assertEqual(fields["sequence"], 2)
        self.assertEqual(fields["previous_state"], "ringing")
        self.assertEqual(registry.event_context("source").state, "in_call")
        self.assertIs(
            registry.event_context("destination"),
            registry.event_context("source"),
        )

    def test_termination_by_leg_alias_retires_the_call_and_exact_dialog(self) -> None:
        registry = _registry()
        registry.upsert("source", state="ringing")
        client = types.SimpleNamespace(terminate=mock.AsyncMock(), close=mock.AsyncMock())
        sip_calls.attach_sip_client(registry, "source", "destination", client, state="ringing")
        _observed_event_fields(registry, "source", "ringing")
        self.assertIsNotNone(registry.event_context("destination"))

        popped = asyncio.run(registry.terminate_call_wait(
            "destination",
            intent=legacy_intent_from(pbx_runtime.TerminationIntent, "test_complete"),
        ))

        self.assertIsNotNone(popped)
        self.assertNotIn("destination", registry.sessions)
        self.assertNotIn("source", registry.sessions)
        self.assertNotIn("destination", registry.leg_index)
        client.terminate.assert_awaited_once()
        client.close.assert_awaited_once()
        self.assertTrue(popped.terminated.is_set())

    def test_revision_advances_for_owner_and_destination_without_state_change(
        self,
    ) -> None:
        registry = _registry()
        session = registry.upsert(
            "call-1", state="connecting", callee="Home Assistant", owner='browser_phone'
        )
        initial = session.revision

        redirected = registry.transition(
            "call-1",
            state="connecting",
            owner="router",
            callee="Assist",
            expected_revision=initial,
            expected_control=session.control,
        )

        self.assertIsNotNone(redirected)
        self.assertEqual(redirected.revision, initial + 1)
        self.assertEqual(redirected.owner, "router")
        self.assertEqual(redirected.callee, "Assist")
        fields = _observed_event_fields(registry, "call-1", "connecting")
        self.assertEqual(fields["revision"], redirected.revision)
        self.assertEqual(fields["owner"], "router")

    def test_event_fields_use_owned_endpoint_ids_not_display_names(self) -> None:
        registry = _registry()
        endpoints = _EndpointRegistryStub()
        registry.bind_endpoint_registry(endpoints)
        registry.upsert(
            "call-1",
            state="ringing",
            caller="Kitchen",
            source_endpoint_id="front-door",
            dest_endpoint_id="kitchen",
        )
        registry.claim_endpoint("call-1", "hall", role="destination")

        fields = _observed_event_fields(registry, "call-1", "ringing")

        self.assertEqual(fields["source_endpoint_id"], "front-door")
        self.assertEqual(fields["dest_endpoint_id"], "kitchen")
        self.assertEqual(
            fields["participant_endpoint_ids"],
            ["front-door", "hall", "kitchen"],
        )
        self.assertNotIn("caller", fields)

    def test_stale_revision_or_control_cannot_mutate_session(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="ringing", owner='browser_phone')

        self.assertIsNone(
            registry.transition(
                "call-1",
                owner="router",
                expected_revision=session.revision + 1,
                expected_control=session.control,
            )
        )
        self.assertIsNone(
            registry.transition(
                "call-1",
                owner="router",
                expected_revision=session.revision,
                expected_control=object(),
            )
        )
        self.assertEqual(session.owner, 'browser_phone')

    def test_queued_ringing_callback_cannot_resurrect_released_ha_owner(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="ringing", owner='browser_phone')
        queued_revision = session.revision
        queued_control = session.control
        published: list[str] = []

        def queued_ringing_callback() -> None:
            if registry.is_current(
                "call-1", revision=queued_revision, control=queued_control
            ):
                published.append("ringing")

        registry.transition(
            "call-1",
            state="connecting",
            owner="router",
            expected_revision=queued_revision,
            expected_control=session.control,
        )
        queued_ringing_callback()

        self.assertEqual(published, [])
        self.assertEqual(registry.sessions["call-1"].owner, "router")

    def test_failed_route_resumes_ha_owner_exactly_once(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="connecting", owner="router")

        resumed = registry.transition(
            "call-1",
            state="ringing",
            owner='browser_phone',
            expected_revision=session.revision,
            expected_control=session.control,
        )
        duplicate = registry.transition(
            "call-1",
            state="ringing",
            owner='browser_phone',
            expected_revision=session.revision - 1,
            expected_control=session.control,
        )

        self.assertIsNotNone(resumed)
        self.assertIsNone(duplicate)
        self.assertEqual(session.owner, 'browser_phone')

    def test_leg_add_replace_remove_and_finish_advance_control_revision(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="connecting", owner="router")
        initial = session.revision
        registry.add_leg("call-1", "leg-1", kind=LegKind.SIP, role="callee", state="ringing")
        after_add = session.revision
        registry.add_leg("call-1", "leg-1", kind=LegKind.SIP, role="callee", state="in_call")
        after_replace = session.revision
        registry.remove_leg("call-1", "leg-1")
        after_remove = session.revision
        asyncio.run(registry.terminate_call_wait(
            "call-1",
            intent=legacy_intent_from(pbx_runtime.TerminationIntent, "remote_hangup"),
        ))

        self.assertGreater(after_add, initial)
        self.assertGreater(after_replace, after_add)
        self.assertGreater(after_remove, after_replace)
        self.assertGreater(session.revision, after_remove)
        self.assertIs(session.phase, pbx_runtime.SessionPhase.TERMINATED)
        self.assertEqual(call_occurrence.event_fields(registry, session.call_id, session.state)["owner"], "terminal")
        self.assertEqual(session.outcome, "remote_hangup")

    def test_leg_state_never_regresses_aggregate_session_state(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="in_call", owner="bridge")

        registry.add_leg("call-1", "late-ringing-leg", kind=LegKind.SIP, role="callee", state="ringing")

        self.assertEqual(session.state, "in_call")
        self.assertEqual(session.legs["late-ringing-leg"].state, "ringing")

    def test_terminal_tombstones_evict_oldest_deterministically(self) -> None:
        registry = _registry()
        for index in range(call_registry.MAX_TERMINATED_CALL_IDS + 1):
            self.assertTrue(
                registry.begin_termination(
                    f"call-{index}", legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
                )
            )

        self.assertFalse(registry.is_terminated("call-0"))
        self.assertTrue(registry.is_terminated("call-1"))
        self.assertTrue(
            registry.is_terminated(f"call-{call_registry.MAX_TERMINATED_CALL_IDS}")
        )

    def test_retired_owner_allows_only_its_terminal_retries(self) -> None:
        registry = _registry()
        original = registry.upsert(
            "retry-call", state="in_call", owner="bridge",
            endpoint_id="kitchen", ring_endpoint_ids=["office"],
        )
        generation = original.generation
        asyncio.run(registry.terminate_call_wait("retry-call", intent=legacy_intent_for(registry.terminate_call_wait, "local_hangup")))
        self.assertTrue(registry.is_terminated_for_endpoint("retry-call", "kitchen"))
        self.assertTrue(registry.is_terminated_for_endpoint("retry-call", "office"))
        self.assertFalse(registry.is_terminated_for_endpoint("retry-call", "bedroom"))
        self.assertFalse(registry.is_terminated_for_endpoint("unknown", "kitchen"))
        # A reused logical ID must use the new generation's owner.
        current = registry.upsert(
            "retry-call", state="ringing", owner='browser_phone',
            endpoint_id="bedroom",
        )
        self.assertGreater(current.generation, generation)
        self.assertFalse(registry.is_terminated_for_endpoint("retry-call", "kitchen"))

    def test_generation_guards_async_transition_and_terminal_tombstone(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="ringing", owner='browser_phone')

        self.assertIsNone(
            registry.transition(
                "call-1",
                state="in_call",
                expected_generation=session.generation + 1,
            )
        )
        self.assertIsNotNone(
            registry.transition(
                "call-1",
                state="in_call",
                expected_generation=session.generation,
            )
        )
        generation = session.generation
        asyncio.run(registry.terminate_call_wait("call-1", intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup")))

        self.assertTrue(registry.is_terminated("call-1", generation=generation))
        self.assertFalse(registry.is_current("call-1", revision=session.revision))

    def test_terminal_claim_closes_transition_mutations_immediately(self) -> None:
        registry = _registry()
        session = registry.upsert("call-1", state="in_call", owner="bridge")
        self.assertTrue(
            registry.begin_termination(
                "call-1", legacy_intent_from(pbx_runtime.TerminationIntent, "remote_hangup")
            )
        )
        revision = session.revision

        self.assertIsNone(
            registry.transition(
                "call-1",
                state="ringing",
                owner="router",
                expected_generation=session.generation,
            )
        )
        self.assertEqual(session.state, "in_call")
        self.assertEqual(session.owner, "bridge")
        self.assertEqual(session.revision, revision)

    def test_terminal_pop_removes_event_context_and_pending_indexes(self) -> None:
        registry = _registry()
        registry.upsert("call-1", state="ringing", owner='browser_phone')
        _observed_event_fields(registry, "call-1", "ringing")
        registry.set_pending_invite("call-1", object())
        PendingRoute().publish(registry, "call-1")

        asyncio.run(registry.terminate_call_wait("call-1", intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup")))

        self.assertIsNotNone(registry.event_context("call-1"))
        self.assertNotIn("call-1", registry.sessions)
        self.assertIsNone(registry.artifact_for("call-1", "pending_invite"))
        self.assertIsNone(registry.artifact_for("call-1", "pending_route"))

    def test_old_route_cannot_detach_a_successor_or_publish_again(self) -> None:
        registry = _registry()
        first = PendingRoute()
        first.publish(registry, "call")
        second = PendingRoute()
        second.publish(registry, "call")
        self.assertFalse(first.withdraw())
        with self.assertRaises(RuntimeError):
            first.publish(registry, "call")
        self.assertIs(registry.sessions["call"].artifacts.pending_route, second)
        self.assertTrue(second.withdraw())

    def test_pending_route_begins_its_authoritative_call_generation(self) -> None:
        registry = _registry()

        route = PendingRoute()
        route.publish(registry, "route-first")

        session = registry.sessions["route-first"]
        assert session.state == "connecting"
        assert session.owner == "router"
        assert registry.get_session("route-first") is not None
        assert registry.artifact_for("route-first", "pending_route") is route

    def test_endpoint_claims_are_atomic_and_released_by_leg_teardown(self) -> None:
        registry = _registry()
        endpoints = _EndpointRegistryStub()
        registry.bind_endpoint_registry(endpoints)
        registry.upsert("source", state="connecting", owner="router")
        registry.claim_endpoint("source", "caller", role="source")
        registry.claim_endpoint("source", "callee", role="destination")
        sip_calls.attach_sip_client(registry, "source", "destination-leg", object(), state="ringing")

        asyncio.run(
            registry.terminate_call_wait(
                "destination-leg",
                intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup"),
            )
        )

        self.assertEqual(endpoints.active, {})
        self.assertCountEqual(
            endpoints.releases,
            [("caller", "source"), ("callee", "source")],
        )
        self.assertEqual(registry.endpoint_claims_snapshot(), {})

    def test_busy_endpoint_claim_never_records_partial_ownership(self) -> None:
        registry = _registry()
        endpoints = _EndpointRegistryStub()
        endpoints.active["kitchen"] = "existing"
        registry.bind_endpoint_registry(endpoints)

        with self.assertRaisesRegex(ValueError, "kitchen is busy"):
            registry.claim_endpoint("new-call", "kitchen")

        self.assertEqual(registry.endpoint_claims_snapshot(), {})
        self.assertEqual(endpoints.active, {"kitchen": "existing"})

    def test_clear_runtime_releases_endpoint_claims_before_indexes(self) -> None:
        registry = _registry()
        endpoints = _EndpointRegistryStub()
        registry.bind_endpoint_registry(endpoints)
        registry.upsert("call-1", state="in_call", owner="bridge")
        registry.claim_endpoint("call-1", "office")

        asyncio.run(registry.shutdown())
        registry.clear_runtime()

        self.assertEqual(endpoints.active, {})
        self.assertEqual(registry.endpoint_claims_snapshot(), {})
        self.assertEqual(registry.sessions, {})

    def test_source_call_can_adopt_provisional_physical_state_token(self) -> None:
        registry = _registry()
        endpoints = _EndpointRegistryStub()
        endpoints.active["kiosk"] = "physical:kiosk"
        registry.bind_endpoint_registry(endpoints)

        registry.claim_endpoint(
            "sip-call",
            "kiosk",
            role="source",
            adopt_transport=True,
        )

        self.assertEqual(endpoints.active["kiosk"], "sip-call")
        asyncio.run(registry.terminate_call_wait("sip-call", intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup")))
        self.assertEqual(endpoints.active, {})

    def test_controller_identity_is_sticky_and_preserves_first_ha_context(self) -> None:
        registry = _registry()
        registry.upsert("call-1", state="calling", owner='browser_phone')
        first_context = types.SimpleNamespace(user_id="user-a", id="context-a")
        duplicate_context = types.SimpleNamespace(user_id="user-a", id="context-b")

        session = registry.bind_controller("call-1", context=first_context)
        duplicate = registry.bind_controller("call-1", context=duplicate_context)

        self.assertIs(session, duplicate)
        self.assertEqual(session.metadata["controller_user_id"], "user-a")
        self.assertIs(session.metadata["ha_context"], first_context)

    def test_controller_identity_cannot_be_reassigned_to_another_user(self) -> None:
        registry = _registry()
        registry.upsert("call-1", state="ringing", owner='browser_phone')
        registry.bind_controller("call-1", user_id="user-a")

        with self.assertRaisesRegex(ValueError, "already controlled"):
            registry.bind_controller("call-1", user_id="user-b")

        self.assertEqual(
            registry.sessions["call-1"].metadata["controller_user_id"],
            "user-a",
        )

    def test_local_bridge_has_one_sticky_controller_per_phone_leg(self) -> None:
        registry = _registry()
        registry.upsert(
            "call-1",
            state="ringing",
            owner="local_bridge",
        )
        registry.scope_controllers_by_endpoint("call-1", "kitchen")

        registry.bind_controller("call-1", user_id="user-a", endpoint_id="kitchen")
        registry.bind_controller("call-1", user_id="user-b", endpoint_id="office")

        session = registry.sessions["call-1"]
        self.assertEqual(
            session.metadata["controller_user_ids"],
            {"kitchen": "user-a", "office": "user-b"},
        )
        self.assertNotIn("controller_user_id", session.metadata)
        with self.assertRaisesRegex(ValueError, "endpoint kitchen"):
            registry.bind_controller("call-1", user_id="user-c", endpoint_id="kitchen")

    def test_existing_controller_transfers_to_endpoint_scope(self) -> None:
        registry = _registry()
        registry.upsert("call-1", state="ringing", owner='browser_phone')
        registry.bind_controller("call-1", user_id="user-a")

        session = registry.scope_controllers_by_endpoint("call-1", "kitchen")
        registry.bind_controller("call-1", user_id="user-b", endpoint_id="office")

        self.assertTrue(session.metadata["local_bridge"])
        self.assertNotIn("controller_user_id", session.metadata)
        self.assertEqual(
            session.metadata["controller_user_ids"],
            {"kitchen": "user-a", "office": "user-b"},
        )

    def test_internal_context_survives_later_admin_media_binding(self) -> None:
        registry = _registry()
        registry.upsert("call-1", state="in_call", owner='browser_phone')
        automation_context = types.SimpleNamespace(user_id=None, id="automation")

        registry.bind_controller("call-1", context=automation_context)
        session = registry.bind_controller("call-1", user_id="admin")

        self.assertEqual(session.metadata["controller_user_id"], "admin")
        self.assertIs(session.metadata["ha_context"], automation_context)


class AutomationEventTypeTest(unittest.TestCase):
    def test_maps_routing_and_call_lifecycle_to_native_event_types(self) -> None:
        cases = (
            ({"state": "route_requested", "direction": "incoming"}, "route_requested"),
            ({"state": "connecting", "direction": "incoming"}, "state_changed"),
            (
                {
                    "state": "connecting",
                    "direction": "incoming",
                    "event_type": "forwarding",
                },
                "forwarding",
            ),
            ({"state": "connecting", "direction": "outgoing"}, "calling"),
            ({"state": "calling", "direction": "outgoing"}, "outgoing_call"),
            ({"state": "remote_ringing"}, "remote_ringing"),
            ({"state": "in_call"}, "answered"),
            ({"state": "in_call", "direction": "outgoing"}, "connected"),
            ({"state": "idle", "type": "ended"}, "ended"),
        )
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(
                    automation_routing.automation_event_type(payload),
                    expected,
                )

    def test_deadline_only_matches_the_armed_state_revision(self) -> None:
        self.assertTrue(
            automation_routing.deadline_is_current(
                "ringing", 3, armed_state="ringing", armed_sequence=3
            )
        )
        self.assertFalse(
            automation_routing.deadline_is_current(
                "in_call", 4, armed_state="ringing", armed_sequence=3
            )
        )
        self.assertFalse(
            automation_routing.deadline_is_current(
                "ringing", 5, armed_state="ringing", armed_sequence=3
            )
        )

    def test_forward_call_id_is_inferred_only_when_unambiguous(self) -> None:
        self.assertEqual(
            automation_routing.resolve_forward_call_id("", {"call-1": {}}, {}),
            "call-1",
        )
        self.assertEqual(
            automation_routing.resolve_forward_call_id(
                "chosen", {"call-1": {}}, {"call-2": object()}
            ),
            "chosen",
        )
        with self.assertRaisesRegex(ValueError, "No forwardable"):
            automation_routing.resolve_forward_call_id("", {}, {})
        with self.assertRaisesRegex(ValueError, "More than one"):
            automation_routing.resolve_forward_call_id(
                "", {"call-1": {}}, {"call-2": object()}
            )

    def test_initial_destination_call_id_is_inferred_only_for_one_pending_route(
        self,
    ) -> None:
        self.assertEqual(
            automation_routing.resolve_pending_route_call_id("", {"call-1": {}}),
            "call-1",
        )
        self.assertEqual(
            automation_routing.resolve_pending_route_call_id(
                "chosen", {"call-1": {}, "call-2": {}}
            ),
            "chosen",
        )
        with self.assertRaisesRegex(ValueError, "No inbound route"):
            automation_routing.resolve_pending_route_call_id("", {})
        with self.assertRaisesRegex(ValueError, "More than one inbound route"):
            automation_routing.resolve_pending_route_call_id(
                "", {"call-1": {}, "call-2": {}}
            )


if __name__ == "__main__":
    unittest.main()


class CanonicalCallStateTest(unittest.TestCase):
    def test_browser_caller_is_answered_when_a_local_application_takes_ownership(self):
        from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
        from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint

        for owner in ('voicemail', 'parking'):
            with self.subTest(owner=owner):
                calls = _registry()
                endpoints = EndpointRegistry()
                endpoints.register(PhoneEndpoint(
                    endpoint_id='caller', name='Caller', kind='browser',
                ))
                endpoints.register(PhoneEndpoint(
                    endpoint_id='mailbox-phone', name='Mailbox phone', kind='sip_account',
                ))
                calls.bind_endpoint_registry(endpoints)
                session = calls.upsert(
                    'application-call', state='calling', owner='browser_phone',
                    endpoint_id='caller', source_endpoint_id='caller',
                    dest_endpoint_id='mailbox-phone',
                )
                calls.claim_endpoint(session.call_id, 'caller', role='source')
                calls.observe_leg(session.call_id, 'browser:caller', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                    endpoint_id='caller', state='calling', generation=session.generation)
                caller_leg = session.legs['browser:caller']
                token = session.token

                # LocalCallApplication changes the application owner first and
                # commits its answer later, retaining the original browser leg.
                calls.transition(session.call_id, owner=owner, route_kind=owner,
                                 expected_generation=token.generation)
                self.assertEqual(caller_leg.state, 'calling')
                _answer_web_leg(calls, session, caller_leg, owner=owner)

                self.assertEqual(session.state, 'in_call')
                self.assertEqual(session.owner, owner)
                self.assertEqual(session.token, token)
                self.assertIs(session.legs['browser:caller'], caller_leg)
                self.assertEqual(caller_leg.state, 'in_call')
                self.assertEqual(caller_leg.phase.value, 'answered')
                self.assertEqual(session.endpoint_claims, {'caller': 'source'})
                self.assertNotIn('browser:mailbox-phone', session.legs)
                committed = next(leg for leg in session.committed_state.legs
                                 if leg.leg_id == 'browser:caller')
                self.assertEqual(committed.state, 'in_call')

    def test_answered_browser_caller_does_not_regress_during_application_reroute(self):
        calls = _registry()
        calls.bind_endpoint_registry(_EndpointRegistryStub())
        session = calls.upsert('retained-application-caller', state='in_call',
                               owner='browser_phone', endpoint_id='caller',
                               source_endpoint_id='caller')
        calls.claim_endpoint(session.call_id, 'caller', role='source')
        calls.observe_leg(session.call_id, 'browser:caller', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id='caller', state='in_call', generation=session.generation)
        leg = session.legs['browser:caller']
        for state in ('connecting', 'calling', 'remote_ringing'):
            with self.subTest(state=state):
                calls.transition(session.call_id, state=state, owner='router',
                                 expected_generation=session.generation)
                self.assertEqual(session.state, 'in_call')
                self.assertEqual(leg.state, 'in_call')
                self.assertEqual(leg.phase.value, 'answered')

    def test_application_answer_does_not_revive_retired_browser_participant(self):
        for released in (False, True):
            with self.subTest(released=released):
                calls = _registry()
                calls.bind_endpoint_registry(_EndpointRegistryStub())
                session = calls.upsert('retired-caller', state='calling',
                                       owner='browser_phone', endpoint_id='caller',
                                       source_endpoint_id='caller')
                calls.claim_endpoint(session.call_id, 'caller', role='source')
                calls.observe_leg(session.call_id, 'browser:caller', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                    endpoint_id='caller', state='calling', generation=session.generation)
                if released:
                    calls.release_endpoint_claim(session.call_id, 'caller')
                else:
                    calls.observe_leg(session.call_id, 'browser:caller',
                                      kind=LegKind.BROWSER, role='browser_phone', projects_account=True, endpoint_id='caller',
                                      state='cancelled', generation=session.generation)
                calls.transition(session.call_id, state='in_call', owner='voicemail',
                                 expected_generation=session.generation)
                self.assertEqual(session.legs['browser:caller'].state, 'cancelled')
                self.assertEqual(session.legs['browser:caller'].phase.value, 'closed')
                self.assertEqual('caller' in session.endpoint_claims, not released)

    def test_application_answer_does_not_create_a_new_browser_leg(self):
        calls = _registry()
        calls.bind_endpoint_registry(_EndpointRegistryStub())
        session = calls.upsert('no-browser-leg', state='calling', owner='router',
                               endpoint_id='caller', source_endpoint_id='caller')
        calls.claim_endpoint(session.call_id, 'caller', role='source')
        self.assertFalse(session.legs)
        calls.transition(session.call_id, state='in_call', owner='voicemail',
                         expected_generation=session.generation)
        self.assertFalse(session.legs)

    def test_publishing_other_endpoint_state_cannot_change_control_context(self):
        calls = _registry()
        session = calls.upsert('canonical', state='ringing', owner='browser_phone')
        call_occurrence.event_fields(calls, session.call_id, 'ringing')
        before = (session.event_context.state, session.event_context.sequence)
        call_occurrence.event_fields(calls, session.call_id, 'remote_ringing')
        self.assertEqual((session.event_context.state, session.event_context.sequence), before)

    def test_driver_answer_confirms_only_its_exact_browser_leg(self):
        calls = _registry()
        calls.bind_endpoint_registry(_EndpointRegistryStub(browser_endpoints={"browser-b", "unrelated"}))
        session = calls.upsert('canonical', state='ringing', owner='browser_phone',
                               endpoint_id='browser-b', dest_endpoint_id='browser-b')
        calls.observe_leg(session.call_id, 'browser:browser-b', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                          endpoint_id='browser-b', state='ringing')
        calls.observe_leg(session.call_id, 'browser:unrelated', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                          endpoint_id='unrelated', state='ringing')
        calls.claim_endpoint(session.call_id, 'browser-b', role='destination')
        calls.transition(session.call_id, state='in_call', owner='browser_phone',
                         expected_generation=session.generation)
        self.assertEqual(session.legs['browser:browser-b'].state, 'ringing')
        _answer_web_leg(calls, session, session.legs['browser:browser-b'], owner='browser_phone')
        self.assertEqual(session.legs['browser:browser-b'].state, 'in_call')
        self.assertEqual(session.legs['browser:unrelated'].state, 'ringing')

    def test_owner_label_never_creates_a_browser_participant(self):
        calls = _registry()
        calls.bind_endpoint_registry(_EndpointRegistryStub())
        session = calls.upsert('unadmitted-browser', state='ringing', owner='browser_phone',
            endpoint_id='caller', source_endpoint_id='caller')
        calls.claim_endpoint(session.call_id, 'caller', role='source')
        calls.transition(session.call_id, state='in_call', owner='browser_phone')
        self.assertFalse(session.legs)

    def test_adoption_never_replaces_materialised_control_context(self):
        calls = _registry()
        calls.observe_external_state('physical:esp', 'calling')
        calls.observe_external_state('physical:esp', 'remote_ringing')
        session = calls.upsert('sip-call', state='in_call', owner='browser_phone')
        original = session.event_context
        calls.adopt_event_observation('physical:esp', session.call_id)
        self.assertIs(session.event_context, original)
        self.assertEqual(session.event_context.state, 'in_call')

    def test_nested_bridge_mutation_emits_one_immutable_result(self):
        calls = _registry()
        seen = []
        calls.subscribe_state(seen.append)
        with calls.state_operation():
            calls.upsert('source', state='ringing', owner='bridge')
            calls.observe_leg('source', 'source', kind=LegKind.SIP, role='caller', state='ringing')
            sip_calls.attach_sip_client(calls, 'source', 'destination', object(), state='ringing')
            calls.set_bridge_link('source', 'destination')
        self.assertEqual(len(seen), 1)
        self.assertEqual({leg.leg_id for leg in seen[0].legs}, {'source', 'destination'})
        original = seen[0]
        calls.transition('source', state='in_call')
        self.assertEqual(original.state, 'ringing')
        count = len(seen)
        call_occurrence.event_fields(calls, 'source', 'remote_ringing')
        self.assertEqual(len(seen), count)

    def test_failed_handoff_restores_state_before_observers_run(self):
        from custom_components.voip_stack.pbx.call.session import SessionHandoff
        calls = _registry()
        session = calls.upsert('handoff', state='ringing', owner='router', callee='Original')
        calls.observe_leg(session.call_id, 'destination', kind=LegKind.SIP, role='callee', state='ringing')
        seen = []
        calls.subscribe_state(seen.append)
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            with SessionHandoff(calls, session):
                calls.transition(session.call_id, state='in_call', callee='Replacement')
                calls.observe_leg(session.call_id, 'destination', kind=LegKind.SIP, role='callee', state='in_call')
                raise RuntimeError('injected')
        self.assertEqual(session.state, 'ringing')
        self.assertEqual(session.callee, 'Original')
        self.assertEqual(session.legs['destination'].state, 'ringing')
        self.assertEqual(seen, [])
