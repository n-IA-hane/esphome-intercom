# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant composition and lifecycle of the PBX and its adapters."""

from __future__ import annotations

import logging
import socket
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, CoreState, Event
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import AnyDeviceEntry
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType
from ..configuration.config import entry_assist_config as _entry_assist_config, entry_transport_config as _entry_transport_config, entry_trunk_config as _entry_trunk_config, transport_config as _get_transport_config
from .config_entry_runtime import async_config_entry_updated as _async_config_entry_updated, async_initialize_directory as _initialize_directory, entry_phone_signature as _entry_phone_signature, entry_runtime_signature as _entry_runtime_signature
from ..configuration.const import CONF_ASSIST_ENDPOINT_ENABLED, CONF_ASSIST_PIPELINE, CONF_ASSIST_INTENTS, CONF_DEBUG_MODE, CONF_INITIAL_PHONE_CREATED, CONF_MEDIA_CAPTURE, CONF_PREFERRED_PHONE_DEVICE_ID, CONF_SIP_VIDEO, DOMAIN
from ..presentation.esphome_state_bridge import register_state_event_bridge as _register_esp_state_event_bridge
from ..configuration.config import async_advertise_host as _ha_advertise_host
from ..services.phone_control import PhoneAdapterRegistry
from ...drivers.sip.streams import PermanentMediaStreams
from ...drivers.sip.audio_engine import AudioEngine
from ..configuration.phone_config import async_bootstrap_initial_account, async_setup_endpoint_registry
from ..configuration.account_records import phone_subentries
from ..entities.endpoint_device import async_ensure_endpoint_device
from ..runtime.phonebook import CONTACTS_UPDATED
from ..runtime.entry import VoipStackConfigEntry, VoipStackRuntime, registration_data, runtime_data as _runtime_data
from ..configuration.contact_config import contact_dicts
from ..web.websocket_api import async_register_websocket_api
from .contact_commands import async_register_contact_websocket
from ..presentation.browser_phone_runtime import _async_load_browser_phone_store
from ..configuration.migrations import async_ensure_duration_policies
from .native_services import register_native_services as _async_register_services

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)

def _preferred_phone_device_id(endpoint_registry, configured_device_id: str, *, ha_bound_endpoint_ids=()) -> str:
    """Keep the setup-facing device DTO of the shared preference policy."""
    from ..runtime.entry import select_preferred_phone
    selected = select_preferred_phone(endpoint_registry, configured_device_id,
                                       ha_bound_endpoint_ids=ha_bound_endpoint_ids)
    return selected.device_id if selected is not None else ""


async def _async_apply_assist_intents(hass: HomeAssistant, enabled: bool) -> None:
    """Register optional Assist intent handlers only when explicitly enabled."""
    if enabled:
        from ..assist.assist_intents import async_register_assist_intents

        async_register_assist_intents(hass)
        return

    if registration_data(hass).assist_intents:
        from ..assist.assist_intents import async_unregister_assist_intents

        async_unregister_assist_intents(hass)


