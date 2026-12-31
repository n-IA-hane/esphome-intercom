# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant sensors for the phonebook, calls and physical SIP lines."""

from .ha.runtime.entry import integration_services as _integration_services


import time
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .ha.entities.contact_entities import attach_contact_entities
from .ha.entities.endpoint_device import (
    endpoint_call_state_attributes,
    endpoint_public_attributes,
    enum_value,
)
from .ha.entities.endpoint_entity_manager import (
    EndpointEntityManager,
    register_endpoint_entity_manager,
)
from .ha.runtime.phonebook import PHONEBOOK_UPDATED
from .ha.runtime.ports import PhonebookRuntimePort
from .ha.diagnostics.pbx_media_diagnostics import PROCESSING_STATES
from .ha.entities.pbx_device import pbx_subentry_id
from .ha.entities.phone_entity import PhoneEndpointEntity
from .ha.runtime.entry import require_runtime_data
from .ha.entities.service_entity import NativeServiceEntity, async_setup_native_service_entities

PARALLEL_UPDATES = 0
PHONE_CALL_STATES = [
    "offline",
    "idle",
    "calling",
    "remote_ringing",
    "ringing",
    "connecting",
    "in_call",
    "held",
    "terminating",
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if attach_contact_entities(entry, Platform.SENSOR, async_add_entities):
        return
    from .ha.entities.esphome_line import async_setup_esphome_line_sensors
    from .ha.entities.physical_phone_entity import async_setup_physical_phone_sensors

    await async_setup_esphome_line_sensors(hass, entry, async_add_entities)
    await async_setup_physical_phone_sensors(hass, entry, async_add_entities)
    runtime = require_runtime_data(hass)
    async_add_entities([VoipPhonebookSensor(runtime.phonebook)])
    active = PbxCountSensor(entry, "active_calls")
    registered = PbxCountSensor(entry, "registered_contacts")
    async_add_entities([active, registered], config_subentry_id=pbx_subentry_id(entry))

    if runtime.sip is not None:
        entry.async_on_unload(runtime.sip.subscribe_state(active.changed))
        entry.async_on_unload(runtime.sip.subscribe_terminating(active.changed))
        registrar = runtime.services.get("registrar")
        if registrar is not None:
            entry.async_on_unload(registrar.subscribe_contact_changes(registered.changed))
            entry.async_on_unload(registrar.subscribe_account_changes(registered.changed))
    reconcile_queues = async_setup_native_service_entities(hass, entry, async_add_entities,
        lambda owner, row: [QueueCountSensor(owner, row.subentry_id, key) for key in ("waiting", "available_agents")],
        include=lambda row: row.subentry_type == "group" and row.data.get("kind") == "queue")
    from .ha.configuration.const import EVENT_QUEUE_CHANGED
    entry.async_on_unload(hass.bus.async_listen(EVENT_QUEUE_CHANGED, reconcile_queues))
    media_manager = EndpointEntityManager(hass, entry, async_add_entities, PhoneEndpointMediaProcessingSensor)
    media_manager.async_setup()
    register_endpoint_entity_manager(entry, "endpoint_media_processing_entity_manager", media_manager)
    endpoint_manager = EndpointEntityManager(
        hass,
        entry,
        async_add_entities,
        PhoneEndpointCallStateSensor,
    )
    endpoint_manager.async_setup()
    register_endpoint_entity_manager(
        entry, "endpoint_call_state_entity_manager", endpoint_manager
    )


class PbxCountSensor(NativeServiceEntity, SensorEntity):
    """Count the existing live session and registrar owners on the PBX device."""

    def __init__(self, entry, key):
        super().__init__(entry, None, key)
        self.key = key
        self._attr_translation_key = "pbx_" + key
        self._attr_icon = "mdi:phone-in-talk" if key == "active_calls" else "mdi:phone-check"

    @callback
    def changed(self, _change=None):
        self.refresh()

    @property
    def native_value(self):
        owner = self.runtime.sip
        if owner is None:
            return None
        if self.key == "active_calls":
            return sum(session.live for session in owner.sessions.values())
        registrar = _integration_services(self.hass).get("registrar")
        if registrar is None:
            return 0
        now = time.time()
        return sum(binding.reachable_until > now and binding.username.casefold() in registrar.accounts
                   and registrar.accounts[binding.username.casefold()].enabled
                   for binding in registrar.registrations.values())


class QueueCountSensor(NativeServiceEntity, SensorEntity):
    """Read waiting and eligible agent counts from the existing queue manager."""

    def __init__(self, entry, subentry_id, key):
        super().__init__(entry, subentry_id, key)
        self.key = key
        self._attr_translation_key = "queue_" + key
        self._attr_icon = "mdi:account-clock" if key == "waiting" else "mdi:account-check"

    @property
    def native_value(self):
        row, owner = self.record, self.runtime.queues
        if row is None or owner is None:
            return None
        try:
            state = owner.get_state(row.data["group_id"])
        except ValueError:
            return None
        return state["waiting"] if self.key == "waiting" else sum(member["available"] for member in state["members"])


class PhoneEndpointMediaProcessingSensor(PhoneEndpointEntity, SensorEntity):
    """Describe current account media through the existing phone-state owner."""

    _attr_options = PROCESSING_STATES

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "phone_endpoint_media_processing"
    _attr_icon = "mdi:transit-connection-variant"

    def __init__(self, hass, endpoint, registry):
        super().__init__(endpoint, registry, key="media_processing")
        self._runtime = require_runtime_data(hass)
        self._observer = None
        self._apply_phone({"calls": []})

    async def async_added_to_hass(self):
        from .ha.presentation.phone_state import phone_state_observer

        await super().async_added_to_hass()
        observer = self._observer = phone_state_observer(self.hass)
        self.async_on_remove(observer.subscribe(self._phone_changed))
        self.async_on_remove(observer.subscribe(self._media_changed, kind="media"))
        self._apply_phone(observer.previous.get(self.endpoint.endpoint_id, {"calls": []}))

    def _apply_phone(self, phone):
        from .ha.diagnostics.pbx_media_diagnostics import account_media_processing

        value, attributes = account_media_processing(self._runtime, self.endpoint.endpoint_id, phone["calls"])
        changed = (value != getattr(self, "_attr_native_value", None)
                   or attributes != getattr(self, "_attr_extra_state_attributes", None))
        self._attr_native_value, self._attr_extra_state_attributes = value, attributes
        return changed

    @callback
    def _phone_changed(self, update, context):
        if update["endpoint_id"] != self.endpoint.endpoint_id:
            return
        if self._apply_phone(update["phone"] or {"calls": []}):
            if context is not None:
                self.async_set_context(context)
            self.async_write_ha_state()

    @callback
    def _media_changed(self, token):
        phone = self._observer.previous.get(self.endpoint.endpoint_id)
        if phone is not None and any(call["call_id"] == token.call_id and call["generation"] == token.generation
                                     for call in phone["calls"]):
            if self._apply_phone(phone):
                self.async_write_ha_state()


class PhoneEndpointCallStateSensor(PhoneEndpointEntity, SensorEntity):
    """Durable, automation-friendly state for one logical phone endpoint."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = PHONE_CALL_STATES
    _attr_translation_key = "phone_endpoint_call_state"

    def __init__(self, hass, endpoint, registry) -> None:
        super().__init__(endpoint, registry, key="call_state")
        self._attr_native_value = self._idle_state(endpoint)
        self._attr_extra_state_attributes = endpoint_public_attributes(endpoint)

    async def async_added_to_hass(self) -> None:
        from .ha.presentation.phone_state import phone_state_observer

        await super().async_added_to_hass()
        observer = phone_state_observer(self.hass)
        self.async_on_remove(observer.subscribe(self._on_phone_state))
        if phone := observer.previous.get(self.endpoint.endpoint_id):
            self._apply_phone_state(phone)

    @callback
    def _on_phone_state(self, update, context):
        if update["endpoint_id"] == self.endpoint.endpoint_id and (phone := update["phone"]):
            self._apply_phone_state(phone, previous=update.get("previous"), occurrence=update.get("call"))
            if context is not None:
                self.async_set_context(context)
            self.async_write_ha_state()

    def _apply_phone_state(self, phone, *, previous=None, occurrence=None):
        """Show the same PBX call state used for the line's BLF and monitor."""
        self._attr_native_value = "offline" if phone["state"] == "unavailable" else phone["state"]
        calls = phone["calls"]
        identity = (occurrence.get("call_id"), occurrence.get("generation")) if occurrence else None
        active = calls[0] if len(calls) == 1 else None
        if active is not None:
            from .ha.presentation import call_occurrence

            envelope = occurrence or call_occurrence.event_fields(
                require_runtime_data(self.hass).sip, active["call_id"], phone["state"])
            payload = {**envelope, **active}
            payload.pop("terminal_reason", None)
        elif not calls:
            prior = next((call for call in (previous or {}).get("calls", ())
                          if identity == (call["call_id"], call["generation"])), {})
            payload = {**self._attr_extra_state_attributes, **prior, **(occurrence or {})}
        else:
            payload = {}
        if payload.get("direction") in {"initiator", "recipient"}:
            payload["direction"] = "outgoing" if payload["direction"] == "initiator" else "incoming"
        self._attr_extra_state_attributes = endpoint_call_state_attributes(
            self.endpoint, payload)
        # Expose account permission changes to native automations without publishing numbers.
        for key in ("allow_external_calls", "external_call_exception_count"):
            if key in phone:
                self._attr_extra_state_attributes[key] = phone[key]

    @staticmethod
    def _idle_state(endpoint) -> str:
        availability = enum_value(endpoint.availability)
        return (
            "idle"
            if availability in {"online", "available", "registered", "connected"}
            else "offline"
        )

class VoipPhonebookSensor(SensorEntity):
    """Expose the latest committed phonebook projection to cards and automations."""

    _attr_has_entity_name = False
    _attr_should_poll = False
    _attr_icon = "mdi:phone-voip"
    _attr_unique_id = "voip_stack_phonebook"
    _attr_name = "VoIP Phonebook"
    _unrecorded_attributes = frozenset({"phonebook", "roster_json"})

    def __init__(self, coordinator: PhonebookRuntimePort) -> None:
        self.coordinator = coordinator
        self.entity_id = "sensor.voip_phonebook"

    @property
    def native_value(self) -> str:
        count = self.coordinator.count
        return "1 entry" if count == 1 else f"{count} entries"

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return {"phonebook": self.coordinator.phonebook, "roster_json": self.coordinator.roster_json,
                "count": self.coordinator.count}

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the projection subscribed during a native entity rename."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, PHONEBOOK_UPDATED, self._directory_updated))

    @callback
    def _directory_updated(self, coordinator: PhonebookRuntimePort) -> None:
        if self.coordinator is coordinator:
            self.async_write_ha_state()
