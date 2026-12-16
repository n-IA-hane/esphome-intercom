# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read operational Call facts without integration or protocol dependencies."""

from __future__ import annotations

from .phases import SessionPhase
from .session import CallSession


def has_ringing_destination(session: CallSession, endpoint_id: str = "") -> bool:
    """An answered source may still have a different ringing participation."""
    if not session.live or session.absorbed_into_call_id:
        return False
    if session.phase is SessionPhase.RINGING:
        return True
    return bool(session.control.ringing_participants(endpoint_id))
