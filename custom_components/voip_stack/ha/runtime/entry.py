# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed config-entry runtime for VoIP Stack."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ...drivers.ws.runtime import BrowserMediaRuntime

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .. import DOMAIN
from ...pbx.account.browser_documents import BrowserDocuments
from ...pbx.account.endpoint_registry import EndpointRegistry
from ...core.media.ports import RtpPortPool
from ...drivers.sip.streams import PermanentMediaStreams
from ...pbx.account.phone_endpoint import PhoneEndpoint
from .services import RuntimeServices
from .phone_commands import DocumentCommandResult, PhoneDispatcher
from .command_receipts import CommandReceipts
from .ports import AssistEditor, AutomationCommands, NativeDeviceLookup, PagingCommands, PhonebookRuntimePort

if TYPE_CHECKING:
    from homeassistant.core import ServiceCall
    from .phone_commands import OriginateRequest, PhoneActionResult, PhoneHandle
    from .phone_profile_catalog import LocalProfileSource, PhoneProfileCatalog
    from ...pbx.plan.plan import Plan
    from ...pbx.dial.forward_plan import ForwardAdmission
    from ...pbx.runtime.registry import CallRegistry
    from ...pbx.pickup import PickupRouting
    from ...pbx.park import ParkReturnRouting
    from .queues import EntryQueue, QueueRouting
    from ...pbx.call.application import ApplicationRoutePort
    from ...pbx.transfer import BlindTransferRouting
    from ..contacts.store import ContactStore
    from ..contacts.photos import PhotoStore
    from ..contacts.sync import SourceSyncManager


@dataclass(slots=True)
class VoipStackRuntime:
    """Entry-scoped configuration used by the live SIP runtime."""

    transport_config: dict[str, Any]
    assist_config: dict[str, Any]
    trunk_config: dict[str, Any]
    endpoints: EndpointRegistry
    phones: PhoneDispatcher
    trunk_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    default_trunk_id: str = ""
    trunk_update_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    archive_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    contact_mailbox_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    preferred_phone_device_id: str = ""
    ha_bindings: Any | None = None
    # Keep the original Store instances through unload for permanent removal.
    entry_stores: tuple[Any, ...] = ()
    debug_mode: bool = False
    media_capture: bool = False
    sip: CallRegistry | None = None
    services: RuntimeServices = field(default_factory=RuntimeServices)
    account_start_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    trunk_stop_task: asyncio.Task[Any] | None = None
    plan: Plan | None = None
    forwarding: ForwardAdmission | None = None
    phone_callback: Callable[[ServiceCall, PhoneHandle, OriginateRequest], Awaitable[PhoneActionResult]] | None = None
    pickup_route: PickupRouting | None = None
    parking_route: ParkReturnRouting | None = None
    queue_route: QueueRouting | None = None
    application_route: ApplicationRoutePort | None = None
    automation_commands: AutomationCommands | None = None
    blind_transfer_route: BlindTransferRouting | None = None
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    capability_probes: dict[tuple[str, str], asyncio.Task[Any]] = field(default_factory=dict)
    shutdown_task: asyncio.Task[Any] | None = None
    cleanup_task: asyncio.Task[Any] | None = None
    entity_managers: dict[str, Any] = field(default_factory=dict)
    entry_runtime_signature: dict[str, Any] | None = None
    entry_configuration_signature: str | None = field(default=None, repr=False)
    parking_validation: tuple[tuple, dict[str, Any]] | None = field(
        default=None, init=False, repr=False, compare=False)
    entry_update_revision: int = 0
    entry_update_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    entry_phone_signature: tuple[Any, ...] | None = None
    entry_phone_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    entry_contacts_signature: tuple[dict[str, Any], ...] | None = None
    entry_assist_signature: tuple = ()
    assist_editor: AssistEditor | None = None
    assist_api_unsub: Callable[[], None] | None = field(default=None, repr=False)
    entry_group_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    entry_paging_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    entry_membership_signature: tuple | None = None
    group_update_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    esp_state_event_generations: dict[str, int] = field(default_factory=dict)
    device_resolver: NativeDeviceLookup | None = None
    media_streams: PermanentMediaStreams = field(default_factory=PermanentMediaStreams)
    media: BrowserMediaRuntime = field(default_factory=BrowserMediaRuntime)
    browser_phone_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    browser_documents: BrowserDocuments = field(default_factory=BrowserDocuments)
    browser_commands: CommandReceipts[DocumentCommandResult] = field(default_factory=CommandReceipts)
    phonebook: PhonebookRuntimePort | None = None
    esp_state_event_bridge_unsub: Any | None = None
    phone_provisioning: Any | None = None
    physical_phones: Any | None = None
    phone_discovery: Any | None = None
    directory: Any | None = None
    ldap_server: Any | None = None
    phone_services: Any | None = None
    queues: EntryQueue | None = None
    contacts: ContactStore | None = None
    contact_photos: PhotoStore | None = None
    media_pages: dict[str, Any] = field(default_factory=dict, repr=False)
    contact_sync: SourceSyncManager | None = None
    entry_address_book_signature: tuple[Any, ...] | None = field(default=None, repr=False)

    remove_mailbox: Callable[[str], Coroutine[Any, Any, None]] | None = None
    reconcile_trunks: Callable[[], Coroutine[Any, Any, None]] | None = None

    @property
    def paging(self) -> PagingCommands | None:
        return self.services.get("paging")

    @property
    def rtp_port_pool(self) -> RtpPortPool:
        """Return the allocator already composed with the permanent streams."""
        return self.media_streams.pool


