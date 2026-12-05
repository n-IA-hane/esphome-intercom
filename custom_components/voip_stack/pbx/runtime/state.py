"""Runtime lifecycle, separate from calls, legs and account presence."""

from enum import StrEnum


class RuntimePhase(StrEnum):
    """Lifecycle of the endpoint-wide PBX owner."""

    DARK = "dark"
    ACTIVE = "active"
    STOPPING = "stopping"
    STOPPED = "stopped"
