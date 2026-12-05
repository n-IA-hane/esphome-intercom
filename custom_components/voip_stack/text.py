"""Editable settings for Home Assistant logical phone endpoints."""

from __future__ import annotations

from functools import partial

from homeassistant.components.text import TextEntity, TextEntityDescription, TextMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .ha.entities.phone_entity import PhoneEndpointEntity
from .ha.entities.endpoint_entity_manager import (
    EndpointEntityManager,
    register_endpoint_entity_manager,
)


_SETTINGS = (
    TextEntityDescription(key="extension", translation_key="phone_endpoint_extension", icon="mdi:dialpad", native_max=255),
    TextEntityDescription(key="ring_group", translation_key="phone_endpoint_ring_group", icon="mdi:phone-ring", native_max=255),
    TextEntityDescription(key="queues", translation_key="phone_endpoint_queues", icon="mdi:human-queue", native_max=240),
    TextEntityDescription(key="conference_group", translation_key="phone_endpoint_conference_group", icon="mdi:account-group", native_max=255),
)


def _is_browser_phone(endpoint) -> bool:
    return endpoint.supports_ha_client


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    for setting in _SETTINGS:
        manager = EndpointEntityManager(
            hass,
            entry,
            async_add_entities,
            partial(PhoneEndpointSettingText, setting=setting),
            predicate=_is_browser_phone,
        )
        manager.async_setup()
        register_endpoint_entity_manager(
            entry,
            f"endpoint_{setting.key}_entity_manager",
            manager,
        )


class PhoneEndpointSettingText(PhoneEndpointEntity, TextEntity):
    """One editable string setting for a Home Assistant browser phone."""

    _attr_mode = TextMode.TEXT
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hass, endpoint, registry, *, setting: TextEntityDescription) -> None:
        self.entity_description = setting
        super().__init__(endpoint, registry, key=setting.key)
        value = getattr(endpoint, setting.key, "")
        self._attr_native_value = ", ".join(value) if setting.key == "queues" else str(value or "")

    @callback
    def apply_endpoint(self, endpoint) -> None:
        super().apply_endpoint(endpoint)
        key = self.entity_description.key
        value = getattr(endpoint, key, "")
        self._attr_native_value = ", ".join(value) if key == "queues" else str(value or "")
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_set_value(self, value: str) -> None:
        from .ha.services.account_policy import async_set_account_settings

        field = self.entity_description.key
        if field in {"queues", "ring_group", "conference_group"}:
            from .ha.configuration.entry import config_entry
            from .ha.configuration.phone_config import phone_subentry_by_endpoint_id, phone_subentry_data
            from .ha.configuration.group_records import group_records, project_phone_memberships
            from .pbx.account.identity import normalize_roster_key
            from .pbx.account.membership import membership_names

            entry = config_entry(self.hass)
            row = phone_subentry_by_endpoint_id(entry, self.endpoint.endpoint_id) if entry is not None else None
            if row is not None:
                parser_field = "queues" if field == "queues" else "ring_group"
                requested = membership_names(parser_field, value)
                current = project_phone_memberships(entry, self.endpoint.endpoint_id, phone_subentry_data(row))
                if requested == membership_names(parser_field, current.get(field)):
                    return
                if field == "conference_group":
                    from .ha.configuration.config_validation import entry_route_mappings

                    known = {normalize_roster_key(name): name
                        for item in entry_route_mappings(entry, entry.data)
                        for name in membership_names("ring_group", item.get(field) or (item.get("metadata") or {}).get(field))}
                else:
                    kind = "queue" if field == "queues" else "ring"
                    known = {normalize_roster_key(group["name"]): group["name"]
                             for group in group_records(entry, kind).values()}
                if any(normalize_roster_key(name) not in known for name in requested):
                    raise ValueError("Select an existing group; create new groups in the group editor")
                value = ", ".join(known[normalize_roster_key(name)] for name in requested)
                if field != "queues":
                    from .ha.presentation.browser_phone_data import _clean_group_name

                    if _clean_group_name(value) != value:
                        raise ValueError("Edit this membership in the native group editor")
        await async_set_account_settings(
            self.hass,
            endpoint_id=self.endpoint.endpoint_id,
            **{field: value},
        )
