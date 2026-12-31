# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant authorization boundaries for VoIP control surfaces."""

from __future__ import annotations

from ...drivers.ws.participants import find_document_participant


import asyncio
from collections.abc import Callable
import re
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import Unauthorized, UnknownUser

from ..configuration.device_identifiers import CONTACT_PREFIX
from ..runtime.entity_identity import shared_entity_ids

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall
    from ...pbx.account.phone_endpoint import PhoneEndpoint


POLICY_READ = "read"
POLICY_CONTROL = "control"
_MEDIA_CLIENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{15,127}\Z", re.ASCII)
_DOMAIN = "voip_stack"


def _require_entity_permission(hass: Any, user: Any, policy: str, *, context: Any = None) -> str:
    """Require one HA entity policy and return the authenticated user id."""

    user_id = str(getattr(user, "id", "") or "")
    permissions = getattr(user, "permissions", None)
    check_entity = getattr(permissions, "check_entity", None)
    entity_id = shared_entity_ids(hass)["call_event"]
    if not user_id or not entity_id or not callable(check_entity) or not check_entity(
        entity_id, policy
    ):
        raise Unauthorized(
            context=context,
            entity_id=entity_id,
            permission=policy,
            user_id=user_id or None,
        )
    return user_id


def _endpoint_permission_entity_ids(hass: Any, endpoint: Any) -> tuple[str, ...]:
    """Return live HA entities which represent one logical phone."""
    entity_ids = {
        str(entity_id or "").strip()
        for entity_id in (getattr(endpoint, "entity_ids", ()) or ())
        if str(entity_id or "").strip()
    }
    device_id = str(getattr(endpoint, "ha_device_id", getattr(endpoint, "device_id", "")) or "").strip()
    endpoint_kind = str(
        getattr(getattr(endpoint, "kind", ""), "value", getattr(endpoint, "kind", ""))
        or ""
    ).strip().lower()
    if device_id and endpoint_kind != "esphome":
        try:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            if getattr(endpoint, 'account_device_id', ''):
                entity_ids = {identity for identity in entity_ids
                              if (row := registry.async_get(identity)) is None or row.device_id == device_id}
            entity_ids.update(
                str(item.entity_id)
                for item in er.async_entries_for_device(
                    registry, device_id, include_disabled_entities=True
                )
                # Reading a person's number never grants control of the phone.
                if not str(getattr(item, "unique_id", "")).startswith(CONTACT_PREFIX)
            )
        except (AttributeError, ImportError):
            pass
    from ..configuration.account_references import is_legacy_default_ha_account
    if is_legacy_default_ha_account(hass, endpoint):
        # Preserve the original singleton permission contract for the master
        # phone while still accepting its newer per-device entities.
        if entity_id := shared_entity_ids(hass)["call_event"]:
            entity_ids.add(entity_id)
    return tuple(sorted(entity_ids))


def _require_endpoint_permission(
    hass: Any,
    user: Any,
    endpoint: Any,
    policy: str,
    *,
    context: Any = None,
) -> str:
    """Require permission on at least one entity owned by a logical phone."""
    user_id = str(getattr(user, "id", "") or "")
    permissions = getattr(user, "permissions", None)
    check_entity = getattr(permissions, "check_entity", None)
    entity_ids = _endpoint_permission_entity_ids(hass, endpoint)
    if (
        not user_id
        or not callable(check_entity)
        or not entity_ids
        or not any(check_entity(entity_id, policy) for entity_id in entity_ids)
    ):
        raise Unauthorized(
            context=context,
            entity_id=entity_ids[0] if entity_ids else None,
            permission=policy,
            user_id=user_id or None,
        )
    return user_id


def require_user_endpoint_permission(hass: Any, user: Any, endpoint: Any, policy: str) -> str:
    """Share the live user/account boundary across state and media adapters."""
    if user is None or not getattr(user, "is_active", True) or endpoint is None:
        raise Unauthorized(permission=policy, user_id=getattr(user, "id", None))
    return _require_endpoint_permission(hass, user, endpoint, policy)


def _require_explicit_entity_permission(
    user: Any,
    entity_ids: tuple[str, ...],
    policy: str,
    *,
    context: Any = None,
) -> str:
    """Require permission on one entity from an action-specific allow-list."""
    user_id = str(getattr(user, "id", "") or "")
    permissions = getattr(user, "permissions", None)
    check_entity = getattr(permissions, "check_entity", None)
    normalized = tuple(
        sorted(
            {
                str(entity_id or "").strip()
                for entity_id in entity_ids
                if str(entity_id or "").strip()
            }
        )
    )
    if (
        not user_id
        or not callable(check_entity)
        or not normalized
        or not any(check_entity(entity_id, policy) for entity_id in normalized)
    ):
        raise Unauthorized(
            context=context,
            entity_id=normalized[0] if normalized else None,
            permission=policy,
            user_id=user_id or None,
        )
    return user_id


