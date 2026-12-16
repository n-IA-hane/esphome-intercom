# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate HA/SIP ingress identities to already-owned participants.

Lookup never creates a transport driver. Composition binds drivers when a leg
is admitted; an application receives that permanent participation afterward.
"""

from __future__ import annotations

from ...pbx.call.phases import LegKind
from ...drivers.sip import calls as sip_calls
from ...pbx.bridge.participation import select_participant
from .entry import require_runtime_data


def _current_registry(hass, session):
    session.ensure_live()
    registry = require_runtime_data(hass).sip
    if registry is not session.state_runtime:
        raise RuntimeError("The participation belongs to a previous entry runtime")
    return registry


def application_driver(hass, session, source, *, local_source=None, source_client=None,
                       selected_leg_id=""):
    """Translate ingress references once to an existing canonical leg."""
    registry = _current_registry(hass, session)
    if selected_leg_id:
        leg = select_participant(session, leg_id=selected_leg_id)
    elif local_source is not None:
        leg_id = getattr(local_source, "owner_leg_id", "")
        if not leg_id or leg_id not in session.legs:
            leg_id = f"browser:{local_source.call.caller_endpoint_id}"
        leg = select_participant(session, leg_id=leg_id)
        leg.driver.bind_source(local_source)
    elif source_client is not None:
        leg = sip_calls.client_leg_for(registry, source_client, call_id=session.call_id)
        if leg is None:
            raise RuntimeError("The application signaling source has ended")
        leg = select_participant(session, leg_id=leg.leg_id)
    else:
        wire_id = str(getattr(source, "call_id", "") or "")
        if wire_id and wire_id in session.legs:
            leg = select_participant(session, leg_id=wire_id)
        else:
            candidates = tuple(leg for leg in session.legs.values()
                if leg.role in {"caller", "source", "trunk"})
            if candidates:
                leg = select_participant(session)
            else:
                if not wire_id:
                    raise RuntimeError("The application has no admitted source identity")
                registry.observe_leg(session.call_id, wire_id, kind=LegKind.SIP, role="caller",
                    sip_call_id=wire_id, endpoint_id=session.participants.source_endpoint_id,
                    state="in_call" if session.answer_committed else "ringing",
                    generation=session.generation)
                leg = select_participant(session, leg_id=wire_id)
    return leg.driver


def command_participant(hass, session, endpoint_id="", *, wire_id="", referrer=None):
    """Translate protocol command identity before invoking PBX membership policy."""
    registry = _current_registry(hass, session)
    if referrer is not None:
        leg = sip_calls.client_leg_for(registry, referrer, call_id=session.call_id)
        if leg is None:
            raise RuntimeError("The referring SIP leg no longer belongs to this call")
        return select_participant(session, leg_id=leg.leg_id)
    if endpoint_id:
        return select_participant(session, endpoint_id=endpoint_id)
    matches = tuple(leg for leg in session.legs.values()
        if wire_id and wire_id in {leg.leg_id, leg.sip_call_id})
    if len(matches) == 1:
        return select_participant(session, leg_id=matches[0].leg_id)
    if wire_id == session.call_id:
        return select_participant(session)
    raise RuntimeError("The command has no unique referring participation")
