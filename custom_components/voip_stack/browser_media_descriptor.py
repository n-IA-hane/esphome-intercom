"""Resolve one browser's media identity inside a shared call session."""


def browser_media_descriptor(registry, call_id, endpoint_id=""):
    """Select an exact endpoint; an unnamed descriptor is not a wildcard."""
    if not call_id:
        return None
    if endpoint_id:
        scoped = registry.resource_for(call_id, f"softphone_media_endpoint:{endpoint_id}")
        if scoped is not None:
            return scoped if isinstance(scoped, dict) and scoped.get("endpoint_id") == endpoint_id else None
    canonical = registry.resource_for(call_id, "softphone_media")
    if not isinstance(canonical, dict) or not endpoint_id:
        return canonical if isinstance(canonical, dict) else None
    owner_endpoint = canonical.get("endpoint_id")
    if not owner_endpoint:
        session = registry.get_session(registry.resolve_session_id(call_id))
        metadata = session.metadata if session is not None else {}
        # A local bridge has an explicit two-participant descriptor. Both
        # named, currently claimed legs may resolve that shared in-process
        # connection; it is never a fallback for an unrelated browser.
        if (canonical.get("local_bridge") and metadata.get("local_bridge")
                and endpoint_id in canonical.get("endpoint_ids", ())
                and session is not None and session.live
                and endpoint_id in session.endpoint_claims
                and f"local:{endpoint_id}" in session.legs):
            return canonical
        owner_endpoint = metadata.get("endpoint_id") or metadata.get("source_endpoint_id")
    return canonical if owner_endpoint == endpoint_id else None


def browser_media_playback(registry, call_id, endpoint_id):
    """Select READY acknowledgements from the same browser descriptor."""
    descriptor = browser_media_descriptor(registry, call_id, endpoint_id)
    if descriptor is None:
        return None
    playback = descriptor.get("browser_playback")
    if playback is not None:
        return playback
    if registry.resource_for(call_id, "softphone_media") is descriptor:
        return registry.resource_for(call_id, "browser_playback")
    return None
