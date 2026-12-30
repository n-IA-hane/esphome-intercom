# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Opt-in physical phone reconciliation, without another call lifecycle."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import time
from urllib.parse import quote

from homeassistant.core import CoreState, callback
from homeassistant.exceptions import HomeAssistantError

from ..configuration.physical_phone import (
    _declared_slots, provisioning_base_url, validate_slot_removal,
    CONF_PHONE_PROVISIONING, PHYSICAL_LINE_TRANSPORTS,
    PHONE_PROVISIONING_CHANGED, PHONE_PROVISIONING_PATH,
    physical_phone_records,
    provisioning_enabled,
    sync_capability, sync_physical_phone_devices, validate_sync_capability,
)
from .phone_profile import render_phone_bundle
from ..configuration.profile_keys import resolve_phone_keys, resolve_phone_language
from ..configuration.physical_phone_quick import account_layout, bound_owner, following
from ...core.utilities.profile_path import safe_profile_path
from ...pbx.account.endpoint_registry import EndpointRegistryEventType
from .physical_phone_apply import is_safe_phone_error, safe_phone_error
from .phone_sync import PhoneSync, desk_name, desk_password, matches_handset
from ..configuration.phone_enrollment import phone_dhcp_unobserved, phone_enrollment_identity, yealink_sync_profile
from ..runtime.entry import runtime_data
from ..runtime.phone_profile_catalog import profile_selector

# Existing v1 deskphone projections predate per-method delivery metadata.
_LEGACY_SNOM_SETTINGS = frozenset({
    "snom/300", "snom/320", "snom/360", "snom/3xx", "snom/720", "snom/7xx", "snom/820", "snom/8xx",
})


_ADDRESS_ERRORS = {"phone_provisioning_url_invalid", "phone_provisioning_url_unavailable",
                   "phone_provisioning_url_too_long"}


@callback
def _idle_phone_event(data):
    """Keep explicit idle notifications. The registry already releases identified calls."""
    return data.get("state") == "idle" and not data.get("call_id")


def _local_phone(entry, phone):
    """Use the shared phone LAN override or HA's internal address, never its external fallback."""
    shared = entry.data.get(CONF_PHONE_PROVISIONING, {}).get("base_url")
    address = "" if shared and phone.get("provisioning_address") != "local" else "local"
    return {**phone, "provisioning_address": address}


def _phone_root(hass, entry, phone):
    return provisioning_base_url(hass, entry, address=phone.get("provisioning_address", "")) + PHONE_PROVISIONING_PATH


def phone_provisioning_url(hass, entry, phone):
    """Keep the same Internet URL when a handset returns to the office LAN."""
    root = _phone_root(hass, entry, phone)
    if phone.get("provisioning_address") == "internet":
        return root + phone["provisioning_token"] + "/"
    return root


def _legacy_grandstream_xml(profile):
    """Older hardware bundles used FusionPBX's template name as an HTTP filename."""
    vendor, _, model = profile.get("id", "").partition("/")
    outputs = profile.get("outputs", ())
    return (vendor == profile.get("vendor") == "grandstream"
            and model.startswith(("grp26", "gxp", "gxv", "wp8"))
            and "delivery" not in profile["capabilities"]
            and len(outputs) == 1 and outputs[0]["format"] == "xml" and outputs[0]["path"] == "{mac}.xml")


def _delivery_url(hass, entry, phone, profile, method):
    limit = profile.get("capabilities", {}).get("max_provisioning_url_bytes")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 4096):
        raise ValueError("phone_profile_not_ready")
    directory = phone_provisioning_url(hass, entry, phone)
    if limit and len(directory.encode()) > limit:
        raise ValueError("phone_provisioning_url_too_long")
    delivery = profile.get("capabilities", {}).get("delivery")
    outputs = profile.get("outputs", ())
    if delivery is not None:
        if not isinstance(delivery, dict):
            raise ValueError("phone_profile_not_ready")
        target = delivery.get(method)
    elif profile.get("id") in _LEGACY_SNOM_SETTINGS and profile.get("vendor") == "snom":
        if len(outputs) != 1 or outputs[0]["format"] != "xml" or "{mac}" not in outputs[0]["path"]:
            raise ValueError("phone_profile_not_ready")
        target = outputs[0]["path"]
    elif (method == "pnp" and profile.get("id", "").startswith("grandstream/grp26")
          and _legacy_grandstream_xml(profile)):
        target = "{mac}.xml"
    else:
        target = None
    # Built-in directory profiles append the MAC themselves, including
    # Fanvil AutoP. Supplemental profiles can supply a manual MAC file.
    if (target is None and method == "manual" and phone.get("catalog_origin")
            and any(o["path"] == "{mac}.cfg" for o in outputs)):
        target = "{mac}.cfg"
    if target is None:
        return directory
    if (not isinstance(target, str) or not target
            or sum(output["path"] == target for output in outputs) != 1):
        raise ValueError("phone_profile_not_ready")
    path = safe_profile_path(target.replace("{mac}", phone["mac"]))
    if "{" in path or "}" in path:
        raise ValueError("phone_profile_not_ready")
    url = directory + quote(path)
    if limit and len(url.encode()) > limit:
        raise ValueError("phone_provisioning_url_too_long")
    return url


@dataclass(frozen=True, slots=True, repr=False)
class RenderDependencies:
    """Immutable inputs, with account generations in place of credentials."""

    phone: tuple
    authentication: tuple
    profile: str
    context: tuple
    shared_services: tuple
    footprint: tuple


def _freeze(value):
    if isinstance(value, dict):
        return tuple((str(key), _freeze(item)) for key, item in sorted(value.items())
                     if str(key).casefold() not in {"password", "auth_password"})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _render_inventory(phone):
    """Credentials and local delivery permissions do not change the rendered file."""
    excluded = {"admin_username", "admin_password", "pnp_enrollment", "yealink_check_sync"}
    return {key: value for key, value in phone.items() if key not in excluded}


def _stored_phone_fields(path, identity, fields):
    """Isolate the Store envelope readback required for durable writes."""
    saved = json.loads(Path(path).read_text(encoding="utf-8"))
    record = saved["data"][identity]
    return tuple(record.get(field) for field in fields)


@dataclass(frozen=True, slots=True, repr=False)
class PreparedPhoneFiles:
    """Rendered bytes and the configuration/account lifetimes that own them."""

    dependencies: RenderDependencies
    profile: dict
    files: dict[str, bytes]
    templates: dict[str, str]


