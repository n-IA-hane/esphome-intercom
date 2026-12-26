# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""The entry-provided phone snapshots and diagnostic updates available to its web transports."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from homeassistant.core import HomeAssistant

from ..runtime.entry import integration_services


class PhoneChanges(Protocol):
    previous: dict[str, dict[str, Any]]
    activity: dict[str, Any]

    def monitor_activity(self, phones: dict[str, dict[str, Any]]) -> dict[str, Any]: ...

    def subscribe(self, listener: Callable[..., None], *, kind: str) -> Callable[[], None]: ...


class PhoneMonitorRow(Protocol):
    def __call__(self, phone: dict[str, Any], *, peer_readable: Callable[[str], bool]) -> dict[str, Any]: ...


class PublishPhone(Protocol):
    def __call__(self, *, endpoint_id: str) -> None: ...


@dataclass(frozen=True, slots=True)
class WebPhoneViews:
    account_state: Callable[[str], dict[str, Any]]
    account_device: Callable[[str], dict[str, Any]]
    account_devices: Callable[[], list[dict[str, Any]]]
    physical_devices: Callable[[], Awaitable[list[dict[str, Any]]]]
    observe: Callable[[], PhoneChanges]
    monitor_row: PhoneMonitorRow
    diagnostics: Callable[[str], dict[str, Any]]
    publish: PublishPhone


def phone_views(hass: HomeAssistant) -> WebPhoneViews:
    views = integration_services(hass).get("web_phone_views")
    if views is None:
        raise RuntimeError("The phone views are unavailable")
    return views
