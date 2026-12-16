# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed Plan admission failures, independent of HA and protocol responses."""

from collections.abc import Mapping
from types import MappingProxyType

from ..call.causes import TerminalReason


class PlanAdmissionError(RuntimeError):
    """A refused command has a cause; presentation data never grants authority."""

    def __init__(self, cause: TerminalReason, message: str, *, code: str = "",
                 values: Mapping[str, str | int] | None = None) -> None:
        if not isinstance(cause, TerminalReason):
            raise TypeError("Plan admission requires a closed cause")
        self.cause = cause
        self.detail = str(message)
        self.code = str(code)
        self.values = MappingProxyType(dict(values or {}))
        super().__init__(self.detail)
