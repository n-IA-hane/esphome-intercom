"""Logical endpoint scope for PBX calls and pending routes."""

from __future__ import annotations

from collections.abc import Iterable

from homeassistant.core import HomeAssistant

from .endpoint_lifecycle import call_registry


def application_owns_browser_answer(session) -> bool:
    """A local application has already claimed this session's inbound answer."""
    return session is not None and session.control.application is not None


def live_browser_sessions(registry, endpoint_id):
    """Return current claimed browser participants, without consulting HA views."""
    return tuple(session for session in registry.sessions.values()
        if session.live and endpoint_id in session.endpoint_claims
        and session.browser_participant(endpoint_id) is not None)


def has_ringing_destination(session, endpoint_id: str = "") -> bool:
    """A retained answered caller can have a different leg still ringing."""
    if not session.live:
        return False
    if session.state in {"ringing", "remote_ringing"}:
        return True
    return bool(session.control.ringing_participants(endpoint_id))


def pending_routes(hass: HomeAssistant) -> dict:
    """Return a detached read projection of pending routes."""
    return dict(call_registry(hass).artifact_items("pending_route"))


def set_pending_route(hass: HomeAssistant, call_id: str, route: dict) -> None:
    """Attach route state to the authoritative call generation."""
    call_registry(hass).set_pending_route(call_id, route)


def take_pending_route(hass: HomeAssistant, call_id: str) -> dict | None:
    """Detach route state for explicit completion or cancellation."""
    return call_registry(hass).take_pending_route(call_id)


def call_endpoint_id(registry, call_id: str) -> str:
    """Return the primary browser endpoint owning a logical call."""
    session = registry.control_session(call_id)
    primary = str(
        ((session.metadata if session is not None else {}) or {}).get("endpoint_id")
        or ""
    ).strip()
    return primary if primary in call_endpoint_ids(registry, call_id) else ""


def call_endpoint_ids(registry, call_id: str) -> frozenset[str]:
    """Return the live phones claimed by the call, excluding historical labels."""
    session = registry.control_session(call_id)
    return frozenset(session.endpoint_claims) if session is not None and session.live else frozenset()


def call_belongs_to_endpoint(registry, call_id: str, endpoint_id: str) -> bool:
    """Return whether an endpoint participates in a logical call."""
    return str(endpoint_id or "").strip() in call_endpoint_ids(registry, call_id)


def endpoint_call_ids(
    registry,
    call_ids: Iterable[object],
    endpoint_id: str,
) -> list[str]:
    """Filter call IDs to those controllable by one logical endpoint."""
    return [
        str(call_id)
        for call_id in call_ids
        if call_belongs_to_endpoint(registry, str(call_id), endpoint_id)
    ]


def single_pending_route_call_id(
    hass: HomeAssistant,
    endpoint_id: str,
) -> str:
    """Return the only pending route visible to one endpoint, if unambiguous."""
    registry = call_registry(hass)
    routes = endpoint_call_ids(
        registry,
        (call_id for call_id, _route in registry.artifact_items("pending_route")),
        endpoint_id,
    )
    return routes[0] if len(routes) == 1 else ""