type VoipStackConfigEntry = ConfigEntry[VoipStackRuntime]


@dataclass(slots=True)
class VoipStackRegistration:
    """Process-wide Home Assistant registrations that survive entry reloads."""

    initialized: bool = False
    audio_view: bool = False
    video_view: bool = False
    physical_phone_view: bool = False
    contact_photo_view: bool = False
    live_announcement_view: bool = False
    assist_intents: bool = False
    phone_profiles: PhoneProfileCatalog | None = None
    phone_profile_sources: dict[str, LocalProfileSource] = field(default_factory=dict)
    route_trigger_filters: dict[object, dict] = field(default_factory=dict)
    unanswered_trigger_filters: dict[object, dict] = field(default_factory=dict)


def registration_data(hass: HomeAssistant) -> VoipStackRegistration:
    """Return the only process-wide VoIP Stack state container."""

    bucket = hass.data.setdefault(DOMAIN, {})
    registration = bucket.get("registration")
    if not isinstance(registration, VoipStackRegistration):
        registration = VoipStackRegistration()
        bucket["registration"] = registration
    return registration


def phone_profile_catalog(hass: HomeAssistant) -> PhoneProfileCatalog:
    """Open one lazy profile cache for the HA instance, including pre-setup editors."""
    registration = registration_data(hass)
    if registration.phone_profiles is None:
        from .phone_profile_catalog import PhoneProfileCatalog

        registration.phone_profiles = PhoneProfileCatalog(hass)
        if registration.phone_profile_sources:
            registration.phone_profiles.sources = registration.phone_profile_sources
    return registration.phone_profiles


def runtime_data(hass: HomeAssistant) -> VoipStackRuntime | None:
    """Return the single loaded entry runtime, if setup has reached it."""

    config_entries = getattr(hass, "config_entries", None)
    async_entries = getattr(config_entries, "async_entries", None)
    if not callable(async_entries):
        return None
    for entry in async_entries(DOMAIN):
        value = getattr(entry, "runtime_data", None)
        if isinstance(value, VoipStackRuntime):
            return value
    return None


def require_runtime_data(hass: HomeAssistant) -> VoipStackRuntime:
    """Return the loaded runtime or reject use outside its lifecycle."""

    runtime = runtime_data(hass)
    if runtime is None:
        raise RuntimeError("VoIP Stack runtime is unavailable")
    return runtime


def call_projection(hass: HomeAssistant) -> CallRegistry | None:
    """Return the entry-owned observable call index, if initialized."""

    runtime = runtime_data(hass)
    return runtime.sip if runtime is not None else None


def endpoint_directory(hass: HomeAssistant) -> EndpointRegistry:
    """Return the entry-owned logical phone directory."""

    return require_runtime_data(hass).endpoints


def select_preferred_phone(endpoints, configured_device_id="", *, ha_bound_endpoint_ids=()) -> PhoneEndpoint | None:
    """Choose one configured HA phone, never an arbitrary unbound account."""
    endpoint = endpoints.by_device_id(str(configured_device_id or "").strip())
    if endpoint is not None and endpoint.supports_ha_client:
        return endpoint
    from ...pbx.account.phone_endpoint import DEFAULT_ENDPOINT_ID
    initial = endpoints.get(DEFAULT_ENDPOINT_ID)
    if initial is not None and initial.supports_ha_client and initial.device_id:
        return initial
    candidates = tuple(
        item
        for item in endpoints.endpoints
        if item.supports_ha_client and item.device_id and item.endpoint_id in ha_bound_endpoint_ids
    )
    return candidates[0] if len(candidates) == 1 else None


