# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP ua-profile discovery on the existing PBX owner, not a second PBX."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import ipaddress
import logging
import re
import secrets
import socket
import time

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from ...core import sip
from ..configuration.phone_enrollment import _model_matches, dhcp_identity, enrollment_matches, phone_dhcp_host
from ..configuration.physical_phone import (
    discovery_enabled, draft_physical_subentry, matches_announced_profile, phone_candidate_name, physical_phone_id,
    physical_phone_records, provisioning_enabled,
)
from ..runtime.entry import runtime_data

PNP_ADDRESS = "224.0.1.75"
PNP_PORT = 5060
HINT_TTL = 86400
MAX_CANDIDATES = 64
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, repr=False)
class _Subscription:
    request: sip.SipMessage
    address: tuple[str, int]
    sender: Callable
    tag: str
    deadline: float
    enrollment: dict | None


@dataclass(slots=True)
class PhoneCandidate:
    phone_id: str
    mac: str
    host: str
    vendor: str = ""
    model: str = ""
    token: str = field(default="", repr=False)
    seen: float = field(default_factory=time.monotonic)
    flow_id: str = ""
    native_subentry: object | None = field(default=None, repr=False)
    pnp_host: str = field(default="", repr=False)
    last_pnp: float = 0
    pending: _Subscription | None = field(default=None, repr=False)
    _flow_task: asyncio.Task | None = field(default=None, repr=False)
    _flow_context: dict | None = field(default=None, repr=False)

    def public(self):
        return {"mac": self.mac, "host": self.host, "vendor": self.vendor, "model": self.model,
                **({"phone_id": self.phone_id} if self.phone_id else {})}

    def current_host(self, hass):
        """A restored announcement can describe a phone but cannot establish its address."""
        if self.last_pnp and not self.pnp_host:
            return phone_dhcp_host(hass, {"mac": self.mac}, require_model=False)
        return self.host

    def setup_data(self):
        """Allocate the native draft only when the user chooses management."""
        if self.native_subentry is None:
            data = {"mac": self.mac}
            if self.token:
                data["provisioning_token"] = self.token
            self.native_subentry = draft_physical_subentry(data, title=phone_candidate_name(self.vendor, self.model))
            self.phone_id = physical_phone_id(self.native_subentry)
            self.token = self.native_subentry.data["provisioning_token"]
        return {"mac": self.mac, "vendor": self.vendor, "model": self.model,
                "phone_id": self.phone_id, "provisioning_token": self.token}


def pnp_identity(request, addr):
    """An unauthenticated announcement is only an inventory candidate."""
    if (request.method != "SUBSCRIBE" or request.header("Event").partition(";")[0].strip().lower() != "ua-profile"
            or not ipaddress.ip_address(addr[0]).is_private):
        raise ValueError("invalid_phone_discovery")
    _package, pairs = sip._split_semicolon_params(request.header("Event"))
    params = dict(pairs)
    # The shared SIP parser decodes URI user escapes once. Snom's documented
    # MAC%3a<address> therefore becomes MAC:<address>. Inspect only the whole
    # user or an explicit MAC parameter, never display names, hosts or tags.
    users = [sip.parse_sip_uri(sip.name_addr_uri(value)).user
             for value in (request.uri, request.header("From"), request.header("Contact")) if value]
    identities = set()
    for value in [*users, params.get("mac"), params.get("macaddress")]:
        value = str(value or "").strip().strip('"')
        if value[:4].casefold() == "mac:":
            value = value[4:]
        elif len(value) == 15 and value[:3].casefold() == "mac":
            # A compact device user has exactly twelve hex digits after MAC.
            value = value[3:]
        if re.fullmatch(r"(?i)([0-9a-f]{12}|(?:[0-9a-f]{2}:){5}[0-9a-f]{2}|(?:[0-9a-f]{2}-){5}[0-9a-f]{2})", value):
            identities.add(re.sub(r"[:-]", "", value).lower())
    if not identities:
        raise ValueError("phone_discovery_mac_missing")
    if len(identities) != 1:
        raise ValueError("phone_discovery_mac_conflict")
    return identities.pop(), str(params.get("vendor") or "").strip('"')[:64], str(params.get("model") or "").strip('"')[:80]