class PhysicalPhoneProvisioner:
    """Resolve one inventory revision using the existing directory and registrar."""

    def __init__(self, hass, entry, *, remove_services=None):
        self._remove_services = remove_services
        from ..runtime.entry import phone_profile_catalog

        self.hass, self.entry, self.runtime = hass, entry, entry.runtime_data
        self.catalog = phone_profile_catalog(hass)
        self.states = {}
        self.files = {}
        self._quick_keys = {}
        self._pending = set()
        self._task = None
        self._closed = False
        self._unsubscribers = []
        self._records = {}
        self._idle_retry_cancel = None
        self._active_apply = None
        self._prepare_lock = asyncio.Lock()
        self.sync = PhoneSync(self)

    async def _async_delivery_profile(self, phone):
        prepared = self.files.get(phone["phone_id"])
        if prepared is not None and prepared.dependencies.phone == _freeze(_render_inventory(phone)):
            return prepared.profile
        if phone["profile_id"] == "fanvil/x3u-pro" and not phone.get("catalog_commit"):
            # Pre-pinning X3U Pro records already use the native directory.
            return {}
        profile, _ = await self.catalog.async_profile(phone["profile_id"], **profile_selector(phone))
        return profile

    async def async_setup_urls(self, phone):
        """Resolve both administrative setup methods against one profile revision."""
        profile = await self._async_delivery_profile(phone)
        local = _local_phone(self.entry, phone)
        external = getattr(self.hass.config, "external_url", None)
        result = {}
        try:
            manual = _delivery_url(self.hass, self.entry, local, profile, "manual")
            dhcp = _delivery_url(self.hass, self.entry, local, profile, "dhcp")
        except ValueError as err:
            if not external or str(err) not in _ADDRESS_ERRORS:
                raise
        else:
            result["local_provisioning_url"] = manual
            if dhcp != manual:
                result["dhcp_provisioning_url"] = dhcp
        if external:
            try:
                result["internet_provisioning_url"] = _delivery_url(
                    self.hass, self.entry, {**phone, "provisioning_address": "internet"}, profile, "manual")
            except ValueError as err:
                if not result or str(err) not in _ADDRESS_ERRORS:
                    raise
        # Keep the original service field for existing automations.
        preferred = "internet" if phone.get("provisioning_address") == "internet" else "local"
        result["provisioning_url"] = (result.get(preferred + "_provisioning_url")
                                      or result.get("local_provisioning_url") or result["internet_provisioning_url"])
        return result

    async def async_provisioning_url(self, phone, *, method="manual"):
        """Resolve the entry URL using this phone's selected, pinned profile."""
        identity = phone["phone_id"]
        if method == "pnp":
            # A phone can issue its GET as soon as it receives the NOTIFY.
            await self.async_prepare(phone)
            prepared = self.files.get(identity)
            if (prepared is None or prepared.dependencies.phone != _freeze(_render_inventory(phone))
                    or self.states.get(identity, {}).get("state") not in {"unassigned", "ready", "downloaded"}):
                raise ValueError("phone_profile_not_ready")
            profile = prepared.profile
        else:
            profile = await self._async_delivery_profile(phone)
        if method in ("pnp", "dhcp"):
            phone = _local_phone(self.entry, phone)
        return _delivery_url(self.hass, self.entry, phone, profile, method)

    def owned(self):
        return (not self._closed and runtime_data(self.hass) is self.runtime
                and self.runtime.physical_phones is self and provisioning_enabled(self.entry))

    @callback
    def source_changed(self, origin):
        """Withdraw only the files supplied by this integration, then reconcile."""
        selected = {identity for identity, phone in physical_phone_records(self.entry).items()
                    if phone.get("catalog_origin") == origin}
        for identity in selected:
            self.files.pop(identity, None)
            self._quick_keys.pop(identity, None)
            self.sync.forget(identity)
        if selected:
            self.schedule(selected)

    def dialog_presentation_batch(self):
        """Index handset lines and live bindings only for the current callback."""
        registrar = self.runtime.services.get("registrar")
        if not self.catalog.sources or not self.owned() or registrar is None:
            return lambda *_: frozenset()
        contacts = registrar.registered_contacts_by_username()
        handsets = {}
        for phone in physical_phone_records(self.entry).values():
            if phone.get("enabled", True):
                host = self.sync.host(phone)
                for endpoint_id in {line["endpoint_id"] for line in phone["lines"]}:
                    handsets.setdefault((host, endpoint_id), []).append(phone)

        def resolve(subscriber, address, transport):
            return self.dialog_presentation(subscriber, address, transport, handsets=handsets, contacts=contacts)

        return resolve

    def verified_display_before_dhcp(self, phone, contacts=None):
        """Recognize the same verified SIP flow for display only while DHCP catches up."""
        identity = phone["phone_id"]
        prepared = self.files.get(identity)
        if (phone.get("host") or not phone["lines"] or not prepared
                or not (spec := sync_capability(phone, prepared.profile))
                or prepared.dependencies.phone != _freeze(_render_inventory(phone))
                or self.authentication_owner(phone) != prepared.dependencies.authentication):
            return None
        state = self.states.get(identity, {})
        saved = self.sync.effective(phone)
        host, user = saved.get("host"), saved.get("current")
        revision = saved.get("registered_revision")
        line = phone["lines"][0]
        if (not host or not user or not revision or state.get("error") or saved.get("pending") or saved.get("recovered")
                or saved.get("endpoint") != line["endpoint_id"] or self.sync.destination(phone) != user
                or state.get("device_download_host") != host or state.get("device_download_identity") != saved["identity"]
                or not (revision == saved.get("revision") == state.get("device_download_revision")
                        == state.get("downloaded_revision") == state.get("desired_revision"))
                or not self.sync.unique(phone, host) or not phone_dhcp_unobserved(self.hass, phone["mac"], host)):
            return None
        registrar = self.runtime.services.get("registrar")
        if not registrar or not registrar.enabled:
            return None
        if contacts is None:
            contacts = registrar.registered_contacts(user)
        matches = [contact for contact in contacts if contact.source_host == host]
        if len(matches) != 1:
            return None
        contact = matches[0]
        if (contact.username == user and contact.capability_generation and 0 < contact.registered_at <= time.time()
                and contact.transport.lower() == (line.get("transport") or "udp").lower()
                and self.sync.same_display_flow(saved, contact) and matches_handset(phone, spec, contact, host)):
            return contact
        return None

    def dialog_presentation(self, subscriber, address, transport, *, handsets=None, contacts=None):
        """Select opt-in display settings for a single registered handset."""
        if not self.catalog.sources or not self.owned():
            return frozenset()
        endpoint = self.runtime.endpoints.by_username(subscriber)
        registrar = self.runtime.services.get("registrar")
        if endpoint is None or registrar is None:
            return frozenset()
        if handsets is None:
            candidates = [phone for phone in physical_phone_records(self.entry).values()
                          if phone.get("enabled", True) and self.sync.host(phone) == address[0]
                          and any(line["endpoint_id"] == endpoint.endpoint_id for line in phone["lines"])]
        else:
            candidates = handsets.get((address[0], endpoint.endpoint_id), ())
        if len(candidates) != 1:
            return frozenset()
        phone = candidates[0]
        source = self.catalog.current_source(phone)
        if source is None:
            return frozenset()
        options = source.presentation.get(phone["profile_id"], frozenset())
        if not options:
            return frozenset()
        prepared = self.files.get(phone["phone_id"])
        if prepared is None or prepared.dependencies.phone != _freeze(_render_inventory(phone)):
            return frozenset()
        bindings = registrar.registered_contacts(subscriber) if contacts is None else contacts.get(subscriber.casefold(), ())
        matches = [item for item in bindings
                   if item.source_host == address[0] and item.source_port == address[1]
                   and item.transport.upper() == transport]
        if spec := sync_capability(phone, prepared.profile):
            # Key-only provisioning does not force a new REGISTER. Preserve
            # indicators on the verified flow without granting paging or photos.
            saved = self.sync.effective(phone)
            if (saved.get("pending") and saved.get("registered_revision")
                    and saved.get("current") == saved["pending"] == endpoint.username
                    and saved.get("endpoint") == saved.get("pending_endpoint") == endpoint.endpoint_id
                    and saved.get("host") == saved.get("pending_host") == address[0]
                    and len(matches) == 1 and self.sync.authorized_host(phone, address[0])
                    and self.sync.confirmed_flow(saved, matches[0])
                    and matches_handset(phone, spec, matches[0], address[0])):
                return options & {"explicit_idle", "login_available", "hold_as_busy"}
            verified = self._device_contacts(phone, matches)
            if not verified and len(matches) == 1 and self.verified_display_before_dhcp(phone, bindings) is matches[0]:
                return options
            matches = verified
        return options if len(matches) == 1 else frozenset()

    async def async_start(self):
        from homeassistant.helpers.storage import Store
        from homeassistant.helpers.start import async_at_started
        self.store = Store(self.hass, 1, f"voip_stack.physical_phones.{self.entry.entry_id}", atomic_writes=True)
        saved = await self.store.async_load()
        if not self.owned():
            return
        if isinstance(saved, dict):
            self.states = {key: value for key, value in saved.items() if isinstance(value, dict)}
            for state in self.states.values():
                if state.get("apply_status") == "requesting":
                    state.update(apply_status="uncertain" if state.get("apply_attempted_revision") else "pending",
                        apply_error="phone_apply_result_uncertain" if state.get("apply_attempted_revision") else "")
        from ..configuration.const import CALL_EVENT
        if self.hass.state is not CoreState.running:
            @callback
            def retry_missing_profiles(_hass):
                self.schedule({key for key, phone in physical_phone_records(self.entry).items()
                               if (origin := phone.get("catalog_origin")) and origin not in self.catalog.sources})

            self._unsubscribers.append(async_at_started(self.hass, retry_missing_profiles))
        self._unsubscribers.append(self.hass.bus.async_listen(
            CALL_EVENT, self._wake_idle, event_filter=_idle_phone_event))
        self._unsubscribers.append(self.hass.bus.async_listen(
            "core_config_updated", self._language_changed))
        self._unsubscribers.append(self.runtime.endpoints.subscribe(self._endpoint_changed))
        if self.runtime.directory is not None:
            self._unsubscribers.append(self.runtime.directory.subscribe(self._directory_changed))
        registrar = self.runtime.services.get("registrar") if self.runtime.sip else None
        if registrar is not None:
            self._unsubscribers.append(registrar.subscribe_account_changes(self._account_changed))
            self._unsubscribers.append(registrar.subscribe_contact_changes(self._account_changed))
        await self.async_reconcile()

    @callback
    def _endpoint_changed(self, event):
        """Only identities, dial targets and queue memberships affect phone files."""
        before, now = event.previous, event.endpoint
        if event.event_type is EndpointRegistryEventType.UPDATED and before is not None and (
            before.name, before.kind, before.extension, before.username, before.queues
        ) == (now.name, now.kind, now.extension, now.username, now.queues):
            if before.active_call_id and not now.active_call_id:
                self._wake_idle(released=now.endpoint_id)
            return
        self._directory_changed(now.endpoint_id)

    @callback
    def _directory_changed(self, endpoint_id=None):
        """A renamed alias may change another handset's keys, even without a shared line."""
        functions = {"speed_dial", "queue_login", "queue_pause"}
        account = endpoint_id.casefold() if endpoint_id else None
        if endpoint_id:
            functions.add("blf")
        selected = set()
        for identity, phone in physical_phone_records(self.entry).items():
            if not phone.get("enabled", True):
                continue
            if (following(phone) or any(key["function"] in functions for key in phone["keys"])
                    or (account and any(line["endpoint_id"].casefold() == account for line in phone["lines"]))):
                selected.add(identity)
        if selected:
            self.schedule(selected)

    @callback
    def _account_changed(self, usernames):
        affected = {str(name).casefold() for name in usernames}
        phones = {identity for identity, phone in physical_phone_records(self.entry).items()
                  if self.sync.changed(phone, affected) or any(endpoint is not None and endpoint.username.casefold() in affected
                              for line in phone["lines"]
                              if (endpoint := self.runtime.endpoints.get(line["endpoint_id"])) is not None)}
        for identity in phones:
            self._changed(identity)
        if phones:
            self.schedule(phones)

    @callback
    def _language_changed(self, event):
        # The same HA event also changes automatic internal/external URL choices.
        self.schedule()

    @callback
    def _wake_idle(self, event=None, *, released=None):
        """Wake a deferred edit only after the handset's last active line is free."""
        if event is not None:
            released = event.data.get("endpoint_id")
        waiting = {identity for identity, state in self.states.items()
                   if state.get("state") == "waiting_idle" or state.get("apply_status") == "waiting_idle"}
        if not waiting:
            return
        records = physical_phone_records(self.entry)
        ready = set()
        for identity in waiting:
            phone = records.get(identity)
            if not phone or not phone.get("enabled", True):
                continue
            lines = self._line_ids(phone)
            if released and not any(ref.casefold() == released.casefold() for ref in lines):
                continue
            if not self._lines_busy(lines):
                ready.add(identity)
        if ready:
            self.schedule(ready)

    def _idle_retry_ids(self):
        if not self.owned():
            return set()
        # Preparation can be pending behind an older requested revision.
        # Waking its worker cannot replay that revision's attempted POST.
        waiting = {identity: state for identity, state in self.states.items()
                   if (state.get("state") == "waiting_idle"
                       or (state.get("apply_status") == "waiting_idle"
                           and state.get("apply_attempted_revision") != state.get("desired_revision")))
                   and not state.get("error")
                   and state.get("apply_status") not in {"requesting", "uncertain", "error", "manual", "not_qualified"}}
        if not waiting:
            return set()
        records = physical_phone_records(self.entry)
        return {identity for identity, state in waiting.items()
                if (phone := records.get(identity)) is not None and phone.get("enabled", True)
                and ((phone.get("admin_username") and phone.get("admin_password"))
                     or ((phone["profile_id"] == "snom/360" or phone.get("yealink_check_sync") is True)
                         and state.get("device_download_revision"))
                     or self.sync.effective(phone))}

    @callback
    def _sync_idle_retry(self):
        if not self._idle_retry_ids():
            if self._idle_retry_cancel is not None:
                self._idle_retry_cancel()
                self._idle_retry_cancel = None
        elif self._idle_retry_cancel is None:
            from homeassistant.helpers.event import async_call_later
            self._idle_retry_cancel = async_call_later(self.hass, 60, self._retry_idle)

    @callback
    def _retry_idle(self, _now):
        self._idle_retry_cancel = None
        if waiting := self._idle_retry_ids():
            self.schedule(waiting)
            self._sync_idle_retry()

    @callback
    def quick_contacts_changed(self, viewer=None):
        """Only enrolled handsets following this account need a new comparison."""
        selected = {identity for identity, phone in physical_phone_records(self.entry).items()
                    if phone.get("enabled", True) and (selection := following(phone))
                    and (viewer is None or selection["account"] == viewer)}
        if selected:
            self.schedule(selected, eager_start=False)

    @callback
    def schedule(self, identities=None, *, eager_start=True):
        if not self.owned():
            return
        self._pending.update(physical_phone_records(self.entry) if identities is None else identities)
        if self._pending and (self._task is None or self._task.done()):
            self._task = self.hass.async_create_task(self._run(), "voip-physical-phone-reconcile", eager_start=eager_start)

    async def _run(self):
        while self._pending and self.owned():
            identity = self._pending.pop()
            phone = physical_phone_records(self.entry).get(identity)
            if phone is None:
                continue
            # Local providers register independently during HA startup. Their
            # source_changed callback schedules preparation as soon as possible.
            if (self.hass.state is not CoreState.running and phone.get("enabled", True)
                    and (origin := phone.get("catalog_origin")) and origin not in self.catalog.sources):
                continue
            try:
                await self.async_prepare(phone)
                discovery = getattr(self.runtime, "phone_discovery", None)
                if discovery is not None and self.states.get(identity, {}).get("state") == "ready":
                    await discovery.complete_pending(phone, self)
                await self._async_apply_if_needed(phone)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # Never recreate a removed phone after an await in a stale worker.
                if physical_phone_records(self.entry).get(identity) != phone:
                    continue
                # A template/transport error must not disclose rendered credentials.
                state = self.states.setdefault(identity, {})
                state.update(state="error", error=safe_phone_error(error))
                self._changed(identity)

    async def _apply_target(self, phone, capability):
        """Resolve a route, never infer phone availability from an address."""
        from yarl import URL

        registrar = self.runtime.services.get("registrar") if self.runtime.sip is not None else None
        contacts = [registration for line in phone["lines"]
                    if (endpoint := self.runtime.endpoints.get(line["endpoint_id"])) is not None and registrar is not None
                    for registration in registrar.registered_contacts(endpoint.username)]
        paired = self.states.get(phone["phone_id"], {}).get("apply_target_instance", "")
        matched = [contact for contact in contacts if paired and contact.instance_id == paired]
        hosts = {contact.source_host for contact in matched}
        if not hosts and phone.get("host"):
            configured = str(phone["host"])
            try:
                hosts = {str(ipaddress.ip_address(configured))}
            except ValueError:
                addresses = await self.hass.loop.getaddrinfo(configured, int(capability.get("port", 80)), type=socket.SOCK_STREAM)
                hosts = {address[4][0] for address in addresses}
            observed = hosts & {contact.source_host for contact in contacts}
            if observed:
                hosts = observed
        elif not hosts and not paired:
            # One registration identifies a line, not a particular handset.
            # Use the same verified file download and MAC as the device state.
            hosts = {c.source_host for c in self._device_contacts(phone, contacts)}
        if len(hosts) != 1:
            from .physical_phone_apply import PhoneApplyError
            raise PhoneApplyError("phone_apply_target_unverified")
        host = next(iter(hosts))
        address = ipaddress.ip_address(host)
        if not address.is_private or address.is_loopback or address.is_unspecified or address.is_multicast:
            from .physical_phone_apply import PhoneApplyError
            raise PhoneApplyError("phone_apply_target_unverified")
        instances = {contact.instance_id for contact in contacts if contact.source_host == host and contact.instance_id}
        instance = next(iter(instances)) if len(instances) == 1 else ""
        return str(URL.build(scheme=capability.get("scheme", "http"), host=host,
                             port=int(capability.get("port", 80)))), instance

    def _resync_contact(self, phone, agent_pattern, *, require_dhcp=False):
        """Use a verified physical contact from one of the phone's assigned lines."""
        registrar = self.runtime.services.get("registrar") if self.runtime.sip is not None else None
        if registrar is None:
            return None
        for line in phone["lines"]:
            endpoint = self.runtime.endpoints.get(line["endpoint_id"])
            if endpoint is None:
                continue
            contacts = self._device_contacts(phone, registrar.registered_contacts(endpoint.username),
                                             require_dhcp=require_dhcp)
            if len(contacts) == 1:
                contact = contacts[0]
                if (contact.transport.upper() in {"UDP", "TCP"}
                        and re.fullmatch(agent_pattern, contact.user_agent, re.ASCII | re.IGNORECASE)):
                    return contact
        return None

    async def _async_apply_if_needed(self, phone):
        """Apply only the latest qualified revision through the existing worker."""
        from aiohttp import ClientError, ClientTimeout, CookieJar
        from .physical_phone_apply import PhoneApplyDeferred, PhoneApplyError, async_apply_fanvil

        identity = phone["phone_id"]
        if not self.owned() or physical_phone_records(self.entry).get(identity) != phone:
            return
        state = self.states.setdefault(identity, {})
        prepared = self.files.get(identity)
        def status(value):
            if state.get("apply_status") != value:
                state["apply_status"] = value
                self._changed(identity)
        if not phone.get("enabled", True) or prepared is None or state.get("error"):
            return
        active = self._active_apply
        if (state.get("apply_status") == "requesting"
                and not (active is not None and active[0] == identity and not active[1].done())):
            attempted = bool(state.get("apply_attempted_revision"))
            state.update(apply_status="uncertain" if attempted else "pending",
                         apply_error="phone_apply_result_uncertain" if attempted else "")
            self.store.async_delay_save(lambda: self.states, 1)
            self._changed(identity)
        caps = prepared.profile["capabilities"]
        capability = caps.get("apply", {})
        snom_firmware = "8.7.3.25.9"
        resync = caps.get("resync", {})
        snom = (phone["profile_id"] == prepared.profile.get("id") == "snom/360"
                and isinstance(resync, dict) and resync.get("method") == "snom_check_sync"
                and resync.get("qualification") == "documented_request"
                and isinstance(resync.get("firmwares"), list) and snom_firmware in resync["firmwares"])
        yealink = (not phone.get("catalog_origin") and phone["profile_id"] == prepared.profile.get("id")
                   and yealink_sync_profile(prepared.profile))
        if yealink and phone.get("yealink_check_sync") is not True:
            status("manual")
            return
        managed = sync_capability(phone, prepared.profile)
        if managed:
            if self.busy(phone) or state.get("state") == "waiting_idle":
                status("waiting_idle")
                return
            if prepared.dependencies.phone != _freeze(_render_inventory(phone)):
                return
            self.sync.reconcile(phone, prepared.profile)
            await self.sync.recover_download(phone, prepared, state)
            self.sync.verify(phone, managed, state)
            if not self.sync.effective(phone):
                status("manual")
                return
        downloaded_phone = snom or yealink
        notify = bool(downloaded_phone or managed)
        if not notify and (not isinstance(capability, dict) or capability.get("qualified") is not True
                         or capability.get("method") != "fanvil_native_http"):
            status("not_qualified")
            return
        if downloaded_phone and (not state.get("device_download_revision")
                                 or state.get("device_download_identity") != phone_enrollment_identity(phone)):
            status("manual")
            return
        if not notify and (not phone.get("admin_username") or not phone.get("admin_password")):
            status("manual")
            return
        revision = state.get("desired_revision", "")
        if notify and state.get("state") == "waiting_idle" and self.busy(phone):
            # A save can be waiting for preparation behind an older downloaded revision.
            if state.get("apply_attempted_revision") != revision:
                status("waiting_idle")
            return
        if managed and self.sync.effective(phone).get("revision") == revision:
            binding = self.sync.effective(phone)
            if binding.get("pending"):
                status("waiting_registration")
            elif binding.get("registered_revision") == revision:
                # The user can undo a layout before the phone follows check-sync.
                # A later re-selection is a new request, even for the same bytes.
                if (state.get("downloaded_revision") == revision and state.get("apply_attempted_revision")
                        and state["apply_attempted_revision"] != revision):
                    state.pop("apply_attempted_revision")
                    self.store.async_delay_save(lambda: self.states, 1)
                contact = self.sync.sender_target(phone, managed)
                if contact and state.get("apply_status") == "offline":
                    application = self.runtime.services.get("sip_application")
                    if application is not None:
                        application.refresh_handset_dialogs(contact)
                status("registered" if contact else "offline")
            return
        if downloaded_phone and state.get("device_download_revision") == revision:
            if state.get("apply_status") in {"waiting_idle", "manual", "pending"}:
                state.pop("apply_status", None)
                self._changed(identity)
            return
        if not revision or state.get("apply_attempted_revision") == revision:
            return
        if self.busy(phone):
            status("waiting_idle")
            return

        dispatched = False

        def same_candidate(*, closing=False):
            owner = physical_phone_records(self.entry).get(identity)
            # Credential edits revoke authority to send, not ownership of an
            # already dispatched command for the same physical/render owner.
            same_phone = (owner is not None and _render_inventory(owner) == _render_inventory(phone)) if dispatched else owner == phone
            return ((closing or self.owned()) and self._active_apply is attempt and self.states.get(identity) is state
                    and self.files.get(identity) is prepared and state.get("desired_revision") == revision
                    and same_phone)

        @callback
        def dispatch():
            nonlocal dispatched
            dispatched = True
            state["apply_attempted_revision"] = revision
            self.store.async_delay_save(lambda: self.states, 1)

        def uncertain(*, closing=False):
            if same_candidate(closing=closing):
                state.update(apply_status="uncertain", apply_error="phone_apply_result_uncertain")

        async def current():
            if (not self.owned() or self.files.get(identity) is not prepared
                    or physical_phone_records(self.entry).get(identity) != phone or self.busy(phone)):
                return False
            try:
                dependencies, _context = await self._capture(phone, prepared.profile,
                    profile_digest=prepared.dependencies.profile)
            except (ValueError, HomeAssistantError):
                return False
            return dependencies == prepared.dependencies

        attempt = (identity, asyncio.current_task())
        self._active_apply = attempt
        try:
            if notify:
                def target():
                    if managed:
                        return self.sync.sender_target(phone, managed)
                    if yealink:
                        model = prepared.profile["model"]
                        product = "W70B" if model == "w70b" else f"SIP-{model}"
                        agent = rf"Yealink {product} [0-9]+(?:[.][0-9]+){{3}}(?: {re.escape(phone['mac'])})?"
                        return self._resync_contact(phone, agent, require_dhcp=True)
                    return self._resync_contact(phone, re.escape(f"snom360/{snom_firmware}"))
                contact = target()
                sender = self.runtime.services.get("udp_listener") if self.runtime.sip else None
                if contact is None or sender is None:
                    status("pending")
                    return
                flow, generation = contact.flow_key, contact.capability_generation
            else:
                origin, instance = await self._apply_target(phone, capability)
            if not await current():
                return
            state.update(apply_status="requesting", apply_error="")
            self._changed(identity)
            self.store.async_delay_save(lambda: self.states, 1)
            if notify:
                def handset_downloaded():
                    # Only a verified fetch of this payload by this handset
                    # supersedes an unacknowledged check-sync. A URL hit alone cannot.
                    if not dispatched or not managed or state.get("device_download_revision") != revision:
                        return False
                    saved = self.sync.effective(phone)
                    return (saved.get("revision") == revision and not saved.get("recovered")
                            and state.get("device_download_host") == contact.source_host
                            and state.get("device_download_identity") == phone_enrollment_identity(phone))

                def contact_current():
                    if handset_downloaded():
                        return False
                    candidate = target()
                    return (same_candidate() and not self.busy(phone) and candidate is not None
                            and candidate.capability_generation == generation and candidate.flow_key == flow
                            and self.runtime.services.get("udp_listener") is sender)

                # Durable reservation before dispatch: a restart cannot repeat an
                # unacknowledged command. A fresh registration can retry a pre-send deferral.
                state["apply_attempted_revision"] = revision
                try:
                    await self._persist_fields(identity, "apply_status", "apply_attempted_revision")
                except (OSError, ValueError, TypeError, KeyError) as error:
                    raise PhoneApplyDeferred("phone_apply_not_persisted") from error
                still_current = await current() and contact_current()
                downloaded = (self.sync.effective(phone).get("revision") if managed
                              else state.get("device_download_revision"))
                if not still_current or downloaded == revision:
                    raise PhoneApplyDeferred("phone_apply_waiting_idle" if self.busy(phone) else "phone_configuration_changed")
                try:
                    send = sender.async_snom_check_sync if snom else sender.async_check_sync
                    response = await send(contact.contact_uri,
                        (contact.source_host, contact.source_port), contact.transport,
                        active=contact_current, on_sent=dispatch)
                except OSError:
                    if dispatched:
                        uncertain()
                        return
                    raise PhoneApplyDeferred("phone_apply_target_unverified") from None
                if response is None:
                    if not dispatched:
                        raise PhoneApplyDeferred("phone_apply_target_unverified")
                    if same_candidate() and handset_downloaded():
                        status("waiting_registration")
                        return
                    uncertain()
                    return
                if not 200 <= response.status_code < 300:
                    if same_candidate():
                        state.update(apply_status="error", apply_error="phone_apply_authentication_failed"
                            if response.status_code in {401, 407} else "phone_apply_sip_rejected")
                    return
                method = "snom_check_sync" if snom else "yealink_check_sync" if yealink else "sip_check_sync"
                result, instance = {"method": method}, ""
            else:
                from homeassistant.helpers.aiohttp_client import async_create_clientsession
                session = async_create_clientsession(self.hass, auto_cleanup=False,
                    cookie_jar=CookieJar(unsafe=True), timeout=ClientTimeout(total=15), trust_env=False)
                try:
                    async with asyncio.timeout(25), session:
                        result = await async_apply_fanvil(session, origin, phone, prepared.profile,
                            phone_provisioning_url(self.hass, self.entry, _local_phone(self.entry, phone)), still_current=current,
                            on_dispatch=dispatch)
                finally:
                    session.detach()
            if same_candidate():
                state.update(apply_status="requested", apply_attempted_revision=revision,
                             apply_request_time=time.time(), apply_error="",
                             apply_target_instance=instance or state.get("apply_target_instance", ""), apply_method=result["method"])
        except asyncio.CancelledError:
            if dispatched:
                uncertain(closing=True)
            elif same_candidate(closing=True):
                if notify and state.get("apply_attempted_revision") == revision:
                    state.pop("apply_attempted_revision", None)
                state.update(apply_status="pending", apply_error="")
            raise
        except PhoneApplyDeferred as error:
            if dispatched:
                uncertain()
            else:
                if self.states.get(identity) is state and state.get("apply_attempted_revision") == revision:
                    state.pop("apply_attempted_revision", None)
                if same_candidate():
                    state["apply_status"] = "waiting_idle" if str(error) == "phone_apply_waiting_idle" else "pending"
                    if str(error) == "phone_apply_not_persisted":
                        state["apply_error"] = str(error)
            if not dispatched and str(error) == "phone_configuration_changed" and self.owned():
                self.schedule({identity})
        except Exception as error:
            if dispatched:
                uncertain()
            elif same_candidate():
                state.update(apply_status="error", apply_attempted_revision=revision,
                             apply_error=safe_phone_error(error) if isinstance(error, PhoneApplyError)
                             else "phone_apply_http_error" if isinstance(error, (ClientError, TimeoutError, OSError))
                             else safe_phone_error(error))
        finally:
            if self._active_apply is attempt:
                self._active_apply = None
            self.store.async_delay_save(lambda: self.states, 1)
            self._changed(identity)

    def _retire_removed(self, records):
        """Keep ownership of line numbers to clear, never a deleted account's credentials."""
        removed = self.states.keys() - records.keys()
        for identity in removed:
            self.sync.forget(identity)
            self.states.pop(identity)
            self.files.pop(identity, None)
            self._quick_keys.pop(identity, None)
            self._pending.discard(identity)
        dirty = bool(removed)
        for identity, phone in records.items():
            state = self.states.get(identity)
            if not state:
                continue
            footprint = self._footprint(phone)
            binding = state.get("sync_binding") or {}
            previous = {ref for refs in footprint["lines"].values() for ref in refs}
            previous.update(ref for ref in (binding.get("endpoint"), binding.get("pending_endpoint"))
                            if isinstance(ref, str) and ref)
            # A normal line reassignment still needs the old registered handset
            # to receive check-sync. Only retire owners missing from the PBX.
            retired = {ref for ref in previous if self.runtime.endpoints.get(ref) is None}
            if not retired:
                continue
            for refs in footprint["lines"].values():
                refs[:] = [ref for ref in refs if ref not in retired]
            self.sync.forget(identity)
            self.files.pop(identity, None)
            self._quick_keys.pop(identity, None)
            self.states[identity] = {"managed_slots": footprint}
            dirty = True
        return dirty

    async def async_reconcile(self):
        # Serialize with slot reservations and their rollback. There may be no
        # remaining phone to schedule a later write, including during startup.
        async with self._prepare_lock:
            records = physical_phone_records(self.entry)
            if self._retire_removed(records):
                await self.store.async_save(deepcopy(self.states))
                if not self.owned() or records != physical_phone_records(self.entry):
                    return
        sync_physical_phone_devices(self.hass, self.entry)
        changed = {identity for identity, phone in records.items() if self._records.get(identity) != phone}
        changed.update(identity for identity in records if self.states.get(identity, {}).get("error"))
        for identity, phone in records.items():
            before = self._records.get(identity)
            if identity in changed:
                self._quick_keys.pop(identity, None)
            state = self.states.get(identity, {})
            if not phone.get("enabled", True) or (before is not None and (
                    phone_enrollment_identity(before) != phone_enrollment_identity(phone)
                    or before.get("host") != phone.get("host") or before.get("catalog_origin") != phone.get("catalog_origin"))):
                self.sync.forget(identity)
                state.pop("sync_binding", None)
                if phone.get("catalog_origin"):
                    state.pop("device_download_identity", None)
            if (before is not None and self.states.get(identity, {}).get("apply_status") == "error"
                    and any(before.get(key) != phone.get(key) for key in ("admin_username", "admin_password"))):
                self.states.setdefault(identity, {}).pop("apply_attempted_revision", None)
        self._records = records
        for identity, phone in records.items():
            prepared = self.files.get(identity)
            if identity in changed or prepared is None:
                continue
            try:
                current, _context = await self._capture(phone, prepared.profile,
                    profile_digest=prepared.dependencies.profile)
            except Exception:
                changed.add(identity)
            else:
                if current != prepared.dependencies:
                    changed.add(identity)
        self.schedule(changed)
        self._changed("")

    def _line_ids(self, phone, *, previous=None):
        """Include retired slots and the previous account until a sync handoff finishes."""
        identities = {line["endpoint_id"] for line in phone["lines"]}
        for footprint in (self._footprint(phone), previous or {}):
            for references in footprint.get("lines", {}).values():
                identities.update(references)
        if phone.get("catalog_origin") and (old := self.sync.effective(phone).get("endpoint")):
            identities.add(old)
        return identities

    def _lines_busy(self, identities):
        return any(endpoint.active_call_id for identity in identities
                   if (endpoint := self.runtime.endpoints.get(identity)) is not None)

    def busy(self, phone, *, previous=None):
        return self._lines_busy(self._line_ids(phone, previous=previous))

    def _footprint(self, phone):
        saved = self.states.get(phone["phone_id"], {}).get("managed_slots", {})
        if not isinstance(saved, dict):
            saved = {}
        keys = saved.get("keys", ())
        lines = saved.get("lines", {})
        result = {"mac": saved.get("mac", phone["mac"]),
                  "keys": sorted({slot for slot in keys if isinstance(slot, str) and slot.isascii()
                                  and slot.isdigit() and str(int(slot)) == slot and 0 < int(slot) <= 256})
                  if isinstance(keys, (list, tuple)) else [], "lines": {}}
        if isinstance(lines, dict):
            for slot, references in lines.items():
                if (isinstance(slot, str) and slot.isascii() and slot.isdigit()
                        and str(int(slot)) == slot and 0 < int(slot) <= 64
                        and isinstance(references, (list, tuple))):
                    result["lines"][slot] = sorted({ref for ref in references
                        if isinstance(ref, str) and ref and len(ref) <= 512})
        return result

    def _proposed_footprint(self, phone):
        saved, declared = self._footprint(phone), _declared_slots(phone, owned=True)
        saved["keys"] = sorted(set(saved["keys"]) | set(declared["keys"]))
        for slot, references in declared["lines"].items():
            # A slot deliberately reused by HA belongs to its new binding.
            saved["lines"][slot] = references
        return saved

    def validate_inventory_change(self, proposed, profile):
        current = physical_phone_records(self.entry).get(proposed["phone_id"])
        state = self.states.get(proposed["phone_id"], {})
        return validate_slot_removal(current, proposed, profile,
            self._footprint(proposed) if "managed_slots" in state else None)

    async def _capture(self, phone, profile, *, profile_digest=None):
        authentication = self.authentication_owner(phone)
        if authentication is None:
            raise ValueError("phone_registrar_or_account_unavailable")
        footprint = self._proposed_footprint(phone)
        context = await self.async_context(phone, profile)
        if phone.get("catalog_origin"):
            source = self.catalog.current_source(phone)
            if source is None or source.options != profile.get("profile_options"):
                raise ValueError("phone_profile_not_ready")
        context["retired"] = validate_slot_removal(phone, {**phone, "keys": context.get("keys", [])}, profile, footprint)
        requested, applied, epoch = self._directory_service()
        # Server certificate paths and account passwords are not snapshot data.
        fields = ("enabled", "ldap_port", "base_dn", "tls", "allow_anonymous")
        shared = ({"requested": {key: requested[key] for key in fields},
                   "applied": {key: applied[key] for key in fields} if applied is not None else None, "epoch": epoch}
                  if "ldap" in profile["capabilities"].get("functions", ()) else {})
        digest = profile_digest or hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
        return RenderDependencies(_freeze(_render_inventory(phone)), authentication, digest, _freeze(context),
                                  _freeze(shared), _freeze(footprint)), context

    def _directory_service(self):
        from ..configuration.directory_service import settings
        requested = settings(self.entry)
        controller = self.runtime.phone_provisioning
        applied = getattr(controller, "_directory_config", None) if controller is not None else None
        epoch = getattr(controller, "_directory_epoch", "") if controller is not None else ""
        return requested, applied if controller is not None else requested, epoch

    async def _persist_fields(self, identity, *fields):
        """Commit on our one Store; HA logs write failures without raising them."""
        snapshot = deepcopy(self.states)
        expected = tuple(snapshot[identity].get(field) for field in fields)

        async def commit():
            await self.store.async_save(snapshot)
            actual = await self.hass.async_add_executor_job(_stored_phone_fields, self.store.path, identity, fields)
            if actual != expected:
                raise ValueError("phone_state_not_persisted")

        # The scoped commit settles before rollback, including its executor
        # write. Cancellation cannot release Store's lock over a running write.
        task = self.hass.async_create_task(commit(), "voip-physical-phone-store-commit")
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    def authentication_owner(self, phone):
        # A standby registration belongs to the physical phone and never
        # participates in the user account authentication generation.
        if not phone["lines"]:
            return ()
        registrar = self.runtime.services.get("registrar") if self.runtime.sip is not None else None
        if registrar is None:
            return None
        owners = []
        for binding in phone["lines"]:
            endpoint = self.runtime.endpoints.get(binding["endpoint_id"])
            if endpoint is None or str(endpoint.kind) != "sip_account":
                return None
            generation = registrar.authentication_generation(endpoint.username)
            if generation is None:
                return None
            owners.append((endpoint.endpoint_id, endpoint.username.casefold(), generation))
        return tuple(owners) if owners else None

    def _account_keys(self, phone, profile, selection, lines):
        """Retain at most the current resolved key rows, never the whole address book."""
        directory, contacts = self.runtime.directory, self.runtime.contacts
        if (not bound_owner(self.entry, phone, selection) or not contacts or not directory
                or directory.closed or directory.contact_book is None
                or not self.entry.subentries[selection["account"]].data.get("enabled", True)):
            raise ValueError("phone_quick_unavailable")
        identity = phone["phone_id"]
        signature = (directory.generation, directory.contact_generation, contacts.revision,
                     contacts.quick.revision(selection["account"]), _freeze(selection),
                     phone["profile_id"], profile_selector(phone), _freeze(phone["keys"]),
                     tuple((line["slot"], line["server"], line["port"]) for line in lines))
        previous = self._quick_keys.get(identity)
        if previous is None or previous[0] != signature:
            layout = account_layout(self.hass, self.entry, phone, profile, selection, sip_lines=lines)
            self._quick_keys[identity] = signature, layout.resolved
        return self._quick_keys[identity][1]

    async def async_context(self, phone, profile):
        from homeassistant.components import network
        from ldap3.utils.dn import escape_rdn

        cfg = self.runtime.transport_config
        managed = validate_sync_capability(phone, profile)
        standby = managed and not phone["lines"]
        host = cfg.get("advertise_host") or (await network.async_get_source_ip(
            self.hass, target_ip=phone.get("host") or "224.0.1.75") if phone["lines"] or standby else "")
        registrar = self.runtime.services.get("registrar") if self.runtime.sip is not None else None
        if (registrar is None and phone["lines"]) or (managed and (not registrar or not registrar.enabled)):
            raise ValueError("phone_registrar_unavailable")
        lines = []
        caps = profile["capabilities"]
        for binding in phone["lines"]:
            endpoint = self.runtime.endpoints.get(binding["endpoint_id"])
            if endpoint is None or str(endpoint.kind) != "sip_account":
                raise ValueError("phone_sip_account_required")
            account = registrar.accounts.get(endpoint.username.casefold())
            if account is None or not account.enabled or not 1 <= int(binding["slot"]) <= int(caps["max_lines"]):
                raise ValueError("phone_line_unsupported")
            transport = str(binding.get("transport") or "udp").lower()
            if transport not in PHYSICAL_LINE_TRANSPORTS:
                raise ValueError("invalid_phone_transport")
            lines.append({"slot": int(binding["slot"]), "username": account.username,
                "auth_username": account.username, "password": account.password,
                "display_name": endpoint.name, "server": host, "domain": host,
                "port": int(cfg["sip_port"]), "transport": transport,
                "expires": 300, "outbound_proxy": ""})
        if lines and caps.get("line_mailbox") is True:
            from ..configuration.mailbox_config import mailbox_settings
            from ..configuration.voicemail_config import mailbox_routes_available
            from ...pbx.plan.feature_address import Feature

            own = Feature.MAILBOX.address() if mailbox_routes_available(self.hass) else ""
            for line, binding in zip(lines, phone["lines"], strict=True):
                settings = mailbox_settings(self.hass, binding["endpoint_id"])
                line["mailbox_code"] = own if settings.get("enabled") else ""
        requested = getattr(self.hass.config, "language", "en") if phone["follow_ha_language"] else phone["language"]
        language_code, language = "", ""
        if caps.get("languages"):
            try:
                language_code, language = resolve_phone_language(profile, requested)
            except ValueError:
                # An unsupported new HA locale must not block line/key updates.
                # The current supported language is retained in the desired data.
                previous = self.states.get(phone["phone_id"], {}).get("language_code", "") or phone.get("language", "")
                if previous:
                    language_code, language = resolve_phone_language(profile, previous)
                elif not phone["follow_ha_language"]:
                    raise
        time_zone = ""
        time_zones = caps.get("time_zones", {})
        if isinstance(time_zones, dict) and time_zones:
            requested_time_zone = getattr(self.hass.config, "time_zone", "")
            if requested_time_zone in time_zones:
                time_zone = requested_time_zone
        selection = following(phone)
        keys = resolve_phone_keys(self.runtime, phone, profile, sip_lines=lines)
        if selection:
            keys.extend(self._account_keys(phone, profile, selection, lines))
            keys.sort(key=lambda key: int(key["slot"]))
        directory = {}
        requested, config, _epoch = self._directory_service()
        ldap_requested = bool(lines) and requested["enabled"] and "ldap" in caps.get("functions", ()) and phone.get("directory_enabled", True)
        if ldap_requested and config is None:
            raise ValueError("phone_directory_service_unavailable")
        if ldap_requested and config["enabled"]:
            mode = "ldaps" if config["tls"] else "plain"
            if mode not in caps.get("ldap_modes", ["plain"]):
                raise ValueError("phone_ldap_mode_unsupported")
            reference = phone.get("quick_keys")
            first = (next(line for line in lines if str(line["slot"]) == reference["line"])
                     if reference and bound_owner(self.entry, phone, reference) else lines[0])
            directory["ldap"] = {"mode": mode, "host": host, "port": config["ldap_port"],
                "base_dn": config["base_dn"], "bind_dn": f"uid={escape_rdn(first['username'])},ou=accounts,{config['base_dn']}",
                "password": first["password"], "display_name": "VoIP Stack",
                "name_filter": "(|(cn=%)(givenName=%)(sn=%))",
                "number_filter": "(|(telephonenumber=%)(mobile=%))",
                "name_attributes": "cn", "number_attributes": "telephonenumber mobile"}
        try:
            provisioning = self._provisioning_links(_local_phone(self.entry, phone), profile)
        except ValueError as err:
            if str(err) not in _ADDRESS_ERRORS:
                raise
            provisioning = self._provisioning_links({**phone, "provisioning_address": "internet"}, profile)
        if standby:
            if not host or (phone.get("host") and not self.sync.unique(phone, phone["host"])):
                raise ValueError("phone_apply_target_unverified")
            provisioning["standby"] = dict(username=desk_name(phone), password=desk_password(phone),
                                            server=host, port=int(cfg["sip_port"]))
        return {"physical": {"name": phone["name"], "mac": phone["mac"],
                             "language": language, "language_code": language_code,
                             "time_zone": time_zone},
                "lines": lines, "keys": keys,
                "directory": directory, "provisioning": provisioning}

    def _provisioning_links(self, phone, profile):
        caps = profile["capabilities"]
        provisioning = {"url": _delivery_url(self.hass, self.entry, phone, profile, "manual")
                        if "provision" in caps.get("functions", ()) else ""}
        if provisioning["url"] and phone.get("catalog_origin"):
            # Extension services retain the original per-device URL.
            from ...pbx.plan.feature_address import Feature
            provisioning["mailbox_code"] = Feature.MAILBOX.address()
            # LAN-only XML services authenticate the direct peer even after HTTPS provisioning.
            try:
                local = _phone_root(self.hass, self.entry, _local_phone(self.entry, phone))
            except ValueError:
                local = ""
            provisioning["local_service_url"] = (local + phone["phone_id"] + "/"
                + phone["provisioning_token"] + "/" if local else "")
            provisioning["service_url"] = (_phone_root(self.hass, self.entry, phone)
                + phone["phone_id"] + "/" + phone["provisioning_token"] + "/")
        return provisioning

    async def async_prepare(self, phone):
        # SUBSCRIBE and the reconciliation worker share one rendering and storage owner.
        async with self._prepare_lock:
            if self.owned() and physical_phone_records(self.entry).get(phone["phone_id"]) == phone:
                await self._prepare(phone)

    async def _prepare(self, phone):
        identity = phone["phone_id"]
        state = self.states.setdefault(identity, {})
        if not phone.get("enabled", True):
            state.pop("sync_binding", None)
            if phone.get("catalog_origin"):
                state.pop("device_download_identity", None)
            self.sync.forget(identity)
            state.update(state="disabled")
            self.files.pop(identity, None)
            self._quick_keys.pop(identity, None)
            self._changed(identity)
            return
        if self.busy(phone):
            state.update(state="waiting_idle")
            self._changed(identity)
            return
        authentication = self.authentication_owner(phone)
        if authentication is None:
            raise ValueError("phone_registrar_or_account_unavailable")
        prepared = self.files.get(identity)
        if (prepared is not None and _freeze(_render_inventory(phone)) == prepared.dependencies.phone
                and not state.get("error")):
            current, _context = await self._capture(phone, prepared.profile,
                profile_digest=prepared.dependencies.profile)
            if current == prepared.dependencies:
                available = "unassigned" if not phone["lines"] else "downloaded" if state.get("downloaded_revision") == state.get("desired_revision") else "ready"
                if state.get("state") != available:
                    state["state"] = available
                    self._changed(identity)
                return
        profile, templates = await self.catalog.async_profile(phone["profile_id"], **profile_selector(phone))
        profile_digest = hashlib.sha256(json.dumps({"profile": profile, "templates": templates},
            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        dependencies, context = await self._capture(phone, profile, profile_digest=profile_digest)
        prepared = self.files.get(identity)
        if prepared is not None and prepared.dependencies == dependencies and not state.get("error"):
            available = "unassigned" if not phone["lines"] else "downloaded" if state.get("downloaded_revision") == state.get("desired_revision") else "ready"
            if state.get("state") != available:
                state["state"] = available
                self._changed(identity)
            return
        files, revision = await self.hass.async_add_executor_job(render_phone_bundle, profile, templates, context)
        current, _current_context = await self._capture(phone, profile, profile_digest=profile_digest)
        if (not self.owned() or physical_phone_records(self.entry).get(identity) != phone
                or self.authentication_owner(phone) != authentication or current != dependencies):
            return
        if self.busy(phone):
            state.update(state="waiting_idle")
            self._changed(identity)
            return
        old_footprint = self._footprint(phone)
        footprint = self._proposed_footprint(phone)
        previous_footprint = state.get("managed_slots")
        footprint_attempted, published = False, False
        try:
            if previous_footprint != footprint:
                footprint_attempted = True
                state["managed_slots"] = footprint
                await self._persist_fields(identity, "managed_slots")
                current, _current_context = await self._capture(phone, profile, profile_digest=profile_digest)
                if (not self.owned() or physical_phone_records(self.entry).get(identity) != phone
                        or current != dependencies):
                    return
            if self.busy(phone, previous=old_footprint):
                state.update(state="waiting_idle")
                self._changed(identity)
                return
            formats = {output["path"].replace("{mac}", phone["mac"]): output["format"] for output in profile["outputs"]}
            if profile["capabilities"].get("accept_uppercase_mac") is True:
                # Some phones rewrite only the MAC in the final path component.
                # Never case-fold the opaque credential or accept arbitrary paths.
                for output in profile["outputs"]:
                    path = output["path"]
                    if "{mac}" not in path:
                        continue
                    canonical = path.replace("{mac}", phone["mac"])
                    alternate = path.replace("{mac}", phone["mac"].upper())
                    if alternate != canonical:
                        if alternate in files:
                            raise ValueError("invalid_phone_profile_output")
                        files[alternate] = files[canonical]
                        formats[alternate] = formats[canonical]
            if _legacy_grandstream_xml(profile):
                filename = phone["mac"] + ".xml"
                files["cfg" + filename] = files[filename]
                formats["cfg" + filename] = formats[filename]
            self.sync.reconcile(phone, profile)
            self.files[identity] = PreparedPhoneFiles(dependencies, deepcopy(profile), files, templates)
            state.update(state="unassigned" if not phone["lines"] else "downloaded" if state.get("downloaded_revision") == revision else "ready",
                         desired_revision=revision, error="", profile_id=phone["profile_id"],
                         language_code=context["physical"]["language_code"],
                         file_formats=formats)
            published = True
            # A restored UDP lease may already have active BLFs when its local
            # profile first becomes available. The recipient check still applies.
            if prepared is None and (spec := sync_capability(phone, profile)):
                application = self.runtime.services.get("sip_application")
                if application is not None:
                    contact = self.sync.sender_target(phone, spec) or self.verified_display_before_dhcp(phone)
                    if contact is not None:
                        application.refresh_handset_dialogs(contact)
            self._changed(identity)
        finally:
            if footprint_attempted and not published:
                # A cancelled/stale candidate must not acquire slots it never
                # made available. Store serializes this rollback with its write.
                if previous_footprint is None:
                    state.pop("managed_slots", None)
                else:
                    state["managed_slots"] = previous_footprint
                await self._persist_fields(identity, "managed_slots")

    async def async_file(self, identity, token, filename, *, peer_host="", local_file=False, secure=False, internet_file=False,
                         proxy_candidate=""):
        if not self.owned():
            return None
        phone = physical_phone_records(self.entry).get(identity)
        if (phone is None or not phone.get("enabled", True)
                or not secrets.compare_digest(phone["provisioning_token"].encode(), token.encode())):
            return None
        if self.busy(phone):
            return None
        prepared = self.files.get(identity)
        if prepared is None:
            return None
        from .physical_phone_enrollment import async_same_phone_lan
        from ..configuration.phone_enrollment import phone_dhcp_host

        internet = internet_file or (not local_file and phone.get("provisioning_address") == "internet")
        if internet and not secure:
            return None
        managed = sync_capability(phone, prepared.profile)
        # A bearer token authorizes file delivery only. It cannot grant a
        # handset binding, consume PnP enrollment or prove a SIP registration.
        require_lan = local_file or (managed and not internet)
        confirmed = bool(peer_host and self.sync.authorized_host(phone, peer_host))
        if require_lan and not confirmed:
            return None
        device_download = False
        if confirmed or (peer_host and not managed and peer_host == phone_dhcp_host(self.hass, phone)):
            try:
                device_download = await async_same_phone_lan(self.hass, peer_host, peer_host)
            except (HomeAssistantError, OSError, ValueError):
                pass
        if require_lan and not device_download:
            return None
        candidate = ""
        if (internet_file and managed and not peer_host and proxy_candidate
                and self.sync.authorized_host(phone, proxy_candidate)):
            try:
                if await async_same_phone_lan(self.hass, proxy_candidate, proxy_candidate):
                    candidate = proxy_candidate
            except (HomeAssistantError, OSError, ValueError):
                pass
        try:
            current, context = await self._capture(phone, prepared.profile,
                                                   profile_digest=prepared.dependencies.profile)
            files = prepared.files
            if internet or local_file:
                source = {**phone, "provisioning_address": "internet"} if internet else _local_phone(self.entry, phone)
                try:
                    links = self._provisioning_links(source, prepared.profile)
                    if internet and not links["url"]:
                        _delivery_url(self.hass, self.entry, source, prepared.profile, "manual")
                except ValueError:
                    return None
                # Phones that store the next AutoP URL must stay on the same route.
                if any(context["provisioning"].get(k) != v for k, v in links.items()):
                    context["provisioning"].update(links)
                    files, _ = await self.hass.async_add_executor_job(
                        render_phone_bundle, prepared.profile, prepared.templates, context)
                    if links != self._provisioning_links(source, prepared.profile):
                        return None
                    current, _ = await self._capture(phone, prepared.profile,
                                                     profile_digest=prepared.dependencies.profile)
        except Exception:
            self.schedule({identity})
            return None
        if (not self.owned() or self.files.get(identity) is not prepared
                or physical_phone_records(self.entry).get(identity) != phone
                or current != prepared.dependencies or self.busy(phone)):
            self.schedule({identity})
            return None
        data = files.get(filename)
        if data is None:
            return None
        state = self.states.setdefault(identity, {})
        if managed and device_download:
            # Recheck DHCP and inventory after all awaits, before consuming
            # the one-time PnP grant or publishing a downloaded revision.
            if not self.sync.downloaded(phone, state, peer_host):
                return None
        elif candidate:
            # No direct-download grant. Only an authenticated registration
            # matching this host, handset model and MAC can finish the sync.
            self.sync.downloaded(phone, state, candidate)
        elif local_file and not self.sync.authorized_host(phone, peer_host):
            return None
        if phone.get("pnp_enrollment") and (not internet or device_download):
            from ..configuration.physical_phone import physical_phone_id, physical_phone_subentries

            record = next(item for item in physical_phone_subentries(self.entry) if physical_phone_id(item) == identity)
            # An empty marker also prevents falling back to the old volatile PnP binding.
            self.hass.config_entries.async_update_subentry(self.entry, record,
                data={**record.data, "pnp_enrollment": {}})
        if device_download:
            state.update(device_download_host=peer_host, device_download_revision=state.get("desired_revision"),
                         device_download_identity=phone_enrollment_identity(phone))
        state.update(state="error" if state.get("error") else "unassigned" if not phone["lines"] else "downloaded",
                     downloaded_revision=state.get("desired_revision"), last_download=time.time())
        if (internet_file and managed and not device_download and not candidate
                and phone.get("host") and len(phone["lines"]) == 1 and state.get("desired_revision")
                and self.sync.effective(phone).get("registered_revision") != state["desired_revision"]):
            # A tokenized HTTPS download may travel through another network.
            # Only the admin-selected SIP host may confirm it. Do not create
            # a LAN delivery receipt or trust the download's source address.
            self.sync.downloaded(phone, state, phone["host"], downloaded_at=state["last_download"])
        self.store.async_delay_save(lambda: self.states, 1)
        self._changed(identity)
        return data

    def contact_presentation(self, lease):
        """One registered handset owns both its image and connected-line policy."""
        if not self.owned() or not (self.catalog.sources or self.files):
            return frozenset()
        registrar = self.runtime.services.get("registrar")
        endpoint = self.runtime.endpoints.by_username(lease.account_username)
        if endpoint is None or not registrar or not registrar.enabled:
            return frozenset()
        for identity, phone in physical_phone_records(self.entry).items():
            if not phone.get("enabled", True) or not any(
                    line["endpoint_id"] == endpoint.endpoint_id for line in phone["lines"]):
                continue
            if phone.get("catalog_origin"):
                source = self.catalog.current_source(phone)
                if source is None or not (options := source.presentation.get(phone["profile_id"])):
                    continue
            else:
                # The verified public bundle can request the connected name.
                # It cannot opt into a private image format or BLF policy.
                prepared = self.files.get(identity)
                if (not prepared or prepared.profile["capabilities"].get("connected_pai") is not True
                        or prepared.dependencies.phone != _freeze(_render_inventory(phone))):
                    continue
                options = frozenset({"connected_pai"})
            state = self.states.get(identity, {})
            host = state.get("device_download_host")
            if not host or state.get("device_download_identity") != phone_enrollment_identity(phone):
                continue
            bindings = registrar.registered_contacts(endpoint.username)
            matches = [c for c in bindings if c.source_host == host]
            if (len(matches) == 1 and matches[0].contact_uri == lease.uri
                    and matches[0].capability_generation == lease.generation
                    and (self.sync.authorized_host(phone, host) or self.verified_display_before_dhcp(phone, bindings) is matches[0])):
                return options
        return frozenset()

    def paging_lease(self, identity, endpoint_id):
        """Return one verified current registration on the selected desk's first line."""
        from ...core.sip_contacts import ContactLease

        if not self.owned():
            return None
        phone = physical_phone_records(self.entry).get(identity)
        endpoint = self.runtime.endpoints.get(endpoint_id)
        registrar = self.runtime.services.get("registrar")
        if (not phone or not phone.get("enabled", True) or not phone.get("lines")
                or phone["lines"][0]["endpoint_id"] != endpoint_id or endpoint is None
                or not registrar or not registrar.enabled):
            return None
        prepared = self.files.get(identity)
        if phone.get("catalog_origin") and (prepared is None
                or prepared.dependencies.phone != _freeze(_render_inventory(phone))):
            return None
        state = self.states.get(identity, {})
        if (state.get("device_download_identity")
                and state["device_download_identity"] != phone_enrollment_identity(phone)):
            return None
        matches = self._device_contacts(phone, registrar.registered_contacts(endpoint.username))
        if len(matches) != 1:
            return None
        contact = matches[0]
        if state.get("apply_target_instance") and contact.instance_id != state["apply_target_instance"]:
            return None
        return ContactLease(endpoint.username, contact.contact_uri, contact.capability_generation)

    def _device_contacts(self, phone, contacts, *, require_dhcp=False):
        """Correlate an authenticated registration with this physical handset."""
        from ..configuration.phone_enrollment import phone_dhcp_host

        state = self.states.get(phone["phone_id"], {})
        prepared = self.files.get(phone["phone_id"])
        spec = sync_capability(phone, prepared.profile) if prepared else None
        if spec:
            host = self.sync.host(phone)
            if not self.sync.authorized_host(phone, host):
                return []
            confirmed = self.sync.effective(phone)
            if (not confirmed or confirmed.get("pending")
                    or confirmed.get("registered_revision") != state.get("desired_revision")):
                return []
            matches = [c for c in contacts if matches_handset(phone, spec, c, host)
                       and c.username == confirmed.get("current") and self.sync.confirmed_flow(confirmed, c)]
            return matches if len(matches) == 1 else []
        paired = state.get("apply_target_instance")
        if paired and not require_dhcp:
            matches = [contact for contact in contacts if contact.instance_id == paired]
            if matches:
                return matches
        source = state.get("device_download_host")
        if (not source or not contacts or state.get("device_download_identity") != phone_enrollment_identity(phone)
                or source != phone_dhcp_host(self.hass, phone, enrollment=True)):
            return []
        matches = [contact for contact in contacts if contact.source_host == source]
        return matches if len(matches) == 1 else []

    def public_state(self, identity, *, phone=None):
        if phone is None:
            phone = physical_phone_records(self.entry).get(identity)
        value = dict(self.states.get(identity, {}))
        value.pop("sync_binding", None)
        value.pop("managed_slots", None)
        value.pop("device_download_host", None)
        value.pop("device_download_identity", None)
        for key in ("error", "apply_error"):
            if key in value and not is_safe_phone_error(value[key]):
                value.pop(key)
        if phone is not None:
            registrar = self.runtime.services.get("registrar") if self.runtime.sip else None
            value["lines"] = []
            for line in phone["lines"]:
                endpoint = self.runtime.endpoints.get(line["endpoint_id"])
                contacts = registrar.registered_contacts(endpoint.username) if registrar and endpoint else ()
                value["lines"].append({"slot": line["slot"], "endpoint_id": line["endpoint_id"],
                    "account_registered": bool(contacts),
                    "device_registration_verified": bool(self._device_contacts(phone, contacts))})
        return value

    @callback
    def _changed(self, identity):
        self._sync_idle_retry()
        self.hass.bus.async_fire(PHONE_PROVISIONING_CHANGED, {"phone_id": identity})

    async def async_close(self, *, clear_assets=False):
        if self._closed:
            if clear_assets:
                await self.catalog.async_clear()
            return
        self._closed = True
        self.sync.close()
        self._sync_idle_retry()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        # An in-flight PnP preparation can still be unwinding a Store write.
        async with self._prepare_lock:
            if (store := getattr(self, "store", None)) is not None:
                await store.async_save(self.states)
        self.files.clear()
        self._quick_keys.clear()
        if self._remove_services is not None:
            self._remove_services()
            self._remove_services = None
        if clear_assets:
            await self.catalog.async_clear()
