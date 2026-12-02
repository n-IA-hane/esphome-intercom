"""Media-agnostic ownership lifecycle for browser WebSocket sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING, Any

from .session_cleanup import async_wait_for_cleanup
from .runtime_data import call_projection, require_runtime_data
from .websocket_owner import (
    MediaWebSocketOwner,
    async_claim_call_media_owner,
    async_release_local_media_if_unowned,
    async_release_media_owner,
)

if TYPE_CHECKING:
    from .runtime_data import BrowserMediaRuntime


_LOGGER = logging.getLogger(__name__)


async def async_wait_for_media_workers(
    *, critical_tasks, browser_task, lifetime_task, websocket,
    websocket_transport=None, call_id: str, channel: str,
) -> None:
    """Stop the browser reader when its call or a required media worker ends."""
    done, _pending = await asyncio.wait(critical_tasks, return_when=asyncio.FIRST_COMPLETED)
    failed_workers = done - {browser_task, lifetime_task}
    for task in failed_workers:
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.warning("HA softphone %s media task failed call_id=%s task=%s error=%s",
                            channel, call_id, task.get_name(), error)
    if lifetime_task in done or failed_workers:
        websocket.force_close()
        if websocket_transport is not None:
            websocket_transport.close()
        browser_task.cancel()
        await asyncio.gather(browser_task, return_exceptions=True)
    if browser_task in done and not browser_task.cancelled():
        browser_task.result()


async def async_stop_media_workers(tasks, transports) -> bool:
    """Close I/O before joining workers; report deferred caller cancellation."""
    for task in tasks:
        task.cancel()
    for transport in transports:
        if transport is not None:
            transport.close()
    try:
        await async_wait_for_cleanup(asyncio.gather(*tasks, return_exceptions=True))
    except asyncio.CancelledError:
        return True
    return False


@dataclass(slots=True)
class MediaWebSocketSession:
    """One claimed audio/video owner plus an optional local bridge lease."""

    media: BrowserMediaRuntime
    owners: dict[str, object]
    owner_lock: asyncio.Lock
    owner_key: str
    owner: MediaWebSocketOwner
    publish_state: Callable[[], None]
    local_bridge: Any | None = None
    local_lease: Any | None = None
    _generation_release: Callable[[], None] | None = field(default=None, repr=False)
    _close_task: asyncio.Task[None] | None = field(default=None, init=False)

    def media_ready(self) -> None:
        """Release admission only after the new receive worker is ready."""
        release, self._generation_release = self._generation_release, None
        if release is not None:
            release()

    def own_local_lease(self, bridge: Any, lease: Any) -> None:
        if self.local_lease is not None:
            raise RuntimeError("media WebSocket session already owns a local lease")
        self.local_bridge = bridge
        self.local_lease = lease

    async def _run_close(self) -> None:
        self.media_ready()
        try:
            await async_release_media_owner(
                self.owners,
                self.owner_lock,
                self.owner_key,
                self.owner,
            )
        finally:
            try:
                if self.local_lease is not None:
                    await async_release_local_media_if_unowned(
                        self.media,
                        self.local_bridge,
                        self.local_lease,
                    )
            finally:
                try:
                    self.publish_state()
                except Exception:  # observer failure cannot leak media ownership
                    _LOGGER.exception(
                        "Media WebSocket final state publication failed owner=%s",
                        self.owner_key,
                    )

    async def close(self) -> None:
        """Release owner, lease, then observable state exactly once."""

        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._run_close(),
                name=f"voip-media-ws-session-close-{self.owner_key}",
            )
        await async_wait_for_cleanup(self._close_task)


@dataclass(frozen=True, slots=True)
class MediaWebSocketRequestContext:
    """Authenticated request identity and its selected logical phone."""

    hass: Any
    user_id: str
    client_id: str
    endpoint_id: str
    call_id: str
    local_bridge: Any | None

    def current_local_call(self) -> Any | None:
        """Resolve the local call again after a media ownership handoff."""

        if self.local_bridge is None:
            return None
        return self.local_bridge.get_call(self.call_id)


@dataclass(frozen=True, slots=True)
class PreparedMediaWebSocketRequest:
    """Validated request plus the channel-specific live session resolver."""

    context: MediaWebSocketRequestContext
    registry: Any
    local_call: Any | None
    active_session_resolver: Callable[[Any, str], Any | None]
    missing_dialog_text: str
    require_local_video: bool = False

    def resolve_current(self) -> tuple[Any | None, Any | None]:
        """Resolve media again after a previous owner's teardown barrier."""

        from aiohttp import web

        from .local_softphone_bridge import LocalCallStateError

        local_call = self.context.current_local_call()
        if local_call is not None:
            try:
                local_state = local_call.state_for(self.context.endpoint_id)
            except (ValueError, LocalCallStateError) as err:
                raise web.HTTPConflict(text=str(err)) from err
            if local_state.value != "in_call":
                raise web.HTTPConflict(
                    text="local phone call has not been answered"
                )
            if self.require_local_video and not local_call.video_enabled:
                raise web.HTTPConflict(text="local phone call is audio-only")
            return local_call, None

        session = self.active_session_resolver(
            self.context.hass,
            self.context.endpoint_id,
        )
        if session is None or self.context.call_id != session.call_id:
            raise web.HTTPConflict(text=self.missing_dialog_text)
        return None, session

    def acquire_local_lease(
        self,
        media_session: MediaWebSocketSession,
    ) -> Any:
        """Bind the current local bridge lease to the shared media owner."""

        from aiohttp import web

        from .local_softphone_bridge import LocalBridgeError

        try:
            lease = self.context.local_bridge.acquire_media(
                self.context.call_id,
                self.context.endpoint_id,
                self.context.client_id,
            )
        except LocalBridgeError as err:
            raise web.HTTPConflict(text=str(err)) from err
        media_session.own_local_lease(self.context.local_bridge, lease)
        return lease


