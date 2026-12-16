# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Logical endpoint scope for PBX calls and pending routes."""

from __future__ import annotations

from collections.abc import Iterable

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .pending_route import PendingRoute
    from .registry import CallRegistryOperations


def pending_routes(registry: CallRegistryOperations) -> dict[str, PendingRoute]:
    """Project the exact currently published decision for each call."""
    return {
        session.call_id: route
        for session in registry.sessions.values()
        if (route := session.artifacts.pending_route) is not None
    }


def call_endpoint_id(registry: CallRegistryOperations, call_id: str) -> str:
    """Return the primary browser endpoint owning a logical call."""
    session = registry.control_session(call_id)
    primary = session.participants.endpoint_id if session is not None else ""
    return primary if primary in call_endpoint_ids(registry, call_id) else ""


def call_endpoint_ids(registry: CallRegistryOperations, call_id: str) -> frozenset[str]:
    """Return the live phones claimed by the call, excluding historical labels."""
    session = registry.control_session(call_id)
    return frozenset(session.endpoint_claims) if session is not None and session.live else frozenset()


def call_belongs_to_endpoint(registry: CallRegistryOperations, call_id: str, endpoint_id: str) -> bool:
    """Return whether an endpoint participates in a logical call."""
    return str(endpoint_id or "").strip() in call_endpoint_ids(registry, call_id)


def endpoint_call_ids(
    registry: CallRegistryOperations,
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
    registry: CallRegistryOperations,
    endpoint_id: str,
) -> str:
    """Return the only pending route visible to one endpoint, if unambiguous."""
    routes = endpoint_call_ids(
        registry,
        (call_id for call_id, _route in registry.artifact_items("pending_route")),
        endpoint_id,
    )
    return routes[0] if len(routes) == 1 else ""
