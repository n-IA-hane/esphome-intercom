# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Project ESPHome phone state changes onto the public VoIP call bus."""

from __future__ import annotations

import asyncio

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from ..runtime.esphome_inventory import entity_role
from ..runtime.tasks import create_runtime_task
from ...pbx.call.observations import CallState
from ...drivers.sip.outcomes import sip_public_state
from ..sip.outbound_lifecycle import BROWSER_PHONE_ACTIVE_STATES
from ..directory.peer_snapshot import device_entity_state
from ...pbx.account.phone_endpoint import EndpointKind
from ..runtime.entry import runtime_data
from .call_events import fire_call_event as _fire_call_event
from ..directory.esphome_phone_inventory import _get_voip_devices

_TERMINAL_ESP_STATES = {
    "idle",
    "ended",
    "busy",
    "declined",
    "cancelled",
    "local_hangup",
    "remote_hangup",
    "not_in_call",
    "timeout",
    "error",
}


async def async_emit_state_event(
    hass: HomeAssistant,
    entity_id: str,
    state: str,
    old_state: str,
    delay: float = 0.0,
    *,
    generation: int = 0,
    expected_endpoint_id: str = "",
    expected_call_id: str = "",
) -> None:
    """Mirror an ESP-published ``voip_state`` change onto the call bus."""
    if delay > 0:
        await asyncio.sleep(delay)
    runtime = runtime_data(hass)
    if runtime is None:
        return
    if generation and int(runtime.esp_state_event_generations.get(entity_id, 0)) != int(
        generation
    ):
        return
    endpoint_registry = runtime.endpoints
    guarded_endpoint = (
        endpoint_registry.get(expected_endpoint_id) if expected_endpoint_id else None
    )
    raw_state = state.strip().lower()
    terminal_state = raw_state in _TERMINAL_ESP_STATES
    if (
        terminal_state
        and guarded_endpoint is not None
        and guarded_endpoint.active_call_id != expected_call_id
    ):
        # The delayed terminal event belongs to an earlier dialog. Never emit
        # it as the state of, or release, a newer call (classic ABA race).
        return
    devices = await _get_voip_devices(hass)
    device = next(
        (
            item
            for item in devices
            if (item.get("entities") or {}).get("voip_state") == entity_id
        ),
        None,
    )
    payload = {
        "state": CallState.RINGING.value if raw_state == "incoming" else sip_public_state(raw_state),
        "reported_state": state,
        "old_state": old_state,
        "entity_id": entity_id,
        "direction": "",
        "call_id": "",
    }
    managed_session = None
    if device is not None:
        entities = device.get("entities") or {}
        endpoint = guarded_endpoint or endpoint_registry.by_device_id(
            device.get("device_id")
        )
        if endpoint is not None and endpoint.kind is EndpointKind.SIP_ACCOUNT:
            # This hardware may be using another SIP line while a different
            # client rings this account. Its native entity remains telemetry;
            # only SIP dialogs own the account's claims and PBX call events.
            return
        canonical_state = (
            CallState.RINGING.value
            if raw_state == "incoming"
            else sip_public_state(raw_state)
        )
        if endpoint is not None and (
            canonical_state in BROWSER_PHONE_ACTIVE_STATES
            or raw_state in _TERMINAL_ESP_STATES
        ):
            active = canonical_state in BROWSER_PHONE_ACTIVE_STATES
            transport_call_id = (
                expected_call_id
                or endpoint.active_call_id
                or (f"physical:{endpoint.endpoint_id}" if active else "")
            )
            if runtime.sip is not None:
                candidate = runtime.sip.get_session(runtime.sip.resolve_session_id(transport_call_id))
                if candidate is not None and not candidate.observation_only:
                    managed_session = candidate
            if active and managed_session is None:
                endpoint = endpoint_registry.sync_transport_call(
                    endpoint.endpoint_id,
                    active=True,
                    fallback_call_id=f"physical:{endpoint.endpoint_id}",
                )
            elif transport_call_id and managed_session is None:
                endpoint_registry.release_call(
                    endpoint.endpoint_id,
                    transport_call_id,
                )
                endpoint = endpoint_registry.require(endpoint.endpoint_id)
            payload["call_id"] = transport_call_id
        caller = device_entity_state(hass, device, "incoming_caller")
        destination = device_entity_state(hass, device, "destination")
        reason = device_entity_state(hass, device, "last_reason")
        payload.update(
            {
                "device_id": device.get("device_id", ""),
                "endpoint_id": str(getattr(endpoint, "endpoint_id", "") or ""),
                "peer_name": device.get("name", ""),
                "local_name": device.get("name", ""),
                "caller": caller,
                "callee": destination,
                "destination": destination,
                "reason": reason,
                "caller_entity_id": entities.get("incoming_caller", ""),
                "destination_entity_id": entities.get("destination", ""),
                "last_reason_entity_id": entities.get("last_reason", ""),
            }
        )
        if raw_state in ("ringing", "incoming"):
            payload["direction"] = "incoming"
        elif raw_state in ("calling", "remote_ringing"):
            payload["direction"] = "outgoing"
    if runtime.sip is not None:
        runtime.sip.observe_external_state(
            str(payload.get("call_id") or ""), payload["state"],
            endpoint_id=str(payload.get("endpoint_id") or ""),
            direction=str(payload.get("direction") or ""),
            caller=str(payload.get("caller") or ""), callee=str(payload.get("callee") or ""),
        )
    if managed_session is not None:
        # A sensor is an observation, never the owner of an HA-anchored dialog.
        # Keep the wire report for diagnostics while publishing its canonical
        # endpoint perspective without a second answered/ended occurrence.
        endpoint_id = str(payload.get("endpoint_id") or "")
        leg = next((item for item in managed_session.legs.values()
                    if item.endpoint_id == endpoint_id), None)
        canonical = leg.state if leg is not None else managed_session.state
        source = endpoint_id == managed_session.participants.source_endpoint_id
        if canonical in {"ringing", "remote_ringing"}:
            canonical = "remote_ringing" if source else "ringing"
        payload.update(state=canonical, reported_state=state, event_type="state_changed",
                       direction="outgoing" if source else "incoming", reason="",
                       caller=managed_session.caller, callee=managed_session.callee)
    _fire_call_event(hass, payload, "esp")


