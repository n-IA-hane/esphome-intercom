#!/usr/bin/env python3
"""Concurrency tests for browser media WebSocket ownership."""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import importlib
import importlib.util
from pathlib import Path
import sys
import types
import unittest


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"
MODULE_PATH = COMPONENT / "ha/web/websocket_owner.py"
PACKAGE_NAME = "voip_stack_websocket_owner_test"
PACKAGE = types.ModuleType(PACKAGE_NAME)
PACKAGE.__path__ = [str(COMPONENT)]
sys.modules[PACKAGE_NAME] = PACKAGE
LegKind = importlib.import_module(f"{PACKAGE_NAME}.pbx.call.phases").LegKind
SPEC = importlib.util.spec_from_file_location(f"{PACKAGE_NAME}.ha.web.websocket_owner", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
OWNER_MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = OWNER_MODULE
SPEC.loader.exec_module(OWNER_MODULE)

MediaWebSocketOwner = OWNER_MODULE.MediaWebSocketOwner
WebSocketOwnerBusyError = OWNER_MODULE.WebSocketOwnerBusyError
async_claim_media_owner = OWNER_MODULE.async_claim_media_owner
async_claim_call_media_owner = OWNER_MODULE.async_claim_call_media_owner
async_release_media_owner = OWNER_MODULE.async_release_media_owner
async_revoke_media_owners = importlib.import_module(f"{PACKAGE_NAME}.drivers.ws.runtime").async_revoke_media_owners
media_websocket_owner_status = OWNER_MODULE.media_websocket_owner_status


class _MediaRuntime(dict):
    """Test view that keeps legacy assertions readable around the new owner."""

    @property
    def identity_locks(self):
        return self.setdefault("media_identity_locks", {})

    def owners_for(self, channel):
        return self.setdefault(f"{channel}_ws_owners", {})

    def owner_lock_for(self, channel):
        return self.setdefault(f"{channel}_ws_owner_lock", asyncio.Lock())


class _FakeWebSocket:
    def __init__(self, *, fail: bool = False) -> None:
        self.force_close_calls = 0
        self.fail = fail

    def force_close(self) -> None:
        self.force_close_calls += 1
        if self.fail:
            raise RuntimeError("synthetic close failure")


class _FakeTransport:
    def __init__(self, *, fail: bool = False) -> None:
        self.close_calls = 0
        self.fail = fail

    def close(self) -> None:
        self.close_calls += 1
        if self.fail:
            raise RuntimeError("synthetic transport failure")


class _CallRegistry(importlib.import_module(f"{PACKAGE_NAME}.pbx.runtime.registry").CallRegistry):
    """Use actual calls, claims, participants and descriptor ownership."""

    def __init__(self, client_id="", *, endpoint_id="kitchen"):
        super().__init__(allow_dark_sessions=True)
        self.endpoints = importlib.import_module(f"{PACKAGE_NAME}.pbx.account.endpoint_registry").EndpointRegistry()
        self.bind_endpoint_registry(self.endpoints)
        self.softphone_media = {}
        self.add_call("call-1", client_id, endpoint_id=endpoint_id)

    def add_call(self, call_id, client_id="", *, endpoint_id="office"):
        session = self.upsert(call_id, state="in_call")
        session.update_participants(endpoint_id=endpoint_id, source_endpoint_id=endpoint_id)
        self.add_participant(call_id, endpoint_id, client_id, canonical=True)
        return session

    def add_participant(self, call_id, endpoint_id, client_id, *, canonical=False):
        endpoint_type = importlib.import_module(f"{PACKAGE_NAME}.pbx.account.phone_endpoint").PhoneEndpoint
        self.endpoints.register(endpoint_type(endpoint_id=endpoint_id, name=endpoint_id,
            kind="browser", availability="available"))
        self.claim_endpoint(call_id, endpoint_id, role="source" if canonical else "destination")
        self.observe_leg(call_id, f"browser:{endpoint_id}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id=endpoint_id, state="in_call")
        session = self.get_session(call_id)
        session.legs[f"browser:{endpoint_id}"].media_client_id = client_id
        session.bind_media_owner(endpoint_id, client_id)
        descriptor = {"endpoint_id": endpoint_id, "media_client_id": client_id}
        key = "softphone_media" if canonical else f"softphone_media_endpoint:{endpoint_id}"
        self.own_resource(call_id, f"{key}:{call_id}", descriptor, None)
        if canonical:
            self.softphone_media[call_id] = descriptor
        return descriptor


class WebSocketOwnerTest(unittest.IsolatedAsyncioTestCase):
    def test_owner_status_never_exposes_browser_identity(self) -> None:
        key = "kitchen|call-1"
        bucket = _MediaRuntime()
        self.assertEqual(
            media_websocket_owner_status(
                bucket, _CallRegistry(), "call-1", "kitchen", "document-a"
            ),
            "available",
        )
        bucket["audio_ws_owners"] = {key: MediaWebSocketOwner(client_id="document-a")}
        self.assertEqual(
            media_websocket_owner_status(
                bucket,
                _CallRegistry("document-a"),
                "call-1",
                "kitchen",
                "document-a",
            ),
            "self",
        )
        self.assertEqual(
            media_websocket_owner_status(
                bucket,
                _CallRegistry("document-a"),
                "call-1",
                "kitchen",
                "document-b",
            ),
            "other",
        )
        bucket["video_ws_owners"] = {key: object()}
        self.assertEqual(
            media_websocket_owner_status(
                bucket,
                _CallRegistry("document-a"),
                "call-1",
                "kitchen",
                "document-a",
            ),
            "other",
        )

    async def test_handoff_for_one_call_does_not_block_an_unrelated_call(
        self,
    ) -> None:
        bucket = _MediaRuntime()
        registry = _CallRegistry("document-a")
        registry.add_call("call-2", "document-b")
        previous = MediaWebSocketOwner(
            user_id="user-a",
            client_id="document-a",
        )
        await async_claim_call_media_owner(
            bucket,
            registry,
            "call-1",
            "kitchen",
            previous,
            channel="audio",
            timeout=1.0,
        )

        handoff = asyncio.create_task(
            async_claim_call_media_owner(
                bucket,
                registry,
                "call-1",
                "kitchen",
                MediaWebSocketOwner(
                    user_id="user-a",
                    client_id="document-a",
                ),
                channel="audio",
                timeout=1.0,
            )
        )
        await asyncio.wait_for(previous.handoff_requested.wait(), timeout=0.2)

        unrelated = MediaWebSocketOwner(
            user_id="user-b",
            client_id="document-b",
        )
        owners, _lock, owner_key = await asyncio.wait_for(
            async_claim_call_media_owner(
                bucket,
                registry,
                "call-2",
                "office",
                unrelated,
                channel="audio",
                timeout=1.0,
            ),
            timeout=0.2,
        )
        self.assertIs(owners[owner_key], unrelated)

        await async_release_media_owner(
            bucket["audio_ws_owners"],
            bucket["audio_ws_owner_lock"],
            "kitchen|call-1",
            previous,
        )
        await handoff

    def test_pinned_originator_blocks_other_client_before_socket_attach(
        self,
    ) -> None:
        bucket = _MediaRuntime()
        registry = _CallRegistry("android-originator")
        self.assertEqual(
            media_websocket_owner_status(
                bucket,
                registry,
                "call-1",
                "kitchen",
                "pc-observer",
            ),
            "other",
        )
        self.assertEqual(
            media_websocket_owner_status(
                bucket,
                registry,
                "call-1",
                "kitchen",
                "android-originator",
            ),
            "available",
        )

    def test_forwarded_call_keeps_source_and_destination_browser_identities(self):
        bucket = _MediaRuntime()
        registry = _CallRegistry("receiver-document", endpoint_id="reception")
        registry.add_participant("call-1", "caller", "caller-document")
        call = registry.get_session("call-1")
        call.update_participants(source_endpoint_id="caller")
        for endpoint, client, expected in (
            ("caller", "caller-document", "available"),
            ("caller", "receiver-document", "other"),
            ("reception", "receiver-document", "available"),
            ("reception", "caller-document", "other"),
        ):
            self.assertEqual(media_websocket_owner_status(bucket, registry, "call-1", endpoint, client), expected)
        with self.assertRaises(WebSocketOwnerBusyError):
            OWNER_MODULE._set_call_media_client_id(registry, "call-1", "new-source", "caller")
        self.assertEqual(call.media_owner_for("reception"), "receiver-document")
        self.assertEqual(registry.softphone_media["call-1"]["media_client_id"], "receiver-document")
        self.assertEqual(call.media_owner_for("caller"), "caller-document")

    def test_two_browser_descriptors_keep_client_pinning_separate(self):
        registry = _CallRegistry("source-document", endpoint_id="source")
        target = registry.add_participant("call-1", "target", "target-document")
        source = registry.softphone_media["call-1"]
        for endpoint, own_id, other_id in (("source", "source-document", "target-document"),
                                           ("target", "target-document", "source-document")):
            self.assertEqual(media_websocket_owner_status(_MediaRuntime(), registry,
                "call-1", endpoint, own_id), "available")
            self.assertEqual(media_websocket_owner_status(_MediaRuntime(), registry,
                "call-1", endpoint, other_id), "other")
            OWNER_MODULE._set_call_media_client_id(registry, "call-1", own_id, endpoint)
            with self.assertRaises(WebSocketOwnerBusyError):
                OWNER_MODULE._set_call_media_client_id(registry, "call-1", other_id, endpoint)
        self.assertEqual(source["media_client_id"], "source-document")
        self.assertEqual(target["media_client_id"], "target-document")
        self.assertEqual(registry.get_session("call-1").media_owner_for("target"), "target-document")

    def test_document_media_status_is_scoped_to_each_endpoint(self):
        bucket = _MediaRuntime()
        registry = _CallRegistry("caller-document", endpoint_id="office")
        registry.add_participant("call-1", "kitchen", "callee-document")
        self.assertEqual(media_websocket_owner_status(bucket, registry, "call-1",
            "kitchen", "callee-document"), "available")
        self.assertEqual(media_websocket_owner_status(bucket, registry, "call-1",
            "kitchen", "caller-document"), "other")

    async def test_disconnected_other_document_cannot_rebind_call_identity(
        self,
    ) -> None:
        bucket = _MediaRuntime()
        registry = _CallRegistry("closed-document")
        replacement = MediaWebSocketOwner(
            user_id="user-a",
            client_id="reloaded-document",
        )
        revision = registry.get_session("call-1").revision

        with self.assertRaises(WebSocketOwnerBusyError):
            await async_claim_call_media_owner(
                bucket,
                registry,
                "call-1",
                "kitchen",
                replacement,
                channel="audio",
                timeout=1.0,
            )

        self.assertEqual(
            registry.sessions["call-1"].metadata["media_client_id"],
            "closed-document",
        )
        self.assertEqual(
            registry.softphone_media["call-1"]["media_client_id"],
            "closed-document",
        )
        self.assertEqual(registry.sessions["call-1"].revision, revision)

    async def test_live_channel_blocks_other_document_identity_takeover(
        self,
    ) -> None:
        bucket = _MediaRuntime()
        registry = _CallRegistry("document-a")
        first = MediaWebSocketOwner(user_id="user-a", client_id="document-a")
        await async_claim_call_media_owner(
            bucket,
            registry,
            "call-1",
            "kitchen",
            first,
            channel="audio",
            timeout=1.0,
        )

        with self.assertRaises(WebSocketOwnerBusyError):
            await async_claim_call_media_owner(
                bucket,
                registry,
                "call-1",
                "kitchen",
                MediaWebSocketOwner(
                    user_id="user-a",
                    client_id="document-b",
                ),
                channel="video",
                timeout=1.0,
            )

        self.assertEqual(
            registry.sessions["call-1"].metadata["media_client_id"],
            "document-a",
        )
        self.assertEqual(bucket.owners_for("video"), {})

    async def test_disconnected_participant_reconnects_with_the_same_document(self):
        bucket = _MediaRuntime()
        registry = _CallRegistry("office-document", endpoint_id="office")
        descriptor = registry.add_participant("call-1", "kitchen", "kitchen-document")
        call = registry.get_session("call-1")
        leg = find_document_participant(call, "kitchen")
        replacement = MediaWebSocketOwner(user_id="user-a", client_id="kitchen-document")
        owners, _lock, owner_key = await async_claim_call_media_owner(bucket, registry,
            "call-1", "kitchen", replacement, channel="audio", timeout=1.0)
        self.assertIs(owners[owner_key], replacement)
        self.assertIs(find_document_participant(call, "kitchen"), leg)
        self.assertEqual(call.media_owner_for("office"), "office-document")
        self.assertEqual(descriptor["media_client_id"], "kitchen-document")

    async def test_disconnected_participant_rejects_another_document(self):
        bucket = _MediaRuntime()
        registry = _CallRegistry("office-document", endpoint_id="office")
        registry.add_participant("call-1", "kitchen", "kitchen-document")
        call = registry.get_session("call-1")
        revision = call.revision
        for endpoint in ("office", "kitchen"):
            for channel in ("audio", "video"):
                with self.subTest(endpoint=endpoint, channel=channel):
                    with self.assertRaises(WebSocketOwnerBusyError):
                        await async_claim_call_media_owner(bucket, registry, "call-1", endpoint,
                            MediaWebSocketOwner(user_id="same-ha-user", client_id="new-page-document"),
                            channel=channel, timeout=1.0)
        self.assertEqual(call.revision, revision)
        self.assertEqual(bucket.owners_for("audio"), {})
        self.assertEqual(bucket.owners_for("video"), {})
        self.assertEqual(bucket.identity_locks, {})

    async def test_ended_call_cannot_claim_media_ownership(self):
        bucket = _MediaRuntime()
        registry = _CallRegistry("document")
        # Use the same package's typed cause at the registry boundary.
        causes = importlib.import_module(f"{PACKAGE_NAME}.pbx.call.causes")
        termination = importlib.import_module(f"{PACKAGE_NAME}.pbx.call.termination")
        await registry.get_session("call-1").terminate(termination.TerminationIntent(causes.TerminalReason.LOCAL_HANGUP))
        for client_id in ("document", "replacement-document"):
            with self.assertRaises(WebSocketOwnerBusyError):
                await async_claim_call_media_owner(bucket, registry, "call-1", "kitchen",
                    MediaWebSocketOwner(user_id="user-a", client_id=client_id),
                    channel="audio", timeout=1.0)
        self.assertEqual(bucket.owners_for("audio"), {})
        self.assertEqual(bucket.owners_for("video"), {})

    async def test_media_channel_release_preserves_permanent_participant(self):
        registry = _CallRegistry("document")
        call = registry.get_session("call-1")
        leg = find_document_participant(call, "kitchen")
        bucket = _MediaRuntime()
        owners = {}
        for channel in ("audio", "video"):
            owner = MediaWebSocketOwner(user_id="user", client_id="document")
            owners[channel] = owner
            await async_claim_call_media_owner(bucket, registry, "call-1", "kitchen",
                owner, channel=channel, timeout=1.0)
        for channel in ("audio", "video"):
            await async_release_media_owner(bucket.owners_for(channel), bucket.owner_lock_for(channel),
                "kitchen|call-1", owners[channel])
            self.assertTrue(owners[channel].released.is_set())
            self.assertTrue(call.live)
            self.assertIs(find_document_participant(call, "kitchen"), leg)
            self.assertEqual(call.media_owner_for("kitchen"), "document")
        self.assertEqual(bucket.owners_for("audio"), {})
        self.assertEqual(bucket.owners_for("video"), {})

    async def test_old_channel_release_cannot_retire_reconnected_participant(self):
        registry = _CallRegistry("document")
        call = registry.get_session("call-1")
        leg = find_document_participant(call, "kitchen")
        bucket = _MediaRuntime()
        previous = MediaWebSocketOwner(user_id="user", client_id="document")
        owners, lock, key = await async_claim_call_media_owner(bucket, registry, "call-1", "kitchen",
            previous, channel="audio", timeout=1.0)
        await async_release_media_owner(owners, lock, key, previous)
        replacement = MediaWebSocketOwner(user_id="user", client_id="document")
        await async_claim_call_media_owner(bucket, registry, "call-1", "kitchen", replacement,
            channel="audio", timeout=1.0)
        await async_release_media_owner(owners, lock, key, previous)
        self.assertIs(owners[key], replacement)
        self.assertFalse(replacement.released.is_set())
        self.assertIs(find_document_participant(call, "kitchen"), leg)
        self.assertEqual(call.media_owner_for("kitchen"), "document")

    async def test_reconnect_revokes_then_waits_for_previous_teardown(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        previous_ws = _FakeWebSocket()
        previous_transport = _FakeTransport()
        previous = MediaWebSocketOwner(
            websocket=previous_ws,
            transport=previous_transport,  # type: ignore[arg-type]
            user_id="user-a",
            client_id="tab-a",
        )
        owners["call-1"] = previous
        replacement = MediaWebSocketOwner(user_id="user-a", client_id="tab-a")

        claim = asyncio.create_task(
            async_claim_media_owner(
                owners,
                lock,
                "call-1",
                replacement,
                timeout=1.0,
            )
        )
        await asyncio.sleep(0)

        self.assertEqual(previous_ws.force_close_calls, 1)
        self.assertEqual(previous_transport.close_calls, 1)
        self.assertFalse(claim.done())
        await async_release_media_owner(owners, lock, "call-1", previous)
        await claim
        self.assertIs(owners["call-1"], replacement)

    async def test_different_user_cannot_revoke_or_claim_active_media(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        previous_ws = _FakeWebSocket()
        previous_transport = _FakeTransport()
        previous = MediaWebSocketOwner(
            websocket=previous_ws,
            transport=previous_transport,  # type: ignore[arg-type]
            user_id="user-a",
            client_id="tab-a",
        )
        owners["private-call"] = previous

        with self.assertRaises(WebSocketOwnerBusyError):
            await async_claim_media_owner(
                owners,
                lock,
                "private-call",
                MediaWebSocketOwner(user_id="user-b", client_id="tab-b"),
                timeout=1.0,
            )

        self.assertIs(owners["private-call"], previous)
        self.assertEqual(previous_ws.force_close_calls, 0)
        self.assertEqual(previous_transport.close_calls, 0)
        self.assertFalse(previous.handoff_requested.is_set())

    async def test_second_tab_of_same_user_cannot_preempt_active_media(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        previous_ws = _FakeWebSocket()
        previous = MediaWebSocketOwner(
            websocket=previous_ws,
            user_id="user-a",
            client_id="tab-a",
        )
        owners["private-call"] = previous

        with self.assertRaises(WebSocketOwnerBusyError):
            await async_claim_media_owner(
                owners,
                lock,
                "private-call",
                MediaWebSocketOwner(user_id="user-a", client_id="tab-b"),
                timeout=1.0,
            )

        self.assertIs(owners["private-call"], previous)
        self.assertEqual(previous_ws.force_close_calls, 0)
        self.assertFalse(previous.handoff_requested.is_set())

    async def test_late_old_teardown_cannot_remove_replacement(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        replacement = MediaWebSocketOwner()
        owners["call-2"] = replacement
        stale = MediaWebSocketOwner()

        await async_release_media_owner(owners, lock, "call-2", stale)

        self.assertIs(owners["call-2"], replacement)
        self.assertTrue(stale.released.is_set())

    async def test_repeated_cancellation_cannot_interrupt_owner_release(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        owner = MediaWebSocketOwner()
        owners["call-cancel"] = owner

        await lock.acquire()
        release = asyncio.create_task(
            async_release_media_owner(owners, lock, "call-cancel", owner)
        )
        await asyncio.sleep(0)
        release.cancel()
        await asyncio.sleep(0)
        release.cancel()
        await asyncio.sleep(0)
        self.assertFalse(release.done())
        self.assertIs(owners["call-cancel"], owner)
        self.assertFalse(owner.released.is_set())

        lock.release()
        with self.assertRaises(asyncio.CancelledError):
            await release

        self.assertEqual(owners, {})
        self.assertTrue(owner.released.is_set())

    async def test_timeout_preserves_previous_owner(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        previous = MediaWebSocketOwner(
            websocket=_FakeWebSocket(),
            transport=_FakeTransport(),  # type: ignore[arg-type]
        )
        owners["call-3"] = previous

        with self.assertRaises(WebSocketOwnerBusyError):
            await async_claim_media_owner(
                owners,
                lock,
                "call-3",
                MediaWebSocketOwner(),
                timeout=0.001,
            )

        self.assertIs(owners["call-3"], previous)

    async def test_teardown_failures_do_not_prevent_handoff(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        previous = MediaWebSocketOwner(
            websocket=_FakeWebSocket(fail=True),
            transport=_FakeTransport(fail=True),  # type: ignore[arg-type]
        )
        owners["call-4"] = previous
        replacement = MediaWebSocketOwner()
        claim = asyncio.create_task(
            async_claim_media_owner(
                owners,
                lock,
                "call-4",
                replacement,
                timeout=1.0,
            )
        )
        await asyncio.sleep(0)
        await async_release_media_owner(owners, lock, "call-4", previous)
        await claim

        self.assertIs(owners["call-4"], replacement)

    async def test_shutdown_revokes_all_owners_and_waits_for_release(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        first = MediaWebSocketOwner(websocket=_FakeWebSocket())
        second = MediaWebSocketOwner(websocket=_FakeWebSocket())
        owners.update({"call-a": first, "call-b": second})

        shutdown = asyncio.create_task(
            async_revoke_media_owners(owners, lock, timeout=1.0)
        )
        await asyncio.sleep(0)

        self.assertTrue(first.handoff_requested.is_set())
        self.assertTrue(second.handoff_requested.is_set())
        self.assertFalse(shutdown.done())
        await async_release_media_owner(owners, lock, "call-a", first)
        await async_release_media_owner(owners, lock, "call-b", second)
        self.assertEqual(await shutdown, set())
        self.assertEqual(owners, {})

    async def test_shutdown_timeout_keeps_owner_mapping_fail_closed(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        owner = MediaWebSocketOwner(websocket=_FakeWebSocket())
        owners["stuck"] = owner

        pending = await async_revoke_media_owners(owners, lock, timeout=0.001)

        self.assertEqual(pending, {"stuck"})
        self.assertIs(owners["stuck"], owner)

    async def test_shutdown_gate_prevents_waiting_reconnect_from_claiming(self) -> None:
        owners: dict[str, object] = {}
        lock = asyncio.Lock()
        shutdown = asyncio.Event()
        previous = MediaWebSocketOwner(websocket=_FakeWebSocket())
        owners["call-race"] = previous
        replacement = MediaWebSocketOwner()
        claim = asyncio.create_task(
            async_claim_media_owner(
                owners,
                lock,
                "call-race",
                replacement,
                timeout=1.0,
                shutdown_event=shutdown,
            )
        )
        await asyncio.sleep(0)
        self.assertTrue(previous.handoff_requested.is_set())

        shutdown.set()
        await async_release_media_owner(owners, lock, "call-race", previous)
        with self.assertRaises(WebSocketOwnerBusyError):
            await claim

        self.assertEqual(owners, {})
        self.assertFalse(replacement.released.is_set())

    async def test_shutdown_gate_rejects_new_owner_before_lookup(self) -> None:
        owners: dict[str, object] = {}
        shutdown = asyncio.Event()
        shutdown.set()

        with self.assertRaises(WebSocketOwnerBusyError):
            await async_claim_media_owner(
                owners,
                asyncio.Lock(),
                "call-new",
                MediaWebSocketOwner(),
                timeout=1.0,
                shutdown_event=shutdown,
            )

        self.assertEqual(owners, {})


if __name__ == "__main__":
    unittest.main()