class PhoneDiscovery:
    def __init__(self, hass, entry):
        self.hass, self.entry, self.runtime = hass, entry, entry.runtime_data
        self.candidates = {}
        self._membership = None
        self._transport = None
        self._tasks = set()
        self._closed = False
        self._start_lock = asyncio.Lock()
        self._dhcp_backfilled = False
        self.store = Store(hass, 1, f"voip_stack.phone_discovery.{entry.entry_id}", private=True, atomic_writes=True)
        self._loaded = False
        self._dirty = False

    def owned(self):
        return (not self._closed and runtime_data(self.hass) is self.runtime
                and self.runtime.phone_discovery is self and discovery_enabled(self.entry))

    async def async_start(self):
        async with self._start_lock:
            if not self.owned():
                return
            if not self._loaded:
                saved = await self.store.async_load() or {}
                if not self.owned():
                    return
                self._loaded = True
                self._restore(saved)
                if saved != self._hints():
                    self._save_later()
            elif any(c.last_pnp for c in self.candidates.values()):
                # Reconciliation can follow adoption. Keep the live exchange
                # for delivery, but remove its discovery hint from storage.
                self._save_later()
            dhcp_available = "dhcp" in self.hass.config.components
            if self.owned() and dhcp_available and not self._dhcp_backfilled:
                from homeassistant.components.dhcp import async_discovered_service_info

                known = async_discovered_service_info(self.hass)
                self._dhcp_backfilled = True
                for info in known:
                    self.observe_dhcp(info)
            try:
                await self._async_start_owned()
            except (OSError, HomeAssistantError) as error:
                self._close_transport()
                if not dhcp_available:
                    raise
                _LOGGER.warning("SIP phone discovery unavailable; native DHCP remains active (%s)", type(error).__name__)

    def _available(self, mac, configured):
        return mac not in configured and not self.hass.config_entries.async_entry_for_domain_unique_id(
            "voip_stack", "physical_phone:" + mac)

    def _hints(self):
        """Whitelist only display fields and the original wall-clock observation."""
        configured = {phone["mac"] for phone in physical_phone_records(self.entry).values()}
        now = time.time()
        return {mac: {"host": c.host, "model": c.model, "vendor": c.vendor, "seen": c.last_pnp}
                for mac, c in self.candidates.items() if c.last_pnp and 0 <= now - c.last_pnp < HINT_TTL
                and self._available(mac, configured)}

    def _save_later(self):
        if self._loaded and not self._dirty:
            self._dirty = True

            def snapshot():
                self._dirty = False
                return self._hints()

            self.store.async_delay_save(snapshot, 5)

    def _restore(self, saved):
        if not isinstance(saved, dict):
            return
        now = time.time()
        configured = {phone["mac"] for phone in physical_phone_records(self.entry).values()}
        for mac, row in saved.items():
            if len(self.candidates) >= MAX_CANDIDATES:
                break
            if (not isinstance(mac, str) or not re.fullmatch("[0-9a-f]{12}", mac) or not isinstance(row, dict)
                    or not self._available(mac, configured)):
                continue
            try:
                seen, host, vendor, model = (row[k] for k in ("seen", "host", "vendor", "model"))
                if (type(seen) not in (float, int) or not 0 <= now - seen < HINT_TTL
                        or not isinstance(host, str) or not ipaddress.ip_address(host).is_private
                        or not isinstance(vendor, str) or not isinstance(model, str)
                        or len(vendor) > 64 or len(model) > 80):
                    continue
            except (KeyError, ValueError, OverflowError):
                continue
            candidate = self.candidates.get(mac)
            if candidate is None:
                candidate = self.candidates[mac] = PhoneCandidate("", mac, host, vendor, model)
            elif candidate.pnp_host or candidate.native_subentry is not None:
                continue
            else:
                # DHCP may have supplied a family name while the store was loading.
                candidate.vendor, candidate.model = vendor or candidate.vendor, model or candidate.model
            candidate.last_pnp = seen
            candidate.seen = time.monotonic() - (now - seen)
            self._schedule_flow(candidate)

    def _prune_candidates(self):
        for key, expired in tuple(self.candidates.items()):
            if time.monotonic() - expired.seen >= HINT_TTL:
                self._abort_candidate_flow(expired)
                if expired._flow_task is not None:
                    expired._flow_task.cancel()
                del self.candidates[key]
                if expired.last_pnp:
                    self._save_later()

    def _schedule_flow(self, candidate):
        if candidate._flow_task is None or candidate._flow_task.done():
            # Finish merging announcements before entering HA's config-flow loader.
            task = candidate._flow_task = self.hass.async_create_task(
                self._start_flow(candidate), "voip-phone-discovery", eager_start=False)
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def observe_dhcp(self, info, *, start_flow=True):
        """Cache a native discovery hint, never a PnP delivery authorization."""
        if not self.owned():
            return None
        try:
            mac, host, vendor, model = dhcp_identity(info)
        except ValueError:
            return None
        if any(phone["mac"] == mac for phone in physical_phone_records(self.entry).values()):
            return None
        self._prune_candidates()
        candidate = self.candidates.get(mac)
        if candidate is None:
            if len(self.candidates) >= MAX_CANDIDATES:
                return None
            candidate = self.candidates[mac] = PhoneCandidate("", mac, host, vendor, model)
        candidate.host = host
        if not candidate.last_pnp:
            candidate.seen = time.monotonic()
        if candidate.native_subentry is None:
            candidate.vendor = candidate.vendor or vendor
            candidate.model = candidate.model or model
        if start_flow:
            self._schedule_flow(candidate)
        return candidate

    async def _async_start_owned(self):
        if not self.owned():
            return
        from homeassistant.components import network
        manager = self.runtime.services.get("udp_listener") if self.runtime.sip else None
        udp = getattr(manager, "udp_server", None)
        transport = getattr(udp, "transport", None)
        # Reconcile again when the existing SIP engine is ready. In particular,
        # never occupy its standard port before its own listener starts.
        if manager is None or transport is None:
            self._close_transport()
            return
        listener_transport, listener_port = transport, manager.port
        current_socket = transport.get_extra_info("socket")
        if current_socket is None:
            self._close_transport()
            return
        if listener_port == PNP_PORT and self._membership is not None and self._membership[0] is current_socket:
            return
        if listener_port != PNP_PORT and self._transport is not None and not self._transport.is_closing():
            return
        interface = await network.async_get_source_ip(self.hass, target_ip=PNP_ADDRESS)
        current_manager = self.runtime.services.get("udp_listener") if self.runtime.sip else None
        if (not self.owned() or current_manager is not manager
                or current_manager.port != listener_port
                or getattr(getattr(current_manager, "udp_server", None), "transport", None) is not listener_transport):
            return
        self._close_transport()
        membership = socket.inet_aton(PNP_ADDRESS) + socket.inet_aton(interface)
        if listener_port == PNP_PORT:
            sock = transport.get_extra_info("socket")
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            self._membership = (sock, membership)
            return
        # A non-default main SIP port still needs only a ua-profile transport
        # adapter on the standardized discovery port. No call state lives here.
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", PNP_PORT))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            sock.setblocking(False)
            transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _PnpTransport(self, interface), sock=sock)
            current_manager = self.runtime.services.get("udp_listener") if self.runtime.sip else None
            if (not self.owned() or current_manager is not manager
                    or current_manager.port != listener_port
                    or getattr(getattr(current_manager, "udp_server", None), "transport", None) is not listener_transport):
                transport.close()
                return
            self._transport = transport
        except BaseException:
            sock.close()
            raise

    async def _start_flow(self, candidate):
        from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY
        from homeassistant.data_entry_flow import UnknownFlow
        from ..configuration.const import DOMAIN
        if not self.owned() or self.candidates.get(candidate.mac) is not candidate:
            return
        title = {"name": phone_candidate_name(candidate.vendor, candidate.model) or candidate.mac}
        try:
            if candidate.flow_id:
                flow = self.hass.config_entries.flow.async_get(candidate.flow_id)
                # HA notifies open discovery lists only on add/remove. Replace
                # an untouched card once when PnP refines the DHCP family.
                if (flow.get("step_id") != "phone_discovered" or candidate.native_subentry is not None
                        or flow["context"].get("dismiss_protected")
                        or flow["context"].get("title_placeholders") == title):
                    return
                self._abort_candidate_flow(candidate)
        except UnknownFlow:
            candidate.flow_id = ""
        context = candidate._flow_context = {"source": SOURCE_INTEGRATION_DISCOVERY, "title_placeholders": title}
        try:
            result = await self.hass.config_entries.flow.async_init(DOMAIN, context=context,
                data={"discovery_candidate": candidate.public()})
        except BaseException:
            self._abort_candidate_flow(candidate)
            raise
        if result.get("type") not in {"abort", "create_entry"}:
            candidate.flow_id = result["flow_id"]
        if not self.owned() or self.candidates.get(candidate.mac) is not candidate:
            self._abort_candidate_flow(candidate)

    def _abort_candidate_flow(self, candidate):
        """Abort only this collector's pending flow, including an init race."""
        if not candidate.flow_id and candidate._flow_context is None:
            return
        from homeassistant.data_entry_flow import UnknownFlow
        from ..configuration.const import DOMAIN

        manager = self.hass.config_entries.flow
        flow_ids = {candidate.flow_id} if candidate.flow_id else set()
        if candidate._flow_context is not None:
            flow_ids.update(item["flow_id"] for item in manager.async_progress_by_handler(
                DOMAIN, include_uninitialized=True) if item.get("context") is candidate._flow_context)
        for flow_id in flow_ids:
            try:
                manager.async_abort(flow_id)
            except UnknownFlow:
                pass
        candidate.flow_id = ""

    async def complete_pending(self, phone, manager):
        """Finish a still-live, direct UDP exchange once the selected line is ready."""
        from .physical_phone_enrollment import async_same_phone_lan
        from ...drivers.sip.sip_listener import SipRequestResult

        candidate = self.candidates.get(phone["mac"])
        if not candidate or not candidate.pending or not phone.get("lines"):
            return
        pending = candidate.pending
        request, addr = pending.request, pending.address
        _, vendor, model = pnp_identity(request, addr)

        def authorized():
            if pending.enrollment is not None:
                # A deferred retry cannot outlive or inherit a different grant.
                return (phone.get("pnp_enrollment") == pending.enrollment
                        and enrollment_matches(self.hass, phone, addr[0], vendor, model))
            if (candidate.phone_id != phone["phone_id"] or candidate.pnp_host != addr[0]
                    or not secrets.compare_digest(candidate.token, phone["provisioning_token"])):
                return False
            if "pnp_enrollment" in phone:
                return enrollment_matches(self.hass, phone, addr[0], vendor, model)
            if phone.get("catalog_origin"):
                prepared = manager.files.get(phone["phone_id"])
                return (prepared is not None and prepared.profile["id"] == phone["profile_id"]
                        and matches_announced_profile(prepared.profile, vendor, model))
            return _model_matches(phone["profile_id"], vendor, model)

        def current():
            return (self.owned() and manager.owned() and self.runtime.physical_phones is manager
                    and provisioning_enabled(self.entry)
                    and self.candidates.get(phone["mac"]) is candidate and candidate.pending is pending
                    and time.monotonic() < pending.deadline and phone.get("enabled", True)
                    and physical_phone_records(self.entry).get(phone["phone_id"]) == phone
                    and authorized() and addr[0] == phone_dhcp_host(self.hass, phone, require_model=False))

        if not current():
            return
        try:
            if not await async_same_phone_lan(self.hass, addr[0], addr[0]) or not current():
                return
            url = await manager.async_provisioning_url(phone, method="pnp")
        except (ValueError, OSError, HomeAssistantError):
            return
        if not current():
            return
        candidate.pending = None
        result = SipRequestResult(to_tag=pending.tag, follow_up=self._notification(request, url))
        task = self.hass.async_create_background_task(pending.sender(request, addr, result), "voip-phone-pnp-delivery")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    def _notification(request, url):
        from ...drivers.sip.sip_listener import SipFollowUpRequest

        return SipFollowUpRequest("NOTIFY", headers=(("Event", request.header("Event")),
            ("Subscription-State", "terminated;reason=timeout")), body=url.encode(), content_type="application/url")

    async def handle(self, request, addr, transport, sender=None):
        from .physical_phone_enrollment import async_same_phone_lan, direct_pnp_contact
        from ...drivers.sip.sip_listener import SipRequestResult
        if not self.owned():
            return SipRequestResult(489, "Bad Event")
        try:
            mac, vendor, model = pnp_identity(request, addr)
        except (ValueError, sip.SipError):
            return SipRequestResult(400, "Bad Request")
        self._prune_candidates()
        phone = next((item for item in physical_phone_records(self.entry).values() if item["mac"] == mac), None)
        candidate = self.candidates.get(mac)
        accepted = SipRequestResult(200, headers=(("Expires", "0"),), to_tag=secrets.token_hex(8))
        expires = request.header("Expires")
        if (expires == "0" and candidate and (pending := candidate.pending)
                and pending.address == addr and request.header("Call-ID") == pending.request.header("Call-ID")
                and direct_pnp_contact(request, addr, transport)):
            candidate.pending = None
            return SipRequestResult(200, headers=accepted.headers, to_tag=pending.tag)
        lifetime = 0
        if (sender and re.fullmatch(r"[0-9]{1,9}", expires or "") and int(expires) > 0
                and direct_pnp_contact(request, addr, transport) and request.header("Call-ID")
                and vendor and model and not request.body):
            lifetime = min(int(expires), 3600)

        def subscribe(candidate):
            grant = phone.get("pnp_enrollment") if phone else None
            candidate.pending = _Subscription(request, addr, sender, accepted.to_tag,
                time.monotonic() + lifetime, dict(grant) if grant else None)
            return SipRequestResult(200, headers=(("Expires", str(lifetime)),), to_tag=accepted.to_tag)

        if phone is None:
            if candidate is not None and candidate.current_host(self.hass) not in ("", addr[0]):
                return SipRequestResult(403, "Forbidden")
            if candidate is None:
                if len(self.candidates) >= MAX_CANDIDATES:
                    return SipRequestResult(503, "Service Unavailable")
                candidate = self.candidates[mac] = PhoneCandidate("", mac, addr[0], vendor, model)
            candidate.seen, candidate.host = time.monotonic(), addr[0]
            candidate.pnp_host = addr[0]
            candidate.last_pnp = time.time()
            candidate.pending = None
            if vendor:
                candidate.vendor = vendor
            if model:
                candidate.model = model
            self._save_later()
            self._schedule_flow(candidate)
            # Admission is not adoption. Neither an enabled provisioner nor a
            # guessed MAC authorizes sending this private URL to an unknown UA.
            return subscribe(candidate) if lifetime else accepted
        manager = self.runtime.physical_phones
        if (manager is None or not manager.owned() or not provisioning_enabled(self.entry)
                or not phone.get("enabled", True) or not direct_pnp_contact(request, addr, transport)):
            return accepted

        def authorized():
            if (not self.owned() or not manager.owned() or self.runtime.physical_phones is not manager
                    or not provisioning_enabled(self.entry)
                    or physical_phone_records(self.entry).get(phone["phone_id"]) != phone):
                return False
            if "pnp_enrollment" in phone:
                return enrollment_matches(self.hass, phone, addr[0], vendor, model)
            return (candidate is not None and self.candidates.get(mac) is candidate
                    and time.monotonic() - candidate.seen < HINT_TTL and candidate.pnp_host == addr[0]
                    and candidate.phone_id == phone["phone_id"]
                    and secrets.compare_digest(candidate.token, phone["provisioning_token"]))

        if not authorized():
            return accepted
        if "pnp_enrollment" in phone:
            try:
                if not await async_same_phone_lan(self.hass, phone["pnp_enrollment"]["host"], addr[0]):
                    return accepted
            except (ValueError, HomeAssistantError, OSError):
                return accepted
            if not authorized():
                return accepted
        # A first assignment can still complete on the original subscription.
        # Previously managed lines must receive their explicit clearing file.
        if (lifetime and not phone["lines"] and not phone.get("catalog_origin")
                and phone_dhcp_host(self.hass, phone, require_model=False) == addr[0]
                and not manager._footprint(phone)["lines"]):
            if not _model_matches(phone["profile_id"], vendor, model):
                return accepted
            if candidate is None:
                if len(self.candidates) >= MAX_CANDIDATES:
                    return accepted
                candidate = self.candidates[mac] = PhoneCandidate("", mac, addr[0], vendor, model)
            return subscribe(candidate)
        manager.schedule({phone["phone_id"]})
        try:
            url = await manager.async_provisioning_url(phone, method="pnp")
        except Exception:
            # Discovery is still useful while the administrator supplies an
            # HTTPS provisioning origin. No credentials are sent as a fallback.
            return accepted
        if not authorized():
            return accepted
        if candidate is not None:
            candidate.pending = None
        return SipRequestResult(200, headers=accepted.headers, to_tag=accepted.to_tag,
                                follow_up=self._notification(request, url))

    def _close_transport(self):
        """Release only discovery I/O, preserving candidate adoption bindings."""
        if self._membership is not None:
            sock, membership = self._membership
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP, membership)
            except OSError:
                pass
            self._membership = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    async def async_close(self):
        if self._closed:
            return
        self._closed = True
        self._close_transport()
        for candidate in self.candidates.values():
            self._abort_candidate_flow(candidate)
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for candidate in self.candidates.values():
            self._abort_candidate_flow(candidate)
        if self._dirty or (self._loaded and any(c.last_pnp for c in self.candidates.values())):
            await self.store.async_save(self._hints())
        self.candidates.clear()


