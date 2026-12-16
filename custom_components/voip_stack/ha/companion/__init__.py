# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Experimental native phone client on the existing mobile_app registration."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from weakref import WeakKeyDictionary

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval

from .calls import CallView, Invitation
from .mobile import phones

_LOGGER = logging.getLogger(__name__)
DOMAIN = "companion_phone"


def _audio_factory():
    from .rtc import AudioPeer
    return AudioPeer


class PhoneManager:
    """One local invitation per opted-in handset, using its current HA server."""

    def __init__(self, hass):
        self.hass = hass
        self.calls = {}
        self.providers = {}
        self._phones = {}
        self._lab_call_ids = WeakKeyDictionary()
        self._audio = None
        self._unsubscribe = []
        self._poll = None

    @callback
    def start(self):
        self._unsubscribe.append(async_dispatcher_connect(
            self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._changed))
        self._unsubscribe.append(self.hass.bus.async_listen("device_registry_updated", self._device))
        self._unsubscribe.append(async_dispatcher_connect(
            self.hass, "companion_lab_availability", self._lab_changed))
        self.refresh()

    @callback
    def _changed(self, change, entry):
        if entry.domain == "mobile_app":
            self.refresh()

    @callback
    def _device(self, event):
        if self._phones:
            self.refresh()

    @callback
    def refresh(self, now=None):
        new = phones(self.hass)
        old, self._phones = self._phones, new
        # The local push subscription has no registry event. Watch only opted-in phones.
        if new and self._poll is None:
            self._poll = async_track_time_interval(self.hass, self.refresh, timedelta(seconds=5))
        elif not new and self._poll is not None:
            self._poll()
            self._poll = None
        for key in old.keys() | new.keys():
            if old.get(key) == new.get(key):
                continue
            before, after = old.get(key), new.get(key)
            if before and (not after or not self.matches(before)):
                for call in tuple(self.calls.values()):
                    if call.phone.device_id == key:
                        call.terminate()
                for provider in self.providers.values():
                    self.hass.async_create_task(provider.async_unbind(key), "companion-revoke")
            _LOGGER.debug("Mobile phone registration updated, local push available=%s", self.available(key))
            self.hass.bus.async_fire("companion_phone_availability",
                                     {"device_id": key, "available": self.available(key)})

    def matches(self, phone):
        other = self._phones.get(phone.device_id)
        return bool(other and other.registration == phone.registration and other.user_id == phone.user_id)

    @callback
    def _lab_changed(self, device_id):
        self.hass.bus.async_fire("companion_phone_availability",
                                 {"device_id": device_id, "available": self.available(device_id)})

    def _lab_phone(self, device_id):
        hub = self.hass.data.get("companion_lab")
        return hub.target(device_id, "calls.audio") if hub is not None else None

    def devices(self):
        devices = {key: item.name for key, item in self._phones.items()}
        if hub := self.hass.data.get("companion_lab"):
            devices.update((key, item.name) for key, item in hub.targets("calls.audio").items())
        return devices

    def user_id(self, device_id):
        phone = self._lab_phone(device_id) or self._phones.get(device_id)
        return phone.user_id if phone else None

    def available(self, device_id):
        if self._lab_phone(device_id) is not None:
            return True
        phone = self._phones.get(device_id)
        return bool(phone and phone.channel is not None)

    def register_provider(self, name, provider):
        if name in self.providers:
            raise RuntimeError("Phone provider already registered")
        self.providers[name] = provider

        def remove():
            if self.providers.get(name) is provider:
                del self.providers[name]

        return remove

    async def audio_factory(self):
        if self._audio is None:
            self._audio = await self.hass.async_add_executor_job(_audio_factory)
        return self._audio

    async def ring_device(self, device_id, caller, timeout, handler):
        self.refresh()
        if any(other.phone.device_id == device_id for other in self.calls.values()):
            return None
        if self._lab_phone(device_id) is not None:
            from .lab import CallParticipant

            participant = CallParticipant(self, handler)
            return participant.ring(self.hass.data["companion_lab"], device_id, caller,
                                    min(timeout or 90, 90), self._lab_call_ids)
        phone = self._phones.get(device_id)
        if not phone or phone.user_id != handler.user_id or phone.channel is None:
            return None
        call = Invitation(self, phone, caller, timeout, handler)
        self.calls[call.key] = call
        try:
            call.notify("ring")
            _LOGGER.debug("Sent a Local Push phone invitation")
        except Exception:
            await call.cancel()
            raise
        return call

    async def async_close(self):
        if self._poll is not None:
            self._poll()
            self._poll = None
        for unsub in self._unsubscribe:
            unsub()
        self._unsubscribe.clear()
        await asyncio.gather(*(call.end() for call in tuple(self.calls.values())))
        self._phones.clear()
        self.providers.clear()


def setup(hass):
    if DOMAIN in hass.data:
        return
    if not hass.data.get("voip_stack_companion_view"):
        hass.http.register_view(CallView)
        hass.data["voip_stack_companion_view"] = True
    owner = hass.data[DOMAIN] = PhoneManager(hass)
    owner.start()


async def shutdown(hass):
    owner = hass.data.get(DOMAIN)
    if isinstance(owner, PhoneManager):
        del hass.data[DOMAIN]
        await owner.async_close()
