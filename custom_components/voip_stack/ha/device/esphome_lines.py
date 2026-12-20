# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Reconcile additional SIP registrations on the verified ESPHome connection."""

import asyncio
from datetime import timedelta
import logging

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from ..configuration.account_records import phone_endpoint_id
from ..configuration.const import ESP_LINES_UPDATED
from ..configuration.esphome_binding import MULTILINE_ACTIONS, verified_handset
from ..configuration.managed_phones import (
    CONF_ESPHOME_ENROLLMENTS, EXTRA_LINE, EXTRA_LINE_IDS, MANAGED_ACCOUNT_ID, ManagedPhone,
    additional_accounts, managed_account_subentries,
)
from ..runtime.esphome_inventory import connected, runtime_for_entry
from .esphome_native import ProvisioningActions

_LOGGER = logging.getLogger(__name__)


class HandsetLines:
    """One bounded read per phone, including manually configured third-party lines."""

    def __init__(self, owner):
        self.owner = owner
        self.inventory = {}
        self.capacity = {}
        self._unsubscribe = None
        self._pending = set()
        self._settling = set()
        self._applying = {}
        self.observed = {}
        self._rescan = None

    def close(self):
        if self._rescan:
            self._rescan()
            self._rescan = None
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None

    def applying(self, device_id, line_id):
        return (device_id, line_id) in self._applying

    def changed(self, device_id, line_id, command, data):
        """One readback per handset after a batch and one after queued SIP work."""
        if line_id != MANAGED_ACCOUNT_ID:
            if command == "set_account":
                self._applying[device_id, line_id] = (data["username"], data["registrar"])
            elif command == "reset_account":
                self._applying[device_id, line_id] = None
        self._pending.add(device_id)
        self._settling.add(device_id)
        if self._rescan is None:
            self._rescan = async_call_later(self.owner.hass, 2, self._settled)

    async def _settled(self, _now):
        self._rescan = None
        ids, self._settling = self._settling, set()
        if self.owner._owned():
            await self.owner.async_read_lines(*ids)
        for key in tuple(self._applying):
            if key[0] in ids and key[0] not in self._settling:
                self._applying.pop(key, None)

    @callback
    def _publish(self, device_id, lines, capacity=0):
        # A read on the same connection can overtake the SIP worker by a
        # few milliseconds. Never replay an update just because it is queued.
        if self._applying and lines is not None:
            reported = {row["id"]: (row["username"], row["registrar"]) for row in lines}
            for line_id in EXTRA_LINE_IDS:
                key = device_id, line_id
                if key in self._applying and self._applying[key] == reported.get(line_id):
                    del self._applying[key]
        if self.inventory.get(device_id) == lines and self.capacity.get(device_id) == capacity:
            return
        previous = {row["id"]: row["state"] for row in self.inventory.get(device_id) or ()}
        for row in lines or ():
            line_id = row["id"]
            if row["state"] == "connected" and previous.get(line_id) == "disconnected":
                key = device_id if line_id == MANAGED_ACCOUNT_ID else (device_id, line_id)
                _, sent = self.owner._delivered.get(key, (None, {}))
                if sent.pop("unregister_account", None) is not None:
                    # An independently restarted registration must respect a
                    # disabled account even when the API connection survived.
                    self.owner.schedule()
        if lines == () and not capacity:
            self.inventory.pop(device_id, None)
        else:
            self.inventory[device_id] = lines
        if capacity:
            self.capacity[device_id] = capacity
        else:
            self.capacity.pop(device_id, None)
        async_dispatcher_send(self.owner.hass, ESP_LINES_UPDATED, self.owner.entry.entry_id, device_id, lines)

    async def read(self, device_id):
        owner = self.owner
        receipt = owner.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}).get(device_id)
        if not owner._owned():
            return None
        # Reporting manual lines only needs a verified read action. Sending
        # managed credentials separately requires the complete handset API.
        if not receipt and device_id not in self.observed:
            return None
        identity = receipt or {"origin_entry_id": self.observed[device_id]}
        candidate = verified_handset(owner.hass, device_id, identity,
                                     required={"register_account", "start_call_on_line"})
        if candidate is None:
            if device_id in self.inventory or device_id in self.capacity:
                self._publish(device_id, None)
            return None
        device, origin, _, mac = candidate
        native = runtime_for_entry(origin)
        if not connected(native):
            if device_id in self.inventory:
                self._publish(device_id, None)
            return None
        session = ProvisioningActions.capture(native)
        if "get_sip_accounts" not in session.by_name():
            if device_id in self.inventory:
                self._publish(device_id, ())
            return None
        try:
            capacity, lines = await session.read_lines()
        except Exception as error:
            if owner._owned():
                self._publish(device_id, None)
                _LOGGER.debug("Could not read ESPHome lines (%s)", type(error).__name__)
            return None
        if (not owner._owned() or not session.current(origin)
                or dr.async_get(owner.hass).async_get(device_id) is not device
                or owner.hass.config_entries.async_get_entry(origin.entry_id) is not origin
                or owner.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}).get(device_id) != receipt):
            if owner._owned():
                self._publish(device_id, None)
            return None
        self._publish(device_id, lines, capacity)
        if self._unsubscribe is None:
            # A registration on a different PBX never emits a local registrar event.
            self._unsubscribe = async_track_time_interval(owner.hass, self._refresh, timedelta(seconds=30))
        return session, origin, mac, lines

    async def _refresh(self, _now):
        if self.owner._owned() and not self.owner._lock.locked():
            await self.owner.async_read_lines()
        if not self.inventory and not self._pending:
            self.close()

    async def sync(self, revision):
        owner = self.owner
        receipts = owner.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {})
        for device_id, origin_id in list(self.observed.items()):
            if (device_id in receipts or device_id in owner._removed_devices or origin_id in owner._removed_origins
                    or owner.hass.config_entries.async_get_entry(origin_id) is None):
                del self.observed[device_id]
        for old_id in (self.inventory.keys() | self.capacity.keys() | owner._removed_devices) - receipts.keys() - self.observed.keys():
            self._publish(old_id, ())
            self.inventory.pop(old_id, None)
        for row in list(owner.entry.subentries.values()):
            if row.subentry_type != "phone" or not (link := row.data.get(EXTRA_LINE)):
                continue
            if (link["device_id"] not in receipts or link["origin_entry_id"] in owner._removed_origins
                    or link["device_id"] in owner._removed_devices):
                # Deleting the hardware must not delete an independently created SIP account.
                owner.hass.config_entries.async_update_subentry(owner.entry, row,
                    data={k: v for k, v in row.data.items() if k != EXTRA_LINE})
                owner._delivered.pop((link["device_id"], link["id"]), None)
        # A handset that stops responding must not delay every other
        # handset by another request timeout. Only the reads run in parallel.
        ids = tuple(receipts.keys() | self.observed.keys())
        results = await asyncio.gather(*(self.read(device_id) for device_id in ids))
        for device_id, result in zip(ids, results, strict=True):
            if device_id not in receipts or result is None or receipts[device_id].get("release_mac"):
                continue
            try:
                await self._sync_handset(device_id, result, revision)
            except Exception as error:
                # A third-party native RPC error may contain the credentials.
                _LOGGER.warning("ESPHome line update failed for %s (%s)", device_id, type(error).__name__)
        if owner._owned() and owner._revision == revision:
            pending, self._pending = self._pending, set()
            await asyncio.gather(*(self.read(identity) for identity in pending))

    async def _sync_handset(self, device_id, result, revision):
        owner = self.owner
        session, origin, mac, lines = result
        if (not owner._owned() or revision != owner._revision
                or not MULTILINE_ACTIONS <= session.by_name().keys()):
            return
        primary = managed_account_subentries(owner.entry).get(device_id)
        if primary and (primary.data.get("origin_entry_id"), primary.data.get("mac")) != (origin.entry_id, mac):
            return
        wanted = additional_accounts(owner.entry, device_id)
        if any((row.data[EXTRA_LINE]["origin_entry_id"], row.data[EXTRA_LINE]["mac"]) != (origin.entry_id, mac)
               for row in wanted.values()):
            return
        actual = {line["id"]: line for line in lines}
        # Remember only the slots written by this entry. On removal (also
        # while unloaded) a matching line ID alone cannot authorize a reset.
        receipts = owner.entry.data[CONF_ESPHOME_ENROLLMENTS]
        receipt = receipts[device_id]
        previous = receipt.get("line_macs", {})
        owned = {key: value for key, value in previous.items()
                 if key in actual or key in wanted or self.applying(device_id, key)}
        # SIP establishes each new line asynchronously. Reserve its seat now
        # while the rest of the batch still sees the same initial snapshot.
        occupied = {MANAGED_ACCOUNT_ID, *actual}
        for line_id in EXTRA_LINE_IDS:
            if not owner._owned() or revision != owner._revision or not session.current(origin):
                return
            key = (device_id, line_id)
            row = wanted.get(line_id)
            if row is None:
                owner._delivered.pop(key, None)
                # Detaching before a queued set has appeared must cancel it
                # too. A reset already in the worker needs no duplicate.
                resetting = key in self._applying and self._applying[key] is None
                if owned.get(line_id) == mac and not resetting:
                    await owner._reset_released_line(device_id, origin, mac, line_id)
                continue
            if line_id in actual and owned.get(line_id) != mac:
                # A disabled assignment can reserve a slot without having
                # supplied credentials. It does not own another client's line.
                continue
            phone = ManagedPhone(device_id=device_id, origin_entry_id=origin.entry_id, mac=mac,
                endpoint_id=phone_endpoint_id(row), username=row.data["username"], password=row.data["password"],
                api_host=str(origin.data.get("host") or ""), active=bool(row.data.get("enabled", True)))
            if line_id not in actual:
                if not phone.active or len(occupied) >= self.capacity[device_id]:
                    continue
                occupied.add(line_id)
            if not await owner._deliver(phone, runtime_for_entry(origin), line_id=line_id):
                return
            if phone.active:
                owned[line_id] = mac
        if owned != previous and owner._owned() and owner._revision == revision:
            updated = dict(receipt)
            if owned:
                updated["line_macs"] = owned
            else:
                updated.pop("line_macs", None)
            owner.hass.config_entries.async_update_entry(owner.entry, data={
                **owner.entry.data, CONF_ESPHOME_ENROLLMENTS: {**receipts, device_id: updated}})
