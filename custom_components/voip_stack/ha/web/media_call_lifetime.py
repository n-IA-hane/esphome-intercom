# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve browser media from the current PBX participant and accepted dialog."""

from __future__ import annotations

from ...drivers.ws.participants import live_browser_sessions

from ...drivers.ws.participants import find_document_participant


from ...drivers.sip.dialog_observations import selected_client_dialog


import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback

from ...pbx.call.session import CallToken
from ...pbx.call.phases import LegPhase
from ...pbx.call.observations import CallState
from ..runtime.entry import call_projection

if TYPE_CHECKING:
    from ...pbx.call.session import CallLeg
    from ...pbx.runtime.registry import CallRegistry


_MEDIA_CALL_STATES = frozenset({CallState.CONNECTING, CallState.IN_CALL})


@dataclass(frozen=True, slots=True)
class ActiveMediaCall:
    """One exact, currently claimed browser participation in the PBX graph."""

    call_id: str
    registry: CallRegistry
    token: CallToken
    participant: CallLeg

    @property
    def state(self) -> str:
        return self.participant.state


def _media_participant_active(registry, session, participant):
    if participant.state in _MEDIA_CALL_STATES or participant.phase is LegPhase.HELD:
        return True
    from ...drivers.ws.browser_media_descriptor import browser_media_prepared
    if participant.media_client_id and browser_media_prepared(registry,
            session.call_id, participant.endpoint_id, document_id=participant.media_client_id):
        # A document READY is preparation, not a SIP provisional response.
        # The exact descriptor/grant must be reachable before answer commits,
        # even while its application or Dial still presents ringing progress.
        return True
    if (participant.state not in {CallState.CALLING, CallState.REMOTE_RINGING}
            or session.endpoint_claims.get(participant.endpoint_id) not in {"source", "caller"}):
        return False
    # A ringing label is insufficient: this exact outbound branch must have
    # committed its provisional SDP. An unrelated 183 cannot open its media.
    return (session.early_media_active
            and selected_client_dialog(registry, session.call_id) is not None)


def _owned_media_call(registry, session, endpoint_id, token=None, *, document_id="", leg_id=""):
    if (session is None or not session.live or endpoint_id not in session.endpoint_claims
            or token is not None and not session.owns(token)):
        return None
    participant = find_document_participant(session, endpoint_id,
        media_client_id=document_id, leg_id=leg_id)
    if participant is None or not _media_participant_active(registry, session, participant):
        return None
    return ActiveMediaCall(session.call_id, registry, session.token, participant)


def active_media_call(
    hass: HomeAssistant,
    endpoint_id: str,
    *,
    call_id: str = "",
    token: CallToken | None = None,
    document_id: str = "",
    leg_id: str = "",
) -> ActiveMediaCall | None:
    """Resolve actual participation; a missing or stale renderer cannot decide it."""
    registry = call_projection(hass)
    if registry is None:
        return None
    if call_id:
        session = registry.get_session(registry.resolve_session_id(call_id))
        return _owned_media_call(registry, session, endpoint_id, token,
            document_id=document_id, leg_id=leg_id)
    candidates = [active for session in live_browser_sessions(registry, endpoint_id)
                  if (active := _owned_media_call(registry, session, endpoint_id, token,
                      document_id=document_id, leg_id=leg_id)) is not None]
    return candidates[0] if len(candidates) == 1 else None


def listen_for_media_call_end(
    hass: HomeAssistant,
    call_id: str,
    endpoint_id: str,
    *,
    token: CallToken | None = None,
    document_id: str = "",
    leg_id: str = "",
) -> tuple[asyncio.Event, Any]:
    """Wake when this exact generation/participant loses media participation."""
    ended = asyncio.Event()
    active = active_media_call(hass, endpoint_id, call_id=call_id, token=token,
        document_id=document_id, leg_id=leg_id)
    if active is None:
        ended.set()
        return ended, lambda: None
    registry, captured_token, participant = active.registry, active.token, active.participant

    @callback
    def changed(snapshot):
        if snapshot.call_id != captured_token.call_id:
            return
        session = registry.get_session(captured_token.call_id, generation=captured_token.generation)
        current = _owned_media_call(registry, session, endpoint_id, captured_token,
            document_id=document_id, leg_id=leg_id)
        if current is None or current.participant is not participant:
            ended.set()

    remove_listener = registry.subscribe_state(changed)
    # Registration is synchronous with the authoritative operation callbacks;
    # neither public event order nor a phone's selected UI view is involved.
    return ended, remove_listener