async def _async_setup_shared(hass: HomeAssistant, config: dict | None = None) -> None:
    """Shared setup logic for both YAML and config entry."""
    registration = registration_data(hass)
    if registration.initialized:
        # Services, websocket commands and HTTP views stay registered across a
        # config-entry reload. The event listeners are explicitly removed by
        # unload, so restore just those idempotent subscriptions here.
        _register_esp_state_event_bridge(hass)
        if _get_transport_config(hass).get(CONF_SIP_VIDEO, False):
            from ..web.video_ws_view import async_register_video_ws_view

            async_register_video_ws_view(hass)
        if hass.state == CoreState.running:
            # Assets can change while process-wide services remain registered.
            # The existing registrar replaces stale URLs/panel and updates the
            # same Lovelace resource instead of creating a second frontend owner.
            from ...frontend import JSModuleRegistration

            await JSModuleRegistration(hass).async_register()
        return

    registration.initialized = True

    async_register_websocket_api(hass)
    async_register_contact_websocket(hass)
    from ..web.mailbox_api import async_register_mailbox_api

    async_register_mailbox_api(hass)
    from ..web.audio_ws_view import async_register_audio_ws_view

    async_register_audio_ws_view(hass)
    from ..media.live_announcement import async_register_live_announcement_view
    async_register_live_announcement_view(hass)
    if _get_transport_config(hass).get(CONF_SIP_VIDEO, False):
        from ..web.video_ws_view import async_register_video_ws_view

        async_register_video_ws_view(hass)
    await _async_register_services(hass)
    from .sip_capture import async_register_sip_capture

    await async_register_sip_capture(hass)
    _register_esp_state_event_bridge(hass)

    # Sensor platform is forwarded per config entry; YAML setup gets only
    # services + websocket API.

    async def _register_frontend(_event: Event | None = None) -> None:
        from ...frontend import JSModuleRegistration

        registration = JSModuleRegistration(hass)
        await registration.async_register()

    if hass.state == CoreState.running:
        await _register_frontend(None)
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _register_frontend)

    _LOGGER.info("VoIP Stack loaded (SIP softphone + SIP B2BUA/router)")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up VoIP Stack defaults from configuration.yaml."""
    from ...core.codec_capabilities import preload_codec_capabilities
    from ..runtime.storage_paths import async_migrate_media

    await async_migrate_media(hass)
    await hass.async_add_executor_job(preload_codec_capabilities)
    await _async_setup_shared(hass, config)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: VoipStackConfigEntry) -> bool:
    """Set up VoIP Stack from a config entry (UI setup)."""
    from ...core.codec_capabilities import preload_codec_capabilities
    from ..configuration.assist_profiles import profiles
    from ..assist.receptionist import register_telephone_api

    if not async_ensure_duration_policies(hass, entry):
        raise ConfigEntryError("Correct the saved duration policy through Repairs")
    from ..configuration.codec_settings import async_remove_retired_codec_preferences
    async_remove_retired_codec_preferences(hass, entry)
    from ..entities.pbx_device import async_ensure_pbx_device
    async_ensure_pbx_device(hass, entry)
    from ..configuration.trunk_config import async_complete_trunk_menu_notices
    await async_complete_trunk_menu_notices(hass, entry)
    previous_runtime = _runtime_data(hass)
    previous_entry_runtime = getattr(entry, "runtime_data", None)
    if isinstance(previous_entry_runtime, VoipStackRuntime):
        await _async_stop_runtime(hass, previous_entry_runtime)
    await hass.async_add_executor_job(preload_codec_capabilities)
    if CONF_INITIAL_PHONE_CREATED not in entry.data:
        async_bootstrap_initial_account(hass, entry)
        data = dict(entry.data)
        data[CONF_INITIAL_PHONE_CREATED] = True
        hass.config_entries.async_update_entry(entry, data=data)
    from ..configuration.phone_config import migrate_browser_accounts
    from ..configuration.account_records import phone_endpoint_id, phone_subentry_data
    migrate_browser_accounts(hass, entry)
    endpoint_registry = async_setup_endpoint_registry(hass, entry)
    for configured_endpoint in tuple(endpoint_registry.endpoints):
        async_ensure_endpoint_device(
            hass,
            entry,
            configured_endpoint,
            endpoint_registry,
        )
    preferred_phone_device_id = _preferred_phone_device_id(
        endpoint_registry,
        str(entry.data.get(CONF_PREFERRED_PHONE_DEVICE_ID) or "").strip(),
    )
    if (
        preferred_phone_device_id
        != str(entry.data.get(CONF_PREFERRED_PHONE_DEVICE_ID) or "").strip()
    ):
        data = dict(entry.data)
        if preferred_phone_device_id:
            data[CONF_PREFERRED_PHONE_DEVICE_ID] = preferred_phone_device_id
        else:
            data.pop(CONF_PREFERRED_PHONE_DEVICE_ID, None)
        hass.config_entries.async_update_entry(entry, data=data)
    from ..configuration.trunk_config import migrate_legacy_trunk
    migrate_legacy_trunk(hass, entry)
    from ..configuration.change_signature import entry_configuration_signature
    setup_configuration = entry_configuration_signature(entry)
    cfg = _entry_transport_config(entry)
    if cfg.get("sip_ipv6_address") and not socket.has_dualstack_ipv6():
        _LOGGER.warning("IPv6 media sockets unavailable on this host. Continuing with IPv4")
        cfg["sip_ipv6_address"] = ""
    assist_cfg = _entry_assist_config(entry)
    trunk_cfg = _entry_trunk_config(entry)
    from ..configuration.trunk_config import entry_trunk_configs, entry_default_trunk

    trunk_configs = entry_trunk_configs(entry)
    default_trunk_id = entry_default_trunk(entry, trunk_configs)
    if default_trunk_id in trunk_configs:
        trunk_cfg = trunk_configs[default_trunk_id]
    from ..media.mailbox import async_remove_mailbox
    from ..sip.trunk_runtime import async_reconcile_trunks
    entry.runtime_data = VoipStackRuntime(
        remove_mailbox=lambda identity: async_remove_mailbox(hass, identity),
        reconcile_trunks=lambda: async_reconcile_trunks(hass, entry),
        transport_config=cfg,
        media_streams=PermanentMediaStreams(dual_stack=bool(cfg.get("sip_ipv6_address"))),
        assist_config=assist_cfg,
        trunk_config=trunk_cfg,
        trunk_configs=trunk_configs,
        default_trunk_id=default_trunk_id,
        endpoints=endpoint_registry,
        phones=PhoneAdapterRegistry(
            hass,
            endpoint_registry,
            preferred_phone_device_id=preferred_phone_device_id,
        ),
        preferred_phone_device_id=preferred_phone_device_id,
        debug_mode=bool(entry.data.get(CONF_DEBUG_MODE, False)),
        media_capture=bool(entry.data.get(CONF_MEDIA_CAPTURE, False)),
        entry_runtime_signature=_entry_runtime_signature(entry),
        entry_phone_signature=_entry_phone_signature(entry),
        entry_phone_records={
            phone_endpoint_id(subentry): phone_subentry_data(subentry)
            for subentry in phone_subentries(entry)
        },
        entry_contacts_signature=tuple(contact_dicts(entry)),
        entry_assist_signature=tuple(profiles(entry)),
        browser_phone_states=(
            previous_runtime.browser_phone_states if previous_runtime is not None else {}
        ),
    )
    # Load the contact store before anything reads manual contacts: the
    # directory, validation and the phonebook coordinator all consume it.
    from ..contacts.store import ContactStore

    contact_store = ContactStore(hass, entry.entry_id)
    await contact_store.async_load()
    entry.runtime_data.contacts = contact_store
    from ..configuration.destination_visibility import prune_directory_accounts
    prune_directory_accounts(entry)
    await contact_store.async_adopt_people(entry)
    # A reload must not lose a pending debounced write.
    entry.async_on_unload(contact_store.async_flush)
    from ..contacts.photo_http import ContactPhotoView
    from ..contacts.photos import PhotoStore

    entry.runtime_data.contact_photos = PhotoStore(hass, entry.entry_id)
    registration = registration_data(hass)
    if not registration.contact_photo_view:
        hass.http.register_view(ContactPhotoView())
        registration.contact_photo_view = True
    # HA invokes these callbacks when setup fails too. Capture this instance
    # before any listener, task or socket can be acquired by later setup.
    _register_runtime_shutdown(hass, entry)
    runtime = entry.runtime_data
    runtime.media_streams.engine = AudioEngine(lambda legs: _audio_failed(runtime, legs))
    try:
        await runtime.media_streams.engine.start()
    except (RuntimeError, OSError) as exc:
        _LOGGER.error("VoIP Stack audio engine startup failed: %s", exc)
        raise ConfigEntryError(f"Audio engine startup failed: {exc}") from exc
    register_telephone_api(hass, entry)
    from .runtime_composition import compose_call_runtime
    compose_call_runtime(hass, entry.runtime_data)
    from ..configuration.contact_devices import async_sync_automation_contact_devices
    async_sync_automation_contact_devices(hass, entry)
    from .phonebook import entry_phonebook
    coordinator = entry_phonebook(hass, entry.runtime_data)
    entry.async_on_unload(coordinator.close)
    from ..contacts.sync import SourceSyncManager, address_book_signature, default_adapter_for

    sync_manager = SourceSyncManager(hass, entry, contact_store, default_adapter_for(hass),
                                     photos=entry.runtime_data.contact_photos)
    entry.runtime_data.contact_sync = sync_manager
    entry.runtime_data.entry_address_book_signature = address_book_signature(entry)
    # Registered after the store flush: unload runs these last-in first-out, so
    # a running sync is cancelled before the store is flushed.
    entry.async_on_unload(sync_manager.async_stop)
    # Check persisted source ownership before the first directory projection.
    await sync_manager.async_start()
    from ..contacts.runtime import async_attach_contacts
    from ..contacts.photo_sources import ContactPhotoSources
    from ..configuration.account_records import account_identity, sip_account_subentries

    def photo_accounts():
        for row in sip_account_subentries(entry):
            yield phone_endpoint_id(row), {
                "person": account_identity(entry, row), "enabled": row.data.get("enabled", True),
                "name": row.data.get("name"), "extension": row.data.get("extension"),
                "username": row.data.get("username"),
            }

    ContactPhotoSources(hass, entry, entry.runtime_data, photo_accounts).attach()
    async_attach_contacts(hass, entry, entry.runtime_data)
    from ..contacts.photo_http import async_attach_photo_cleanup
    entry.async_on_unload(async_attach_photo_cleanup(hass, entry, entry.runtime_data))
    from .queue.queue_manager import async_setup_queues

    await async_setup_queues(hass, entry)
    from ..configuration.group_config import group_records, membership_signature
    from ..configuration.paging_config import paging_group_configs
    entry.runtime_data.entry_group_records = group_records(entry)
    entry.runtime_data.entry_paging_records = paging_group_configs(entry)
    entry.runtime_data.entry_membership_signature = membership_signature(hass, entry)
    from ..diagnostics.configuration_issues import async_sync_runtime_issues

    async_sync_runtime_issues(hass)
    await _async_setup_shared(hass)
    for subentry in phone_subentries(entry):
        endpoint = endpoint_registry.get(phone_endpoint_id(subentry))
        if endpoint is None or not endpoint.supports_ha_client:
            continue
        await _async_load_browser_phone_store(
            hass,
            entry,
            endpoint_id=endpoint.endpoint_id,
            endpoint_data=phone_subentry_data(subentry),
        )
    await _async_apply_assist_intents(
        hass,
        bool(entry.data.get(CONF_ASSIST_INTENTS, False)),
    )
    if assist_cfg[CONF_ASSIST_ENDPOINT_ENABLED]:
        from ..assist.assist_pipeline import configured_pipeline

        pipeline = configured_pipeline(hass, assist_cfg[CONF_ASSIST_PIPELINE])
        assist_cfg["name"] = pipeline.name
    if not await _async_start_sip_endpoint(hass):
        raise ConfigEntryError(
            f"Failed to bind SIP port {cfg['sip_port']}. Another SIP "
            "endpoint may already be listening on that port."
        )
    from ..directory.account_runtime import recompute_account_availability, watch_account_presence
    from ..web.ha_bindings import HaCardBindings

    def bindings_changed(identities):
        runtime = entry.runtime_data
        recompute_account_availability(hass, identities)
        selected = _preferred_phone_device_id(runtime.endpoints,
            str(entry.data.get(CONF_PREFERRED_PHONE_DEVICE_ID) or ""),
            ha_bound_endpoint_ids={endpoint.endpoint_id for endpoint in runtime.endpoints.endpoints
                if runtime.ha_bindings is not None and runtime.ha_bindings.has_card_binding(endpoint.endpoint_id)})
        runtime.preferred_phone_device_id = selected
        runtime.phones.set_preferred_phone_device_id(selected)

    from .. import companion
    companion.setup(hass)
    entry.runtime_data.ha_bindings = HaCardBindings(hass, entry, entry.runtime_data, bindings_changed)
    await entry.runtime_data.ha_bindings.async_start()
    recompute_account_availability(hass)
    watch_account_presence(hass, entry)
    bindings_changed(frozenset())
    await _async_start_sip_trunk(hass)
    from .paging_runtime import async_setup_paging

    await async_setup_paging(hass, entry)
    from ..configuration.paging_config import sync_paging_devices
    sync_paging_devices(hass, entry)
    from ..configuration.group_devices import watch_group_devices
    watch_group_devices(hass, entry)
    from .mailbox import async_setup_mailboxes
    await async_setup_mailboxes(hass, entry)
    from ..device.esphome_provisioning import setup_provisioning
    setup_provisioning(hass, entry)
    from ..device.phone_services import async_setup_phone_services
    await async_setup_phone_services(hass, entry)
    from .physical_phone_runtime import async_reconcile_physical_phone_runtime
    await async_reconcile_physical_phone_runtime(hass, entry)
    from ..configuration.trunk_config import sync_trunk_devices
    sync_trunk_devices(hass, entry)
    await coordinator.async_start()
    from ..entities.phone_entity import async_remove_retired_account_entities

    async_remove_retired_account_entities(hass, entry)
    from ..entities.contact_entities import ContactEntities

    contacts = entry.runtime_data.entity_managers["contacts"] = ContactEntities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    contacts.start()
    from ...logbook import async_setup_account_activity
    async_setup_account_activity(hass, entry)
    if (setup_configuration is not None
            and entry_configuration_signature(entry) == setup_configuration
            and _entry_phone_signature(entry) == entry.runtime_data.entry_phone_signature):
        entry.runtime_data.entry_configuration_signature = setup_configuration
    entry.async_on_unload(entry.add_update_listener(_async_config_entry_updated))
    if entry.runtime_data.entry_configuration_signature is None:
        # Normal setup can materialize canonical group ownership. Apply that
        # persisted delta through the same owner before declaring readiness.
        if _entry_runtime_signature(entry) == entry.runtime_data.entry_runtime_signature:
            await _async_config_entry_updated(hass, entry)
        else:
            # A transport reload must wait for Core to release its setup lock.
            # Match HA's own update-listener task ownership, not entry tasks
            # that unloading this same entry would cancel.
            hass.async_create_task(_async_config_entry_updated(hass, entry),
                "voip-entry-post-setup-update", eager_start=False)
    entry.async_create_background_task(hass, _initialize_directory(coordinator), "voip-directory-initialize")
    # Platforms can now serve fresh snapshots after an entry reload.
    hass.bus.async_fire(f"{DOMAIN}.runtime_ready")
    return True


def _audio_failed(runtime, legs):
    """Retire only sessions using the failed process, via normal PBX teardown."""
    from ...core.trace import call_progress
    from ...pbx.call.causes import TerminalReason
    from ...pbx.call.termination import TerminationIntent

    registry = runtime.sip
    if registry is None:
        return
    failed = {id(port) for port in legs}
    for session in tuple(registry.sessions.values()):
        if any(leg.media is not None and id(leg.media.audio) in failed
               for leg in session.legs.values()):
            call_progress(_LOGGER, session.generation, "Audio engine unavailable -> Ending call")
            registry.request_termination(session.call_id,
                TerminationIntent(TerminalReason.MEDIA_ERROR, detail="audio_engine_stopped"),
                generation=session.generation)


def _register_runtime_shutdown(hass: HomeAssistant, entry: VoipStackConfigEntry) -> None:
    """Close the entry's sessions and transports when Home Assistant stops."""
    from .browser_document_runtime import bind_entry_documents

    runtime = entry.runtime_data
    bind_entry_documents(hass, runtime)

    def schedule_cleanup() -> None:
        if runtime.media_streams.engine is not None:
            runtime.media_streams.engine.closed = True
        if runtime.cleanup_task is None:
            runtime.cleanup_task = hass.async_create_task(
                _async_close_runtime(hass, runtime), "voip-entry-cleanup"
            )

    async def stop(_event: Event) -> None:
        await _async_stop_runtime(hass, runtime)

    entry.async_on_unload(schedule_cleanup)
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop))


