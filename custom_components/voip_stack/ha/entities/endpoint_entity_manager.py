# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Dynamic entity manager shared by PhoneEndpoint platforms."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import TYPE_CHECKING, Generic, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from ..configuration.device_selection import endpoint_config_subentry_id
from .endpoint_device import (
    async_ensure_endpoint_device,
    endpoint_device_info,
    is_managed_endpoint,
)

if TYPE_CHECKING:
    from ...pbx.account.endpoint_registry import EndpointRegistry, EndpointRegistryEvent
    from ...pbx.account.phone_endpoint import PhoneEndpoint

_LOGGER = logging.getLogger(__name__)

_EntityT = TypeVar("_EntityT", bound=Entity)


@callback
def register_endpoint_entity_manager(
    entry: ConfigEntry,
    key: str,
    manager: "EndpointEntityManager",
) -> None:
    """Store a platform manager and remove it with a void unload callback."""
    managers = entry.runtime_data.entity_managers
    managers[key] = manager

    @callback
    def _remove_manager() -> None:
        managers.pop(key, None)

    entry.async_on_unload(_remove_manager)


class EndpointEntityManager(Generic[_EntityT]):
    """Add and update one entity per integration-owned phone endpoint."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
        factory: Callable[[HomeAssistant, PhoneEndpoint, EndpointRegistry], _EntityT],
        *,
        predicate: Callable[[PhoneEndpoint], bool] | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.async_add_entities = async_add_entities
        self.factory = factory
        self.predicate = predicate
        self.entities: dict[str, _EntityT] = {}
        self._creating_endpoint_ids: set[str] = set()
        self.registry: EndpointRegistry = entry.runtime_data.endpoints

    @callback
    def async_setup(self) -> None:
        """Install the registry listener and add the initial endpoint set."""
        if self.registry is None:
            _LOGGER.warning(
                "Phone endpoint registry is unavailable while setting up entities"
            )
            return
        new_entities: dict[str | None, list[_EntityT]] = {}
        for endpoint in self.registry.endpoints:
            entity = self._create(endpoint)
            if entity is not None:
                subentry_id = self._subentry_id(endpoint.endpoint_id)
                new_entities.setdefault(subentry_id, []).append(entity)
        self.entry.async_on_unload(self.registry.subscribe(self._on_registry_event))
        for subentry_id, entities in new_entities.items():
            self.async_add_entities(entities, config_subentry_id=subentry_id)

    @callback
    def _supports_endpoint(self, endpoint: PhoneEndpoint) -> bool:
        if not is_managed_endpoint(endpoint) or (self.predicate is not None and not self.predicate(endpoint)):
            return False
        if endpoint.endpoint_id in self.registry.pending_removals:
            return False
        subentry_id = self._subentry_id(endpoint.endpoint_id)
        if endpoint.account_device_id and not subentry_id:
            return False
        subentries = getattr(self.entry, "subentries", None)
        return not (subentry_id and subentries is not None and subentry_id not in subentries)

    @callback
    def _create(self, endpoint: PhoneEndpoint) -> _EntityT | None:
        if not self._supports_endpoint(endpoint):
            return None
        if endpoint.endpoint_id in self.entities:
            return None
        # Creating the HA Device writes its Device Registry ID back to the
        # immutable endpoint and therefore emits a synchronous UPDATED event.
        # Guard that re-entrant listener call so a dynamically registered phone
        # cannot create and add the same entity twice.
        if endpoint.endpoint_id in self._creating_endpoint_ids:
            return None
        self._creating_endpoint_ids.add(endpoint.endpoint_id)
        try:
            async_ensure_endpoint_device(
                self.hass, self.entry, endpoint, self.registry
            )
            # Ensuring the device may replace the immutable endpoint with one
            # that contains its registry ID. Always consume the latest object.
            endpoint = self.registry.get(endpoint.endpoint_id)
            entity = self.factory(self.hass, endpoint, self.registry)
            self.entities[endpoint.endpoint_id] = entity
            return entity
        finally:
            self._creating_endpoint_ids.discard(endpoint.endpoint_id)

    @callback
    def _on_registry_event(self, event: EndpointRegistryEvent) -> None:
        endpoint_id = event.endpoint.endpoint_id
        event_type = str(getattr(event.event_type, "value", event.event_type))
        if event.previous is not None and event.previous.endpoint_id != endpoint_id:
            entity = self.entities.pop(event.previous.endpoint_id, None)
            if entity is not None:
                self.entities[endpoint_id] = entity
                prefix = "phone_endpoint_" + event.previous.endpoint_id + "_"
                identity = str(getattr(entity, "unique_id", "") or "")
                if identity.startswith(prefix):
                    entity._attr_unique_id = "phone_endpoint_" + endpoint_id + "_" + identity[len(prefix):]
        if event_type == "removed" or not self._supports_endpoint(event.endpoint):
            subentry_id = self._subentry_id(endpoint_id)
            permanent = (event_type == "removed" and (
                endpoint_id in self.registry.pending_removals
                or (subentry_id is not None and subentry_id not in self.entry.subentries)))
            entity = self.entities.pop(endpoint_id, None) if event_type == 'removed' else self.entities.get(endpoint_id)
            record = er.async_get(self.hass).async_get(entity.entity_id) if entity is not None and entity.hass is not None else None
            permanent = permanent or bool(event_type == 'removed' and record is not None
                and record.config_subentry_id and record.config_subentry_id not in self.entry.subentries)
            if permanent and entity is not None and entity.hass is not None:
                if record is not None and (
                    record.unique_id == entity.unique_id
                    and str(record.unique_id).startswith('phone_endpoint_' + endpoint_id + '_')
                ):
                    self.entry.async_create_task(self.hass, self._async_remove_entity(entity),
                                                  f"voip-remove-entity-{endpoint_id}")
            return
        entity = self.entities.get(endpoint_id)
        if entity is None:
            entity = self._create(event.endpoint)
            if entity is not None:
                self.async_add_entities(
                    [entity],
                    config_subentry_id=self._subentry_id(endpoint_id),
                )
            return
        if (entity.hass is not None and getattr(entity, "entity_id", None)
                and hasattr(entity, "registry_entry") and entity.registry_entry is None):
            return
        # Re-submit DeviceInfo only when device-facing configuration changes.
        # Runtime availability and call claims must not churn the HA Device
        # Registry. Consume the latest immutable snapshot in case ensuring the
        # device had to write its Device Registry ID back into the endpoint.
        previous = event.previous
        if (
            previous is None
            or not event.endpoint.device_id
            or previous.name != event.endpoint.name
            or previous.kind != event.endpoint.kind
        ):
            async_ensure_endpoint_device(
                self.hass, self.entry, event.endpoint, self.registry
            )
        endpoint = self.registry.get(endpoint_id) or event.endpoint
        if (
            previous is None
            or previous.name != endpoint.name
            or previous.kind != endpoint.kind
        ):
            entity._attr_device_info = endpoint_device_info(endpoint)
        apply_endpoint = getattr(entity, "apply_endpoint", None)
        if callable(apply_endpoint):
            apply_endpoint(endpoint)

    def _subentry_id(self, endpoint_id: str) -> str | None:
        return endpoint_config_subentry_id(self.hass, endpoint_id, self.registry)

    async def _async_remove_entity(self, entity: _EntityT) -> None:
        """Remove runtime state and its now-orphaned Entity Registry entry."""
        entity_id = entity.entity_id
        await entity.async_remove(force_remove=True)
        if entity_id and er.async_get(self.hass).async_get(entity_id) is not None:
            er.async_get(self.hass).async_remove(entity_id)


def event_matches_endpoint(
    payload: dict[str, object],
    endpoint: PhoneEndpoint,
    registry: EndpointRegistry | None = None,
    *,
    owner_scoped: bool = False,
) -> bool:
    """Return whether a canonical call event involves ``endpoint``."""
    # Browser phone session events are emitted once per logical browser leg.
    # When the publisher supplies that owner explicitly, state/event entities
    # must consume only their own projection; source/destination fields merely
    # describe the shared call and must not make both entities apply both
    # states (calling then ringing, or vice versa).
    if owner_scoped:
        owner_endpoint_id = str(payload.get("account_username") or payload.get("endpoint_id") or "").strip()
        if owner_endpoint_id:
            return owner_endpoint_id.casefold() == endpoint.endpoint_id.casefold()
        owner_device_id = str(payload.get("device_id") or "").strip()
        if owner_device_id:
            device_id = endpoint.ha_device_id
            return bool(device_id and owner_device_id == device_id)

    endpoint_ids = {
        str(payload.get(key.replace("endpoint_id", "account_username")) or payload.get(key) or "").strip()
        for key in (
            "endpoint_id",
            "source_endpoint_id",
            "dest_endpoint_id",
            "target_endpoint_id",
        )
    }
    participant_endpoint_ids = payload.get("participant_account_usernames") or payload.get("participant_endpoint_ids")
    if isinstance(participant_endpoint_ids, (list, tuple, set, frozenset)):
        endpoint_ids.update(
            str(value or "").strip() for value in participant_endpoint_ids
        )
    if endpoint.endpoint_id in endpoint_ids:
        return True

    device_id = endpoint.ha_device_id
    device_ids = {
        str(payload.get(key) or "").strip()
        for key in (
            "device_id",
            "source_device_id",
            "dest_device_id",
            "target_device_id",
            "session_device_id",
        )
    }
    participant_device_ids = payload.get("participant_device_ids")
    if isinstance(participant_device_ids, (list, tuple, set, frozenset)):
        device_ids.update(
            str(value or "").strip() for value in participant_device_ids
        )
    if device_id and device_id in device_ids:
        return True

    # Explicit endpoint/device metadata is authoritative. Do not let a caller
    # display name such as "Kitchen" make the Kitchen phone mirror a call that
    # explicitly belongs to another logical endpoint.
    if any(endpoint_ids) or any(device_ids):
        return False

    call_id = str(payload.get("call_id") or "").strip()
    dest_call_id = str(payload.get("dest_call_id") or "").strip()
    if endpoint.active_call_id and endpoint.active_call_id in {call_id, dest_call_id}:
        return True

    # Caller, callee and display-name fields are untrusted SIP text. They may
    # help users read a global event, but can never select a per-phone entity:
    # an external caller named "Kitchen" must not impersonate that endpoint.
    return False


def event_projects_endpoint_state(
    payload: dict[str, object],
    endpoint: PhoneEndpoint,
    registry: EndpointRegistry | None = None,
) -> bool:
    """Return whether ``payload`` is the authoritative state of one phone.

    Bridge, DTMF and routing events describe the call as a whole.  They may
    involve several endpoints, but must never become the durable state of any
    one phone; only the endpoint-scoped session projection may do that.
    """
    return str(payload.get("scope") or "") == "session" and event_matches_endpoint(
        payload,
        endpoint,
        registry,
        owner_scoped=True,
    )
