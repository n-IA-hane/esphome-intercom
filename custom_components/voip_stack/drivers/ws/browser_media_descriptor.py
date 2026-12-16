# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve one browser's media identity inside a shared call session."""

from __future__ import annotations

from .participants import find_document_participant


from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...pbx.runtime.registry import CallRegistry


def record_browser_media_observation(registry, session, endpoint_id, *, method,
                                     video_requested=None, failure_detail="", accepted=False):
    """Commit an operation fact on the exact current participant, without UI writes."""
    from ...pbx.call.session import MediaObservation

    if (registry.get_session(session.call_id, generation=session.generation) is not session
            or not session.live or endpoint_id not in session.endpoint_claims):
        return False
    leg = find_document_participant(session, endpoint_id)
    if leg is None:
        return False
    previous = leg.media_observation
    leg.media_observation = MediaObservation(str(method), video_requested, str(failure_detail),
        (previous.revision if previous is not None else 0) + int(accepted),
        previous.early_dialog_tag if previous is not None else "")
    session.state_changed()
    return True


def _document_descriptor(registry, call_id, endpoint_id, document_id):
    descriptor = registry.resource_for(call_id,
        f"softphone_media_document:{endpoint_id}:{document_id}")
    if descriptor is None:
        return None
    session = registry.get_session(registry.resolve_session_id(call_id))
    if (not isinstance(descriptor, dict) or not descriptor.get("document_scoped")
            or descriptor.get("endpoint_id") != endpoint_id
            or descriptor.get("media_client_id") != document_id
            or not descriptor.get("leg_id") or session is None or not session.live
            or endpoint_id not in session.endpoint_claims):
        return None
    leg = find_document_participant(session, endpoint_id, media_client_id=document_id,
        leg_id=descriptor["leg_id"])
    return descriptor if leg is not None else None


def browser_document_descriptors(registry, call_id, endpoint_id):
    """List committed grants for projection, never choose one for a consumer."""
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live:
        return ()
    return tuple(descriptor for leg in session.legs.values()
        if leg.endpoint_id == endpoint_id and leg.media_client_id
        and (descriptor := _document_descriptor(registry, call_id,
            endpoint_id, leg.media_client_id)) is not None)


def browser_media_descriptor(registry: CallRegistry, call_id: str, endpoint_id: str = "", *,
                             document_id: str = "") -> dict[str, object] | None:
    """Select an exact grant; another document's descriptor is never a fallback."""
    if not call_id:
        return None
    if endpoint_id and document_id:
        scoped_document = _document_descriptor(registry, call_id, endpoint_id, document_id)
        if scoped_document is not None:
            return scoped_document
    if endpoint_id and browser_document_descriptors(registry, call_id, endpoint_id):
        # Multi-output participation has no account-wide media grant, even when
        # only one of its outputs has completed preparation so far.
        return None
    if endpoint_id:
        scoped = registry.resource_for(call_id, f"softphone_media_endpoint:{endpoint_id}")
        if scoped is not None:
            if (not isinstance(scoped, dict) or scoped.get("endpoint_id") != endpoint_id
                    or document_id and scoped.get("media_client_id") not in {"", None, document_id}):
                return None
            return scoped
    canonical = registry.resource_for(call_id, "softphone_media")
    if not isinstance(canonical, dict):
        return None
    if document_id and canonical.get("media_client_id") not in {"", None, document_id}:
        return None
    if not endpoint_id:
        return canonical
    owner_endpoint = canonical.get("endpoint_id")
    if not owner_endpoint:
        session = registry.get_session(registry.resolve_session_id(call_id))
        owner_endpoint = (session.participants.endpoint_id or session.participants.source_endpoint_id
                          if session is not None else "")
    return canonical if owner_endpoint == endpoint_id else None


def browser_media_playback(registry, call_id, endpoint_id, *, document_id=""):
    """Select READY acknowledgements from the exact authorized descriptor."""
    descriptor = browser_media_descriptor(registry, call_id, endpoint_id,
        document_id=document_id)
    if descriptor is None:
        return None
    playback = descriptor.get("browser_playback")
    if playback is not None:
        return playback
    if registry.resource_for(call_id, "softphone_media") is descriptor:
        return registry.resource_for(call_id, "browser_playback")
    return None


def browser_media_owner_key(registry, call_id, endpoint_id, document_id):
    """Document outputs get independent owners only for their explicit grants."""
    descriptor = browser_media_descriptor(registry, call_id, endpoint_id,
        document_id=document_id)
    base = f"{str(endpoint_id or '').strip()}|{str(call_id or '').strip()}"
    return f"{base}|{document_id}" if descriptor is not None and descriptor.get("document_scoped") else base


def browser_media_prepared(registry, call_id, endpoint_id, *, document_id=""):
    """Derive pre-answer media admission from current descriptors and legs."""
    from ...pbx.call.phases import LegPhase

    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live:
        return False
    exact = browser_media_descriptor(registry, call_id, endpoint_id, document_id=document_id)
    descriptors = ((exact,) if exact is not None else
        browser_document_descriptors(registry, call_id, endpoint_id) if not document_id else ())
    for descriptor in descriptors:
        if descriptor.get("browser_playback") is None:
            continue
        participant = find_document_participant(session, endpoint_id,
            media_client_id=str(descriptor.get("media_client_id") or ""),
            leg_id=str(descriptor.get("leg_id") or ""))
        if participant is not None and participant.phase in {
                LegPhase.NEW, LegPhase.INVITING, LegPhase.RINGING}:
            return True
    return False