async def _async_stop_runtime(hass: HomeAssistant, runtime=None) -> None:
    """Join the same instance-owned cleanup on stop, unload or failed setup."""
    runtime = runtime or _runtime_data(hass)
    if runtime is None:
        return
    if runtime.cleanup_task is None:
        runtime.cleanup_task = hass.async_create_task(
            _async_close_runtime(hass, runtime), "voip-entry-cleanup"
        )
    from ...core.task_cleanup import async_wait_for_cleanup
    await async_wait_for_cleanup(runtime.cleanup_task)


async def _async_close_runtime(hass: HomeAssistant, runtime) -> None:
    """Release media owners before closing the PBX runtime."""
    from ..presentation.browser_phone_runtime import _async_shutdown_all

    async def close(owner):
        if owner is None:
            return
        try:
            await owner.async_close()
        except Exception:
            _LOGGER.exception("VoIP entry resource cleanup failed: %s", type(owner).__name__)

    engine = runtime.media_streams.engine
    if engine is not None:
        engine.closed = True
    if release_api := runtime.assist_api_unsub:
        release_api()
    # Leases live with this entry, including while its SIP endpoint is stopped.
    runtime.browser_documents.close()
    if runtime is not None and runtime.phonebook is not None:
        await close(runtime.phonebook)
    if runtime is not None and runtime.phone_discovery is not None:
        discovery, runtime.phone_discovery = runtime.phone_discovery, None
        await close(discovery)
    if runtime is not None:
        stores = tuple(store for owner in (runtime.ha_bindings, runtime.physical_phones, runtime.queues)
                       if owner is not None
                       if (store := getattr(owner, "store", None) or getattr(owner, "_store", None)) is not None)
        if stores:
            runtime.entry_stores = stores
    if runtime is not None and runtime.ha_bindings is not None:
        bindings, runtime.ha_bindings = runtime.ha_bindings, None
        await close(bindings)
    from .. import companion
    await companion.shutdown(hass)
    queues = runtime.queues if runtime is not None else None
    if queues is not None:
        queues.closed = True
        queues._changed()
    await close(runtime.phone_services)
    runtime.phone_services = None
    await close(runtime.ldap_server)
    runtime.ldap_server = None
    if runtime is not None and runtime.phone_provisioning is not None:
        await close(runtime.phone_provisioning)
    if runtime is not None and runtime.physical_phones is not None:
        await close(runtime.physical_phones)
        runtime.physical_phones = None
    if runtime is not None and runtime.directory is not None:
        runtime.directory.close()
    # Helpers below consume the active entry. A delayed old callback must not
    # resolve and shut down a replacement runtime.
    if _runtime_data(hass) is runtime:
        try:
            await _async_shutdown_all(hass)
        except Exception:
            _LOGGER.exception("VoIP browser runtime cleanup failed")
        try:
            await _async_stop_sip_endpoint(hass)
        except Exception:
            _LOGGER.exception("VoIP SIP runtime cleanup failed")
    elif runtime.sip is not None:
        try:
            await runtime.sip.shutdown()
        except Exception:
            _LOGGER.exception("Previous VoIP SIP runtime cleanup failed")
    if engine is not None:
        await engine.close()
    if queues is not None:
        try:
            await queues.close()
        except Exception:
            _LOGGER.exception("VoIP queue runtime cleanup failed")
        runtime.queues = None
    unsub, runtime.esp_state_event_bridge_unsub = runtime.esp_state_event_bridge_unsub, None
    if unsub is not None:
        unsub()
    runtime.endpoints.close()


