"""Call and permanent-participant lifecycle vocabularies."""

from enum import StrEnum


class SessionPhase(StrEnum):
    """Internal lifecycle of one logical PBX call."""

    NEW = "new"
    ROUTING = "routing"
    CALLING = "calling"
    RINGING = "ringing"
    CONNECTING = "connecting"
    ESTABLISHED = "established"
    HELD = "held"
    TRANSFERRING = "transferring"
    TERMINATING = "terminating"
    TERMINATED = "terminated"

class LegKind(StrEnum):
    SIP = "sip"
    BROWSER = "browser"
    ESPHOME = "esphome"
    TRUNK = "trunk"
    ASSIST = "assist"
    CONFERENCE = "conference"

class LegPhase(StrEnum):
    NEW = "new"
    INVITING = "inviting"
    RINGING = "ringing"
    ANSWERED = "answered"
    HELD = "held"
    CLOSING = "closing"
    CLOSED = "closed"

class ParticipantExitScope(StrEnum):
    """The topology owner's policy for losing this adopted participant."""

    CALL = "call"
    PARTICIPANT = "participant"
