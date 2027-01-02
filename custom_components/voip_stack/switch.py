# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Switch entities for logical VoIP Stack phone endpoints."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .ha.configuration.const import DOMAIN
from .ha.entities.endpoint_entity_manager import (
    EndpointEntityManager,
    register_endpoint_entity_manager,
)
from .ha.entities.phone_entity import PhoneEndpointEntity
from .ha.entities.service_entity import NativeServiceEntity, async_setup_native_service_entities
from .ha.runtime.entry import require_runtime_data
from .ha.services.account_policy import async_set_endpoint_dnd
from .ha.sip.direct_number import direct_selected, direct_switchable, observe_direct_number, set_direct_number


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_setup_native_service_entities(hass, entry, async_add_entities,
        lambda owner, row: [NativeServiceEnabledSwitch(owner, row.subentry_id)],
        include=lambda row: row.subentry_type in {"group", "paging"})
    manager = EndpointEntityManager(
        hass,
        entry,
        async_add_entities,
        PhoneEndpointDndSwitch,
        predicate=lambda endpoint: endpoint.supports_ha_client,
    )
    manager.async_setup()
    register_endpoint_entity_manager(
        entry, "endpoint_dnd_entity_manager", manager
    )
    preference_manager = EndpointEntityManager(
        hass,
        entry,
        async_add_entities,
        PhoneEndpointAutoAnswerSwitch,
        predicate=lambda endpoint: endpoint.supports_ha_client,
    )
    preference_manager.async_setup()
    register_endpoint_entity_manager(
        entry, "endpoint_auto_answer_entity_manager", preference_manager
    )
    access_manager = EndpointEntityManager(hass, entry, async_add_entities, PhoneEndpointExternalCallsSwitch)
    access_manager.async_setup()
    register_endpoint_entity_manager(entry, "endpoint_allow_external_calls_entity_manager", access_manager)
    direct_manager = EndpointEntityManager(hass, entry, async_add_entities, PhoneEndpointDirectNumberSwitch,
                                           predicate=lambda endpoint: bool(endpoint.policy.outbound_caller_id))
    direct_manager.async_setup()
    register_endpoint_entity_manager(entry, "endpoint_direct_number_entity_manager", direct_manager)


class PhoneEndpointDirectNumberSwitch(PhoneEndpointEntity, SwitchEntity):
    """Choose between the default line and the line that owns the account's number."""

    entity_description = SwitchEntityDescription(
        key="direct_number", translation_key="phone_endpoint_direct_number", icon="mdi:phone-forward")

    def __init__(self, hass, endpoint, registry) -> None:
        super().__init__(endpoint, registry, key=self.entity_description.key)
        self.runtime = require_runtime_data(hass)

    @property
    def available(self) -> bool:
        return direct_switchable(self.runtime, self.registry.get(self.endpoint.endpoint_id))

    @property
    def is_on(self) -> bool:
        endpoint = self.registry.get(self.endpoint.endpoint_id)
        return endpoint is not None and direct_selected(self.runtime, endpoint)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(observe_direct_number(self.hass, self.async_write_ha_state))

    async def async_turn_on(self, **kwargs) -> None:
        set_direct_number(self.hass, self.endpoint.endpoint_id, True)

    async def async_turn_off(self, **kwargs) -> None:
        set_direct_number(self.hass, self.endpoint.endpoint_id, False)


