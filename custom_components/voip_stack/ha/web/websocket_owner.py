# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Deterministic ownership handoff for browser media WebSockets."""

from __future__ import annotations

from ...drivers.ws.participants import find_document_participant


import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import logging
from typing import Any

from ...core.task_cleanup import run_cleanup
from ...drivers.ws.runtime import BrowserMediaRuntime, MediaWebSocketOwner


_LOGGER = logging.getLogger(__name__)


class WebSocketOwnerBusyError(RuntimeError):
    """Raised when an existing media WebSocket cannot release ownership."""


@dataclass(slots=True)
class _MediaIdentityLock:
    """One short-lived serialization point for a logical call endpoint."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


@asynccontextmanager
async def _media_identity_guard(media: BrowserMediaRuntime, owner_key: str):
    """Serialize one call without head-of-line blocking unrelated calls."""

    locks: dict[str, _MediaIdentityLock] = media.identity_locks
    entry = locks.get(owner_key)
    if entry is None:
        entry = _MediaIdentityLock()
        locks[owner_key] = entry
    entry.users += 1
    try:
        async with entry.lock:
            yield
    finally:
        entry.users -= 1
        if entry.users == 0 and locks.get(owner_key) is entry:
            locks.pop(owner_key, None)


def _call_media_client_id(registry: Any, call_id: str, endpoint_id: str = "", *, document_id: str = "") -> str:
    """Return the browser identity currently pinned to one logical call."""
    from ...drivers.ws.browser_media_descriptor import browser_media_descriptor

    session_id = registry.resolve_session_id(str(call_id or "").strip())
    session = registry.sessions.get(session_id)
    descriptor = browser_media_descriptor(registry, call_id, endpoint_id, document_id=document_id)
    if isinstance(descriptor, dict) and descriptor.get("media_client_id"):
        return str(descriptor["media_client_id"])
    if session is None:
        return ""
    return session.media_owner_for(endpoint_id or session.participants.endpoint_id)



def media_websocket_owner_status(
    media: BrowserMediaRuntime,
    registry: Any,
    call_id: str,
    endpoint_id: str,
    client_id: str,
) -> str:
    """Return whether this browser owns, may claim, or must observe media."""

    from ...drivers.ws.browser_media_descriptor import (
        browser_document_descriptors, browser_media_descriptor, browser_media_owner_key,
    )

    descriptor = browser_media_descriptor(registry, call_id, endpoint_id, document_id=client_id)
    if descriptor is None and browser_document_descriptors(registry, call_id, endpoint_id):
        return "other"
    expected_client_id = _call_media_client_id(registry, call_id, endpoint_id, document_id=client_id)
    if expected_client_id and expected_client_id != client_id:
        return "other"
    owner_key = browser_media_owner_key(registry, call_id, endpoint_id, client_id)
    live_owners = [
        owner
        for channel in ("audio", "video")
        if (
            owner := media.owners_for(channel).get(owner_key)
        )
        is not None
    ]
    if not live_owners:
        return "available"
    if all(
        isinstance(owner, MediaWebSocketOwner)
        and owner.client_id == client_id
        for owner in live_owners
    ):
        return "self"
    return "other"


def _set_call_media_client_id(registry: Any, call_id: str, client_id: str, endpoint_id: str = "") -> None:
    """Pin an unclaimed call participation to its authorized document."""
    from ...drivers.ws.browser_media_descriptor import browser_media_descriptor

    session_id = registry.resolve_session_id(str(call_id or "").strip())
    session = registry.sessions.get(session_id)
    if session is None:
        raise WebSocketOwnerBusyError(call_id)
    selected = endpoint_id or session.participants.endpoint_id
    participant = find_document_participant(session, selected)
    if participant is not None:
        if participant.media_client_id and participant.media_client_id != client_id:
            raise WebSocketOwnerBusyError(call_id)
        participant.media_client_id = client_id
    session.bind_media_owner(selected, client_id)
    for media_call_id in {call_id, session_id}:
        media = browser_media_descriptor(registry, media_call_id, endpoint_id)
        if isinstance(media, dict):
            media["media_client_id"] = client_id


async def async_claim_call_media_owner(
    media: BrowserMediaRuntime,
    registry: Any,
    call_id: str,
    endpoint_id: str,
    owner: MediaWebSocketOwner,
    *,
    channel: str,
    timeout: float,
    shutdown_event: asyncio.Event | None = None,
) -> tuple[dict[str, object], asyncio.Lock, str]:
    """Claim one media channel or reconnect the authorized document.

    Every audio/video claim for the same endpoint/call is serialized by a
    keyed identity lock. Closing every socket does not release the pinned
    document identity. A genuine reload retains that identity; another page
    remains an observer, even for the same authenticated HA user. The HTTP
    view separately validates the participation's sticky controller.
    """
    if channel not in {"audio", "video"}:
        raise ValueError(f"unsupported media channel {channel!r}")
    call_id = str(call_id or "").strip()
    endpoint_id = str(endpoint_id or "").strip()
    from ...drivers.ws.browser_media_descriptor import (
        browser_document_descriptors, browser_media_descriptor, browser_media_owner_key,
    )
    owner_key = browser_media_owner_key(registry, call_id, endpoint_id, owner.client_id)
    owners = media.owners_for(channel)
    owner_lock = media.owner_lock_for(channel)

    async with _media_identity_guard(media, owner_key):
        session = registry.get_session(registry.resolve_session_id(call_id))
        if (session is None or not session.live
                or endpoint_id not in session.endpoint_claims):
            raise WebSocketOwnerBusyError(call_id)
        descriptor = browser_media_descriptor(registry, call_id, endpoint_id,
            document_id=owner.client_id)
        if descriptor is None and browser_document_descriptors(registry, call_id, endpoint_id):
            raise WebSocketOwnerBusyError(call_id)
        expected_client_id = _call_media_client_id(registry, call_id, endpoint_id,
            document_id=owner.client_id)
        if expected_client_id != owner.client_id:
            if expected_client_id:
                raise WebSocketOwnerBusyError(call_id)
            _set_call_media_client_id(registry, call_id, owner.client_id, endpoint_id)
        await async_claim_media_owner(
            owners,
            owner_lock,
            owner_key,
            owner,
            timeout=timeout,
            shutdown_event=shutdown_event,
        )
    return owners, owner_lock, owner_key




async def async_claim_media_owner(
    owners: dict[str, object],
    owner_lock: asyncio.Lock,
    call_id: str,
    owner: MediaWebSocketOwner,
    *,
    timeout: float,
    shutdown_event: asyncio.Event | None = None,
) -> None:
    """Replace a stale browser owner only after its teardown completes."""

    async with owner_lock:
        if shutdown_event is not None and shutdown_event.is_set():
            raise WebSocketOwnerBusyError(call_id)
        previous_owner = owners.get(call_id)

    if isinstance(previous_owner, MediaWebSocketOwner):
        # Media contains private microphone/camera/call audio.  A reconnect is
        # a handoff only when it comes from the exact authenticated browser
        # instance that already owns the stream.  Merely having general
        # control permission must never allow another user or tab to evict it.
        if (
            previous_owner.user_id != owner.user_id
            or previous_owner.client_id != owner.client_id
        ):
            raise WebSocketOwnerBusyError(call_id)
        previous_owner.revoke()
        try:
            await asyncio.wait_for(previous_owner.released.wait(), timeout=timeout)
        except TimeoutError as err:
            raise WebSocketOwnerBusyError(call_id) from err
    elif previous_owner is not None:
        # Compatibility with an owner created before an integration reload.
        raise WebSocketOwnerBusyError(call_id)

    async with owner_lock:
        if shutdown_event is not None and shutdown_event.is_set():
            raise WebSocketOwnerBusyError(call_id)
        if call_id in owners:
            # Another reconnect won the race while this request was waiting.
            raise WebSocketOwnerBusyError(call_id)
        owners[call_id] = owner


async def async_release_media_owner(
    owners: dict[str, object],
    owner_lock: asyncio.Lock,
    call_id: str,
    owner: MediaWebSocketOwner,
) -> None:
    """Release only this request's ownership and wake every waiter."""

    async def release() -> None:
        try:
            async with owner_lock:
                if owners.get(call_id) is owner:
                    owners.pop(call_id, None)
        finally:
            # Handoff waiters must always wake, including shutdown/cancellation
            # while this release is queued behind the ownership lock.
            owner.released.set()

    await run_cleanup(release, name=f"voip-media-owner-release-{call_id}")
