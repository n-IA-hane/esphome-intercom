# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Media-agnostic ownership lifecycle for browser WebSocket sessions."""

from __future__ import annotations

from ...drivers.ws.participants import find_document_participant


import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING, Any

from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from ..runtime.entry import call_projection, require_runtime_data
from .websocket_owner import (
    MediaWebSocketOwner,
    async_claim_call_media_owner,
    async_release_media_owner,
)

if TYPE_CHECKING:
    from ...drivers.ws.runtime import BrowserMediaRuntime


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
            _LOGGER.warning("Browser phone %s media task failed call_id=%s task=%s error=%s",
                            channel, call_id, task.get_name(), error)
    if lifetime_task in done or failed_workers:
        websocket.force_close()
        if websocket_transport is not None:
            websocket_transport.close()
        browser_task.cancel()
        await asyncio.gather(browser_task, return_exceptions=True)
    if browser_task in done and not browser_task.cancelled():
        browser_task.result()


@dataclass(slots=True)
class MediaWebSocketSession:
    """One claimed audio/video owner and its deterministic cleanup barrier."""

    media: BrowserMediaRuntime
    owners: dict[str, object]
    owner_lock: asyncio.Lock
    owner_key: str
    owner: MediaWebSocketOwner
    publish_state: Callable[[], None]
    _generation_release: Callable[[], None] | None = field(default=None, repr=False)
    _close_task: asyncio.Task[None] | None = field(default=None, init=False)

    def media_ready(self) -> None:
        """Release admission only after the new receive worker is ready."""
        release, self._generation_release = self._generation_release, None
        if release is not None:
            release()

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
                self.publish_state()
            except Exception:  # observer failure cannot leak media ownership
                _LOGGER.exception(
                    "Media WebSocket final state publication failed owner=%s",
                    self.owner_key,
                )

    async def close(self) -> None:
        """Release the owner and publish its final state exactly once."""

        if self._close_task is None:
            self._close_task = create_deferred_task(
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


@dataclass(frozen=True, slots=True)
class PreparedMediaWebSocketRequest:
    """Validated request plus the channel-specific live session resolver."""

    context: MediaWebSocketRequestContext
    registry: Any
    active_session_resolver: Callable[[Any, str], Any | None]
    missing_dialog_text: str

    def resolve_current(self) -> Any:
        """Resolve the same authoritative media after the teardown barrier."""
        from aiohttp import web

        session = self.active_session_resolver(self.context.hass, self.context.endpoint_id)
        if session is None or self.context.call_id != session.call_id:
            raise web.HTTPConflict(text=self.missing_dialog_text)
        return session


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
    from .phone_views import phone_views
    from ..runtime.entry import runtime_data

    runtime = require_runtime_data(context.hass)
    call = registry.control_session(context.call_id)
    generation = call.generation if call is not None else None
    from ...drivers.ws.browser_media_descriptor import browser_media_descriptor
    descriptor = browser_media_descriptor(registry, context.call_id, context.endpoint_id,
        document_id=context.client_id)
    selected_leg_id = str((descriptor or {}).get("leg_id") or "")
    participant = (find_document_participant(call, context.endpoint_id,
        media_client_id=context.client_id, leg_id=selected_leg_id) if call is not None else None)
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
                or find_document_participant(current, context.endpoint_id,
                    media_client_id=context.client_id, leg_id=selected_leg_id) is not participant
                or descriptor is not None and descriptor.get("document_scoped")
                    and browser_media_descriptor(registry, context.call_id, context.endpoint_id,
                        document_id=context.client_id) is not descriptor):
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
    detach_access = phone_views(context.hass).observe().subscribe(access_changed, kind="projection")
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

    from ..directory.phone_selectors import browser_endpoint_id

    hass = request.app["hass"]
    try:
        endpoint_id = browser_endpoint_id(
            hass,
            endpoint_id=str(request.query.get("endpoint_id") or ""),
            device_id=str(request.query.get("device_id") or ""),
        )
    except ValueError as err:
        raise web.HTTPNotFound(text=str(err)) from err

    call_id = str(request.query.get("call_id") or "").strip()
    if not call_id:
        raise web.HTTPBadRequest(text="call_id is required")

    return MediaWebSocketRequestContext(
        hass=hass,
        user_id=user_id,
        client_id=client_id,
        endpoint_id=endpoint_id,
        call_id=call_id,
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
        raise web.HTTPConflict(text="Browser phone call registry is unavailable")
    from ...drivers.ws.browser_media_descriptor import browser_media_descriptor
    descriptor = browser_media_descriptor(registry, context.call_id, context.endpoint_id,
        document_id=context.client_id)
    await async_require_media_controller(
        context.hass,
        registry,
        context.call_id,
        request.get("hass_user"),
        endpoint_id=context.endpoint_id,
        endpoint=endpoint,
        media_client_id=context.client_id,
        leg_id=str((descriptor or {}).get("leg_id") or ""),
        document_scoped=bool(descriptor and (descriptor.get("document_scoped") or descriptor.get("leg_grant"))),
    )
    return registry


async def async_prepare_media_websocket_request(
    request: Any,
    *,
    active_session_resolver: Callable[[Any, str], Any | None],
    missing_dialog_text: str,
) -> PreparedMediaWebSocketRequest:
    """Resolve, validate and authorize one audio or video media request."""

    context = resolve_media_websocket_request(request)
    prepared = PreparedMediaWebSocketRequest(
        context=context,
        registry=None,
        active_session_resolver=active_session_resolver,
        missing_dialog_text=missing_dialog_text,
    )
    prepared.resolve_current()
    registry = await async_authorize_media_websocket_request(context, request)
    return PreparedMediaWebSocketRequest(
        context=context,
        registry=registry,
        active_session_resolver=active_session_resolver,
        missing_dialog_text=missing_dialog_text,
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