class _PnpTransport(asyncio.DatagramProtocol):
    """Only discovery framing; the shared SIP parser remains authoritative."""
    def __init__(self, owner, interface):
        self.owner, self.interface, self.transport = owner, interface, None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, raw, addr):
        try:
            request = sip.parse_message(raw)
        except sip.SipError:
            return
        if request.is_response or request.method != "SUBSCRIBE":
            return
        task = self.owner.hass.async_create_task(self._respond(request, addr), "voip-pnp-response")
        self.owner._tasks.add(task)
        task.add_done_callback(self.owner._tasks.discard)

    async def _respond(self, request, addr):
        result = await self.owner.handle(request, addr, "UDP", self._notify)
        to = request.header("To") + (";tag=" + result.to_tag if result.to_tag else "")
        headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers.extend((("To", to), *result.headers))
        self.transport.sendto(sip.build_response(result.status, result.reason, headers), addr)
        if result.follow_up is not None:
            await self._notify(request, addr, result)

    async def _notify(self, request, addr, result):
        if not self.owner.owned() or self.transport.is_closing():
            return
        to = request.header("To") + (";tag=" + result.to_tag if result.to_tag else "")
        notify = result.follow_up
        headers = [("Via", f"SIP/2.0/UDP {self.interface}:5060;branch=z9hG4bK{secrets.token_hex(8)};rport"),
            ("From", to), ("To", request.header("From")), ("Call-ID", request.header("Call-ID")),
            ("CSeq", "1 NOTIFY"), ("Contact", f"<sip:provision@{self.interface}:5060>"),
            ("Content-Type", notify.content_type), *notify.headers]
        target = sip.name_addr_uri(request.header("Contact")) or request.uri
        self.transport.sendto(sip.build_request("NOTIFY", target, headers, notify.body), addr)
