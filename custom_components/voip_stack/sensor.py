"""Home Assistant sensor projections for the phonebook and logical phone call state."""

from .ha.runtime.entry import integration_services as _integration_services


import time
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .ha.entities.endpoint_device import (
    endpoint_call_state_attributes,
    endpoint_public_attributes,
    enum_value,
)
from .ha.entities.endpoint_entity_manager import (
    EndpointEntityManager,
    event_projects_endpoint_state,
    register_endpoint_entity_manager,
)
from .ha.runtime.phonebook import PHONEBOOK_UPDATED
from .ha.runtime.ports import PhonebookRuntimePort
from .ha.diagnostics.pbx_media_diagnostics import PROCESSING_STATES
from .ha.entities.pbx_device import pbx_subentry_id
from .ha.entities.phone_entity import PhoneEndpointEntity
from .ha.runtime.entry import require_runtime_data, runtime_data
from .pbx.account.phone_endpoint import EndpointKind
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
TERMINAL_CALL_STATES = {
    "idle",
    "busy",
    "declined",
    "cancelled",
    "media_incompatible",
    "transport_unreachable",
    "auth_required_unsupported",
    "protocol_error",
    "error",
}
async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    from .ha.entities.physical_phone_entity import async_setup_physical_phone_sensors
    await async_setup_physical_phone_sensors(hass, entry, async_add_entities)
    runtime = require_runtime_data(hass)
    async_add_entities([VoipPhonebookSensor(runtime.phonebook)])
    counters = [PbxCountSensor(entry, key) for key in ("active_calls", "registered_contacts")]
    async_add_entities(counters, config_subentry_id=pbx_subentry_id(entry))

    @callback
    def refresh_counters(_change=None):
        for entity in counters:
            entity.refresh()

    if runtime.sip is not None:
        entry.async_on_unload(runtime.sip.subscribe_state(refresh_counters))
        registrar = runtime.services.get("registrar")
        if registrar is not None:
            entry.async_on_unload(registrar.subscribe_contact_changes(refresh_counters))
            entry.async_on_unload(registrar.subscribe_account_changes(refresh_counters))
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
        return sum(binding.expires_at > now and binding.username.casefold() in registrar.accounts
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
        self._active_call_id = ""
        self._revision = -1

    async def async_added_to_hass(self) -> None:
        from .ha.configuration.const import CALL_EVENT
        from .ha.presentation.browser_phone_projection import _ha_softphone_state

        await super().async_added_to_hass()
        if self.endpoint.account_device_id or self.endpoint.kind is EndpointKind.SIP_ACCOUNT:
            from .ha.presentation.phone_state import phone_state_observer

            observer = phone_state_observer(self.hass)
            self.async_on_remove(observer.subscribe(self._on_managed_phone_state))
            if phone := observer.previous.get(self.endpoint.endpoint_id):
                self._apply_managed_phone_state(phone)
            return
        runtime = runtime_data(self.hass)
        if (self.endpoint.supports_ha_client and runtime is not None
                and runtime.endpoints is self.registry):
            self._apply_call_payload(
                _ha_softphone_state(self.hass, self.endpoint.endpoint_id)
            )
        self.async_on_remove(
            self.hass.bus.async_listen(CALL_EVENT, self._on_call_event)
        )

    @callback
    def _on_managed_phone_state(self, update, context):
        if update["endpoint_id"] == self.endpoint.endpoint_id and (phone := update["phone"]):
            self._apply_managed_phone_state(phone)
            if context is not None:
                self.async_set_context(context)
            self.async_write_ha_state()

    def _apply_managed_phone_state(self, phone):
        """Show the same PBX call state used for the line's BLF and monitor."""
        self._attr_native_value = "offline" if phone["state"] == "unavailable" else phone["state"]
        calls = phone["calls"]
        self._attr_extra_state_attributes = endpoint_call_state_attributes(
            self.endpoint, calls[0] if len(calls) == 1 else {})

    @staticmethod
    def _idle_state(endpoint) -> str:
        availability = enum_value(endpoint.availability)
        return (
            "idle"
            if availability in {"online", "available", "registered", "connected"}
            else "offline"
        )

    @callback
    def apply_endpoint(self, endpoint) -> None:
        super().apply_endpoint(endpoint)
        if endpoint.account_device_id or endpoint.kind is EndpointKind.SIP_ACCOUNT:
            return
        if not endpoint.active_call_id or self._attr_native_value in {
            "idle",
            "offline",
        }:
            self._attr_native_value = self._idle_state(endpoint)
        self._attr_extra_state_attributes = endpoint_public_attributes(endpoint)
        if self.hass is not None:
            self.async_write_ha_state()

    @callback
    def _on_call_event(self, event: Event) -> None:
        payload = dict(event.data)
        if not event_projects_endpoint_state(
            payload,
            self.endpoint,
            self.registry,
        ):
            return
        if not self._apply_call_payload(payload):
            return
        self.async_set_context(event.context)
        self.async_write_ha_state()

    @callback
    def _apply_call_payload(self, payload: dict[str, object]) -> bool:
        state = str(payload.get("state") or "idle").strip().lower()
        call_id = str(payload.get("call_id") or "").strip()
        revision = int(payload.get("revision") or payload.get("sequence") or 0)
        terminal_reason = str(
            payload.get("terminal_reason") or payload.get("reason") or ""
        )
        terminal = state in TERMINAL_CALL_STATES
        if (
            call_id
            and self._active_call_id
            and call_id != self._active_call_id
            and self._attr_native_value not in {"idle", "offline"}
        ):
            return False
        if (
            not terminal
            and call_id == self._active_call_id
            and revision < self._revision
        ):
            return False
        if terminal:
            state = self._idle_state(self.endpoint)
        elif state not in PHONE_CALL_STATES:
            state = self._attr_native_value
        if call_id:
            self._active_call_id = call_id
            self._revision = revision
        if terminal and terminal_reason != "forwarded":
            self._active_call_id = ""
            self._revision = -1
        self._attr_native_value = state
        self._attr_extra_state_attributes = endpoint_call_state_attributes(
            self.endpoint,
            payload,
        )
        return True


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
