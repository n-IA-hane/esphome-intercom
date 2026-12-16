# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Associate opted-in Companion phones with their existing SIP accounts."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from homeassistant.auth import EVENT_USER_REMOVED, EVENT_USER_UPDATED
from homeassistant.core import callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED

from ..configuration.account_records import phone_endpoint_id, sip_account_subentries
from .authorization import POLICY_CONTROL, POLICY_READ, require_user_endpoint_permission


@dataclass(frozen=True, slots=True)
class ReceiverBinding:
    device_id: str
    user_id: str
    subentry_id: str


class CompanionProvider:
    """Map consent to immutable account subentries, never to a display name."""

    def __init__(self, owner):
        self.owner = owner
        self.hass = owner.hass
        self._users = {}
        self.manager = None
        self.active = set()
        self._unregister = None
        self._listeners = []

    @property
    def bindings(self):
        return tuple(ReceiverBinding(device_id, user_id, sub.subentry_id)
                     for sub in sip_account_subentries(self.owner.entry)
                     for device_id, user_id in sub.data.get("companion_receivers", {}).items())

    @callback
    def refresh_config(self):
        if self.bindings or self._users:
            self.hass.async_create_task(self._refresh(), "voip-companion-receivers")

    async def async_start(self):
        self._listeners = [
            self.hass.bus.async_listen(event, self._changed)
            for event in ("companion_phone_ready", "companion_phone_availability",
                          EVENT_USER_UPDATED, EVENT_USER_REMOVED, EVENT_ENTITY_REGISTRY_UPDATED)
        ]
        await self._refresh()

    @callback
    def _changed(self, event):
        if event.event_type in (EVENT_USER_UPDATED, EVENT_USER_REMOVED):
            if event.data.get("user_id") not in self._users:
                return
        elif event.event_type == EVENT_ENTITY_REGISTRY_UPDATED:
            if not self._users:
                return
        self.hass.async_create_task(self._refresh(), "voip-companion-receivers")

    async def _refresh(self):
        async with self.owner._lock:
            if not self.owner._owned():
                return
            manager = self.hass.data.get("companion_phone")
            if manager is not self.manager:
                if self._unregister is not None:
                    self._unregister()
                self.manager = manager
                self._unregister = manager.register_provider("voip_stack", self) if manager else None
            self._users = {key: await self.hass.auth.async_get_user(key)
                           for key in {row.user_id for row in self.bindings}}
            self.owner._reindex()
        await self._revoke_stale()

    def _account(self, subentry_id):
        sub = self.owner.entry.subentries.get(subentry_id)
        if sub is None:
            return None
        return self.owner.runtime.endpoints.get(phone_endpoint_id(sub))

    def _allowed(self, user, endpoint):
        if endpoint is None or not endpoint.supports_ha_client or user is None:
            return False
        try:
            for policy in (POLICY_READ, POLICY_CONTROL):
                require_user_endpoint_permission(self.hass, user, endpoint, policy)
        except Unauthorized:
            return False
        return True

    async def accounts(self, user_id):
        user = await self.hass.auth.async_get_user(user_id)
        return [{"account_id": endpoint.endpoint_id, "name": endpoint.name}
                for sub in sip_account_subentries(self.owner.entry)
                if self._allowed(user, endpoint := self._account(sub.subentry_id))]

    def binding(self, device_id):
        return [account.endpoint_id for row in self.bindings if row.device_id == device_id
                and (account := self._account(row.subentry_id)) is not None]

    async def async_bind(self, device_id, user_id, account_id):
        async with self.owner._lock:
            user = await self.hass.auth.async_get_user(user_id)
            subentry = next((sub for sub in sip_account_subentries(self.owner.entry)
                             if phone_endpoint_id(sub) == account_id), None)
            if (not self.owner._owned() or self.manager is None or not device_id or not user_id
                    or self.manager.user_id(device_id) != user_id or subentry is None
                    or not self._allowed(user, self._account(subentry.subentry_id))):
                raise Unauthorized(user_id=user_id)
            self._users[user_id] = user
            for sub in sip_account_subentries(self.owner.entry):
                selected = dict(sub.data.get("companion_receivers", {}))
                if sub is subentry:
                    selected[device_id] = user_id
                elif device_id in selected and selected[device_id] != user_id:
                    selected.pop(device_id)
                self._save_selection(sub, selected)
            self.owner._reindex()
        await self._revoke_stale()

    async def async_unbind(self, device_id, account_id=None):
        async with self.owner._lock:
            if not self.owner._owned():
                return
            for sub in sip_account_subentries(self.owner.entry):
                if account_id is None or phone_endpoint_id(sub) == account_id:
                    selected = dict(sub.data.get("companion_receivers", {}))
                    selected.pop(device_id, None)
                    self._save_selection(sub, selected)
            self.owner._reindex()
        await self._revoke_stale()

    def _save_selection(self, subentry, selected):
        if selected == subentry.data.get("companion_receivers", {}):
            return
        data = dict(subentry.data)
        if selected:
            data["companion_receivers"] = selected
        else:
            data.pop("companion_receivers", None)
        self.hass.config_entries.async_update_subentry(self.owner.entry, subentry, data=data)

    def form_devices(self):
        if self.manager is None:
            return {}
        return {key: (name, user_id) for key, name in self.manager.devices().items()
                if (user_id := self.manager.user_id(key))}

    def current(self, row, endpoint_id, *, require_push=True):
        sub = self.owner.entry.subentries.get(row.subentry_id)
        account = self._account(row.subentry_id)
        return (self.owner._owned() and self.manager is not None and sub is not None
                and sub.data.get("companion_receivers", {}).get(row.device_id) == row.user_id
                and self.manager is self.hass.data.get("companion_phone")
                and self.manager.user_id(row.device_id) == row.user_id
                and (not require_push or self.manager.available(row.device_id))
                and account is not None and account.endpoint_id == endpoint_id
                and self._allowed(self._users.get(row.user_id), account))

    def references(self):
        for row in self.bindings:
            if (account := self._account(row.subentry_id)) is not None:
                yield account, {"source": "companion_phone", "enabled": self.current(row, account.endpoint_id)}

    def offers(self, endpoint, member):
        from ...drivers.ws.dial import BrowserLeg
        from ..media.companion_receiver import CompanionReceiver

        for row in self.bindings:
            if self.current(row, endpoint.endpoint_id):
                receiver = CompanionReceiver(self, row, endpoint)
                yield BrowserLeg(member, endpoint.endpoint_id, endpoint.name, endpoint.device_id,
                    media_client_id=receiver.client_id, receiver=receiver)

    async def _revoke_stale(self):
        await asyncio.gather(*(receiver.async_hangup() for receiver in tuple(self.active)
                               if not receiver.current()))

    async def async_close(self):
        for remove in self._listeners:
            remove()
        self._listeners.clear()
        if self._unregister is not None:
            self._unregister()
            self._unregister = None
        self.manager = None
        await self._revoke_stale()
