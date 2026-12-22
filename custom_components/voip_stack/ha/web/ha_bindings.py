# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Declared HA clients from dashboards, popup opt-ins and saved SIP accounts."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import re

from homeassistant.core import callback
from homeassistant.const import EVENT_COMPONENT_LOADED
from homeassistant.helpers.storage import Store

from ...pbx.account.endpoint_registry import EndpointLookup, EndpointRegistryEventType
from .companion_provider import CompanionProvider
from .lovelace_adapter import async_dashboard_declarations

_BINDING_ID = re.compile(r"[A-Za-z0-9._~-]{16,128}")




class HaCardBindings:
    """One persistent configuration index, never browser presence or call state."""

    def __init__(self, hass, entry, runtime, on_change):
        self.hass, self.entry, self.runtime, self.on_change = hass, entry, runtime, on_change
        self._store = Store(hass, 1, f"voip_stack.ha_bindings.{entry.entry_id}", atomic_writes=True)
        self._dashboards, self._popups, self._index = {}, {}, {}
        self._lock = asyncio.Lock()
        self._unsubscribers = []
        self._task = None
        self._requested = False
        self._closed = False
        self.companion = CompanionProvider(self)

    def _owned(self):
        return not self._closed and self.runtime.ha_bindings is self

    async def async_start(self):
        saved = await self._store.async_load()
        if not self._owned():
            return
        if isinstance(saved, dict):
            self._dashboards = {key: value for key, value in saved.get("dashboards", {}).items()
                                if isinstance(key, str) and isinstance(value, list)}
            self._popups = {key: value for key, value in saved.get("popups", {}).items()
                            if isinstance(key, str) and isinstance(value, dict)}
        await self.companion.async_start()
        self._unsubscribers.append(self.hass.bus.async_listen("lovelace_updated", self._schedule))
        self._unsubscribers.append(self.hass.bus.async_listen(EVENT_COMPONENT_LOADED, self._component_loaded))
        self._unsubscribers.append(self.runtime.endpoints.subscribe(self._endpoint_changed))
        await self._async_reload(force=False)

    @callback
    def _endpoint_changed(self, event):
        previous, endpoint = event.previous, event.endpoint
        if event.event_type is EndpointRegistryEventType.UPDATED and previous is not None and (
            previous.endpoint_id, previous.kind, previous.ha_device_id
        ) == (endpoint.endpoint_id, endpoint.kind, endpoint.ha_device_id):
            return
        self._reindex()

    @callback
    def refresh_config(self):
        """Rebuild declared associations only when their configuration changes."""
        self.companion.refresh_config()
        self._reindex()

    @callback
    def _component_loaded(self, event):
        if event.data.get("component") == "lovelace":
            self._schedule()

    @callback
    def _schedule(self, event=None):
        if not self._owned():
            return
        self._requested = True
        if self._task is None or self._task.done():
            self._task = self.hass.async_create_task(self._reload_requested(), "voip-ha-card-bindings")

    async def _reload_requested(self):
        while self._requested and self._owned():
            self._requested = False
            await self._async_reload(force=False)

    async def async_reload(self):
        """Explicit admin reload also refreshes cached YAML, without a watcher."""
        await self._async_reload(force=True)

    async def _async_reload(self, *, force):
        async with self._lock:
            if not self._owned():
                return
            current = await async_dashboard_declarations(self.hass, self._dashboards, force=force)
            if not self._owned():
                return
            if current is not None and current != self._dashboards:
                await self._save(current, self._popups)
                self._dashboards = current
            self._reindex()

    async def _save(self, dashboards, popups):
        await self._store.async_save({"dashboards": dashboards, "popups": popups})

    def _resolve(self, selector):
        registry = self.runtime.endpoints
        endpoint = registry.resolve(selector["device_id"], namespace=EndpointLookup.DEVICE_ID) if selector.get("device_id") else None
        if selector.get("endpoint_id"):
            from ..configuration.account_references import resolve_ha_endpoint
            explicit = resolve_ha_endpoint(registry, selector["endpoint_id"], entry=self.entry)
            if selector.get("device_id") and (endpoint is None or explicit != endpoint):
                return None
            endpoint = explicit
        if endpoint is None and not selector.get("device_id") and not selector.get("endpoint_id"):
            # Do not call the sole-HA-bound fallback here: that fallback queries
            # this owner, creating a cycle for an implicit card declaration.
            preferred = getattr(self.entry, "data", {}).get("preferred_phone_device_id") or getattr(
                self.runtime, "preferred_phone_device_id", "")
            from ..configuration.account_references import resolve_ha_endpoint
            endpoint = (registry.resolve(preferred, namespace=EndpointLookup.DEVICE_ID)
                        or resolve_ha_endpoint(registry, "default", entry=self.entry))
        return endpoint if endpoint is not None and str(endpoint.kind) in {"browser", "sip_account"} else None

    def _references(self):
        result = {}
        implicit = []
        def add(endpoint, row):
            if endpoint is not None:
                result.setdefault(endpoint.endpoint_id, []).append(row)
        for url, rows in self._dashboards.items():
            for row in rows:
                reference = {"source": "dashboard", "reference": f"dashboard:{url}{row['reference']}", "enabled": True}
                endpoint = self._resolve(row)
                if endpoint is None and not row.get("device_id") and not row.get("endpoint_id"):
                    implicit.append(reference)
                else:
                    add(endpoint, reference)
        for value in self._popups.values():
            add(self._resolve(value), {"source": "popup", "reference": f"popup:{value['user_id']}:{value['binding_id']}",
                "enabled": value.get("enabled") is True})
        from ..configuration.account_records import phone_endpoint_id, phone_subentries
        for subentry in phone_subentries(self.entry):
            data = subentry.data
            endpoint = self.runtime.endpoints.get(phone_endpoint_id(subentry))
            for row in data.get("ha_bindings", ()):
                if isinstance(row, dict) and row.get("source") == "migration":
                    # The enclosing account already identifies the old HA receiver.
                    add(endpoint, {"source": "migration", "enabled": row.get("enabled", True) is True})
        candidates = [identity for identity, rows in result.items() if any(row["enabled"] for row in rows)]
        if len(candidates) == 1:
            for row in implicit:
                add(self.runtime.endpoints.get(candidates[0]), row)
        # A native receiver never chooses the implicit account of a card.
        for endpoint, row in self.companion.references():
            add(endpoint, row)
        return {identity: tuple(sorted(rows, key=lambda row: (row["source"], row.get("reference", ""))))
                for identity, rows in result.items()}

    def _reindex(self):
        if not self._owned():
            return
        current = self._references()
        changed = frozenset(identity for identity in current.keys() | self._index.keys()
                            if current.get(identity) != self._index.get(identity))
        self._index = current
        if changed:
            self.on_change(changed)

    def has_binding(self, endpoint_id):
        return any(row["enabled"] for row in self.references(endpoint_id))

    def has_card_binding(self, endpoint_id):
        return any(row["enabled"] and row["source"] != "companion_phone"
                   for row in self.references(endpoint_id))

    def has_receiver_binding(self, endpoint_id):
        return any(row["enabled"] and row["source"] in {"popup", "companion_phone"}
                   for row in self.references(endpoint_id))

    def has_popup_binding(self, endpoint_id):
        """An enabled popup is a durable receiver, independently of its live page."""
        return any(row["source"] == "popup" and row["enabled"]
                   for row in self.references(endpoint_id))

    def references(self, endpoint_id):
        return tuple(dict(row) for row in self._index.get(str(endpoint_id), ())) if self._owned() else ()

    def popup_binding(self, user_id, binding_id):
        value = self._popups.get(f"{user_id}:{binding_id}")
        return deepcopy(value) if value is not None else None

    async def async_forget_accounts(self, endpoint_ids: set[str]) -> None:
        """Revoke saved popup consent before another account can reuse a login."""
        async with self._lock:
            if not self._owned():
                return
            popups = {key: value for key, value in self._popups.items()
                      if value.get("endpoint_id") not in endpoint_ids}
            if popups != self._popups:
                await self._save(self._dashboards, popups)
                self._popups = popups
                self._reindex()

    async def async_set_popup_binding(self, user_id, binding_id, endpoint_id, enabled):
        """Persist an explicitly authorized browser choice; WS owns authorization."""
        if (not isinstance(user_id, str) or not user_id or len(user_id) > 128
                or not isinstance(binding_id, str) or not _BINDING_ID.fullmatch(binding_id)
                or not isinstance(endpoint_id, str) or not isinstance(enabled, bool)):
            raise ValueError("invalid_popup_binding")
        async with self._lock:
            if not self._owned():
                raise ValueError("ha_bindings_unavailable")
            previous = self.popup_binding(user_id, binding_id)
            if enabled and self._resolve({"endpoint_id": endpoint_id}) is None:
                raise ValueError("unknown_ha_account")
            value = {"user_id": user_id, "binding_id": binding_id,
                     "endpoint_id": endpoint_id or (previous or {}).get("endpoint_id", ""), "enabled": enabled}
            if value != previous:
                popups = {**self._popups, f"{user_id}:{binding_id}": value}
                await self._save(self._dashboards, popups)
                if not self._owned():
                    raise ValueError("ha_bindings_unavailable")
                self._popups = popups
                self._reindex()
            return deepcopy(value)

    async def async_close(self):
        if self._closed:
            return
        self._closed = True
        await self.companion.async_close()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        async with self._lock:
            await self._save(self._dashboards, self._popups)