def register_state_event_bridge(hass: HomeAssistant) -> None:
    """Forward ESP ``voip_state`` entity changes to the VoIP event bus."""
    runtime = runtime_data(hass)
    if runtime is None:
        return
    if runtime.esp_state_event_bridge_unsub is not None:
        return
    state_entities = frozenset()
    unsubscribe_state = None

    @callback
    def _refresh_state_entities():
        nonlocal state_entities, unsubscribe_state
        entities = frozenset(entity.entity_id for entity in er.async_get(hass).entities.values()
                             if entity.platform == "esphome" and entity_role(entity) == "voip_state")
        if entities == state_entities:
            return
        if unsubscribe_state is not None:
            unsubscribe_state()
            unsubscribe_state = None
        state_entities = entities
        if entities:
            unsubscribe_state = async_track_state_change_event(hass, entities, _on_state_changed)

    @callback
    def _on_state_changed(event: Event) -> None:
        if runtime_data(hass) is not runtime or runtime.esp_state_event_bridge_unsub is not unsubscribe:
            return
        entity_id = str(event.data.get("entity_id") or "")
        entity = er.async_get(hass).async_get(entity_id)
        if entity is None or entity_role(entity) != "voip_state":
            return
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        if new is None:
            return
        old_value = "" if old is None else str(old.state or "")
        new_value = str(new.state or "")
        if old_value == new_value:
            return
        if new_value.lower() in ("unknown", "unavailable"):
            return
        generations = runtime.esp_state_event_generations
        generation = int(generations.get(entity_id, 0) or 0) + 1
        generations[entity_id] = generation
        endpoint_registry = runtime.endpoints
        endpoint = endpoint_registry.by_entity_id(entity_id)
        terminal_delay = (
            0.2 if new_value.strip().lower() in ("idle", "ended", "declined") else 0.0
        )
        create_runtime_task(
            hass,
            async_emit_state_event(
                hass,
                entity_id,
                new_value,
                old_value,
                terminal_delay,
                generation=generation,
                expected_endpoint_id=str(getattr(endpoint, "endpoint_id", "") or ""),
                expected_call_id=str(getattr(endpoint, "active_call_id", "") or ""),
            ),
        )

    @callback
    def _on_entity_registry_changed(event: Event) -> None:
        if runtime_data(hass) is not runtime or runtime.esp_state_event_bridge_unsub is not unsubscribe:
            return
        old_id = event.data.get("old_entity_id")
        new_id = event.data.get("entity_id")
        entity = er.async_get(hass).async_get(new_id) if new_id else None
        if (old_id in state_entities or new_id in state_entities
                or (entity is not None and entity.platform == "esphome" and entity_role(entity) == "voip_state")):
            _refresh_state_entities()
            if event.data.get("action") == "remove":
                runtime.esp_state_event_generations.pop(new_id, None)
        endpoint = runtime.endpoints.by_entity_id(old_id or new_id)
        if endpoint is None and entity is not None and entity.platform == "esphome":
            endpoint = runtime.endpoints.by_device_id(entity.device_id)
        if endpoint is None or str(endpoint.kind) != "sip_account":
            return
        if entity is not None and (entity.platform != "esphome" or entity.device_id != endpoint.device_id):
            return
        from ..configuration.phone_config import sync_registry_from_entry
        from ..configuration.entry import config_entry

        owner = config_entry(hass)
        if owner is not None:
            sync_registry_from_entry(hass, owner)
        if old_id:
            runtime.esp_state_event_generations.pop(old_id, None)

    unsubscribe_registry = hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED, _on_entity_registry_changed
    )

    @callback
    def unsubscribe() -> None:
        if runtime.esp_state_event_bridge_unsub is unsubscribe:
            runtime.esp_state_event_bridge_unsub = None
        if unsubscribe_state is not None:
            unsubscribe_state()
        unsubscribe_registry()

    runtime.esp_state_event_bridge_unsub = unsubscribe
    _refresh_state_entities()
