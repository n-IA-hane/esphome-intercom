# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Supply configured content and return destinations to parking policy."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from ...pbx.call.application import AudioStream
from ..runtime.entry import require_runtime_data

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...apps.parking import ParkingSettings
    from ...pbx.park import ParkedCall, ParkingLot, PickupClaim


class ParkingServices:
    """An application's restricted configured inputs and exact lot operations."""

    __slots__ = ("__hass", "__lot", "__parked", "__settings", "__return_call")

    def __init__(self, hass: HomeAssistant, lot: ParkingLot, parked: ParkedCall, settings: ParkingSettings,
                 return_call: Callable[[PickupClaim], Awaitable[None]]) -> None:
        self.__hass, self.__lot, self.__parked = hass, lot, parked
        self.__settings, self.__return_call = settings, return_call

    @property
    def slot(self) -> str:
        """Present the slot accepted by the common parking commit."""
        return self.__parked.slot

    def audio(self, reference: str) -> AudioStream:
        """Resolve HA content for the application's owned playback lease."""
        from ..media.announcement_media import async_audio_stream

        return async_audio_stream(self.__hass, reference, repeat=True)

    def release(self) -> None:
        """Release only this host's exact reservation through its lot."""
        self.__lot.release(self.__parked)

    def arm_return(self, timeout: float) -> None:
        """Delegate the accepted policy duration to the common deadline owner."""
        self.__lot.arm_return(self.__parked, timeout, self.__return_call)

    def return_target(self) -> tuple[str, float | None]:
        """Resolve configured account aliases and the account's ringing policy."""
        from ...pbx.plan.ringing_policy import resolve_ringing_timeout

        destination = self.__parked.return_destination
        runtime = require_runtime_data(self.__hass)
        target = runtime.endpoints.get(destination) if destination else None
        timeout = resolve_ringing_timeout(
            runtime.transport_config, account=target,
            override=self.__settings.return_timeout,
        )
        return (target.username if target is not None else destination), timeout
