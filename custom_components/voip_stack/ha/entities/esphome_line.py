# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Display the SIP registrations reported by each ESPHome handset."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from ..configuration.const import DOMAIN, ESP_LINES_UPDATED
from ..configuration.managed_phones import EXTRA_LINE_IDS, MANAGED_ACCOUNT_ID

_LINE_LABELS = {key: key.upper().replace(":", " ") for key in (MANAGED_ACCOUNT_ID, *EXTRA_LINE_IDS)}


async def async_setup_esphome_line_sensors(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Reconcile complete handset snapshots, keeping registrations across outages."""
    registry = er.async_get(hass)
    prefix = f"esphome_line:{entry.entry_id}:"
    sensors: dict[str, dict[str, EspHomeLineSensor | None]] = {}

    def handset(device_id: str) -> dr.AnyDeviceEntry | None:
        device, origin = dr.async_get_device_and_config_entry_for_domain(hass, device_id, domain="esphome")
        return device if origin and device and device.id == device_id else None

    # A reload can leave disabled or unavailable rows with no live entity.
    # Only a missing handset or an authoritative snapshot retires them.
    for row in er.async_entries_for_config_entry(registry, entry.entry_id):
        if row.platform != DOMAIN or row.domain != "sensor" or not row.unique_id.startswith(prefix):
            continue
        device_id, _, line_id = row.unique_id[len(prefix):].partition(":")
        if not line_id:
            continue
        if not row.device_id or handset(device_id) is None:
            registry.async_remove(row.entity_id)
        else:
            sensors.setdefault(device_id, {})[line_id] = None

    @callback
    def reconcile(entry_id: str, device_id: str, lines: tuple[dict, ...] | None) -> None:
        if entry_id != entry.entry_id:
            return
        current = sensors.get(device_id, {})
        if lines is None:
            for sensor in current.values():
                if sensor is not None:
                    sensor.apply(None)
            return

        device = handset(device_id)
        if lines and device is None:
            return
        wanted = {line["id"]: line for line in lines if line.get("id") and line.get("username")}
        for line_id in current.keys() - wanted.keys():
            del current[line_id]
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}{device_id}:{line_id}")
            if entity_id and (row := registry.async_get(entity_id)) and row.config_entry_id == entry_id:
                registry.async_remove(entity_id)

        additions = []
        for line_id, line in wanted.items():
            if (sensor := current.get(line_id)) is None:
                sensor = EspHomeLineSensor(device, f"{prefix}{device_id}:{line_id}", line)
                current[line_id] = sensor
                additions.append(sensor)
            else:
                sensor.apply(line)
        if current:
            sensors[device_id] = current
        else:
            sensors.pop(device_id, None)
        if additions:
            async_add_entities(additions)

    entry.async_on_unload(async_dispatcher_connect(hass, ESP_LINES_UPDATED, reconcile))
    owner = entry.runtime_data.phone_provisioning
    if owner is not None:
        for device_id, lines in owner.line_inventory.items():
            reconcile(entry.entry_id, device_id, lines)


class EspHomeLineSensor(SensorEntity):
    """One hardware line. The handset reports registration independently of PBX calls."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["connected", "disconnected", "connecting", "disconnecting"]
    _attr_translation_key = "esphome_line"
    _attr_icon = "mdi:phone-voip"

    def __init__(self, device: dr.AnyDeviceEntry, unique_id: str, line: dict) -> None:
        # ESPHome keeps ownership and naming of the existing physical DeviceEntry.
        self.device_entry = device
        self._attr_unique_id = unique_id
        self._attr_translation_placeholders = {
            "line": _LINE_LABELS.get(line["id"], line["id"]), "username": line["username"]
        }
        self.apply(line)

    @callback
    def apply(self, line: dict | None) -> None:
        """Publish only the public fields of a configured line."""
        if line is None:
            if not self.available:
                return
            self._attr_available = False
        else:
            attributes = {"line_id": line["id"], "username": line["username"],
                          "registrar": line["registrar"], "selected": line["selected"]}
            state = line["state"] if line["state"] in self._attr_options else None
            if self.available and self.native_value == state and self.extra_state_attributes == attributes:
                return
            if line["username"] != self.translation_placeholders["username"]:
                self._attr_translation_placeholders = {**self.translation_placeholders, "username": line["username"]}
                if self.hass is not None:
                    # The translated name is cached separately from its placeholders.
                    del self.name
            self._attr_available = True
            self._attr_native_value = state
            self._attr_extra_state_attributes = attributes
        if self.hass is not None and self.registry_entry and not self.registry_entry.disabled:
            self.async_write_ha_state()
