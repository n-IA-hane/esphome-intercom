# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Physical phone actions and temporary SIP authentication blocks."""

from homeassistant.components.button import ButtonEntity
from homeassistant.helpers.entity import EntityCategory

from .ha.configuration.const import DOMAIN
from .ha.entities.source_blocks import async_setup_source_blocks
from .ha.entities.physical_phone_entity import PhysicalPhoneEntity, async_setup_physical_phone_entities


class PhysicalPhoneProvisionButton(PhysicalPhoneEntity, ButtonEntity):
    """Ask the current provisioning owner to prepare this inventory revision."""

    _attr_translation_key = "physical_phone_provision"
    _attr_icon = "mdi:cloud-download"
    _attr_entity_category = EntityCategory.CONFIG
    service = "provision_phone"

    def __init__(self, hass, entry, phone_id):
        super().__init__(hass, entry, phone_id, self.service)

    async def async_press(self) -> None:
        await self.hass.services.async_call(DOMAIN, self.service, {"phone_id": self.phone_id},
            blocking=True, context=self._context)


class PhysicalPhoneRotateButton(PhysicalPhoneProvisionButton):
    """Rotate this phone's delivery credential without exposing it in state."""

    _attr_translation_key = "physical_phone_rotate"
    _attr_icon = "mdi:key-change"
    service = "rotate_phone_provisioning_token"


async def async_setup_entry(hass, entry, async_add_entities):
    async_setup_source_blocks(hass, entry, async_add_entities)
    await async_setup_physical_phone_entities(hass, entry, async_add_entities,
        lambda _hass, _entry, identity: [PhysicalPhoneProvisionButton(_hass, _entry, identity),
                                       PhysicalPhoneRotateButton(_hass, _entry, identity)])
