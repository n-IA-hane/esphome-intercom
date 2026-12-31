# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native, event-driven views of the existing physical provisioning owner."""

from __future__ import annotations

import math
import re

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory

from ..configuration.const import DOMAIN
from ..configuration.physical_phone import (
    PHONE_PROVISIONING_CHANGED, physical_phone_data, physical_phone_id, physical_phone_model,
    physical_phone_subentries, provisioning_enabled,
)
from ..device.physical_phone_apply import is_safe_phone_error


async def async_setup_physical_phone_entities(hass, entry, async_add_entities, factory):
    """Reconcile each platform's entities without adopting logical line devices."""
    entities = {}
    inventory_revision = None

    async def remove(entity):
        entity_id = entity.entity_id
        await entity.async_remove(force_remove=True)
        registry = er.async_get(hass)
        if entity_id and registry.async_get(entity_id) is not None:
            registry.async_remove(entity_id)

    @callback
    def reconcile(event=None):
        nonlocal inventory_revision
        manager = entry.runtime_data.physical_phones
        active = manager is not None and manager.owned()
        target = event.data.get("phone_id") if event else None
        # HA updates modified_at on subentry changes. A state-only event
        # cannot change button availability or device metadata.
        if active and inventory_revision == entry.modified_at and isinstance(target, str) and target and target in entities:
            for entity in entities[target]:
                if isinstance(entity, PhysicalPhoneProvisioningSensor) and entity.entity_id is not None:
                    entity._write_state()
            return
        inventory_revision = entry.modified_at
        records = {physical_phone_id(item): item for item in physical_phone_subentries(entry)} if active else {}
        for identity in entities.keys() - records.keys():
            for entity in entities.pop(identity):
                if entity.entity_id is not None:
                    hass.async_create_task(remove(entity))
        for identity, subentry in records.items():
            if identity not in entities:
                rows = entities[identity] = factory(hass, entry, subentry)
                async_add_entities(rows, config_subentry_id=subentry.subentry_id)
            else:
                for entity in entities[identity]:
                    entity.apply_record(subentry)

    entry.async_on_unload(hass.bus.async_listen(PHONE_PROVISIONING_CHANGED, reconcile))
    reconcile()


class PhysicalPhoneEntity:
    """Common physical inventory identity, separate from SIP account identities."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hass, entry, phone_id, suffix):
        if isinstance(phone_id, str):
            subentry = next((item for item in physical_phone_subentries(entry) if physical_phone_id(item) == phone_id), None)
        else:
            subentry = phone_id
            phone_id = physical_phone_id(subentry)
        self._subentry_id = subentry.subentry_id if subentry else None
        self.hass, self.entry, self.phone_id = hass, entry, phone_id
        self._attr_unique_id = f"physical_phone:{phone_id}:{suffix}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"physical_phone:{phone_id}")})
        self.apply_record()

    def _subentry(self):
        item = self.entry.subentries.get(self._subentry_id)
        return item if item and physical_phone_id(item) == self.phone_id else None

    @property
    def available(self):
        manager = self.entry.runtime_data.physical_phones
        return (provisioning_enabled(self.entry) and manager is not None and manager.owned()
                and self._subentry() is not None)

    @callback
    def apply_record(self, subentry=None):
        if subentry is not None:
            self._subentry_id = subentry.subentry_id
        item = self._subentry()
        phone = item.data if item else None
        if phone is not None:
            vendor = phone["profile_id"].split("/", 1)[0]
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, f"physical_phone:{self.phone_id}")},
                name=phone["name"], manufacturer=vendor.title(),
                model=physical_phone_model(phone["profile_id"]),
            )
        if self.entity_id is not None:
            self._write_state()

    def _write_state(self):
        self.async_write_ha_state()


class PhysicalPhoneProvisioningSensor(PhysicalPhoneEntity, SensorEntity):
    """Observe preparation and file delivery, without claiming device adoption."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "physical_phone_provisioning"
    _attr_icon = "mdi:phone-settings"
    _attr_options = ["pending", "unassigned", "waiting_idle", "ready", "requested", "unconfirmed",
                     "downloaded", "registered", "error", "disabled"]
    # What asking the phone to fetch a ready file led to. Only the first two still wait for something.
    _REQUEST_STATES = {"requesting": "requested", "requested": "requested", "uncertain": "unconfirmed", "error": "error"}

    def __init__(self, hass, entry, phone_id):
        super().__init__(hass, entry, phone_id, "provisioning")

    _writing_state = None

    def _details(self):
        if self._writing_state is not None:
            return self._writing_state
        return self.entry.runtime_data.physical_phones.public_state(
            self.phone_id, phone=physical_phone_data(self._subentry()))

    def _write_state(self):
        # HA reads both sensor properties synchronously. Outside this write,
        # always recheck live registrations, including revocations.
        previous = self._writing_state
        try:
            self._writing_state = None
            if self.available:
                self._writing_state = self._details()
            self.async_write_ha_state()
        finally:
            self._writing_state = previous

    @property
    def native_value(self):
        if not self.available:
            return None
        details = self._details()
        state = details.get("state", "pending")
        lines = details.get("lines", ())
        if state == "downloaded" and lines and all(line.get("device_registration_verified") for line in lines):
            return "registered"
        if state == "ready":
            request = details.get("apply_status")
            if request == "waiting_idle":
                return request
            # An older file's request says nothing about this one.
            if details.get("apply_attempted_revision") == details.get("desired_revision") and isinstance(request, str):
                return self._REQUEST_STATES.get(request, state)
        return state if state in self._attr_options else None

    @property
    def extra_state_attributes(self):
        if not self.available:
            return {"phone_id": self.phone_id}
        phone = self._subentry().data
        state = self._details()
        result = {"phone_id": self.phone_id, "profile_id": phone["profile_id"]}
        for key in ("desired_revision", "downloaded_revision", "apply_attempted_revision"):
            if isinstance(value := state.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", value):
                result[key] = value
        if isinstance(value := state.get("last_download"), (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            result["last_download"] = value
        if (value := state.get("error")) and is_safe_phone_error(value):
            result["error"] = value
        if isinstance(value := state.get("apply_status"), str) and value in {
            "pending", "waiting_idle", "not_qualified", "manual", "requesting", "requested", "uncertain", "error",
            "waiting_registration", "registered", "offline",
        }:
            result["apply_status"] = value
        if (value := state.get("apply_error")) is not None and is_safe_phone_error(value):
            result["apply_error"] = value
        if isinstance(value := state.get("language_code"), str) and re.fullmatch(r"[a-zA-Z0-9_-]{0,24}", value):
            result["language_code"] = value
        result["lines"] = [{"slot": line["slot"], "endpoint_id": line["endpoint_id"],
            "account_registered": bool(line.get("account_registered")),
            "device_registration_verified": bool(line.get("device_registration_verified"))}
            for line in state.get("lines", ())]
        return result


async def async_setup_physical_phone_sensors(hass, entry, async_add_entities):
    await async_setup_physical_phone_entities(hass, entry, async_add_entities,
        lambda _hass, _entry, identity: [PhysicalPhoneProvisioningSensor(_hass, _entry, identity)])