async def _service_user(hass: Any, call: Any) -> Any | None:
    """Resolve a service caller; an empty user is an internal HA automation."""

    context = getattr(call, "context", None)
    user_id = str(getattr(context, "user_id", "") or "")
    if not user_id:
        return None
    user = await hass.auth.async_get_user(user_id)
    if user is None:
        raise UnknownUser(context=context, user_id=user_id)
    return user


async def async_require_service_read(hass: Any, call: Any) -> None:
    user = await _service_user(hass, call)
    if user is not None:
        _require_entity_permission(hass, user, POLICY_READ, context=getattr(call, "context", None))


async def async_require_service_endpoint_read(hass: Any, call: Any, endpoint: Any) -> None:
    user = await _service_user(hass, call)
    if user is not None:
        _require_endpoint_permission(hass, user, endpoint, POLICY_READ, context=getattr(call, "context", None))


async def async_require_service_control(hass: Any, call: Any) -> None:
    """Allow internal automations or users allowed to control VoIP Stack."""

    user = await _service_user(hass, call)
    if user is not None:
        _require_entity_permission(
            hass, user,
            POLICY_CONTROL,
            context=getattr(call, "context", None),
        )


async def async_require_service_admin(hass: Any, call: Any) -> None:
    """Allow internal automations or authenticated HA administrators."""

    user = await _service_user(hass, call)
    if user is not None and not bool(getattr(user, "is_admin", False)):
        raise Unauthorized(
            context=getattr(call, "context", None),
            user_id=str(getattr(user, "id", "") or "") or None,
        )


async def async_require_service_endpoint_control(
    hass: Any,
    call: Any,
    endpoint: Any,
) -> None:
    """Allow internal automations or users allowed to control this phone."""
    await async_authorize_selected_endpoint(hass, call, lambda: endpoint)


async def async_authorize_selected_endpoint(
    hass: HomeAssistant, call: ServiceCall, resolve: Callable[[], PhoneEndpoint],
) -> PhoneEndpoint:
    """Authorize the current account snapshot after the HA user lookup completes."""
    user = await _service_user(hass, call)
    endpoint = resolve()
    if user is not None:
        _require_endpoint_permission(hass, user, endpoint, POLICY_CONTROL, context=call.context)
    from ..diagnostics.service_activity import observe_service_account

    observe_service_account(endpoint.endpoint_id)
    return endpoint


async def async_require_service_entity_control(
    hass: Any,
    call: Any,
    entity_ids: tuple[str, ...],
) -> None:
    """Allow internal automations or users controlling an exact action entity."""
    user = await _service_user(hass, call)
    if user is not None:
        _require_explicit_entity_permission(
            user,
            entity_ids,
            POLICY_CONTROL,
            context=getattr(call, "context", None),
        )


def require_websocket_read(hass: Any, connection: Any) -> str:
    """Require read access before exposing call/device topology."""

    return _require_entity_permission(hass, getattr(connection, "user", None), POLICY_READ)


def require_websocket_authenticated(connection: Any) -> str:
    """Authenticate endpoint requests before their native entity permission check."""
    user = getattr(connection, "user", None)
    identity = str(getattr(user, "id", "") or "")
    if not identity or not getattr(user, "is_active", True):
        raise Unauthorized(user_id=identity or None)
    return identity


def require_websocket_control(hass: Any, connection: Any) -> str:
    """Require control access before starting or mutating a call."""

    return _require_entity_permission(
        hass, getattr(connection, "user", None), POLICY_CONTROL
    )


def require_websocket_endpoint_read(
    hass: Any,
    connection: Any,
    endpoint: Any,
) -> str:
    """Require read access to the selected logical phone."""
    return require_user_endpoint_permission(
        hass,
        getattr(connection, "user", None),
        endpoint,
        POLICY_READ,
    )


def require_websocket_endpoint_control(
    hass: Any,
    connection: Any,
    endpoint: Any,
) -> str:
    """Require control access to the selected logical phone."""
    return require_user_endpoint_permission(
        hass,
        getattr(connection, "user", None),
        endpoint,
        POLICY_CONTROL,
    )


def websocket_can_control_endpoint(
    hass: Any,
    connection: Any,
    endpoint: Any | None,
) -> bool:
    """Return whether this HA principal may control the account.

    Commands and media attachment retain the existing HA permission boundary.
    Document presence is owned independently and does not consult this result.
    Legacy singleton setups retain the integration-wide control boundary.
    """
    try:
        if endpoint is not None:
            require_websocket_endpoint_control(hass, connection, endpoint)
        else:
            require_websocket_control(hass, connection)
    except Unauthorized:
        return False
    return True


def require_http_control(request: Any) -> str:
    """Require control access before attaching private browser media."""

    getter = getattr(request, "get", None)
    user = getter("hass_user") if callable(getter) else None
    return _require_entity_permission(request.app["hass"], user, POLICY_CONTROL)