@dataclass(frozen=True, slots=True)
class ClaimedMediaWebSocket:
    """One HTTP WebSocket bound to its authenticated media owner."""

    websocket: Any
    owner: MediaWebSocketOwner
    media_session: MediaWebSocketSession
    validate: Callable[[], None]

    async def prepare(self, request):
        from aiohttp import web
        from homeassistant.exceptions import Unauthorized

        self.validate()
        await self.websocket.prepare(request)
        try:
            self.validate()
        except (Unauthorized, web.HTTPException):
            self.owner.revoke()
            return False
        return True


@asynccontextmanager
async def async_claimed_media_websocket(
    request: Any,
    context: MediaWebSocketRequestContext,
    registry: Any,
    *,
    channel: str,
    max_msg_size: int,
    timeout: float,
    local_call: Any | None,
    publish_state: Callable[[], None],
):
    """Create and claim one audio or video WebSocket through the shared owner."""

    from aiohttp import web

    ws = web.WebSocketResponse(max_msg_size=max_msg_size)
    owner = MediaWebSocketOwner(
        websocket=ws,
        transport=request.transport,
        user_id=context.user_id,
        client_id=context.client_id,
    )
    media = require_runtime_data(context.hass).media
    from homeassistant.auth import EVENT_USER_REMOVED
    from homeassistant.core import callback
    from homeassistant.exceptions import Unauthorized

    from .authorization import POLICY_CONTROL, POLICY_READ, require_http_control, require_user_endpoint_permission
    from .phone_state import phone_state_observer
    from .runtime_data import runtime_data

    runtime = require_runtime_data(context.hass)
    call = registry.control_session(context.call_id)
    generation = call.generation if call is not None else None
    participant = call.browser_participant(context.endpoint_id) if call is not None else None
    revoked = False

    def validate():
        if revoked:
            raise Unauthorized(user_id=context.user_id)
        require_http_control(request)
        for policy in (POLICY_READ, POLICY_CONTROL):
            require_user_endpoint_permission(context.hass, request.get("hass_user"),
                runtime.endpoints.get(context.endpoint_id), policy)
        current = registry.control_session(context.call_id)
        if (runtime_data(context.hass) is not runtime or runtime.sip is not registry
                or runtime.media.shutdown.is_set() or current is not call
                or current is None or current.generation != generation or not current.live
                or context.endpoint_id not in current.endpoint_claims
                or participant is None
                or current.browser_participant(context.endpoint_id) is not participant):
            raise web.HTTPConflict(text="media call changed before attachment")

    @callback
    def access_changed(update):
        nonlocal revoked
        event = update.access_event
        if (event is not None and event.event_type == EVENT_USER_REMOVED
                and event.data.get("user_id") == context.user_id):
            revoked = True
        try:
            if update.closed:
                raise Unauthorized(user_id=context.user_id)
            validate()
        except (Unauthorized, web.HTTPException):
            # Only this request's owner is retired; existing token-based cleanup
            # cannot remove another user's or a later generation's lease.
            owner.revoke()

    validate()
    detach_access = phone_state_observer(context.hass).subscribe(access_changed, kind="projection")
    generation_lock = call.video_intent_lock if channel == "video" else None
    generation_acquired = False

    def release_generation():
        nonlocal generation_acquired
        if generation_acquired:
            generation_acquired = False
            generation_lock.release()

    try:
        if generation_lock is not None:
            # Admission precedes revocation: a pending accepted generation is
            # allowed to finish using its current receive worker. Claiming its
            # replacement may not close the very worker acknowledging it.
            await generation_lock.acquire()
            generation_acquired = True
            validate()
        async with async_media_websocket_session(
            media,
            registry,
            context.call_id,
            context.endpoint_id,
            owner,
            channel=channel,
            timeout=timeout,
            shutdown_event=media.shutdown,
            pin_client_identity=local_call is None,
            local_bridge=(
                context.local_bridge if local_call is not None else None
            ),
            publish_state=publish_state,
        ) as media_session:
            media_session._generation_release = release_generation
            validate()
            yield ClaimedMediaWebSocket(ws, owner, media_session, validate)
    finally:
        release_generation()
        detach_access()


