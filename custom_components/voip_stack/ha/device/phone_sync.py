# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind a handset's provisioning lifecycle to a single authenticated LAN contact."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import hmac
import json
from ipaddress import ip_address
import re
import time

from homeassistant.exceptions import HomeAssistantError

from ..configuration.phone_enrollment import phone_dhcp_host, phone_enrollment_identity
from ..configuration.physical_phone import physical_phone_records, sync_capability
from .physical_phone_enrollment import async_same_phone_lan

_RECOVERY_WINDOW = 3600


def desk_name(phone):
    return "desk-" + hashlib.sha256(phone["phone_id"].encode()).hexdigest()[:16]


def desk_password(phone):
    # Domain-separated credential tied to the existing random per-device secret.
    # Rotation invalidates the registration; no second secret store is needed.
    return hmac.digest(phone["provisioning_token"].encode(),
                       ("phone-standby-v1:" + desk_name(phone)).encode(), "sha256").hex()[:32]


def private_address(host):
    try:
        addr = ip_address(host)
    except ValueError:
        return False
    return (addr.version == 4 and addr.is_private and not addr.is_loopback and not addr.is_link_local
            and not addr.is_multicast and not addr.is_unspecified)


def matches_handset(phone, spec, contact, host):
    if not host or contact.source_host != host or contact.transport.upper() not in ("UDP", "TCP", "TLS"):
        return False
    ua = contact.user_agent.casefold()
    if not ua.startswith(spec["user_agent"].casefold() + " "):
        return False
    if not any(model.casefold() in ua.split() for model in spec["models"]):
        return False
    macs = re.findall(r"(?<![a-f0-9])(?:[a-f0-9]{2}[:-]?){5}[a-f0-9]{2}(?![a-f0-9])", ua)
    return {re.sub("[:-]", "", mac) for mac in macs} == {phone["mac"]}


def _flow_id(contact):
    """Keep enough evidence for exact retirement without persisting SIP URIs."""
    return hashlib.sha256(json.dumps(contact.flow_key).encode()).hexdigest()


def _same_line_inputs(previous, current):
    """Compare the original render inputs, including the account generation."""
    def without_keys(rows):
        return tuple((key, without_keys(value) if key == "retired" else value)
                     for key, value in rows if key not in {"keys", "quick_keys"})

    def line_inputs(inputs):
        return replace(inputs, phone=without_keys(inputs.phone), context=without_keys(inputs.context),
                       footprint=without_keys(inputs.footprint))

    return previous == current or line_inputs(previous) == line_inputs(current)