async def async_unload_entry(hass: HomeAssistant, entry: VoipStackConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False
    await _async_apply_assist_intents(hass, False)

    await _async_stop_runtime(hass)
    unsub = entry.runtime_data.esp_state_event_bridge_unsub
    entry.runtime_data.esp_state_event_bridge_unsub = None
    if unsub is not None:
        unsub()
    entry.runtime_data.endpoints.close()
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: VoipStackConfigEntry) -> None:
    """Forget all runtime state owned by a permanently removed entry.

    Services, websocket commands and HTTP views are process-wide Home
    Assistant registrations and intentionally survive. ``initialized`` and
    the view-registration sentinels therefore remain in the domain bucket so
    adding the integration again cannot attempt duplicate registrations.
    """
    from ..media.mailbox import async_remove_entry_mailboxes

    await async_remove_entry_mailboxes(hass, entry)
    from homeassistant.helpers.storage import Store

    runtime = getattr(entry, "runtime_data", None)
    stores = {store.key: store for store in getattr(runtime, "entry_stores", ())}
    if discovery := getattr(runtime, "phone_discovery", None):
        runtime.phone_discovery = None
        await discovery.async_close()
        stores[discovery.store.key] = discovery.store
    for name in ("ha_bindings", "physical_phones", "phone_discovery", "queues", "messages", "smtp_recipients"):
        key = f"voip_stack.{name}.{entry.entry_id}"
        store = stores.get(key)
        if store is None:
            # A disabled/never-loaded entry has no live owner or delayed writer.
            store = Store(hass, 1, key)
        await store.async_remove()
    if runtime is not None:
        runtime.entry_stores = ()
    # The contact store holds the manual contacts and the synced address books.
    from ..contacts.store import ContactStore

    contacts = getattr(runtime, "contacts", None) or ContactStore(hass, entry.entry_id)
    await contacts.async_remove()
    from ..contacts.photos import PhotoStore

    await PhotoStore(hass, entry.entry_id).async_remove_all()
    bucket = hass.data.get(DOMAIN)
    if not isinstance(bucket, dict):
        return

    bucket.pop("manual_roster_entries", None)
    bucket.pop(entry.entry_id, None)
    async_dispatcher_send(hass, CONTACTS_UPDATED)


