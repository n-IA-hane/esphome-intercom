# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bounded diagnostics for work completed under an existing Call lifetime."""

from dataclasses import dataclass
from enum import StrEnum


class CallTaskScope(StrEnum):
    OPERATION = "operation"
    TEARDOWN = "teardown"


@dataclass(frozen=True, slots=True)
class CallTaskFailure:
    """A completed task's diagnostic result, never a termination command."""

    sequence: int
    task_name: str
    scope: CallTaskScope
    exception_type: str
    detail: str
