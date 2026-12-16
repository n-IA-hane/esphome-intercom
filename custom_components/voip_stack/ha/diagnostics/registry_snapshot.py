# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA diagnostic snapshot assembled from Call owners and SIP adapter observations."""

from __future__ import annotations

from typing import Any, Iterable

from ...drivers.sip import calls as sip_calls

def snapshot(registry, *, call_ids: Iterable[str] | None = None) -> dict[str, Any]:
    """Describe the registry, optionally limited to existing call owners."""
    scope = None if call_ids is None else frozenset(call_ids)
    identities = None if scope is None else scope | frozenset(
        identity for call_id in scope if (session := registry.sessions.get(call_id)) is not None
        for leg in session.legs.values() for identity in (leg.leg_id, leg.sip_call_id)
        if identity
    )

    def scoped(items):
        return {key: value for key, value in dict(items).items()
                if identities is None or key in identities or registry.resolve_session_id(key) in scope}

    sessions = scoped(registry.sessions)
    pending_routes = scoped(registry.artifact_items("pending_route"))
    pending_invites = scoped(registry.artifact_items("pending_invite"))
    preanswered = scoped(registry.resources_snapshot("preanswered"))
    media = scoped(registry.resources_snapshot("softphone_media"))
    bridges = scoped(registry.bridge_links_snapshot())
    claims = scoped(registry.endpoint_claims_snapshot())
    resource_counts = {
        "sessions": len(sessions),
        "legs": sum(len(session.legs) for session in sessions.values()),
        "pending_routes": len(pending_routes),
        "pending_invites": len(pending_invites),
        "preanswered": len(preanswered),
        "softphone_media": len(media),
        "sip_clients": len(scoped(sip_calls.sip_clients_snapshot(registry))),
        "client_watchers": len(scoped(registry.client_watchers_snapshot())),
        "relays": len(scoped(registry.relays_snapshot())),
        "bridges": len(bridges),
        "endpoint_claims": sum(len(item) for item in claims.values()),
    }
    return {
        "sessions": len(sessions),
        "active_sessions": sum(session.live for session in sessions.values()) if scope is not None else registry.active_count(),
        "terminated_calls": 0 if scope is not None else len(registry.terminated_call_ids),
        "resource_counts": resource_counts,
        "call_ids": sorted(sessions),
        "pending_call_ids": sorted(pending_invites),
        "media_call_ids": sorted(media),
        "bridge_call_ids": sorted(bridges),
        "endpoint_claims": {
            call_id: dict(item) for call_id, item in sorted(claims.items())
        },
    }