async def async_remove_config_entry_device(hass: HomeAssistant, config_entry: VoipStackConfigEntry,
                                          device_entry: AnyDeviceEntry) -> bool:
    """Remove the owned native account, retaining its hardware integration."""
    if device_entry.config_entry_id != config_entry.entry_id:
        return False
    subentry_id = device_entry.config_subentry_id
    row = config_entry.subentries.get(subentry_id) if subentry_id else None
    if row is None:
        return True
    if row.subentry_type == "phone":
        from ..configuration.account_records import phone_endpoint_id
        runtime = getattr(config_entry, "runtime_data", None)
        endpoint = runtime.endpoints.get(phone_endpoint_id(row)) if runtime is not None else None
        if endpoint is not None and endpoint.active_call_id:
            return False
    hass.config_entries.async_remove_subentry(config_entry, row.subentry_id)
    return True


async def _async_start_sip_trunk(hass: HomeAssistant) -> bool:
    from ..sip.trunk_runtime import async_start_sip_trunk

    return await async_start_sip_trunk(hass, local_ip=await _ha_advertise_host(hass))


async def _async_stop_sip_trunk(hass: HomeAssistant) -> None:
    from ..sip.trunk_runtime import async_stop_sip_trunk

    await async_stop_sip_trunk(hass)


async def _async_start_sip_endpoint(hass: HomeAssistant) -> bool:
    from .endpoint_runtime import async_start_sip_endpoint

    return await async_start_sip_endpoint(hass)


async def _async_stop_sip_endpoint(hass: HomeAssistant) -> None:
    from .endpoint_lifecycle import async_stop_sip_endpoint

    await async_stop_sip_endpoint(hass)
