# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve native ESPHome hardware and controls independently of SIP routing."""

from __future__ import annotations

from ..configuration.device_identifiers import device_identifier_values
from typing import Optional

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from ..configuration.const import DOMAIN
from ..runtime.ports import NativeDeviceLookup
from ..runtime.entry import runtime_data
from ..runtime.esphome_inventory import connected, device_info, entity_role, runtime_for_entry, slugify_route_id


class VoipDeviceResolver(NativeDeviceLookup):
    """Resolve native phone hardware and its existing Home Assistant controls."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def list_devices(self) -> list[dict]:
        """Read native phone hardware; DeviceInfo never supplies a SIP route."""
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)
        entry = next((item for item in self.hass.config_entries.async_entries(DOMAIN)
                      if getattr(item, "source", None) != "ignore"), None)
        provisioner = getattr(getattr(entry, "runtime_data", None), "phone_provisioning", None)
        entities_by_device = {}
        phone_device_ids = set()
        for entity in entity_registry.entities.values():
            if entity.device_id is None or entity.platform != "esphome":
                continue
            entities_by_device.setdefault(entity.device_id, []).append(entity)
            if entity_role(entity) == "voip_state":
                phone_device_ids.add(entity.device_id)
        result = []
        for device_id in sorted(phone_device_ids):
            device = device_registry.async_get(device_id)
            if device is None:
                continue
            origin = self.hass.config_entries.async_get_entry(str(device.config_entry_id or ""))
            if origin is None or origin.domain != "esphome":
                continue
            if provisioner is not None and provisioner.is_removed(origin.entry_id, device_id):
                continue
            native = runtime_for_entry(origin)
            info = device_info(native)
            node_name = str(getattr(info, "name", "") or origin.data.get("device_name") or "")
            route_id = slugify_route_id(node_name) or self._route_id_from_device(device)
            entities = self._collect_entities(entities_by_device[device_id])
            if route_id:
                entities["start_call_service"] = f"esphome.{route_id}_start_call"
            result.append({
                "device_id": device_id, "origin_entry_id": origin.entry_id,
                "name": device.name_by_user or device.name or getattr(info, "friendly_name", "") or node_name or "ESPHome phone",
                "route_id": route_id, "api_host": str(origin.data.get("host") or ""),
                "esphome_id": self._device_esphome_id(device), "entities": entities,
                "camera_entity_id": entities.get("camera", ""),
                "api_available": connected(native),
            })
        return result

    async def resolve_target(self, call: ServiceCall) -> Optional[dict]:
        """Match a service call's target selector to one of our devices."""
        device_ids: set[str] = set()
        entity_registry = er.async_get(self.hass)
        for source in [call.data, getattr(call, "target", None) or {}]:
            ids = source.get("device_id")
            if isinstance(ids, str):
                device_ids.add(ids)
            elif isinstance(ids, list):
                device_ids.update(ids)
            eids = source.get("entity_id")
            if isinstance(eids, str):
                eids = [eids]
            if eids:
                for eid in eids:
                    entry = entity_registry.async_get(eid)
                    if entry and entry.device_id:
                        device_ids.add(entry.device_id)
        if not device_ids:
            return None
        runtime = runtime_data(self.hass)
        if runtime is not None:
            device_ids.update(endpoint.device_id for selected in tuple(device_ids)
                              if (endpoint := runtime.endpoints.by_device_id(selected)) is not None)
        for dev in await self.list_devices():
            if dev["device_id"] in device_ids:
                return dev
        return None

    def _route_id_from_device(self, device) -> str:
        """Find the owning ESPHome entry and return its service slug."""
        entry_id = str(device.config_entry_id or "")
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry and entry.domain == "esphome":
            raw = entry.data.get("device_name") or entry.title or ""
            return slugify_route_id(raw)
        return ""

    @staticmethod
    def _device_esphome_id(device) -> Optional[str]:
        return next(device_identifier_values(device, "esphome"), None)

    @staticmethod
    def _collect_entities(entities) -> dict[str, str]:
        out: dict[str, str] = {}
        for entity in entities:
            eid = entity.entity_id
            role = entity_role(entity)
            if role and role not in out:
                out[role] = eid
        return out


def get_resolver(hass: HomeAssistant) -> NativeDeviceLookup:
    runtime = runtime_data(hass)
    resolver = runtime.device_resolver if runtime is not None else None
    if resolver is None:
        resolver = VoipDeviceResolver(hass)
        if runtime is not None:
            runtime.device_resolver = resolver
    return resolver
