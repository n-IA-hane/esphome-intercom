"""Translate external HA command/error labels before admitting a core intent."""

from __future__ import annotations

from dataclasses import replace

from ...drivers.sip.termination import parse_sip_terminal
from ...pbx.call.termination import TerminationInitiator


def command_termination(reason: str, *, initiator=TerminationInitiator.LOCAL_USER,
                        detail: str = "", status: int = 0, actor_endpoint_id: str = ""):
    """The versioned HA boundary accepts legacy labels; PBX policy does not."""
    return replace(parse_sip_terminal(reason, initiator=initiator,
        detail=detail, status=status).intent, actor_endpoint_id=actor_endpoint_id)
