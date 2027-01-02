"""Administrative projections of the registrar's temporary authentication blocks."""

from __future__ import annotations

from datetime import timedelta
from itertools import count
import time

from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ...drivers.sip.sip_registrar import SourceBlock
from ..configuration.const import DOMAIN
from ..runtime.entry import sip_registrar


class UnbanButton(ButtonEntity):
    """Expose the current address and deadline without publishing authentication data."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "sip_unban"
    _attr_icon = "mdi:shield-lock-open-outline"

    def __init__(self, owner: _BlockButtons, block: SourceBlock):
        self.owner = owner
        self.block = block
        self._attr_device_info = owner.device
        # Home Assistant remembers every identity it has seen. Reuse a few
        # numbered ones instead of leaving a row behind for each address.
        used = {button.slot for button in owner.buttons.values()}
        self.slot = next(slot for slot in count(1) if slot not in used)
        self._attr_unique_id = f"{owner.prefix}{self.slot}"
        self.entity_id = f"button.sip_unban_{self.slot}"
        expires = dt_util.utcnow() + timedelta(seconds=block.deadline - time.monotonic())
        self._attr_translation_placeholders = {"address": block.address,
            "expires": dt_util.as_local(expires).strftime("%Y-%m-%d %H:%M:%S")}
        self._attr_extra_state_attributes = {"ip_address": block.address, "expires_at": expires.isoformat()}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        # The platform queues additions. A block can expire before it adds us.
        if self.owner.buttons.get(self.block.address) is not self:
            self.owner.remove(self)

    async def async_press(self) -> None:
        context = self._context
        user = await self.hass.auth.async_get_user(context.user_id) if context and context.user_id else None
        if not user or not user.is_active or not user.is_admin:
            raise Unauthorized(context=context)
        if (self.owner.buttons.get(self.block.address) is not self
                or sip_registrar(self.hass) is not self.owner.registrar
                or not self.owner.registrar.revoke_source_block(self.block)):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="sip_block_expired")


class _BlockButtons:
    """Coalesce bursts and schedule only the earliest monotonic deadline."""

    def __init__(self, hass, entry, add, registrar):
        self.hass = hass
        self.add = add
        self.registrar = registrar
        self.prefix = f"voip_stack:{entry.entry_id}:sip_block:"
        self.device = dr.DeviceInfo(identifiers={(DOMAIN, f"{entry.entry_id}:sip_blocks")},
            translation_key="banned_ips", manufacturer="VoIP Stack", entry_type=dr.DeviceEntryType.SERVICE)
        dr.async_get(hass).async_get_or_create_from_info(config_entry_id=entry.entry_id, device_info=self.device)
        self.registry = er.async_get(hass)
        # After an unclean shutdown HA may still know buttons from the previous process.
        for row in er.async_entries_for_config_entry(self.registry, entry.entry_id):
            if row.domain == "button" and row.platform == DOMAIN and row.unique_id.startswith(self.prefix):
                self.registry.async_remove(row.entity_id)
        self.buttons: dict[str, UnbanButton] = {}
        self.pending = None
        self.cancel = None
        self.deadline = None
        self.unsubscribe = registrar.subscribe_source_blocks(self.changed)

    @callback
    def changed(self):
        if self.pending is None:
            self.pending = self.hass.loop.call_soon(self.refresh)

    @callback
    def refresh(self):
        self.pending = None
        blocks = {block.address: block for block in self.registrar.active_source_blocks()}
        for address, button in tuple(self.buttons.items()):
            if blocks.get(address) is not button.block:
                del self.buttons[address]
                self.remove(button)
        added = []
        for address, block in blocks.items():
            if address not in self.buttons:
                self.buttons[address] = button = UnbanButton(self, block)
                added.append(button)
        if added:
            self.add(added)
        deadline = min((block.deadline for block in blocks.values()), default=None)
        if deadline != self.deadline:
            if self.cancel:
                self.cancel()
            self.deadline = deadline
            self.cancel = (async_call_later(self.hass, max(0, deadline - time.monotonic()), self.expire)
                           if deadline is not None else None)

    @callback
    def expire(self, _now):
        self.deadline = None
        self.cancel = None
        self.changed()

    @callback
    def remove(self, button):
        entity_id = self.registry.async_get_entity_id("button", DOMAIN, button.unique_id)
        if entity_id is not None:
            self.registry.async_remove(entity_id)

    @callback
    def close(self):
        self.unsubscribe()
        if self.pending is not None:
            self.pending.cancel()
        if self.cancel:
            self.cancel()
        for button in self.buttons.values():
            self.remove(button)
        self.buttons.clear()


@callback
def async_setup_source_blocks(hass, entry, async_add_entities):
    registrar = sip_registrar(hass)
    if registrar is not None:
        owner = _BlockButtons(hass, entry, async_add_entities, registrar)
        entry.async_on_unload(owner.close)
        owner.refresh()