def resolve_media_websocket_request(request: Any) -> MediaWebSocketRequestContext:
    """Resolve the shared authenticated parameters of a media WebSocket."""

    from aiohttp import web

    from .authorization import require_http_control, require_media_client_id

    user_id = require_http_control(request)
    try:
        client_id = require_media_client_id(request)
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err)) from err

    from .browser_phone_data import _endpoint_id_from_selector

    hass = request.app["hass"]
    try:
        endpoint_id = _endpoint_id_from_selector(
            hass,
            endpoint_id=str(request.query.get("endpoint_id") or ""),
            device_id=str(request.query.get("device_id") or ""),
        )
    except ValueError as err:
        raise web.HTTPNotFound(text=str(err)) from err

    call_id = str(request.query.get("call_id") or "").strip()
    if not call_id:
        raise web.HTTPBadRequest(text="call_id is required")

    from .local_softphone_runtime import local_softphone_bridge

    return MediaWebSocketRequestContext(
        hass=hass,
        user_id=user_id,
        client_id=client_id,
        endpoint_id=endpoint_id,
        call_id=call_id,
        local_bridge=local_softphone_bridge(hass),
    )


async def async_authorize_media_websocket_request(
    context: MediaWebSocketRequestContext,
    request: Any,
) -> Any:
    """Authorize the selected call after channel-specific state validation."""

    from aiohttp import web

    from .authorization import POLICY_CONTROL, POLICY_READ, async_require_media_controller, require_user_endpoint_permission
    endpoint = require_runtime_data(context.hass).endpoints.get(context.endpoint_id)
    for policy in (POLICY_READ, POLICY_CONTROL):
        require_user_endpoint_permission(context.hass, request.get("hass_user"), endpoint, policy)
    registry = call_projection(context.hass)
    if registry is None:
        raise web.HTTPConflict(text="HA softphone call registry is unavailable")
    await async_require_media_controller(
        context.hass,
        registry,
        context.call_id,
        request.get("hass_user"),
        endpoint_id=context.endpoint_id,
        endpoint=endpoint,
    )
    return registry


async def async_prepare_media_websocket_request(
    request: Any,
    *,
    active_session_resolver: Callable[[Any, str], Any | None],
    missing_dialog_text: str,
    require_local_video: bool = False,
) -> PreparedMediaWebSocketRequest:
    """Resolve, validate and authorize one audio or video media request."""

    context = resolve_media_websocket_request(request)
    prepared = PreparedMediaWebSocketRequest(
        context=context,
        registry=None,
        local_call=None,
        active_session_resolver=active_session_resolver,
        missing_dialog_text=missing_dialog_text,
        require_local_video=require_local_video,
    )
    local_call, _session = prepared.resolve_current()
    registry = await async_authorize_media_websocket_request(context, request)
    return PreparedMediaWebSocketRequest(
        context=context,
        registry=registry,
        local_call=local_call,
        active_session_resolver=active_session_resolver,
        missing_dialog_text=missing_dialog_text,
        require_local_video=require_local_video,
    )


@asynccontextmanager
async def async_media_websocket_session(
    media: BrowserMediaRuntime,
    registry: Any,
    call_id: str,
    endpoint_id: str,
    owner: MediaWebSocketOwner,
    *,
    channel: str,
    timeout: float,
    shutdown_event: asyncio.Event | None,
    pin_client_identity: bool,
    local_bridge: Any | None,
    publish_state: Callable[[], None],
):
    """Claim and always release one media channel through a shared barrier."""

    owners, owner_lock, owner_key = await async_claim_call_media_owner(
        media,
        registry,
        call_id,
        endpoint_id,
        owner,
        channel=channel,
        timeout=timeout,
        shutdown_event=shutdown_event,
        pin_client_identity=pin_client_identity,
        local_bridge=local_bridge,
    )
    session = MediaWebSocketSession(
        media,
        owners,
        owner_lock,
        owner_key,
        owner,
        publish_state,
    )
    try:
        yield session
    finally:
        await session.close()