def preferred_browser_phone(hass: HomeAssistant) -> PhoneEndpoint | None:
    """Read the entry's preference through the shared selection policy."""
    runtime = require_runtime_data(hass)
    bindings = runtime.ha_bindings
    bound = {endpoint.endpoint_id for endpoint in runtime.endpoints.endpoints
             if bindings is not None and getattr(bindings, "has_card_binding", bindings.has_binding)(endpoint.endpoint_id)}
    return select_preferred_phone(runtime.endpoints, runtime.preferred_phone_device_id,
                                  ha_bound_endpoint_ids=bound)


def call_runtime_artifacts(hass: HomeAssistant) -> CallRegistry:
    """Read the current Call owner; never allocate, compose or reactivate it."""

    runtime = sip_endpoint_runtime(hass)
    if runtime is None:
        raise RuntimeError("VoIP Stack SIP runtime is unavailable")
    return runtime


def sip_endpoint_runtime(hass: HomeAssistant) -> CallRegistry | None:
    """Return the entry-owned authoritative SIP runtime, if active."""

    runtime = runtime_data(hass)
    return runtime.sip if runtime is not None else None


def sip_component(hass: HomeAssistant, name: str) -> Any | None:
    """Return one component owned by the active SIP runtime."""

    runtime = runtime_data(hass)
    return runtime.services.get(name) if runtime is not None else None


def integration_services(hass: HomeAssistant) -> RuntimeServices:
    """Return the composition's service lifetime owner, independently of Calls."""
    return require_runtime_data(hass).services


def sip_registrar(hass: HomeAssistant) -> Any | None:
    """Return the local registrar without exposing its storage location."""

    return sip_component(hass, "registrar")


def sip_trunk(hass: HomeAssistant, trunk_id: str | None = None) -> Any | None:
    """Return one selected trunk, never substitute another available line."""
    runtime = runtime_data(hass)
    if runtime is not None and runtime.trunk_configs:
        identity = runtime.default_trunk_id if trunk_id is None else trunk_id
        return sip_component(hass, f"trunk:{identity}") if identity in runtime.trunk_configs else None
    return sip_component(hass, "trunk") if not trunk_id else None


def sip_trunks(hass: HomeAssistant) -> dict[str, Any]:
    """Enumerate clients from the existing SIP component owner."""
    runtime = runtime_data(hass)
    if runtime is not None and runtime.trunk_configs:
        return {identity: client for identity in runtime.trunk_configs
                if (client := sip_trunk(hass, identity)) is not None}
    client = sip_trunk(hass)
    return {"": client} if client is not None else {}


def conference_component(hass: HomeAssistant) -> Any | None:
    """Return the conference manager owned by the active SIP runtime."""

    return sip_component(hass, "conference_manager")


def sip_endpoint_manager(hass: HomeAssistant) -> Any | None:
    """Return the shared UDP/TCP endpoint manager owned by the SIP runtime."""

    return sip_component(hass, "udp_listener")


def get_queue_manager(hass):
    runtime = runtime_data(hass)
    return runtime.queues if runtime is not None else None


def automation_commands(hass: HomeAssistant) -> AutomationCommands:
    """Read the entry's installed automation route owner."""
    from homeassistant.exceptions import ServiceValidationError

    commands = require_runtime_data(hass).automation_commands
    if commands is None:
        raise ServiceValidationError("Automation call routing is unavailable")
    return commands


def active_plan(hass: HomeAssistant) -> Plan:
    plan = require_runtime_data(hass).plan
    if plan is None:
        from ...pbx.plan.errors import PlanAdmissionError
        from ...pbx.call.causes import TerminalReason
        raise PlanAdmissionError(TerminalReason.UNAVAILABLE, "The PBX plan is not available")
    return plan


def trunk_has_calls(hass: HomeAssistant, identity: str, client) -> bool:
    """Use existing dialogs/session metadata before replacing signaling settings."""
    runtime = sip_endpoint_runtime(hass)
    return bool(
        getattr(client, "_outbound_dialogs", {})
        or getattr(getattr(client, "inbound_endpoint", None), "active_dialogs", {})
        or (runtime is not None and any(
            session.live and (session.routing_origin.inbound_trunk_id == identity
                              or any(leg.trunk_id == identity for leg in session.legs.values()))
            for session in runtime.sessions.values()
        ))
    )
