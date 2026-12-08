#!/usr/bin/env python3
"""Shared audio/video WebSocket lifecycle contracts."""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from aiohttp import web


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "voip_stack_media_ws_session_test"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _load_module(name: str):
    if PKG_NAME not in sys.modules:
        package = types.ModuleType(PKG_NAME)
        package.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = package
    full_name = f"{PKG_NAME}.{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(full_name, PKG_DIR.joinpath(*name.split(".")).with_suffix(".py"))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {full_name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


_load_module("drivers.sip.session_cleanup")
LegKind = _load_module("pbx.call.phases").LegKind
websocket_owner = _load_module("ha.web.websocket_owner")


class _MediaRuntime(dict):
    """Test view that keeps legacy assertions readable around the new owner."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.shutdown = asyncio.Event()

    @property
    def identity_locks(self):
        return self.setdefault("media_identity_locks", {})

    def owners_for(self, channel):
        return self.setdefault(f"{channel}_ws_owners", {})

    def owner_lock_for(self, channel):
        return self.setdefault(f"{channel}_ws_owner_lock", asyncio.Lock())


runtime_data = types.ModuleType(f"{PKG_NAME}.ha.runtime.entry")
runtime_data.call_projection = lambda hass: hass.data.get("voip_stack", {}).get(
    "call_registry"
)
runtime_data.endpoint_directory = lambda hass: hass.data.get("voip_stack", {}).get(
    "endpoint_registry",
    types.SimpleNamespace(get=lambda _endpoint_id: None),
)
runtime_data.sip_trunk = lambda hass: hass.data.get("voip_stack", {}).get(
    "sip_trunk"
)
runtime_data.sip_endpoint_manager = lambda hass: hass.data.get(
    "voip_stack", {}
).get("sip_endpoint")
runtime_data.require_runtime_data = lambda hass: hass.runtime
sys.modules[runtime_data.__name__] = runtime_data
media_ws_session = _load_module("ha.web.media_ws_session")


class _Registry(_load_module("pbx.runtime.registry").CallRegistry):
    """Use production call, participation and media identity ownership."""

    def __init__(self):
        super().__init__(allow_dark_sessions=True)
        endpoints = _load_module("pbx.account.endpoint_registry").EndpointRegistry()
        endpoints.register(_load_module("pbx.account.phone_endpoint").PhoneEndpoint(
            endpoint_id="phone", name="Phone", kind="browser", availability="available"))
        self.bind_endpoint_registry(endpoints)
        call = self.upsert("call-1", state="in_call")
        self.claim_endpoint(call.call_id, "phone", role="source")
        self.observe_leg(call.call_id, "browser:phone", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="phone", state="in_call")
        call.update_participants(endpoint_id="phone", source_endpoint_id="phone")
        call.legs["browser:phone"].media_client_id = "c"
        call.bind_media_owner("phone", "c")


class _Request:
    def __init__(self, hass: object) -> None:
        self.app = {"hass": hass}
        self.query = {
            "client_id": "browser-document-1234",
            "endpoint_id": "kitchen",
            "device_id": "",
            "call_id": "call-1",
        }
        self._user = object()

    def get(self, key: str) -> object | None:
        if key == "hass_user":
            return self._user
        return None


class MediaWebSocketSessionTest(unittest.IsolatedAsyncioTestCase):
    def test_prepared_request_rechecks_current_video_participation(self):
        context = media_ws_session.MediaWebSocketRequestContext(
            hass=object(), user_id="user-1", client_id="browser-document-1234",
            endpoint_id="kitchen", call_id="call-1")
        current = types.SimpleNamespace(call_id="call-1")
        resolutions = iter((current, None))
        prepared = media_ws_session.PreparedMediaWebSocketRequest(context=context,
            registry=_Registry(), active_session_resolver=lambda *_: next(resolutions),
            missing_dialog_text="missing video participation")
        self.assertIs(prepared.resolve_current(), current)
        with self.assertRaises(web.HTTPConflict) as raised:
            prepared.resolve_current()
        self.assertEqual(raised.exception.text, "missing video participation")

    def test_prepared_request_rejects_missing_remote_dialog(self) -> None:
        context = media_ws_session.MediaWebSocketRequestContext(
            hass=object(),
            user_id="user-1",
            client_id="browser-document-1234",
            endpoint_id="kitchen",
            call_id="call-1",
        )
        prepared = media_ws_session.PreparedMediaWebSocketRequest(
            context=context,
            registry=_Registry(),
            active_session_resolver=lambda _hass, _endpoint_id: None,
            missing_dialog_text="missing media dialog",
        )
        with self.assertRaises(web.HTTPConflict) as raised:
            prepared.resolve_current()
        self.assertEqual(raised.exception.text, "missing media dialog")

    def test_request_resolution_is_shared_and_reloads_current_media(self):
        hass = types.SimpleNamespace(data={})
        request = _Request(hass)
        authorization = types.ModuleType(f"{PKG_NAME}.ha.web.authorization")
        authorization.require_http_control = lambda _: "user-1"
        authorization.require_media_client_id = lambda _: "browser-document-1234"
        selectors = types.ModuleType(f"{PKG_NAME}.ha.directory.phone_selectors")
        selectors.browser_endpoint_id = lambda _, *, endpoint_id, device_id: endpoint_id or device_id
        with patch.dict(sys.modules, {authorization.__name__: authorization,
                selectors.__name__: selectors}):
            context = media_ws_session.resolve_media_websocket_request(request)
        self.assertIs(context.hass, hass)
        self.assertEqual(context.user_id, "user-1")
        self.assertEqual(context.client_id, "browser-document-1234")
        self.assertEqual(context.endpoint_id, "kitchen")
        self.assertEqual(context.call_id, "call-1")
        sessions = [types.SimpleNamespace(call_id="call-1", generation=i) for i in (1, 2)]
        resolutions = iter(sessions)
        prepared = media_ws_session.PreparedMediaWebSocketRequest(context, _Registry(),
            lambda *_: next(resolutions), "missing media")
        self.assertIs(prepared.resolve_current(), sessions[0])
        self.assertIs(prepared.resolve_current(), sessions[1])

    def test_request_resolution_rejects_invalid_media_identity(self) -> None:
        request = _Request(types.SimpleNamespace(data={}))
        authorization = types.ModuleType(f"{PKG_NAME}.ha.web.authorization")
        authorization.require_http_control = lambda _request: "user-1"

        def invalid_client_id(_request) -> str:
            raise ValueError("invalid client")

        authorization.require_media_client_id = invalid_client_id
        with patch.dict(sys.modules, {authorization.__name__: authorization}):
            with self.assertRaises(web.HTTPBadRequest) as raised:
                media_ws_session.resolve_media_websocket_request(request)
        self.assertEqual(raised.exception.text, "invalid client")

    async def test_controller_authorization_runs_after_channel_validation(self) -> None:
        calls: list[tuple[object, ...]] = []

        registry = _Registry()
        hass = types.SimpleNamespace(
            data={"voip_stack": {"call_registry": registry}}
        )
        request = _Request(hass)
        context = media_ws_session.MediaWebSocketRequestContext(
            hass=hass,
            user_id="user-1",
            client_id="browser-document-1234",
            endpoint_id="kitchen",
            call_id="call-1",
        )
        authorization = types.ModuleType(f"{PKG_NAME}.ha.web.authorization")

        async def authorize(
            authorized_hass,
            authorized_registry,
            call_id,
            user,
            *,
            endpoint_id,
            endpoint=None,
            media_client_id="",
            leg_id="",
            document_scoped=False,
        ) -> None:
            self.assertEqual(media_client_id, context.client_id)
            self.assertEqual(leg_id, "")
            self.assertFalse(document_scoped)
            calls.append(
                (
                    authorized_hass,
                    authorized_registry,
                    call_id,
                    user,
                    endpoint_id,
                )
            )

        authorization.async_require_media_controller = authorize
        authorization.POLICY_CONTROL = "control"
        authorization.POLICY_READ = "read"
        authorization.require_user_endpoint_permission = lambda *_: "user-1"
        hass.runtime = types.SimpleNamespace(endpoints=types.SimpleNamespace(get=lambda _: object()))
        const = types.ModuleType(f"{PKG_NAME}.ha.configuration.const")
        const.DOMAIN = "voip_stack"
        with patch.dict(
            sys.modules,
            {
                authorization.__name__: authorization,
                const.__name__: const,
            },
        ):
            result = (
                await media_ws_session.async_authorize_media_websocket_request(
                    context,
                    request,
                )
            )

        self.assertIs(result, registry)
        self.assertEqual(
            calls,
            [(hass, registry, "call-1", request._user, "kitchen")],
        )

    async def test_context_claims_and_releases_audio_owner_then_publishes(self) -> None:
        bucket = _MediaRuntime()
        owner = websocket_owner.MediaWebSocketOwner(user_id="u", client_id="c")
        published: list[str] = []

        async with media_ws_session.async_media_websocket_session(
            bucket,
            _Registry(),
            "call-1",
            "phone",
            owner,
            channel="audio",
            timeout=0.1,
            shutdown_event=None,
            publish_state=lambda: published.append("published"),
        ):
            self.assertIs(bucket["audio_ws_owners"]["phone|call-1"], owner)

        self.assertEqual(bucket["audio_ws_owners"], {})
        self.assertTrue(owner.released.is_set())
        self.assertEqual(published, ["published"])

    async def test_shared_claim_builds_the_channel_websocket_and_owner(self) -> None:
        media = _MediaRuntime()
        hass = types.SimpleNamespace(
            data={"voip_stack": {}},
            runtime=types.SimpleNamespace(media=media),
        )
        context = media_ws_session.MediaWebSocketRequestContext(
            hass=hass,
            user_id="user-1",
            client_id="browser-document-1234",
            endpoint_id="phone",
            call_id="call-1",
        )
        request = types.SimpleNamespace(transport=object(), get=lambda _: object())
        registry = _load_module('pbx.runtime.registry').CallRegistry(allow_dark_sessions=True)
        endpoints = _load_module("pbx.account.endpoint_registry").EndpointRegistry()
        phone = _load_module("pbx.account.phone_endpoint").PhoneEndpoint(
            endpoint_id="phone", name="Phone", kind="browser", availability="available")
        endpoints.register(phone)
        registry.bind_endpoint_registry(endpoints)
        call = registry.upsert("call-1", state="in_call")
        registry.claim_endpoint(call.call_id, "phone", role="source")
        registry.observe_leg(call.call_id, "browser:phone", kind=_load_module("pbx.call.phases").LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="phone", state="in_call")
        call.legs["browser:phone"].media_client_id = context.client_id
        call.bind_media_owner("phone", context.client_id)
        hass.runtime.sip = registry
        hass.runtime.endpoints = endpoints
        runtime_data.runtime_data = lambda value: value.runtime
        authorization = types.ModuleType(f"{PKG_NAME}.ha.web.authorization")
        authorization.POLICY_CONTROL = "control"
        authorization.POLICY_READ = "read"
        authorization.require_http_control = lambda _: "user-1"
        authorization.require_user_endpoint_permission = lambda *_: "user-1"
        state = types.ModuleType(f"{PKG_NAME}.ha.web.phone_views")
        state.phone_views = lambda _: types.SimpleNamespace(
            observe=lambda: types.SimpleNamespace(subscribe=lambda *a, **kw: lambda: None))
        ha_auth = types.ModuleType("homeassistant.auth")
        ha_auth.EVENT_USER_REMOVED = "user_removed"
        ha_core = types.ModuleType("homeassistant.core")
        ha_core.callback = lambda fn: fn
        ha_exceptions = types.ModuleType("homeassistant.exceptions")
        ha_exceptions.Unauthorized = PermissionError
        const = types.ModuleType(f"{PKG_NAME}.ha.configuration.const")
        const.DOMAIN = "voip_stack"
        published: list[str] = []

        with patch.dict(sys.modules, {const.__name__: const, authorization.__name__: authorization,
                state.__name__: state, "homeassistant.auth": ha_auth, "homeassistant.core": ha_core,
                "homeassistant.exceptions": ha_exceptions}):
            async with media_ws_session.async_claimed_media_websocket(
                request,
                context,
                registry,
                channel="audio",
                max_msg_size=4096,
                timeout=0.1,
                publish_state=lambda: published.append("published"),
            ) as claimed:
                self.assertIsInstance(claimed.websocket, web.WebSocketResponse)
                self.assertEqual(claimed.owner.user_id, "user-1")
                self.assertEqual(
                    claimed.owner.client_id,
                    "browser-document-1234",
                )
                self.assertIs(
                    media.owners_for("audio")["phone|call-1"],
                    claimed.owner,
                )

        self.assertEqual(
            media.owners_for("audio"),
            {},
        )
        self.assertEqual(published, ["published"])

    async def test_each_channel_releases_without_retiring_the_participant(self):
        bucket = _MediaRuntime()
        registry = _Registry()
        call = registry.get_session("call-1")
        leg = find_document_participant(call, "phone")
        audio_owner = websocket_owner.MediaWebSocketOwner(user_id="u", client_id="c")
        video_owner = websocket_owner.MediaWebSocketOwner(user_id="u", client_id="c")
        published = []
        async with media_ws_session.async_media_websocket_session(bucket, registry,
                "call-1", "phone", video_owner, channel="video", timeout=0.1,
                shutdown_event=None, publish_state=lambda: published.append("video")):
            async with media_ws_session.async_media_websocket_session(bucket, registry,
                    "call-1", "phone", audio_owner, channel="audio", timeout=0.1,
                    shutdown_event=None, publish_state=lambda: published.append("audio")):
                self.assertIs(bucket.owners_for("audio")["phone|call-1"], audio_owner)
            self.assertTrue(audio_owner.released.is_set())
            self.assertFalse(video_owner.released.is_set())
            self.assertIs(bucket.owners_for("video")["phone|call-1"], video_owner)
            self.assertEqual(published, ["audio"])
        self.assertEqual(published, ["audio", "video"])
        self.assertTrue(video_owner.released.is_set())
        self.assertIs(find_document_participant(call, "phone"), leg)
        self.assertTrue(call.live)
        self.assertEqual(call.media_owner_for("phone"), "c")
        self.assertEqual(bucket.owners_for("audio"), {})
        self.assertEqual(bucket.owners_for("video"), {})

    async def test_cancelled_close_waiter_cannot_skip_release_or_publication(self) -> None:
        bucket = _MediaRuntime({"audio_ws_owners": {}})
        owner_lock = asyncio.Lock()
        await owner_lock.acquire()
        owner = websocket_owner.MediaWebSocketOwner(user_id="u", client_id="c")
        bucket["audio_ws_owners"]["phone|call-1"] = owner
        published: list[str] = []
        session = media_ws_session.MediaWebSocketSession(
            bucket,
            bucket["audio_ws_owners"],
            owner_lock,
            "phone|call-1",
            owner,
            lambda: published.append("published"),
        )
        waiter = asyncio.create_task(session.close())
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())

        owner_lock.release()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertEqual(bucket["audio_ws_owners"], {})
        self.assertEqual(published, ["published"])

    async def test_publication_failure_does_not_restore_released_owner(self) -> None:
        bucket = _MediaRuntime()
        owner = websocket_owner.MediaWebSocketOwner(user_id="u", client_id="c")

        async with media_ws_session.async_media_websocket_session(
            bucket,
            _Registry(),
            "call-1",
            "phone",
            owner,
            channel="video",
            timeout=0.1,
            shutdown_event=None,
            publish_state=lambda: (_ for _ in ()).throw(RuntimeError("observer")),
        ):
            pass

        self.assertEqual(bucket["video_ws_owners"], {})
