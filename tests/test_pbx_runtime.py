from __future__ import annotations

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _load_module(name: str):
    if "custom_components" not in sys.modules:
        root_pkg = types.ModuleType("custom_components")
        root_pkg.__path__ = [str(ROOT / "custom_components")]
        sys.modules["custom_components"] = root_pkg
    if PKG_NAME not in sys.modules:
        package = types.ModuleType(PKG_NAME)
        package.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = package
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


_load_module("session_cleanup")
endpoint_session = _load_module("endpoint_session")
pbx_runtime = _load_module("pbx_runtime")
SessionPhase = endpoint_session.SessionPhase
RuntimePhase = pbx_runtime.RuntimePhase
SipEndpointRuntime = pbx_runtime.SipEndpointRuntime


def _registry_runtime():
    runtime = SipEndpointRuntime()
    return runtime, runtime


class SipEndpointRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_observed_participant_has_complete_authority_at_its_first_notification(self):
        routing = _load_module("routing_selection")
        terminal = _load_module("fsm").TerminalReason
        for state, phase, cause in (
            ("ringing", endpoint_session.LegPhase.RINGING, None),
            ("declined", endpoint_session.LegPhase.CLOSED, terminal.DECLINED),
        ):
            with self.subTest(state=state):
                registry = SipEndpointRuntime()
                registry.activate()
                session = registry.upsert("observed", state="ringing", owner="router")
                selection = routing.DestinationSelection.collected("221")
                observed = []

                def changed(snapshot):
                    leg = session.legs.get("browser:desk")
                    if leg is not None:
                        observed.append((leg.state, leg.phase, leg.selection,
                            tuple(activity.cause for activity in snapshot.activities)))

                unsubscribe = registry.subscribe_state(changed)
                try:
                    registry.observe_leg(session.call_id, "browser:desk", role="ha_softphone",
                        endpoint_id="desk", state=state, selection=selection, cause=cause)
                    self.assertEqual(observed, [(state, phase, selection,
                        () if cause is None else (cause,))])
                finally:
                    unsubscribe()
                    await registry.shutdown()

    async def test_claim_is_owned_before_notification_and_busy_refusal_rolls_back(self):
        endpoints_module = _load_module("endpoint_registry")
        phones_module = _load_module("phone_endpoint")
        endpoints = endpoints_module.EndpointRegistry()
        endpoints.register(phones_module.PhoneEndpoint(endpoint_id="desk", name="Desk", kind="sip_account"))
        runtime = SipEndpointRuntime()
        runtime.activate()
        runtime.bind_endpoint_registry(endpoints)
        first = runtime.upsert("first", state="ringing", owner="router")
        observed = []
        endpoints.subscribe(lambda event: observed.append((event.endpoint.active_call_id, dict(first.endpoint_claims))))
        runtime.claim_endpoint("first", "desk", role="destination")
        self.assertEqual(observed, [("first", {"desk": "destination"})])
        other = runtime.upsert("other", state="connecting", owner="router")
        revision = other.revision
        with self.assertRaises(endpoints_module.EndpointBusyError):
            runtime.claim_endpoint("other", "desk", role="destination")
        self.assertFalse(other.endpoint_claims)
        self.assertFalse(other.resources)
        self.assertEqual(other.revision, revision)
        self.assertEqual(endpoints.get("desk").active_call_id, "first")
        await runtime.shutdown()

    async def test_transferred_claim_is_never_published_idle_or_owned_twice(self):
        endpoints_module = _load_module("endpoint_registry")
        phones_module = _load_module("phone_endpoint")
        endpoints = endpoints_module.EndpointRegistry()
        endpoints.register(phones_module.PhoneEndpoint(endpoint_id="desk", name="Desk", kind="sip_account"))
        runtime = SipEndpointRuntime()
        runtime.activate()
        runtime.bind_endpoint_registry(endpoints)
        old = runtime.upsert("old", state="in_call", owner="bridge")
        new = runtime.upsert("new", state="connecting", owner="bridge")
        runtime.claim_endpoint("old", "desk", role="destination")
        observed = []
        endpoints.subscribe(lambda event: observed.append((
            event.endpoint.active_call_id, "desk" in old.endpoint_claims, "desk" in new.endpoint_claims,
        )))
        runtime.transfer_endpoint_claim("old", "new", "desk")
        self.assertEqual(observed, [("new", False, True)])
        with self.assertRaises(ValueError):
            runtime.transfer_endpoint_claim("old", "new", "desk")
        await runtime.terminate_call_wait("old", intent=legacy_intent_for(runtime.terminate_call_wait, "forwarded"))
        self.assertEqual(endpoints.get("desk").active_call_id, "new")
        await runtime.terminate_call_wait("new", intent=legacy_intent_for(runtime.terminate_call_wait, "remote_hangup"))
        self.assertEqual(endpoints.get("desk").active_call_id, "")
        self.assertFalse(runtime.endpoint_claims_snapshot())
        await runtime.shutdown()

    async def test_sip_consultation_retains_each_claim_until_its_own_cleanup(self):
        endpoints_module = _load_module("endpoint_registry")
        phones_module = _load_module("phone_endpoint")
        for kind, first_closed in ((kind, first_closed) for kind in ("sip_account", "esphome")
                                  for first_closed in ("original", "consultation")):
            with self.subTest(kind=kind, first_closed=first_closed):
                endpoints = endpoints_module.EndpointRegistry()
                endpoints.register(phones_module.PhoneEndpoint(
                    endpoint_id="desk", name="Desk", kind=kind,
                ))
                runtime = SipEndpointRuntime()
                runtime.activate()
                runtime.bind_endpoint_registry(endpoints)
                runtime.upsert("original", state="in_call", owner="router")
                runtime.claim_endpoint("original", "desk", role="destination")
                runtime.upsert("consultation", state="connecting", owner="router")
                runtime.claim_endpoint("consultation", "desk", role="source", adopt_transport=True)
                self.assertEqual(endpoints.get("desk").active_call_id, "original")
                runtime.upsert("unrelated", state="connecting", owner="router")
                with self.assertRaises(endpoints_module.EndpointBusyError):
                    runtime.claim_endpoint("unrelated", "desk", role="destination")
                await runtime.terminate_call_wait(first_closed, intent=legacy_intent_for(runtime.terminate_call_wait, "remote_hangup"))
                remaining = "consultation" if first_closed == "original" else "original"
                self.assertEqual(endpoints.get("desk").active_call_id, remaining)
                self.assertEqual(set(runtime.get_session(remaining).endpoint_claims), {"desk"})
                self.assertFalse(endpoints.release_call("desk", first_closed))
                self.assertEqual(endpoints.get("desk").active_call_id, remaining)
                await runtime.terminate_call_wait(remaining, intent=legacy_intent_for(runtime.terminate_call_wait, "remote_hangup"))
                self.assertEqual(endpoints.get("desk").active_call_id, "")
                await runtime.shutdown()
                self.assertFalse(runtime.endpoint_claims_snapshot())

    async def test_consultation_does_not_allow_busy_browser_or_unanswered_native_phone(self):
        endpoints_module = _load_module("endpoint_registry")
        phones_module = _load_module("phone_endpoint")
        for kind, state in (("browser", "in_call"), ("esphome", "ringing"), ("sip_account", "ringing")):
            with self.subTest(kind=kind, state=state):
                endpoints = endpoints_module.EndpointRegistry()
                endpoints.register(phones_module.PhoneEndpoint(endpoint_id="phone", name="Phone", kind=kind))
                runtime = SipEndpointRuntime()
                runtime.activate()
                runtime.bind_endpoint_registry(endpoints)
                runtime.upsert("original", state=state, owner="router")
                runtime.claim_endpoint("original", "phone", role="destination")
                runtime.upsert("consultation", state="connecting", owner="router")
                with self.assertRaises(endpoints_module.EndpointBusyError):
                    runtime.claim_endpoint("consultation", "phone", role="source", adopt_transport=True)
                self.assertEqual(endpoints.get("phone").active_call_id, "original")
                await runtime.shutdown()

    async def test_answered_sip_leg_can_consult_before_parent_bridge_commits(self):
        endpoints_module = _load_module("endpoint_registry")
        phones_module = _load_module("phone_endpoint")
        for leg_state, confirmed in (("ringing", False), ("in_call", True), ("ringing", True)):
            with self.subTest(leg_state=leg_state, confirmed=confirmed):
                endpoints = endpoints_module.EndpointRegistry()
                endpoints.register(phones_module.PhoneEndpoint(endpoint_id="desk", name="Desk", kind="sip_account"))
                runtime = SipEndpointRuntime()
                runtime.activate()
                runtime.bind_endpoint_registry(endpoints)
                original = runtime.upsert("original", state="remote_ringing", owner="bridge", target_endpoint_id="desk")
                runtime.claim_endpoint("original", "desk", role="destination")
                leg = runtime.add_leg("original", "desk-dialog", role="callee", state=leg_state)
                leg.dialog = types.SimpleNamespace(dialog=object() if confirmed else None)
                runtime.set_bridge_link("original", "desk-dialog")
                runtime.upsert("consultation", state="connecting", owner="router")
                try:
                    if not confirmed:
                        with self.assertRaises(endpoints_module.EndpointBusyError):
                            runtime.claim_endpoint("consultation", "desk", role="source", adopt_transport=True)
                    else:
                        runtime.claim_endpoint("consultation", "desk", role="source", adopt_transport=True)
                        self.assertEqual(original.state, "remote_ringing")
                        self.assertEqual(endpoints.get("desk").active_call_id, "original")
                        self.assertIn("desk", runtime.get_session("consultation").endpoint_claims)
                finally:
                    await runtime.shutdown()

    async def test_dark_runtime_has_no_io_and_rejects_calls(self) -> None:
        runtime = SipEndpointRuntime()

        self.assertIs(runtime.phase, RuntimePhase.DARK)
        self.assertIsNone(runtime.component("udp_listener"))
        with self.assertRaisesRegex(RuntimeError, "not active"):
            runtime.create_session("call-1")

    async def test_live_bridge_requires_lifecycle_owner_before_registration(
        self,
    ) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()
        registry.upsert("source", state="ringing", owner="router")

        with self.assertRaisesRegex(ValueError, "requires a lifecycle task"):
            registry.register_bridge(
                source_call_id="source",
                dest_call_id="destination",
                client=object(),
                state="connecting",
            )

        self.assertEqual(registry.bridge_links_snapshot(), {})
        self.assertEqual(registry.sip_clients_snapshot(), {})
        self.assertNotIn("destination", registry.leg_index)
        await registry.terminate_call_wait("source", intent=legacy_intent_for(registry.terminate_call_wait, "cancelled"))
        await runtime.shutdown()

    async def test_runtime_owns_generations_and_retires_derived_indexes(self) -> None:
        runtime = SipEndpointRuntime()
        runtime.activate()

        first = runtime.create_session("call-1", origin="trunk")
        runtime.transition("call-1", state="route_requested")
        self.assertIs(first.phase, SessionPhase.ROUTING)
        first.update_metadata(destination="100")
        runtime.observe_leg("call-1", "leg-1", role="sip")
        token = first.token

        self.assertIs(runtime.get_session("call-1", generation=token.generation), first)
        await first.terminate(endpoint_session.TerminationIntent.from_external("cancelled"))
        self.assertIsNone(runtime.get_session("call-1"))
        self.assertNotIn("leg-1", runtime.leg_index)
        self.assertIsNone(runtime.event_context("leg-1"))
        self.assertTrue(runtime.is_terminated("call-1", generation=token.generation))

        second = runtime.create_session("call-1")
        self.assertGreater(second.generation, token.generation)
        self.assertFalse(second.owns(token))
        self.assertIsNot(second.event_context, first.event_context)
        self.assertEqual(second.event_context.sequence, 0)

    async def test_cleanup_retains_only_the_bounded_terminal_event_summary(self) -> None:
        runtime = SipEndpointRuntime()
        runtime.activate()
        session = runtime.create_session("call-1")
        runtime.transition("call-1", state="in_call")
        runtime.event_fields("call-1", "in_call")
        runtime.record_route("call-1", action="forward", destination="Casa")

        await session.terminate(endpoint_session.TerminationIntent.from_external("remote_hangup"))

        context = runtime.event_context("call-1")
        assert context is not None
        self.assertEqual(context.state, "idle")
        self.assertEqual(context.sequence, 2)
        self.assertEqual(context.route_history[-1]["destination"], "Casa")
        self.assertTrue(runtime.claim_terminal_summary("call-1"))
        self.assertFalse(runtime.claim_terminal_summary("call-1"))

    async def test_duplicate_live_call_id_is_rejected(self) -> None:
        runtime = SipEndpointRuntime()
        runtime.activate()
        runtime.create_session("same")

        with self.assertRaisesRegex(ValueError, "already active"):
            runtime.create_session("same")

    async def test_completed_named_task_can_be_reused_before_its_forget_callback(self):
        runtime = SipEndpointRuntime()
        runtime.activate()
        runtime.create_session("call-1")
        result = asyncio.get_running_loop().create_future()
        stop = asyncio.Event()

        async def continue_route():
            replacement = asyncio.create_task(stop.wait())
            try:
                result.set_result(runtime.own_task("call-1", replacement, name="forward"))
            except Exception as error:
                replacement.cancel()
                result.set_exception(error)

        async def first_route():
            runtime.own_task("call-1", asyncio.create_task(continue_route()))

        first = asyncio.create_task(first_route())
        runtime.own_task("call-1", first, name="forward")
        try:
            self.assertTrue(await asyncio.wait_for(result, 1))
            self.assertTrue(first.done())
            self.assertIsNot(runtime.task_for("call-1", "forward"), first)
            self.assertEqual(runtime.named_task_count("forward"), 1)
        finally:
            await runtime.shutdown()

    async def test_named_call_task_replacement_has_one_authoritative_owner(
        self,
    ) -> None:
        runtime = SipEndpointRuntime()
        runtime.activate()
        runtime.create_session("call-1")
        first = asyncio.create_task(asyncio.sleep(10))
        second = asyncio.create_task(asyncio.sleep(10))

        self.assertTrue(runtime.own_task("call-1", first, name="deadline"))
        self.assertIs(runtime.cancel_task("call-1", "deadline"), first)
        self.assertTrue(runtime.own_task("call-1", second, name="deadline"))
        await asyncio.sleep(0)

        self.assertTrue(first.cancelled())
        self.assertIs(runtime.task_for("call-1", "deadline"), second)
        self.assertEqual(runtime.named_task_count("deadline"), 1)

        await runtime.shutdown()
        self.assertTrue(second.cancelled())

    async def test_stale_termination_cannot_remove_new_generation(self) -> None:
        runtime = SipEndpointRuntime()
        runtime.activate()
        first = runtime.create_session("same")
        await first.terminate(endpoint_session.TerminationIntent.from_external("done"))
        second = runtime.create_session("same")

        runtime._on_terminated(
            first, await first.terminate(endpoint_session.TerminationIntent.from_external("late"))
        )

        self.assertIs(runtime.get_session("same"), second)

    async def test_shutdown_stops_calls_before_endpoint_components(self) -> None:
        events: list[str] = []
        runtime = SipEndpointRuntime()

        async def close(name: str) -> None:
            events.append(name)

        runtime.attach_component("udp_listener", object(), closer=lambda: close("udp"))
        runtime.attach_component("trunk", object(), closer=lambda: close("trunk"))
        runtime.attach_component("extra", object(), closer=lambda: close("extra"))
        runtime.activate()
        session = runtime.create_session("call-1")
        session.add_resource("relay", object(), lambda _reason: close("call"))

        await runtime.shutdown()

        self.assertEqual(events, ["call", "trunk", "udp", "extra"])
        self.assertIs(runtime.phase, RuntimePhase.STOPPED)
        self.assertEqual(runtime.calls, {})

    async def test_shutdown_continues_after_component_close_failure(self) -> None:
        events: list[str] = []
        runtime = SipEndpointRuntime()

        async def broken() -> None:
            events.append("trunk")
            raise OSError("close failed")

        async def close_udp() -> None:
            events.append("udp")

        runtime.attach_component("trunk", object(), closer=broken)
        runtime.attach_component("udp_listener", object(), closer=close_udp)
        runtime.activate()

        await runtime.shutdown()

        self.assertEqual(events, ["trunk", "udp"])
        self.assertIs(runtime.phase, RuntimePhase.STOPPED)

    async def test_shutdown_survives_repeated_waiter_cancellation(self) -> None:
        release = asyncio.Event()
        runtime = SipEndpointRuntime()
        runtime.attach_component("udp_listener", object(), closer=release.wait)
        runtime.activate()

        first = asyncio.create_task(runtime.shutdown())
        second = asyncio.create_task(runtime.shutdown())
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        self.assertFalse(first.done())
        self.assertIs(runtime.phase, RuntimePhase.STOPPING)

        release.set()
        await second
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertIs(runtime.phase, RuntimePhase.STOPPED)

    async def test_registry_is_projection_of_runtime_owned_generation(self) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()

        projected = registry.upsert(
            "call-1",
            state="ringing",
            owner="router",
            caller="door",
            callee="home",
        )
        registry.add_leg(
            "call-1",
            "door-leg",
            role="esp",
            state="ringing",
            endpoint_id="door-endpoint",
        )
        authoritative = runtime.get_session("call-1")

        self.assertIsNotNone(authoritative)
        self.assertEqual(projected.generation, authoritative.generation)
        self.assertIs(authoritative.phase, SessionPhase.RINGING)
        self.assertIs(projected, authoritative)
        self.assertNotIn("pbx_phase", authoritative.metadata)
        self.assertEqual(
            authoritative.legs["door-leg"].kind,
            endpoint_session.LegKind.ESPHOME,
        )

        await registry.terminate_call_wait("call-1", intent=legacy_intent_for(registry.terminate_call_wait, "cancelled"))
        await authoritative.terminated.wait()

        self.assertNotIn("call-1", registry.sessions)
        self.assertIsNone(runtime.get_session("call-1"))

    async def test_registry_delegates_terminal_claim_to_session_owner(self) -> None:
        events: list[str] = []
        registry, runtime = _registry_runtime()
        runtime.activate()
        projected = registry.upsert("call-1", state="in_call", owner="bridge")
        authoritative = runtime.get_session("call-1")
        self.assertIsNotNone(authoritative)
        authoritative.add_resource(
            "relay",
            object(),
            lambda reason: events.append(f"relay:{reason}"),
            stage=endpoint_session.CleanupStage.MEDIA,
        )

        self.assertTrue(
            registry.begin_termination(
                "call-1",
                pbx_runtime.TerminationIntent.from_external("remote_hangup"),
            )
        )
        self.assertFalse(
            registry.begin_termination(
                "call-1",
                pbx_runtime.TerminationIntent.from_external("duplicate"),
            )
        )
        self.assertIs(authoritative.phase, SessionPhase.TERMINATING)
        self.assertIs(projected, authoritative)
        self.assertEqual(events, [])

        await registry.terminate_call_wait("call-1", intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup"))
        await authoritative.terminated.wait()

        self.assertEqual(events, ["relay:remote_hangup"])
        self.assertIsNone(runtime.get_session("call-1"))

    async def test_owner_completion_removes_the_call_projection(self) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()
        registry.upsert("call-1", state="in_call", owner="bridge")

        session = runtime.get_session("call-1")
        self.assertIsNotNone(session)
        result = await session.terminate(
            endpoint_session.TerminationIntent.from_external("remote_hangup")
        )

        self.assertIsNotNone(result)
        self.assertNotIn("call-1", registry.sessions)
        self.assertEqual(registry.active_count(), 0)
        self.assertTrue(registry.is_terminated("call-1"))

    async def test_waited_removal_allows_same_call_id_to_change_owner(self) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()

        first = registry.upsert("call-1", state="ringing", owner="router")
        await registry.terminate_call_wait(
            "call-1",
            intent=legacy_intent_for(registry.terminate_call_wait, "local_group_selected"),
        )
        second = registry.upsert(
            "call-1",
            state="connecting",
            owner="local_bridge",
        )

        self.assertGreater(second.generation, first.generation)
        self.assertFalse(registry.is_terminated("call-1"))
        self.assertTrue(registry.is_terminated("call-1", generation=first.generation))
        self.assertTrue(registry.is_generation_current("call-1", second.generation))
        await registry.terminate_call_wait("call-1", intent=legacy_intent_for(registry.terminate_call_wait, "test_complete"))

    async def test_projected_phase_cannot_override_authoritative_phase(self) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()

        registry.upsert("call-1", state="new", owner="router")
        projected = registry.upsert("call-1", state="ringing", owner="router")
        authoritative = runtime.get_session("call-1")

        self.assertIsNotNone(authoritative)
        self.assertIs(projected, authoritative)
        self.assertIs(authoritative.phase, SessionPhase.RINGING)
        self.assertNotIn("pbx_phase", authoritative.metadata)

    async def test_late_public_state_cannot_regress_established_call(self) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()
        session = registry.upsert("call-1", state="in_call")
        registry.transition("call-1", state="ringing")

        self.assertIs(session.phase, SessionPhase.ESTABLISHED)
        self.assertEqual(session.state, "in_call")

    async def test_connecting_call_can_return_to_ringing_after_failed_forward(
        self,
    ) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()
        session = registry.upsert("call-1", state="ringing")
        registry.transition("call-1", state="connecting")
        registry.transition("call-1", state="ringing")

        self.assertIs(session.phase, SessionPhase.RINGING)

    async def test_runtime_component_can_be_adopted_after_activation(self) -> None:
        runtime = SipEndpointRuntime()
        runtime.activate()
        trunk = object()

        runtime.adopt_component("trunk", trunk)
        runtime.adopt_component("trunk", trunk)

        self.assertIs(runtime.component("trunk"), trunk)
        self.assertTrue(runtime.release_component("trunk", trunk))
        self.assertIsNone(runtime.component("trunk"))

    async def test_registry_indexes_are_cleaned_by_session_owned_resources(
        self,
    ) -> None:
        events: list[str] = []

        class Client:
            async def terminate(self) -> None:
                events.append("client-terminate")

            async def close(self) -> None:
                events.append("client-close")

        class Relay:
            async def stop(self) -> None:
                events.append("relay-stop")

        registry, runtime = _registry_runtime()
        runtime.activate()
        client = Client()
        relay = Relay()
        registry.upsert("source", state="ringing", owner="router")
        invite = object()
        registry.set_pending_invite("source", invite)
        route_future = asyncio.get_running_loop().create_future()
        route = {"future": route_future, "destination": "100"}
        registry.set_pending_route("source", route)
        parameter_sets = (b"sps", b"pps")
        registry.cache_video_parameter_sets("source", parameter_sets)
        watcher = asyncio.create_task(asyncio.Event().wait())
        registry.register_bridge(
            source_call_id="source",
            dest_call_id="destination",
            client=client,
            lifecycle_task=watcher,
            state="connecting",
        )
        registry.attach_relay("source", relay)
        media = {"call_id": "source"}
        registry.attach_media("source", media)
        authoritative = runtime.get_session("source")

        self.assertIs(registry.sip_client_for("destination"), client)
        self.assertEqual(registry.bridge_links_snapshot(), {"source": "destination"})
        self.assertIs(registry.artifact_for("source", "pending_invite"), invite)
        self.assertIs(authoritative.artifacts.pending_invite, invite)
        self.assertIs(registry.artifact_for("source", "pending_route"), route)
        self.assertIs(authoritative.artifacts.pending_route, route)
        self.assertEqual(
            registry.artifact_for("source", "video_parameter_sets"), parameter_sets
        )
        self.assertEqual(authoritative.artifacts.video_parameter_sets, parameter_sets)
        self.assertEqual(
            authoritative.metadata["bridge_dest_call_id"],
            "destination",
        )
        self.assertIs(registry.client_watchers_snapshot()["destination"], watcher)
        self.assertIs(
            authoritative.named_tasks["client_watcher:destination"],
            watcher,
        )
        self.assertIs(registry.resource_for("source", "relay"), relay)
        self.assertIs(registry.resource_for("source", "softphone_media"), media)
        self.assertEqual(
            [resource.name for resource in authoritative.resources],
            ["relay:source", "softphone_media:source"],
        )

        await registry.terminate_call_wait("source", intent=legacy_intent_for(registry.terminate_call_wait, "cancelled"))
        await authoritative.terminated.wait()
        await asyncio.sleep(0)

        self.assertTrue(watcher.cancelled())
        self.assertEqual(events, ["relay-stop", "client-terminate", "client-close"])
        self.assertEqual(registry.relays_snapshot(), {})
        self.assertEqual(registry.resources_snapshot("softphone_media"), {})
        self.assertEqual(registry.sip_clients_snapshot(), {})
        self.assertEqual(registry.client_watchers_snapshot(), {})
        self.assertEqual(registry.bridge_links_snapshot(), {})
        self.assertIsNone(registry.artifact_for("source", "pending_invite"))
        self.assertIsNone(registry.artifact_for("source", "pending_route"))
        self.assertEqual(
            route_future.result(),
            {
                "action": "cancel",
                "reason": "Request Terminated",
                "decline_reason": "cancelled",
            },
        )
        self.assertIsNone(registry.artifact_for("source", "video_parameter_sets"))

    async def test_authoritative_session_owns_endpoint_claims_and_cleanup(self) -> None:
        class Endpoints:
            def __init__(self) -> None:
                self.active: dict[str, str] = {}

            def get(self, endpoint_id: str):
                return endpoint_id if endpoint_id in {"caller", "callee"} else None

            def claim_call(self, endpoint_id: str, call_id: str) -> None:
                if endpoint_id in self.active:
                    raise ValueError("busy")
                self.active[endpoint_id] = call_id

            def release_call(self, endpoint_id: str, call_id: str) -> bool:
                if self.active.get(endpoint_id) != call_id:
                    return False
                self.active.pop(endpoint_id)
                return True

        endpoints = Endpoints()
        registry, runtime = _registry_runtime()
        runtime.activate()
        registry.bind_endpoint_registry(endpoints)
        registry.upsert("call-1", state="connecting", owner="router")

        registry.claim_endpoint("call-1", "caller", role="source")
        registry.claim_endpoint("call-1", "callee", role="destination")

        authoritative = runtime.get_session("call-1")
        self.assertEqual(
            authoritative.endpoint_claims,
            {"caller": "source", "callee": "destination"},
        )
        self.assertEqual(
            registry.endpoint_claims_snapshot(),
            {"call-1": authoritative.endpoint_claims},
        )

        await registry.terminate_call_wait("call-1", intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup"))
        await authoritative.terminated.wait()

        self.assertEqual(endpoints.active, {})
        self.assertEqual(registry.endpoint_claims_snapshot(), {})

    async def test_watcher_that_ends_call_is_not_cancelled_by_own_cleanup(self) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()
        registry.upsert("call-1", state="ringing", owner="router")
        completed = asyncio.Event()

        async def watcher_body() -> None:
            await registry.terminate_call_wait("call-1", intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup"))
            await asyncio.sleep(0)
            completed.set()

        watcher = asyncio.create_task(watcher_body())
        registry.attach_client_watcher("call-1", watcher)
        await watcher

        self.assertTrue(completed.is_set())
        self.assertFalse(watcher.cancelled())

    async def test_waited_termination_preserves_cancellation_until_resources_close(self) -> None:
        registry, runtime = _registry_runtime()
        runtime.activate()
        session = registry.upsert('cancel-wait', state='in_call', owner='bridge')
        entered, release = asyncio.Event(), asyncio.Event()
        closed = []
        async def close(reason):
            entered.set()
            await release.wait()
            closed.append(reason)
        session.add_resource('recording', object(), close)
        waiter = asyncio.create_task(registry.terminate_call_wait(session.call_id, intent=legacy_intent_for(registry.terminate_call_wait, 'remote_hangup')))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            waiter.cancel()
            await asyncio.sleep(0)
            waiter.cancel()
            await asyncio.sleep(0)
            self.assertFalse(waiter.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(waiter, 1)
            self.assertEqual(closed, ['remote_hangup'])
            self.assertFalse(registry.sessions)
            self.assertFalse(session._termination_task.result().errors)
        finally:
            release.set()
            await asyncio.gather(waiter, return_exceptions=True)
