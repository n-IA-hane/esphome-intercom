# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native HA persistence for still-valid UDP leases and temporary source blocks.

The registrar remains authoritative. This adapter restores only datagram
leases and block deadlines, never authentication attempts, TCP connections,
Digest nonces or capability-probe results.
"""

from __future__ import annotations

from dataclasses import asdict, fields
import hashlib
import hmac
import logging
import time

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from ...core import sip
from ...core.sip_gruu import GruuTokens
from ...drivers.sip.dialog_lease import DialogLease
from ...drivers.sip.event_methods import MAX_EVENT_USAGES
from ...drivers.sip.sip_registrar import SipRegistration

_LOGGER = logging.getLogger(__name__)


# Only scalar lease fields survive a listener restart. Never copy probe results.
_LEASE_FIELDS = tuple(field.name for field in fields(SipRegistration)
                      if field.name != "capabilities" and not field.name.startswith("capability_"))


class RegistrarLeaseStore:
    """Flush before signaling shutdown; coalesce ordinary Contact updates."""

    def __init__(self, hass, registrar, entry_id):
        self.registrar = registrar
        self.store = Store(hass, 1, f"voip_stack.registrar.{entry_id}", private=True, atomic_writes=True)
        self._dialogs: list[tuple[SipRegistration, DialogLease]] = []
        self._subscriptions = []
        self._closed = False

    @staticmethod
    def _stamp(account):
        return hashlib.sha256((account.username + "\0" + account.password).encode()).hexdigest()

    def snapshot(self, *, dialogs=None):
        rows = []
        now = time.time()
        for binding in self.registrar.registrations.values():
            account = self.registrar.accounts.get(binding.username.casefold())
            if (binding.transport.upper() != "UDP" or binding.expires_at <= now
                    or account is None or not account.enabled):
                continue
            row = {key: getattr(binding, key) for key in _LEASE_FIELDS}
            record = {"credential_stamp": self._stamp(account), "binding": row}
            if dialogs and (leases := dialogs.get(binding.capability_generation)):
                record["dialogs"] = [asdict(lease) for lease in leases]
            rows.append(record)
        tokens = self.registrar._gruu_tokens
        data = {"bindings": rows, "gruu_key": tokens.persistence_key.hex() if tokens is not None else ""}
        if blocks := self.registrar.active_source_blocks():
            epoch = time.time() - time.monotonic()
            data["source_blocks"] = {block.address: epoch + block.deadline for block in blocks}
        if repeated := self.registrar.repeated_sources():
            epoch = time.time() - time.monotonic()
            data["repeated_sources"] = {address: [repeats, epoch + until]
                                        for address, (repeats, until) in repeated.items()}
        if dialogs:
            data["dialog_restart"] = {"version": 1, "port": self.registrar.local_sip_port}
        return data

    def take_dialogs(self):
        """One successful listener startup can claim the consumed checkpoint."""
        rows, self._dialogs = self._dialogs, []
        return rows

    async def async_restore(self):
        data = await self.store.async_load()
        if isinstance(data, dict):
            blocks, repeated = data.get("source_blocks"), data.get("repeated_sources")
            self.registrar.restore_source_blocks(blocks if isinstance(blocks, dict) else {},
                                                 repeated if isinstance(repeated, dict) else {})
            key = data.get("gruu_key", "")
            if key:
                try:
                    self.registrar._gruu_tokens = GruuTokens(bytes.fromhex(key))
                except (TypeError, ValueError):
                    _LOGGER.warning("Stored SIP instance-routing key is invalid")
            restored = 0
            records = data.get("bindings", ())
            if not isinstance(records, (list, tuple)):
                _LOGGER.warning("Stored SIP leases are invalid")
                records = ()
            restart = data.get("dialog_restart")
            valid = (isinstance(restart, dict) and type(restart.get("version")) is int
                     and restart.get("version") == 1 and restart.get("port") == self.registrar.local_sip_port)
            pending = []
            for record in records:
                try:
                    values = {key: value for key, value in dict(record["binding"]).items() if key in _LEASE_FIELDS}
                    account = self.registrar.accounts.get(str(values["username"]).casefold())
                    if (account is None or not account.enabled
                            or not hmac.compare_digest(str(record.get("credential_stamp", "")), self._stamp(account))):
                        continue
                    binding = SipRegistration(**values)
                    sip.parse_sip_uri(binding.contact_uri)
                    if (binding.transport.upper() != "UDP" or binding.expires_at <= time.time()
                            or not 0 < binding.source_port <= 65535):
                        continue
                    identity = self.registrar._new_binding_key(self.registrar.registrations, account.username)
                    self.registrar.registrations[identity] = binding
                    restored += 1
                except (KeyError, TypeError, ValueError):
                    _LOGGER.warning("Ignoring an invalid stored SIP lease")
                    continue
                dialogs = record.get("dialogs")
                if valid and isinstance(dialogs, list):
                    for row in dialogs[:MAX_EVENT_USAGES - len(pending)]:
                        try:
                            pending.append((binding, DialogLease(**row)))
                        except TypeError:
                            continue
            if restored:
                _LOGGER.info("Restored %s unexpired SIP UDP registrations", restored)
            if "dialog_restart" in data:
                # The Store can log an I/O failure without raising it. Consume
                # and read back before allowing a single new NOTIFY sequence.
                plain = self.snapshot()
                try:
                    await self.store.async_save(plain)
                    if await self.store.async_load() == plain:
                        self._dialogs = pending
                    else:
                        _LOGGER.warning("Skipped BLF recovery after an unconfirmed registrar write")
                except (HomeAssistantError, OSError):
                    _LOGGER.warning("Skipped BLF recovery because the checkpoint could not be consumed")
        self._subscriptions = [
            self.registrar.subscribe_contact_changes(self._changed),
            self.registrar.subscribe_account_changes(self._changed),
            self.registrar.subscribe_source_blocks(self._changed),
        ]

    def _changed(self, _usernames=None):
        if not self._closed:
            self.store.async_delay_save(self.snapshot, 1.0)

    async def async_close(self, *, dialogs=None):
        if self._closed:
            return
        self._closed = True
        for remove in self._subscriptions:
            remove()
        self._subscriptions.clear()
        self._dialogs.clear()
        await self.store.async_save(self.snapshot(dialogs=dialogs))
