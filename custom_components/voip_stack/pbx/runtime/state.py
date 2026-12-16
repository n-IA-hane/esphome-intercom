# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Runtime lifecycle, separate from calls, legs and account presence."""

from enum import StrEnum


class RuntimePhase(StrEnum):
    """Lifecycle of the endpoint-wide PBX owner."""

    DARK = "dark"
    ACTIVE = "active"
    STOPPING = "stopping"
    STOPPED = "stopped"
