# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Supply the queue coordinator with the entry's clock, endpoint facts and observers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
import time
from typing import TYPE_CHECKING

from ....apps.queue.coordinator import QueueEndpoint, QueueEvent
from ....core.clock import Timer
from ....pbx.account.identity import normalize_roster_key
from ....pbx.account.phone_endpoint import EndpointAvailability

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ....pbx.account.endpoint_registry import EndpointRegistry
    from ...runtime.entry import VoipStackConfigEntry


class QueueHostPorts:
    """The scheduler receives facts and callbacks, never an HA runtime handle."""

    def __init__(self, hass: HomeAssistant | None, entry: VoipStackConfigEntry, endpoints: EndpointRegistry,
                 changed: Callable[[bool], None], *, clock: Callable[[], float] | None = None) -> None:
        self._hass, self._entry = hass, entry
        self._endpoints, self._changed = endpoints, changed
        self._clock = clock or time.monotonic
        self._schedule: Callable[[float, Callable[[], None]], Timer] | None = None
        if hass is not None:
            calls = entry.runtime_data.sip
            if calls is not None:
                self._clock = clock or calls.clock.time
                self._schedule = calls.clock.call_later
            else:
                self._clock = clock or hass.loop.time
                self._schedule = hass.loop.call_later

    def endpoint(self, endpoint_id: str) -> QueueEndpoint | None:
        """Project only the facts used by queue eligibility."""
        endpoint = self._endpoints.get(endpoint_id)
        calls = self._entry.runtime_data.sip if self._hass is not None else None
        active = (calls.get_session(endpoint.active_call_id)
                  if endpoint is not None and endpoint.active_call_id and calls is not None else None)
        return (None if endpoint is None else QueueEndpoint(
            endpoint.availability is EndpointAvailability.AVAILABLE,
            endpoint.dnd, endpoint.active_call_id,
            bool(active is not None and active.state in {"ringing", "remote_ringing", "calling", "answering"}),
        ))

    @staticmethod
    def normalize_identity(reference: str) -> str:
        """Use the integration's existing configured alias normalization."""
        return normalize_roster_key(reference)

    def time(self) -> float:
        """Share the composed Call clock in a running integration."""
        return self._clock()

    @staticmethod
    def wall_time() -> float:
        """Timestamp persisted operational history at the host boundary."""
        return time.time()

    def schedule(self, delay: float, callback: Callable[[], None]) -> Timer | None:
        """Wake wrap-up eligibility only when attached to a running host loop."""
        return self._schedule(delay, callback) if self._schedule is not None else None

    def emit(self, event: QueueEvent) -> None:
        """Preserve the public queue activity payload on the HA event bus."""
        if self._hass is None:
            return
        from ...presentation.queue_events import emit_queue_event

        payload = {key: value for key, value in asdict(event).items() if value is not None}
        emit_queue_event(self._hass, {**payload, "config_entry_id": self._entry.entry_id})

    def changed(self, *, persist: bool) -> None:
        """Publish the policy owner's changed state through existing HA observers."""
        self._changed(persist)