class PhoneSync:
    """Track effective vs desired ownership. Never assume a NOTIFY changes a line."""

    def __init__(self, owner):
        self.owner = owner
        self.desks = {}
        self._verified = {}

    def forget(self, identity):
        self._verified.pop(identity, None)
        old = self.desks.pop(identity, None)
        if old:
            old[0].remove_desk(old[1])

    def close(self):
        self._verified.clear()
        for identity in tuple(self.desks):
            self.forget(identity)

    def effective(self, phone):
        saved = self.owner.states.get(phone["phone_id"], {}).get("sync_binding") or {}
        if (saved.get("identity") == phone_enrollment_identity(phone)
                and (not phone.get("host") or saved.get("host") == phone["host"])):
            return saved
        return {}

    def host(self, phone):
        return phone.get("host") or self.effective(phone).get("host", "")

    def candidate(self, phone):
        return self.effective(phone).get("pending_host") or self.host(phone)

    def dhcp_matches(self, phone, host):
        """Check the device and the address both ways, independent of vendor detection."""
        return bool(host and phone_dhcp_host(self.owner.hass, phone, require_model=False) == host)

    def authorized_host(self, phone, host):
        return self.unique(phone, host) and (
            host == phone["host"] if phone.get("host") else self.dhcp_matches(phone, host))

    def unique(self, phone, host):
        if not private_address(host):
            return False
        for other in physical_phone_records(self.owner.entry).values():
            if other["phone_id"] == phone["phone_id"] or not other.get("enabled", True):
                continue
            if other.get("host") == host or other.get("mac") == phone.get("mac"):
                return False
            # A remembered address is not a reservation. Two DHCP leases
            # can exchange addresses while both handsets are offline.
            if (not other.get("host") and host in (self.host(other), self.candidate(other))
                    and self.dhcp_matches(other, host)):
                return False
        return True

    def destination(self, phone):
        if not phone["lines"]:
            return desk_name(phone)
        endpoint = self.owner.runtime.endpoints.get(phone["lines"][0]["endpoint_id"])
        return endpoint.username if endpoint is not None else ""

    def changed(self, phone, usernames):
        if not phone.get("catalog_origin"):
            return False
        saved = self.effective(phone)
        destination = self.destination(phone) if phone["lines"] else None
        return any(user and user.casefold() in usernames
                   for user in (saved.get("current"), saved.get("pending"), destination, desk_name(phone)))

    def busy(self, phone):
        old = self.effective(phone).get("endpoint") if phone.get("catalog_origin") else None
        endpoint = self.owner.runtime.endpoints.get(old) if old else None
        return bool(endpoint and endpoint.active_call_id)

    def reconcile(self, phone, profile):
        identity = phone["phone_id"]
        registrar = self.owner.runtime.services.get("registrar")
        host = self.candidate(phone)
        if not sync_capability(phone, profile) or not registrar or not registrar.enabled:
            self.forget(identity)
            return
        saved = self.effective(phone)
        if not self.authorized_host(phone, host):
            # A lease can change after the GET. Never promote that candidate
            # from a later registration, even if its old IP reappears.
            if saved.get("pending"):
                for key in ("pending", "pending_endpoint", "pending_host", "downloaded_at"):
                    saved.pop(key, None)
                saved["revision"] = saved.get("registered_revision")
                self.owner.store.async_delay_save(lambda: self.owner.states, 1)
            self.forget(identity)
            return
        self._update_desk(phone, saved, registrar, host)

    def _update_desk(self, phone, saved, registrar, host):
        """Publish the standby identity in the same turn that verified its address."""
        identity = phone["phone_id"]
        name = desk_name(phone)
        if not phone["lines"] or name in (saved.get("current"), saved.get("pending")):
            if identity in self.desks and self.desks[identity][0] is not registrar:
                self.forget(identity)
            registrar.provision_desk(name, desk_password(phone), host)
            self.desks[identity] = registrar, name
        elif identity in self.desks:
            self.forget(identity)

    def contacts(self, phone, spec, user, *, candidate=False):
        registrar = self.owner.runtime.services.get("registrar")
        host = self.candidate(phone) if candidate else self.host(phone)
        if not user or not registrar or not registrar.enabled or not self.authorized_host(phone, host):
            return ()
        if user == desk_name(phone):
            rows = registrar.desk_contacts(user)
        else:
            rows = registrar.registered_contacts(user)
        return tuple(v for v in rows if matches_handset(phone, spec, v, host))

    def sender_target(self, phone, spec):
        saved = self.effective(phone)
        if saved.get("pending_host") and saved["pending_host"] != saved.get("host"):
            return None
        rows = self.contacts(phone, spec, saved.get("current"))
        return rows[0] if len(rows) == 1 else None

    async def recover_download(self, phone, prepared, state):
        """Match a recent download to a previously enrolled LAN phone and a later REGISTER."""
        identity = phone["phone_id"]
        spec = sync_capability(phone, prepared.profile)
        host = state.get("device_download_host")
        stamp = state.get("last_download")
        revision = state.get("desired_revision")
        delivered = state.get("downloaded_revision")
        if (not spec or not phone["lines"] or not revision or not delivered
                or not isinstance(host, str) or not private_address(host)
                or type(stamp) not in (int, float) or not 0 <= time.time() - stamp <= _RECOVERY_WINDOW
                or not self.dhcp_matches(phone, host)):
            return
        # A later key layout can already be queued. Only a requested and
        # downloaded revision can carry a prior binding to another line.
        previous = state.get("sync_binding")
        attempted = state.get("apply_attempted_revision")
        if delivered != revision and (not previous or attempted != delivered):
            return
        if "sync_binding" in state:
            saved = self.effective(phone)
            if (not saved or saved.get("pending") or saved.get("host") != host
                    or (saved.get("current") != self.destination(phone) and attempted != delivered)
                    or not saved.get("registered_revision") or saved["registered_revision"] == delivered
                    or saved.get("revision") != saved["registered_revision"]):
                return
            previous = dict(saved)
        try:
            if not await async_same_phone_lan(self.owner.hass, host, host):
                return
        except (HomeAssistantError, OSError, ValueError):
            return
        # The network lookup yielded. Revalidate the inventory, download, DHCP
        # lease and live contact together before creating any pending binding.
        registrar = self.owner.runtime.services.get("registrar")
        if (not registrar or not registrar.enabled or not self.owner.owned()
                or self.owner.files.get(identity) is not prepared or self.owner.states.get(identity) is not state
                or physical_phone_records(self.owner.entry).get(identity) != phone or self.owner.busy(phone)
                or state.get("sync_binding") != previous or not state.get("device_download_revision")
                or state.get("device_download_identity") != phone_enrollment_identity(phone)
                or state.get("device_download_host") != host or state.get("last_download") != stamp
                or state.get("desired_revision") != revision or state.get("downloaded_revision") != delivered
                or state.get("apply_attempted_revision") != attempted
                or not self.dhcp_matches(phone, host) or not self.authorized_host(phone, host)):
            return
        user = self.destination(phone)
        if not user:
            return
        contacts = [row for row in registrar.registered_contacts(user) if row.source_host == host]
        now = time.time()
        if (len(contacts) != 1 or contacts[0].username != user or not matches_handset(phone, spec, contacts[0], host)
                or not stamp < contacts[0].registered_at <= now or now - stamp > _RECOVERY_WINDOW):
            return
        self.downloaded(phone, state, host, downloaded_at=stamp)

    def downloaded(self, phone, state, host, *, downloaded_at=None):
        registrar = self.owner.runtime.services.get("registrar")
        if not registrar or not registrar.enabled or not self.authorized_host(phone, host):
            return False
        saved = dict(self.effective(phone))
        saved.update(identity=phone_enrollment_identity(phone), pending_host=host,
                     host=saved.get("host") or phone.get("host", ""),
                     downloaded_at=time.time() if downloaded_at is None else downloaded_at,
                     pending=self.destination(phone),
                     pending_endpoint=phone["lines"][0]["endpoint_id"] if phone["lines"] else "",
                     revision=state.get("downloaded_revision" if downloaded_at is not None else "desired_revision"))
        # A recovered REGISTER proves the current line, not which client fetched
        # the file. Preserve the earlier handset receipt across verification.
        if downloaded_at is not None:
            saved["recovered"] = True
        else:
            saved.pop("recovered", None)
        state["sync_binding"] = saved
        self._update_desk(phone, saved, registrar, host)
        # The next change can return to an earlier revision (A -> B -> A).
        if state.get("apply_attempted_revision") != saved["revision"]:
            state.pop("apply_attempted_revision", None)
        # async_file still has to publish the downloaded revision and receipt.
        self.owner.schedule({phone["phone_id"]}, eager_start=False)
        return True

    @staticmethod
    def confirmed_flow(saved, contact):
        return saved.get("flow") == _flow_id(contact)

    @staticmethod
    def same_display_flow(saved, contact):
        """A re-REGISTER may replace only Call-ID before the DHCP cache is ready."""
        if PhoneSync.confirmed_flow(saved, contact):
            return True
        prior = contact.capability_previous_call_id
        return bool(prior and PhoneSync.confirmed_flow(saved, replace(contact, call_id=prior)))

    def verify(self, phone, spec, state):
        """Confirm the last served revision, even if a newer one is queued."""
        saved = self.effective(phone)
        user = saved.get("pending")
        if not user:
            # The same handset can renew with a different Call-ID or port.
            # Only refresh an already verified binding, never infer a first one.
            current = self.sender_target(phone, spec) if saved.get("current") else None
            if current is not None and saved.get("flow") != _flow_id(current):
                saved["flow"] = _flow_id(current)
                self.owner.store.async_delay_save(lambda: self.owner.states, 1)
            return
        contacts = self.contacts(phone, spec, user, candidate=True)
        if len(contacts) != 1:
            return
        contact = contacts[0]
        identity = phone["phone_id"]
        prepared = self.owner.files.get(identity)
        direct = (not saved.get("recovered") and state.get("device_download_host") == contact.source_host
                  and state.get("device_download_revision") == saved.get("revision")
                  and state.get("device_download_identity") == saved.get("identity"))
        # A boot-time registration may precede the download on a matching lease.
        early = contact.registered_at <= saved.get("downloaded_at", float("inf"))
        routed = saved.get("recovered") and phone.get("host")
        if early and (saved.get("recovered") or not 0 < contact.registered_at < saved.get("downloaded_at", 0)
                      or saved.get("current", user) != user
                      or saved.get("endpoint", "") not in ("", saved.get("pending_endpoint"))):
            return
        if early and (phone.get("host") or saved.get("registered_revision", saved.get("revision")) != saved.get("revision")):
            # A key-only check-sync need not renew the SIP line. Require the
            # same live Contact and the exact prior verification in this runtime.
            previous = self._verified.get(identity)
            if (not direct or not previous or not prepared
                    or not self.confirmed_flow(saved, contact)
                    or saved.get("host") != contact.source_host or saved.get("current") != user
                    or saved.get("endpoint") != saved.get("pending_endpoint")
                    or saved.get("revision") != state.get("apply_attempted_revision")
                    or previous[:2] != (saved.get("registered_revision"), contact.capability_generation)
                    or not _same_line_inputs(previous[2], prepared.dependencies)):
                return
        if early or routed:
            # contacts() already matched the model, MAC, and authorized address.
            # An ambiguous source or changed owner cannot prove this delivery.
            host = contact.source_host
            registrar = self.owner.runtime.services.get("registrar")
            if (not phone["lines"] or not prepared or self.owner.catalog.current_source(phone) is None
                    or self.owner.authentication_owner(phone) != prepared.dependencies.authentication
                    or saved["pending_host"] != host or self.destination(phone) != user
                    or phone["lines"][0]["endpoint_id"] != saved["pending_endpoint"]
                    or saved["revision"] != state.get("desired_revision")
                    or saved["revision"] != state.get("downloaded_revision")
                    or not 1 <= contact.source_port <= 65535
                    or contact.transport.lower() != (phone["lines"][0].get("transport") or "udp").lower()
                    or sum(c.source_host == host for c in registrar.registered_contacts(user)) != 1):
                return
        if routed:
            now = time.time()
            if (contact.source_host != phone["host"] or saved["downloaded_at"] != state.get("last_download")
                    or now - saved["downloaded_at"] > _RECOVERY_WINDOW or contact.registered_at > now):
                return
        previous = saved.get("current")
        moved = saved.get("host") != saved.get("pending_host")
        previous_flow = saved.get("flow")
        saved.update(current=user, endpoint=saved.pop("pending_endpoint", ""), host=saved.pop("pending_host"),
                     flow=_flow_id(contact), registered_revision=saved.get("revision"))
        saved.pop("pending", None)
        if not saved.get("recovered"):
            state.update(device_download_host=contact.source_host, device_download_revision=saved["registered_revision"],
                         device_download_identity=phone_enrollment_identity(phone))
        if previous == desk_name(phone) and previous != user:
            self.forget(phone["phone_id"])
        elif previous_flow and previous and (previous != user or moved):
            # An old DHCP address may already have another owner. Retire only
            # the exact previously confirmed flow, never a sibling registration.
            registrar = self.owner.runtime.services.get("registrar")
            for prior in registrar.registered_contacts(previous):
                if _flow_id(prior) == previous_flow and prior.flow_key != contact.flow_key:
                    registrar.remove_contact(prior.flow_key)
                    break
        # A REGISTER confirms the line. It cannot prove a key or LED changed.
        self._verified.pop(identity, None)
        if saved["registered_revision"] == state.get("desired_revision"):
            if direct and prepared and phone["lines"]:
                self._verified[identity] = saved["registered_revision"], contact.capability_generation, prepared.dependencies
            state.update(apply_status="registered", apply_error="")
        self.owner.store.async_delay_save(lambda: self.owner.states, 1)
        if application := self.owner.runtime.services.get("sip_application"):
            application.refresh_handset_dialogs(contact)
        self.owner._changed(phone["phone_id"])
