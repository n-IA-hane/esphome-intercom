# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native entity identity and registry linkage shared by phone platforms."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity

from ..configuration.const import DOMAIN
from .endpoint_device import async_link_endpoint_entity, endpoint_device_info


_RETIRED_ACCOUNT_ENTITY_KEYS = {
    "text": ("extension", "ring_group", "queues", "conference_group"),
    "switch": ("conference_ring", "external_call_access", "send_video"),
}


@callback
def async_remove_retired_account_entities(hass, entry) -> None:
    """Remove only this entry's retired account controls and their entity links.

    Configuration imports must finish first. ESPHome hardware entities have a
    different platform and remain available to the legacy firmware migration.
    """
    entities = er.async_get(hass)
    removed = set()
    for row in er.async_entries_for_config_entry(entities, entry.entry_id):
        if (row.platform == DOMAIN
                and row.unique_id.startswith("phone_endpoint_")
                and any(row.unique_id.endswith("_" + key)
                        and len(row.unique_id) > len("phone_endpoint__" + key)
                        for key in _RETIRED_ACCOUNT_ENTITY_KEYS.get(row.domain, ()))):
            removed.add(row.entity_id)
            entities.async_remove(row.entity_id)
    if not removed:
        return
    registry = getattr(getattr(entry, "runtime_data", None), "endpoints", None)
    if registry is not None:
        for endpoint in registry.endpoints:
            retained = endpoint.entity_ids - removed
            if retained != endpoint.entity_ids:
                registry.update(endpoint.endpoint_id, entity_ids=retained)


class PhoneEndpointEntity(Entity):
    """Keep a phone's HA identity independent from its state/control policy."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, endpoint, registry, *, key: str) -> None:
        super().__init__()
        self.endpoint, self.registry = endpoint, registry
        self._attr_unique_id = f"phone_endpoint_{endpoint.endpoint_id}_{key}"
        self._attr_device_info = endpoint_device_info(endpoint)
        self._linked_entity_id = None

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        if parent := getattr(super(), "async_entity_id_changed", None):
            parent(old_entity_id)
        async_link_endpoint_entity(self.registry, self.endpoint.endpoint_id,
                                    self.entity_id, old_entity_id)
        self._linked_entity_id = self.entity_id

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._unlink_removed_entity)
        async_link_endpoint_entity(self.registry, self.endpoint.endpoint_id,
                                    self.entity_id, self._linked_entity_id)
        self._linked_entity_id = self.entity_id

    @callback
    def _unlink_removed_entity(self) -> None:
        if not self._linked_entity_id:
            return
        # Renames and unloads retain a native registry row. The next add relinks
        # its current ID; actual registry deletion releases only this entity.
        domain = self._linked_entity_id.partition(".")[0]
        if er.async_get(self.hass).async_get_entity_id(domain, DOMAIN, self.unique_id):
            return
        endpoint = self.registry.get(self.endpoint.endpoint_id)
        if endpoint is not None and self._linked_entity_id in endpoint.entity_ids:
            self.registry.update(endpoint.endpoint_id,
                entity_ids=endpoint.entity_ids - {self._linked_entity_id})
        self._linked_entity_id = None

    @callback
    def apply_endpoint(self, endpoint) -> None:
        self.endpoint = endpoint
