# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Services injected into HA entry state without importing their implementations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from homeassistant.core import ServiceCall
    from ...apps.paging import PagingReport
    from ...pbx.call.application import ApplicationHost
    from ...pbx.plan.routing import RouteDecision
    from ...pbx.plan.roster import RosterEntry


@dataclass(frozen=True, slots=True)
class AssistEditor:
    """Expose the current pipeline check and local choices to the profile editor."""

    validate_pipeline: Callable[[str, bool], None]
    destinations: Callable[[], dict[str, tuple[str, str]]]


class NativeDeviceLookup(Protocol):
    """Discover native phone controls without granting routing authority."""

    async def list_devices(self) -> list[dict[str, Any]]: ...

    async def resolve_target(self, call: ServiceCall) -> dict[str, Any] | None: ...


class PhonebookRuntimePort(Protocol):
    """Committed directory projection and its entry-scoped lifetime."""

    closed: bool
    phonebook: str
    roster_json: str
    count: int

    async def async_start(self) -> None: ...

    def close(self) -> None: ...

    async def async_close(self) -> None: ...

    def request_refresh(self) -> None: ...

    async def async_refresh(self, *, deliver: bool = False) -> None: ...


class PagingCommands(Protocol):
    """Entry-owned controls for finite Home Assistant announcements."""

    async def announce(self, data: dict[str, Any]) -> PagingReport: ...
    async def stop_announcement(self, identity: str) -> PagingReport: ...


class AutomationCommands(Protocol):
    """Call operations installed by the current endpoint routing owner."""

    async def originate(self, call: ServiceCall) -> dict: ...
    async def take_over(self, call: ServiceCall, call_id: str) -> ApplicationHost: ...
    def decide(self, call_id: str, destination: str, entries: list[RosterEntry], *, trunk_id: str) -> RouteDecision: ...
