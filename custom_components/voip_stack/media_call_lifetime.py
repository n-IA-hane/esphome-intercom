"""Resolve browser media from the current PBX participant and accepted dialog."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback

from .endpoint_session import CallToken, LegPhase
from .call_scope import live_browser_sessions
from .runtime_data import call_projection

if TYPE_CHECKING:
    from .endpoint_session import CallLeg
    from .pbx_runtime import SipEndpointRuntime


_MEDIA_CALL_STATES = frozenset({"connecting", "in_call"})


@dataclass(frozen=True, slots=True)
class ActiveMediaCall:
    """One exact, currently claimed browser participation in the PBX graph."""

    call_id: str
    registry: SipEndpointRuntime
    token: CallToken
    participant: CallLeg

    @property
    def state(self) -> str:
        return self.participant.state


def selected_browser_dialog(registry, call_id):
    """Use the confirmed dialog or the selected provisional branch of this owner."""
    session = registry.get_session(registry.resolve_session_id(call_id))
    client = registry.sip_client_for(call_id)
    if session is None or not session.live or client is None:
        return None
    if client.dialog is not None:
        return client.dialog
    tag = session.metadata.get("browser_early_media_tag")
    return client.early_dialogs.get(tag) if tag else None


def _media_participant_active(registry, session, participant):
    if participant.state in _MEDIA_CALL_STATES or participant.phase is LegPhase.HELD:
        return True
    if (participant.state not in {"calling", "remote_ringing"}
            or session.endpoint_claims.get(participant.endpoint_id) not in {"source", "caller"}):
        return False
    # A ringing label is insufficient: this exact outbound branch must have
    # committed its provisional SDP. An unrelated 183 cannot open its media.
    return (bool(session.metadata.get("browser_early_media_tag"))
            and selected_browser_dialog(registry, session.call_id) is not None)


def _owned_media_call(registry, session, endpoint_id, token=None):
    if (session is None or not session.live or endpoint_id not in session.endpoint_claims
            or token is not None and not session.owns(token)):
        return None
    participant = session.browser_participant(endpoint_id)
    if participant is None or not _media_participant_active(registry, session, participant):
        return None
    return ActiveMediaCall(session.call_id, registry, session.token, participant)


def active_media_call(
    hass: HomeAssistant,
    endpoint_id: str,
    *,
    call_id: str = "",
    token: CallToken | None = None,
) -> ActiveMediaCall | None:
    """Resolve actual participation; a missing or stale renderer cannot decide it."""
    registry = call_projection(hass)
    if registry is None:
        return None
    if call_id:
        session = registry.get_session(registry.resolve_session_id(call_id))
        return _owned_media_call(registry, session, endpoint_id, token)
    candidates = [active for session in live_browser_sessions(registry, endpoint_id)
                  if (active := _owned_media_call(registry, session, endpoint_id, token)) is not None]
    return candidates[0] if len(candidates) == 1 else None


def listen_for_media_call_end(
    hass: HomeAssistant,
    call_id: str,
    endpoint_id: str,
    *,
    token: CallToken | None = None,
) -> tuple[asyncio.Event, Any]:
    """Wake when this exact generation/participant loses media participation."""
    ended = asyncio.Event()
    active = active_media_call(hass, endpoint_id, call_id=call_id, token=token)
    if active is None:
        ended.set()
        return ended, lambda: None
    registry, captured_token, participant = active.registry, active.token, active.participant

    @callback
    def changed(snapshot):
        if snapshot.call_id != captured_token.call_id:
            return
        session = registry.get_session(captured_token.call_id, generation=captured_token.generation)
        current = _owned_media_call(registry, session, endpoint_id, captured_token)
        if current is None or current.participant is not participant:
            ended.set()

    remove_listener = registry.subscribe_state(changed)
    # Registration is synchronous with the authoritative operation callbacks;
    # neither public event order nor a phone's selected UI view is involved.
    return ended, remove_listener
