# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Private, bounded history of SIP text accepted by this PBX or a local client."""

from __future__ import annotations

import asyncio
import logging
import time
from uuid import uuid4

from homeassistant.helpers.storage import Store

from ..configuration.account_records import phone_subentry_by_endpoint_id, phone_subentries
from ..configuration.entry import config_entry
from ..runtime.entry import runtime_data
from ...pbx.account.endpoint_registry import EndpointAmbiguousError

_LOGGER = logging.getLogger(__name__)
_HISTORY_LIMIT = 200
_MAX_BYTES = 4096


def owner_id(entry, endpoint):
    """Use the subentry identity so a reused extension cannot inherit old texts."""
    if entry is None or endpoint is None:
        return None
    row = phone_subentry_by_endpoint_id(entry, endpoint.endpoint_id)
    return row.subentry_id if row is not None else None


class MessageHistory:
    def __init__(self, hass, entry):
        self.entry = entry
        self.store = Store(hass, 1, f"voip_stack.messages.{entry.entry_id}", private=True, atomic_writes=True)
        self.lock = asyncio.Lock()
        self.rows = None
        self.pending = set()

    async def close(self):
        if self.pending:
            await asyncio.gather(*tuple(self.pending), return_exceptions=True)

    async def _load(self):
        if self.rows is None:
            data = await self.store.async_load()
            self.rows = data or {}
        return self.rows

    async def for_owner(self, key):
        async with self.lock:
            data = await self._load()
            return data.get(key, {})

    async def append(self, deliveries, text):
        if not deliveries or not text.strip() or len(text.encode("utf-8")) > _MAX_BYTES:
            return
        try:
            async with self.lock:
                current = await self._load()
                valid = {row.subentry_id for row in phone_subentries(self.entry)}
                updated = {key: value for key, value in current.items() if key in valid}
                when = time.time()
                for key, direction, peer in deliveries:
                    if key not in valid:
                        continue
                    folders = dict(updated.get(key, {}))
                    row = {"id": uuid4().hex, "time": when, "peer": peer[:128], "text": text}
                    folders[direction] = [row, *folders.get(direction, [])[:_HISTORY_LIMIT - 1]]
                    updated[key] = folders
                if updated != current:
                    await self.store.async_save(updated)
                    self.rows = updated
        except Exception:
            # Delivery already happened. Never include a private message in diagnostics.
            _LOGGER.error("Could not save SIP message history")


def history(hass, runtime, entry):
    store = runtime.services.get("message_history")
    if store is None:
        store = MessageHistory(hass, entry)
        runtime.services.adopt("message_history", store, closer=store.close)
    return store


def record_incoming(hass, sender, recipient, text):
    """Use the authenticated sender and a uniquely resolved local destination."""
    runtime = runtime_data(hass)
    if runtime is None:
        return
    entry = config_entry(hass)
    if entry is None:
        return
    accounts = runtime.endpoints
    source = accounts.by_username(sender)
    try:
        target = accounts.by_username(recipient) or accounts.by_extension(recipient)
    except EndpointAmbiguousError:
        target = None
    deliveries = []
    if key := owner_id(entry, source):
        deliveries.append((key, "sent", target.name if target else recipient))
    if key := owner_id(entry, target):
        deliveries.append((key, "received", source.name if source else sender))
    if not deliveries:
        return
    store = history(hass, runtime, entry)
    task = hass.async_create_task(store.append(deliveries, text), "Save VoIP message")
    store.pending.add(task)
    task.add_done_callback(store.pending.discard)