class PhoneEndpointExternalCallsSwitch(PhoneEndpointEntity, SwitchEntity):
    """Follow the account's outbound permission and keep the action's administrator check."""

    entity_description = SwitchEntityDescription(
        key="allow_external_calls",
        translation_key="phone_endpoint_allow_external_calls",
        entity_category=EntityCategory.CONFIG,
        icon="mdi:phone-outgoing",
    )

    def __init__(self, hass, endpoint, registry) -> None:
        super().__init__(endpoint, registry, key=self.entity_description.key)

    async def async_added_to_hass(self) -> None:
        from .ha.presentation.phone_state import phone_state_observer

        await super().async_added_to_hass()
        observer = phone_state_observer(self.hass)
        self.async_on_remove(observer.subscribe(self._on_phone_state))
        if phone := observer.previous.get(self.endpoint.endpoint_id):
            self._attr_is_on = phone["allow_external_calls"]

    @callback
    def _on_phone_state(self, update, context) -> None:
        if update["endpoint_id"] != self.endpoint.endpoint_id or not (phone := update["phone"]):
            return
        if self.is_on != phone["allow_external_calls"]:
            self._attr_is_on = phone["allow_external_calls"]
            self.async_write_ha_state()

    async def _async_set(self, allowed: bool) -> None:
        await self.hass.services.async_call(
            DOMAIN, "set_external_call_access",
            {"device_id": self.endpoint.ha_device_id, "allowed": allowed},
            blocking=True, context=self._context,
        )

    async def async_turn_on(self, **kwargs) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_set(False)


class NativeServiceEnabledSwitch(NativeServiceEntity, SwitchEntity):
    """Change the same enabled setting used by the object's native editor."""

    _attr_translation_key = "service_enabled"
    _attr_icon = "mdi:phone-settings"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry, subentry_id):
        super().__init__(entry, subentry_id, "enabled")

    @property
    def is_on(self):
        row = self.record
        return bool(row is not None and row.data.get("enabled", True))

    async def _async_set(self, enabled):
        from homeassistant.exceptions import ServiceValidationError
        row = self.record
        if row is None:
            raise ServiceValidationError("The configured PBX application no longer exists")
        manager = self.runtime.queues
        if (row.subentry_type == "group" and row.data.get("kind") == "queue"
                and manager is not None and manager.resolve(row.data["group_id"]) is not None):
            manager.configure(row.data["group_id"], {"enabled": bool(enabled)})
        else:
            self.hass.config_entries.async_update_subentry(self.entry, row,
                data={**row.data, "enabled": bool(enabled)})
        self.refresh()

    async def async_turn_on(self, **kwargs):
        await self._async_set(True)

    async def async_turn_off(self, **kwargs):
        await self._async_set(False)


class PhoneEndpointSettingSwitch(PhoneEndpointEntity, SwitchEntity):
    """Read native switch metadata and persist one semantic setting."""

    _attr_entity_category = EntityCategory.CONFIG
    entity_description: SwitchEntityDescription

    def __init__(self, hass, endpoint, registry) -> None:
        super().__init__(endpoint, registry, key=self.entity_description.key)
        self._attr_is_on = bool(getattr(endpoint, self.entity_description.key))

    @callback
    def apply_endpoint(self, endpoint) -> None:
        super().apply_endpoint(endpoint)
        self._attr_is_on = bool(getattr(endpoint, self.entity_description.key))
        if self.hass is not None:
            self.async_write_ha_state()

    async def _async_set(self, enabled: bool) -> None:
        from .ha.services.account_policy import async_set_account_settings
        await async_set_account_settings(self.hass, endpoint_id=self.endpoint.endpoint_id,
            context=self._context, **{self.entity_description.key: enabled})

    async def async_turn_on(self, **kwargs) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_set(False)


class PhoneEndpointDndSwitch(PhoneEndpointSettingSwitch):
    """DND keeps its endpoint policy and transport-specific setter."""

    entity_description = SwitchEntityDescription(key="dnd", translation_key="phone_endpoint_dnd", icon="mdi:phone-off")

    async def _async_set(self, enabled: bool) -> None:
        await async_set_endpoint_dnd(self.hass, self.endpoint.endpoint_id, enabled)


class PhoneEndpointAutoAnswerSwitch(PhoneEndpointSettingSwitch):
    entity_description = SwitchEntityDescription(key="auto_answer", translation_key="phone_endpoint_auto_answer",
                                                 icon="mdi:phone-check")