def require_media_client_id(request: Any) -> str:
    """Return one bounded browser-instance token covered by HA's signed path."""

    query = getattr(request, "query", None)
    getter = getattr(query, "get", None)
    client_id = str(getter("client_id") if callable(getter) else "")
    if _MEDIA_CLIENT_ID.fullmatch(client_id) is None:
        raise ValueError("a valid signed media client_id is required")
    return client_id


def _media_controller_user_id(
    registry: Any,
    call_id: str,
    endpoint_id: str = "",
    *, leg_id: str = "",
) -> str:
    """Return the sticky HA user controlling a call or retained phone leg."""

    session_id = registry.resolve_session_id(str(call_id or "").strip())
    session = registry.sessions.get(session_id)
    if session is None:
        return ""
    if leg_id:
        leg = session.legs.get(leg_id)
        if leg is None or endpoint_id and leg.endpoint_id != endpoint_id:
            return ""
        grant = session.controllers.document_grant_for(leg_id)
        return grant.user_id if grant is not None and grant.leg is leg and grant.document_id == leg.media_client_id else ""
    requested_endpoint_id = str(endpoint_id or "").strip()
    if requested_endpoint_id and (
        session.controllers.scoped
    ):
        return str(
            (session.controllers.endpoint_user_ids or {}).get(
                requested_endpoint_id
            )
            or ""
        ).strip()
    return str(session.controllers.user_id or "").strip()


def media_controller_status(
    registry: Any,
    call_id: str,
    endpoint_id: str,
    user_id: str,
    *, leg_id: str = "",
) -> str:
    """Return whether this HA user controls or may observe one media leg."""

    controller_user_id = _media_controller_user_id(
        registry,
        call_id,
        endpoint_id,
        leg_id=leg_id,
    )
    if not controller_user_id:
        return "available"
    return "self" if controller_user_id == str(user_id or "").strip() else "other"


async def async_require_media_controller(
    hass: Any,
    registry: Any,
    call_id: str,
    user: Any,
    *,
    endpoint_id: str = "",
    endpoint: Any | None = None,
    media_client_id: str = "",
    leg_id: str = "",
    document_scoped: bool = False,
) -> str:
    """Authorize a media attachment against the call's sticky controller.

    Calls started or answered by an authenticated user remain private to that
    user, including administrators.  Calls created by internal automations do
    not have a user identity; an administrator may bind the first browser
    atomically, after which the same rule applies for reconnects.
    """

    user_id = str(getattr(user, "id", "") or "")
    if not user_id:
        raise Unauthorized(user_id=None)
    lock = getattr(registry, "media_controller_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        registry.media_controller_lock = lock
    async with lock:
        if endpoint is not None:
            from ..runtime.entry import endpoint_directory

            endpoint = endpoint_directory(hass).get(str(endpoint_id or "").strip())
            _require_entity_permission(hass, user, POLICY_CONTROL)
            for policy in (POLICY_READ, POLICY_CONTROL):
                require_user_endpoint_permission(hass, user, endpoint, policy)
        session = registry.control_session(str(call_id or "").strip())
        if session is None or not session.live:
            raise Unauthorized(user_id=user_id)
        session_id = session.call_id
        requested_endpoint_id = str(endpoint_id or "").strip()
        selectors = {"media_client_id": media_client_id, "leg_id": leg_id} if document_scoped else {}
        if document_scoped and (not media_client_id or not leg_id):
            raise Unauthorized(user_id=user_id)
        try:
            if not requested_endpoint_id:
                participants = tuple(identity for identity in session.endpoint_claims
                    if find_document_participant(session, identity, **selectors) is not None)
                if len(participants) == 1:
                    requested_endpoint_id = participants[0]
            participant = find_document_participant(session, requested_endpoint_id, **selectors)
        except RuntimeError as error:
            raise Unauthorized(user_id=user_id) from error
        if requested_endpoint_id not in session.endpoint_claims or participant is None:
            raise Unauthorized(user_id=user_id)
        document_grant = session.controllers.document_grant_for(participant.leg_id)
        if document_scoped or document_grant is not None:
            if (document_grant is None or document_grant.user_id != user_id
                    or document_grant.leg is not participant or document_grant.document_id != media_client_id
                    or participant.leg_id != leg_id or participant.media_client_id != media_client_id):
                raise Unauthorized(user_id=user_id)
            return user_id
        scoped = bool(requested_endpoint_id and session.controllers.scoped)
        controller_user_id = _media_controller_user_id(
            registry,
            session_id,
            requested_endpoint_id,
        )
        if controller_user_id:
            if controller_user_id != user_id:
                raise Unauthorized(user_id=user_id)
            return user_id
        if not bool(getattr(user, "is_admin", False)):
            raise Unauthorized(user_id=user_id)
        try:
            registry.bind_controller(
                session_id,
                user_id=user_id,
                endpoint_id=requested_endpoint_id if scoped else "",
            )
        except ValueError as err:
            raise Unauthorized(user_id=user_id) from err
        return user_id
