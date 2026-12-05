"""Local SIP registrar for standard SIP endpoints registered to Home Assistant."""

from __future__ import annotations

from dataclasses import dataclass, asdict, field, replace
from enum import StrEnum
import hashlib
import hmac
import logging
import math
from secrets import token_hex, token_urlsafe
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from ...core.sip_contacts import ContactLease, ContactOptionsEvidence
from ...core import sip
from ...core.codec_capabilities import supports_dahua_pcm
from ...core.sip_auth import AccountDigestMode, parse_digest_challenge, verify_digest_authorization
from ...pbx.plan.roster import RosterEntry
from .sip_registration_policy import RegistrarPolicy


_LOGGER = logging.getLogger(__name__)
def _register_digest_uri_matches(auth_uri: str, request_uri: str) -> bool:
    """Allow an omitted default port without changing the signed Digest URI."""
    if auth_uri == request_uri:
        return True
    if any(char in auth_uri or char in request_uri for char in "<>\r\n\t "):
        return False
    try:
        auth = sip.parse_sip_uri(auth_uri)
        request = sip.parse_sip_uri(request_uri)
    except (sip.SipError, ValueError):
        return False
    return (
        (auth.port is None) != (request.port is None)
        and auth.scheme == request.scheme
        and auth.user == request.user
        and auth.host.casefold() == request.host.casefold()
        and auth.params == request.params
        and sip.sip_default_port(auth) == sip.sip_default_port(request)
    )


REALM = "voip_stack"
NONCE_TTL = 600.0
LEGACY_NONCE_TTL = 30.0
LEGACY_RETRANSMISSION_TTL = 32.0
MAX_ACTIVE_NONCES = 256
MAX_NONCE_USE_RECORDS = 2048
MAX_AUTH_FAILURE_SOURCES = 256


@dataclass(slots=True)
class _SourceAuthenticationFailures:
    failures: dict[bytes, float] = field(default_factory=dict)
    blocked_until: float = 0.0


@dataclass(frozen=True, slots=True)
class AuthenticatedOutboundFlow:
    """One selected Contact lifetime, never an IP-based authorization."""

    registrar: SipRegistrar
    username: str
    contact_uri: str
    generation: str
    flow_key: tuple
    outbound: bool = True


@dataclass(frozen=True, slots=True)
class SipAccount:
    username: str
    display_name: str
    password: str
    enabled: bool = True
    extension: str = ""
    conference_group: str = ""
    conference_ring: bool = False
    ring_group: str = ""
    digest_mode: AccountDigestMode = AccountDigestMode.MODERN

    def __post_init__(self) -> None:
        object.__setattr__(self, "digest_mode", AccountDigestMode(self.digest_mode))

    @property
    def roster_name(self) -> str:
        return self.display_name or self.username


@dataclass(slots=True)
class SipRegistration:
    username: str
    contact_uri: str
    source_host: str
    source_port: int
    transport: str
    expires_at: float
    advertised_contact_uri: str = ""
    user_agent: str = ""
    call_id: str = ""
    cseq: int = 0
    q: float = 1.0
    instance_id: str = ""
    reg_id: int = 0
    outbound: bool = False
    gruu_epoch: str = ""
    public_gruu: str = ""
    temporary_gruu: str = ""
    capabilities: dict[str, Any] | None = None
    capability_generation: str = field(default_factory=lambda: uuid.uuid4().hex)
    capability_observed_at: float = 0
    capability_valid_until: float = 0
    capability_refresh_at: float = 0
    capability_probe_due: bool = True
    capability_source_generation: str = ""
    capability_source_flow: tuple = ()
    capability_source_user_agent: str = ""
    capability_observation_id: str = ""

    @property
    def capabilities_fresh(self) -> bool:
        return (self.capabilities is not None and time.monotonic() < self.capability_valid_until
                and self.capability_source_generation == self.capability_generation
                and self.capability_source_flow == self.flow_key
                and self.capability_source_user_agent == self.user_agent)

    def capability_fields(self) -> dict[str, Any]:
        """Export provenance only for an observation of this exact binding."""
        result = {**(self.capabilities or {}), "sip_capabilities_known": self.capabilities is not None}
        if self.capabilities_fresh:
            result["sip_options_evidence"] = {
                "source": "contact_options", "username": self.username,
                "uri": self.contact_uri, "generation": self.capability_generation,
                "flow_key": self.flow_key, "user_agent": self.user_agent,
                "observed_at": self.capability_observed_at, "valid_until": self.capability_valid_until,
                "observation_id": self.capability_observation_id,
            }
        return result

    def schedule_capability_renewal(self, now: float, remaining_lease: float) -> None:
        """Renew a usable observation before expiry if the Contact will outlive it."""
        self.capability_refresh_at = 0
        remaining = self.capability_valid_until - now
        if remaining <= 0 or remaining_lease <= remaining + 1:
            return
        valid_for = self.capability_valid_until - self.capability_observed_at
        lead = min(30.0, valid_for / 10)
        self.capability_refresh_at = max(now, self.capability_valid_until - lead)

    @property
    def flow_key(self) -> tuple:
        """Authenticated routing identity, excluding refresh sequence/expiry."""
        return (self.username.casefold(), self.call_id, self.contact_uri,
            self.advertised_contact_uri, self.source_host, self.source_port,
            self.transport.upper(), self.instance_id, self.reg_id)

    def snapshot(self) -> dict[str, Any]:
        return {
            "username": self.username,
            "contact_uri": self.contact_uri,
            "advertised_contact_uri": self.advertised_contact_uri,
            "source_host": self.source_host,
            "source_port": self.source_port,
            "transport": self.transport.lower(),
            "expires_at": self.expires_at,
            "user_agent": self.user_agent,
            "call_id": self.call_id,
            "cseq": self.cseq,
            "q": self.q,
            "outbound": self.outbound,
            "reg_id": self.reg_id,
        }


@dataclass(frozen=True, slots=True)
class _PreparedContact:
    advertised_uri: str
    expires: int
    contact_uri: str
    q: float
    instance_id: str = ""
    reg_id: int = 0
    outbound: bool = False


@dataclass(frozen=True, slots=True)
class SipRegisterResult:
    status: int
    reason: str
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(slots=True)
class _NonceContext:
    """The challenge that issued a nonce, including explicit legacy scope."""

    algorithm: str
    account: str = ""
    method: str = ""
    uri: str = ""
    flow: tuple[str, int, str] | None = None
    admit_until: float = 0.0
    used_fingerprint: bytes | None = None
    register_result: SipRegisterResult | None = None

    @property
    def legacy(self) -> bool:
        return self.flow is not None


class _AuthorizationStatus(StrEnum):
    VALID = "valid"
    INVALID = "invalid"
    STALE = "stale"


def generate_password() -> str:
    return token_urlsafe(18)


def normalize_username(value: str) -> str:
    """Keep the literal login used for Digest. SIP URI rendering handles escaping."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError("username is required")
    if len(cleaned.encode("utf-8")) > 64:
        raise ValueError("SIP username exceeds 64 UTF-8 bytes")
    if any(byte < 32 or byte == 127 for byte in cleaned.encode()):
        raise ValueError("SIP username contains a control character")
    return cleaned


def validate_managed_username(value: str) -> str:
    """Validate a literal ESPHome name against the device and Digest limits."""
    if (not isinstance(value, str) or value != value.strip()
            or len(value.encode()) > 64):
        raise ValueError("Invalid managed SIP username")
    return normalize_username(value)


def account_from_mapping(raw: dict[str, Any]) -> SipAccount:
    username = normalize_username(str(raw.get("username") or raw.get("id") or ""))
    return SipAccount(
        username=username,
        display_name=str(raw.get("display_name") or raw.get("name") or username).strip(),
        password=str(raw.get("password") or ""),
        enabled=bool(raw.get("enabled", True)),
        extension=str(raw.get("extension") or "").strip(),
        conference_group=str(raw.get("conference_group") or "").strip(),
        conference_ring=bool(raw.get("conference_ring", False)),
        ring_group=str(raw.get("ring_group") or "").strip(),
        digest_mode=AccountDigestMode(raw.get("digest_mode", AccountDigestMode.MODERN)),
    )


def dump_account(account: SipAccount) -> dict[str, Any]:
    return asdict(account)


def _extract_uri(header: str) -> str:
    value = (header or "").strip()
    if "<" in value and ">" in value:
        value = value[value.index("<") + 1:value.index(">")]
    return value.strip()


def _extract_register_username(request: sip.SipMessage) -> str:
    """Return the address-of-record user from the mandatory To header."""

    uri = sip.parse_sip_uri(_extract_uri(request.header("To")))
    return normalize_username(uri.user)


def _header_param(header: str, name: str) -> str:
    _head, parameters = sip._split_semicolon_params(header or "")
    return next((value or "" for key, value in parameters if key == name.casefold()), "")


def _parse_expires(raw: str, default: int = 3600) -> int:
    try:
        return max(0, min(int(raw), 86400))
    except (TypeError, ValueError):
        return default


def _register_contacts(request: sip.SipMessage) -> list[tuple[str, int, str]]:
    default_expires = _parse_expires(request.header("Expires") or "3600")
    contacts: list[tuple[str, int, str]] = []
    for raw in request.header_values("Contact"):
        header = raw.strip()
        if not header:
            continue
        if header == "*":
            contacts.append(("*", 0, header))
            continue
        uri = _extract_uri(header)
        if not uri:
            continue
        try:
            uri = str(sip.parse_sip_uri(uri))
        except (TypeError, ValueError, sip.SipError):
            continue
        contact_expires = _header_param(header, "expires")
        expires = _parse_expires(contact_expires, default_expires) if contact_expires else default_expires
        contacts.append((uri, expires, header))
    return contacts


def _same_contact(left: str, right: str) -> bool:
    return _extract_uri(left).strip().lower() == _extract_uri(right).strip().lower()


def _register_cseq(request: sip.SipMessage) -> int:
    parts = request.header("CSeq").split()
    if len(parts) != 2 or parts[1].upper() != "REGISTER":
        raise ValueError("invalid REGISTER CSeq")
    value = int(parts[0])
    if value < 0:
        raise ValueError("invalid REGISTER CSeq")
    return value


def _contact_q(raw_contact: str) -> float:
    raw = _header_param(raw_contact, "q")
    if not raw:
        return 1.0
    value = float(raw)
    if not 0.0 <= value <= 1.0:
        raise ValueError("invalid Contact q value")
    return value


def _outbound_contact(
    request: sip.SipMessage,
    raw_contact: str,
) -> tuple[str, int, bool]:
    instance_id = _header_param(raw_contact, "+sip.instance").strip('"<>')
    raw_reg_id = _header_param(raw_contact, "reg-id")
    supports_outbound = "outbound" in sip.option_tags(request, "Supported")
    if not supports_outbound or not raw_reg_id:
        # +sip.instance is also used independently by GRUU-aware user agents.
        # Supported: outbound advertises capability, it does not require every
        # registration to use an outbound flow.  The Contact becomes an RFC
        # 5626 flow identity only when the UA supplies the paired parameters.
        if "gruu" in sip.option_tags(request, "Supported") and instance_id:
            if not instance_id.lower().startswith("urn:uuid:"):
                raise ValueError("invalid GRUU instance ID")
            return f"urn:uuid:{uuid.UUID(instance_id[9:])}", 0, False
        return "", 0, False
    if not instance_id:
        raise ValueError("incomplete RFC 5626 Contact")
    reg_id = int(raw_reg_id)
    if not 1 <= reg_id <= 2_147_483_647:
        raise ValueError("invalid RFC 5626 reg-id")
    if not instance_id.lower().startswith("urn:uuid:"):
        raise ValueError("invalid RFC 5626 instance ID")
    instance_id = f"urn:uuid:{uuid.UUID(instance_id[9:])}"
    return instance_id, reg_id, True


def _registration_matches_contact(
    registration: SipRegistration,
    contact: _PreparedContact,
) -> bool:
    if contact.outbound:
        return (
            registration.outbound
            and registration.instance_id == contact.instance_id
            and registration.reg_id == contact.reg_id
        )
    return _same_contact(
        contact.advertised_uri,
        registration.advertised_contact_uri or registration.contact_uri,
    )


def _contact_for_source_flow(
    contact_uri: str,
    addr: tuple[str, int],
    transport: str,
) -> str:
    """Pin a REGISTER binding to the authenticated signaling flow.

    The Contact user and non-transport URI parameters remain intact, while an
    endpoint cannot turn its authenticated account into an arbitrary network
    target.  This is also the NAT-friendly behavior expected for a registrar
    that receives REGISTER directly rather than through a trusted edge proxy.
    """

    advertised = sip.parse_sip_uri(contact_uri)
    source_host = str(addr[0] or "").strip()
    if ":" in source_host and not source_host.startswith("["):
        source_host = f"[{source_host}]"
    source_port = int(addr[1])
    if not source_host or not 1 <= source_port <= 65535:
        raise sip.SipError("REGISTER source flow is invalid")
    actual_transport = str(transport or "UDP").strip().lower()
    had_transport = any(
        key.lower() == "transport" for key, _value in advertised.params
    )
    params = tuple(
        (key, value)
        for key, value in advertised.params
        if key.lower() != "transport"
    )
    if had_transport or actual_transport != "udp":
        params += (("transport", actual_transport),)
    return str(
        sip.SipUri(
            user=advertised.user,
            host=source_host,
            port=source_port,
            params=params,
        )
    )


class SipRegistrar:
    def __init__(
        self,
        *,
        enabled: bool,
        accounts: list[SipAccount],
        local_ip: str,
        local_sip_port: int,
        policy: RegistrarPolicy,
        on_registration_change: Callable[[str, bool], None] | None = None,
        on_source_block: Callable[[str, int], None] | None = None,
    ) -> None:
        if policy is None:
            raise ValueError("Registrar policy must be explicitly configured")
        self.policy = policy
        self.on_source_block = on_source_block
        self.authentication_failures: OrderedDict[str, _SourceAuthenticationFailures] = OrderedDict()
        self.enabled = bool(enabled)
        self.local_ip = local_ip
        self.local_sip_port = int(local_sip_port)
        self.accounts = {account.username.casefold(): account for account in accounts}
        self._authentication_generations = {username: uuid.uuid4().hex for username in self.accounts}
        self._account_observers = set()
        self._contact_observers = set()
        self.registrations: dict[str, SipRegistration] = {}
        self.nonces: dict[str, float] = {}
        self._nonce_contexts: dict[str, _NonceContext] = {}
        self.nonce_uses: dict[
            tuple[str, str, str],
            tuple[int, tuple[Any, ...]],
        ] = {}
        self.source_nonces: dict[str, str] = {}
        self.last_sip_event = ""
        self.last_sip_status_code = 0
        self.last_sip_reason = ""
        self.on_registration_change = on_registration_change
        self._gruu_tokens = None

    def configure_policy(self, policy: RegistrarPolicy) -> None:
        """Apply configured admission policy without revoking existing Contacts."""
        if policy != self.policy:
            self.authentication_failures.clear()
            self.policy = policy

    def _prune_authentication_failures(self) -> None:
        now = time.monotonic()
        cutoff = now - self.policy.auth_failure_window
        for source, state in tuple(self.authentication_failures.items()):
            state.failures = {key: when for key, when in state.failures.items() if when > cutoff}
            if state.blocked_until <= now and not state.failures:
                self.authentication_failures.pop(source, None)

    def source_block_remaining(self, source: str) -> int:
        """Return the in-memory source block lifetime without allocating state."""
        if not self.policy.auth_block_enabled:
            return 0
        self._prune_authentication_failures()
        state = self.authentication_failures.get(str(source))
        return max(0, math.ceil(state.blocked_until - time.monotonic())) if state else 0

    def _failed_authentication(self, request: sip.SipMessage, addr: tuple[str, int],
                               transport: str, status: _AuthorizationStatus) -> int:
        # A normal first challenge or an expired/replayed nonce is not a bad
        # password. Hash the complete transaction and credentials so an exact
        # retransmission counts once, while changed password guesses still count.
        if (not self.policy.auth_block_enabled or status is not _AuthorizationStatus.INVALID
                or not request.header_values("Authorization")):
            return 0
        self._prune_authentication_failures()
        source = str(addr[0])
        state = self.authentication_failures.get(source)
        if state is None:
            while len(self.authentication_failures) >= MAX_AUTH_FAILURE_SOURCES:
                # Retain active blocks before counters when the fixed budget is full.
                oldest = next((key for key, value in self.authentication_failures.items()
                    if value.blocked_until <= time.monotonic()), next(iter(self.authentication_failures)))
                self.authentication_failures.pop(oldest)
            state = _SourceAuthenticationFailures()
            self.authentication_failures[source] = state
        fingerprint = hashlib.sha256(repr((self._register_fingerprint(request, addr, transport),
            request.header_values("Authorization"))).encode()).digest()
        if fingerprint not in state.failures:
            state.failures[fingerprint] = time.monotonic()
            self.authentication_failures.move_to_end(source)
        if len(state.failures) < self.policy.auth_failure_threshold:
            return 0
        state.failures.clear()
        state.blocked_until = time.monotonic() + self.policy.auth_block_duration
        _LOGGER.warning("SIP authentication temporarily blocked source=%s duration=%ss",
            source, self.policy.auth_block_duration)
        if self.on_source_block is not None:
            try:
                self.on_source_block(source, self.policy.auth_block_duration)
            except Exception:
                _LOGGER.exception("SIP authentication block observer failed")
        return self.policy.auth_block_duration

    def _notify_registration_change(self, username: str, registered: bool) -> None:
        if self.on_registration_change is None:
            return
        try:
            self.on_registration_change(str(username), bool(registered))
        except Exception:  # pragma: no cover - runtime observer isolation
            _LOGGER.exception(
                "SIP registrar registration observer failed user=%s registered=%s",
                username,
                registered,
            )

    def update_accounts(self, accounts: list[SipAccount]) -> None:
        previous_accounts = self.accounts
        self.accounts = {account.username.casefold(): account for account in accounts}
        changed = {username for username in previous_accounts.keys() | self.accounts.keys()
                   if username not in previous_accounts or username not in self.accounts
                   or previous_accounts[username].enabled != self.accounts[username].enabled
                   or previous_accounts[username].digest_mode != self.accounts[username].digest_mode
                   or not hmac.compare_digest(previous_accounts[username].password.encode(),
                                              self.accounts[username].password.encode())}
        for username in changed:
            if username in self.accounts:
                self._authentication_generations[username] = uuid.uuid4().hex
            else:
                self._authentication_generations.pop(username, None)
        for nonce, context in tuple(self._nonce_contexts.items()):
            if context.account in changed:
                self.nonces.pop(nonce, None)
        self._prune_nonces()
        retained: dict[str, list[SipRegistration]] = {}
        retained_usernames: set[str] = set()
        for registration in self.registrations.values():
            key = registration.username.casefold()
            account = self.accounts.get(key)
            previous = previous_accounts.get(key)
            if (
                account is None
                or not account.enabled
                or previous is None
                or not hmac.compare_digest(previous.password.encode(), account.password.encode())
            ):
                continue
            registration.username = account.username
            retained.setdefault(account.username.casefold(), []).append(registration)
            retained_usernames.add(account.username.casefold())
        removed = {
            registration.username
            for registration in self.registrations.values()
            if registration.username.casefold() not in retained_usernames
        }
        registrations: dict[str, SipRegistration] = {}
        for wanted, bindings in retained.items():
            account = self.accounts[wanted]
            for registration in bindings:
                key = self._new_binding_key(registrations, account.username)
                registrations[key] = registration
        self.registrations = registrations
        for username in removed:
            self._notify_registration_change(username, False)
        if changed:
            for observer in tuple(self._account_observers):
                try:
                    observer(frozenset(changed))
                except Exception:
                    _LOGGER.exception("SIP account observer failed")

    def authentication_generation(self, username):
        """One private account lifetime, independent of Contact reachability."""
        account = self.accounts.get(str(username).casefold())
        return self._authentication_generations.get(str(username).casefold()) if account and account.enabled else None

    def subscribe_account_changes(self, observer):
        self._account_observers.add(observer)
        return lambda: self._account_observers.discard(observer)

    def subscribe_contact_changes(self, observer):
        """Observe individual clients, including on an already registered account."""
        self._contact_observers.add(observer)
        return lambda: self._contact_observers.discard(observer)

    def _contacts_changed(self, usernames):
        for observer in tuple(self._contact_observers):
            try:
                observer(usernames)
            except Exception:  # Keep registrar transactions independent of HA observers.
                _LOGGER.exception("SIP Contact observer failed")

    def _registrations(self, username: str) -> list[SipRegistration]:
        wanted = str(username or "").casefold()
        return [
            registration
            for registration in self.registrations.values()
            if registration.username.casefold() == wanted
        ]

    def registered_contacts(self, username: str) -> tuple[SipRegistration, ...]:
        """Return every live Contact for one logical SIP account."""

        self.expire()
        return tuple(
            sorted(
                self._registrations(username),
                key=lambda registration: (-registration.q, registration.contact_uri),
            )
        )

    def select_outbound_flow(self, username: str, uri: sip.SipUri, *, allow_ordinary=False) -> AuthenticatedOutboundFlow | None:
        """Select only the resolved account's exact authenticated UDP Contact."""
        account = self.accounts.get(username.casefold())
        if account is None or not account.enabled:
            return None
        for binding in self.registered_contacts(account.username):
            if (binding.outbound or allow_ordinary) and binding.transport.upper() == "UDP" and binding.contact_uri == str(uri):
                return AuthenticatedOutboundFlow(self, binding.username, binding.contact_uri,
                    binding.capability_generation, binding.flow_key, binding.outbound)
        return None

    def resolve_outbound_flow(self, selected: AuthenticatedOutboundFlow) -> SipRegistration | None:
        """Fence expiry, owner replacement, revocation and binding ABA."""
        if selected.registrar is not self:
            return None
        account = self.accounts.get(selected.username.casefold())
        if account is None or not account.enabled:
            return None
        return next((binding for binding in self.registered_contacts(selected.username)
            if binding.outbound == selected.outbound and binding.transport.upper() == "UDP"
            and binding.capability_generation == selected.generation
            and binding.contact_uri == selected.contact_uri and binding.flow_key == selected.flow_key), None)

    def resolve_gruu(self, uri: sip.SipUri) -> tuple[SipRegistration, ...] | None:
        """Return only the addressed instance; None denotes an ordinary AoR."""
        params = {key.casefold(): value for key, value in uri.params}
        if "gr" not in params:
            return None
        if self._gruu_tokens is None:
            return ()
        if uri.user.startswith("tgruu-"):
            identity = self._gruu_tokens.temporary_identity(uri)
            if identity is None:
                return ()
            account, instance, epoch = identity
            return tuple(item for item in self.registered_contacts(account)
                         if item.instance_id == instance and item.gruu_epoch == epoch)
        return tuple(item for item in self.registered_contacts(uri.user)
                     if item.instance_id and params["gr"] == self._gruu_tokens.public_id(uri.user, item.instance_id))

    def local_gruu_target(self, uri: sip.SipUri) -> sip.SipUri | None:
        """Resolve an issued instance address without rewriting its Request-URI."""
        if (uri.host.casefold() != self.local_ip.casefold()
                or sip.sip_default_port(uri) != self.local_sip_port):
            return None
        contacts = self.resolve_gruu(uri)
        if not contacts:
            return None
        binding = max(contacts, key=lambda item: (item.q, item.expires_at, item.cseq))
        return sip.parse_sip_uri(binding.contact_uri)

    @staticmethod
    def _new_binding_key(
        registrations: dict[str, SipRegistration],
        username: str,
    ) -> str:
        if username not in registrations:
            return username
        index = 2
        while f"{username}#{index}" in registrations:
            index += 1
        return f"{username}#{index}"

    def remove_registration(self, username: str) -> None:
        wanted = str(username or "").casefold()
        removed_username = ""
        for key in list(self.registrations):
            registration = self.registrations[key]
            if registration.username.casefold() == wanted:
                self.registrations.pop(key, None)
                removed_username = registration.username
        if removed_username:
            self._notify_registration_change(removed_username, False)
            self._contacts_changed({removed_username})

    def remove_contact(self, flow_key: tuple) -> bool:
        """Revoke one exact authenticated binding without disturbing shared clients."""
        for key, registration in tuple(self.registrations.items()):
            if registration.flow_key == flow_key:
                self.registrations.pop(key)
                if not self._registrations(registration.username):
                    self._notify_registration_change(registration.username, False)
                self._contacts_changed({registration.username})
                return True
        return False

    def remove_flow(self, host: str, port: int, transport: str) -> bool:
        """Remove Contact bindings whose authenticated signaling flow closed."""

        wanted_host = str(host or "")
        wanted_port = int(port)
        wanted_transport = str(transport or "").upper()
        for nonce, context in tuple(self._nonce_contexts.items()):
            if context.flow == (wanted_host, wanted_port, wanted_transport):
                self.nonces.pop(nonce, None)
        self._prune_nonces()
        affected = {
            registration.username.casefold(): registration.username
            for registration in self.registrations.values()
            if registration.source_host == wanted_host
            and registration.source_port == wanted_port
            and registration.transport.upper() == wanted_transport
        }
        if not affected:
            return False
        self.registrations = {
            key: registration
            for key, registration in self.registrations.items()
            if not (
                registration.source_host == wanted_host
                and registration.source_port == wanted_port
                and registration.transport.upper() == wanted_transport
            )
        }
        remaining = {
            registration.username.casefold() for registration in self.registrations.values()
        }
        for username_key, username in affected.items():
            if username_key not in remaining:
                _LOGGER.info(
                    "SIP registrar removed final binding for closed %s flow user=%s",
                    wanted_transport,
                    username,
                )
                self._notify_registration_change(username, False)
        self._contacts_changed(affected.values())
        return True

    def registration_matches_source(
        self,
        username: str,
        host: str,
        port: int,
        transport: str,
    ) -> bool:
        """Authenticate an in-dialog origin against its live REGISTER flow."""

        self.expire()
        account = self.accounts.get(username.casefold())
        if account is None or not account.enabled:
            return False
        return any(
            registration.source_host == str(host or "")
            and int(registration.source_port) == int(port)
            and registration.transport.upper() == str(transport or "").upper()
            for registration in self._registrations(username)
        )

    def _prune_nonces(self) -> None:
        now = time.time()
        self.nonces = {key: exp for key, exp in self.nonces.items() if exp > now}
        active = set(self.nonces)
        self._nonce_contexts = {key: value for key, value in self._nonce_contexts.items() if key in active}
        self.nonce_uses = {
            key: value for key, value in self.nonce_uses.items() if key[0] in active
        }
        self.source_nonces = {
            source: nonce
            for source, nonce in self.source_nonces.items()
            if nonce in active
        }

    def _challenge(
        self,
        source: str = "",
        *,
        force_new: bool = False,
        stale: bool = False,
        account: SipAccount | None = None,
        request: sip.SipMessage | None = None,
        addr: tuple[str, int] | None = None,
        transport: str = "",
    ) -> tuple[str, str]:
        self._prune_nonces()
        mode = account.digest_mode if account is not None and account.enabled else AccountDigestMode.MODERN
        algorithm = "SHA-256" if mode is AccountDigestMode.MODERN else "MD5"
        context = _NonceContext(algorithm)
        if mode is AccountDigestMode.LEGACY_2069:
            if request is None or addr is None or request.method not in {"REGISTER", "INVITE"}:
                raise ValueError("Legacy SIP challenge requires an initial request and flow")
            context.account = account.username.casefold()
            context.method, context.uri = request.method, request.uri
            context.flow = (str(addr[0]), int(addr[1]), transport.upper())
            context.admit_until = time.monotonic() + LEGACY_NONCE_TTL
        # A challenge for another account, method or flow can never authorize
        # an RFC 2069 request. Modern challenges also pin their algorithm.
        cache_key = repr((source, context.account, algorithm, context.method, context.uri, context.flow)) if source else ""
        cached_nonce = self.source_nonces.get(cache_key) if cache_key else None
        cached = self._nonce_contexts.get(cached_nonce or "")
        if (not force_new and cached is not None and cached_nonce in self.nonces
                and (not cached.legacy or (cached.used_fingerprint is None and time.monotonic() < cached.admit_until))):
            nonce = cached_nonce
        else:
            nonce = ""
        while not nonce and len(self.nonces) >= MAX_ACTIVE_NONCES:
            expired_nonce = next(iter(self.nonces))
            self.nonces.pop(expired_nonce)
            self._nonce_contexts.pop(expired_nonce, None)
            self.nonce_uses = {
                key: value
                for key, value in self.nonce_uses.items()
                if key[0] != expired_nonce
            }
            self.source_nonces = {
                key: value
                for key, value in self.source_nonces.items()
                if value != expired_nonce
            }
        if not nonce:
            nonce = token_hex(16)
            self.nonces[nonce] = time.time() + (LEGACY_NONCE_TTL if context.legacy else NONCE_TTL)
            self._nonce_contexts[nonce] = context
            if cache_key:
                self.source_nonces[cache_key] = nonce
        qop = "" if context.legacy else ', qop="auth"'
        return nonce, (
            f'Digest realm="{REALM}", nonce="{nonce}", algorithm={algorithm}{qop}'
            f'{", stale=true" if stale else ""}'
        )

    def _valid_nonce(self, nonce: str) -> bool:
        self._prune_nonces()
        return bool(nonce and nonce in self.nonces)

    @staticmethod
    def _register_fingerprint(
        request: sip.SipMessage,
        addr: tuple[str, int],
        transport: str,
    ) -> tuple[Any, ...]:
        return (
            request.method,
            request.uri,
            request.header("Call-ID"),
            request.header("CSeq"),
            request.header_values("Via")[:1],
            request.header_values("Contact"),
            request.header("Expires"),
            str(addr[0]),
            int(addr[1]),
            str(transport or "").upper(),
        )

    def _check_authorization(
        self,
        request: sip.SipMessage,
        account: SipAccount,
        addr: tuple[str, int],
        transport: str,
    ) -> _AuthorizationStatus:
        if (len(request.header_values("Authorization")) != 1
                or not request.header("Authorization").lower().startswith("digest ")):
            return _AuthorizationStatus.INVALID
        params = parse_digest_challenge(request.header("Authorization"))
        nonce = params.get("nonce", "")
        if not self._valid_nonce(nonce):
            return (
                _AuthorizationStatus.STALE
                if nonce
                else _AuthorizationStatus.INVALID
            )
        context = self._nonce_contexts.get(nonce)
        if context is None or (context.account and context.account != account.username.casefold()):
            return _AuthorizationStatus.INVALID
        if account.digest_mode is AccountDigestMode.MODERN and context.algorithm != "SHA-256":
            return _AuthorizationStatus.INVALID
        fingerprint = self._legacy_fingerprint(request, addr, transport) if context.legacy else None
        if context.legacy:
            if (account.digest_mode is not AccountDigestMode.LEGACY_2069
                    or (request.method, request.uri, (str(addr[0]), int(addr[1]), transport.upper()))
                    != (context.method, context.uri, context.flow)):
                return _AuthorizationStatus.INVALID
            if context.used_fingerprint is not None:
                # INVITE retransmission belongs to the listener's transaction.
                # Re-entering admission after that owner is gone is a replay.
                return (_AuthorizationStatus.VALID if request.method == "REGISTER"
                    and fingerprint == context.used_fingerprint else _AuthorizationStatus.STALE)
            if time.monotonic() >= context.admit_until:
                return _AuthorizationStatus.STALE
        auth_uri = params.get("uri", "")
        if not (auth_uri == request.uri if context.legacy else _register_digest_uri_matches(auth_uri, request.uri)):
            return _AuthorizationStatus.INVALID
        try:
            _algorithm, cnonce, nonce_count = verify_digest_authorization(
                authorization_header=request.header("Authorization"),
                username=account.username,
                password=account.password,
                method=request.method,
                uri=auth_uri,
                realm=REALM,
                nonce=nonce,
                body=request.body,
                offered_algorithms=frozenset({context.algorithm}),
                offered_qops=frozenset({"", "auth"} if context.legacy else {"auth"}),
                legacy_no_qop=context.legacy,
            )
        except (TypeError, ValueError):
            return _AuthorizationStatus.INVALID
        if context.legacy:
            context.used_fingerprint = fingerprint
            self.nonces[nonce] = time.time() + LEGACY_RETRANSMISSION_TTL
            return _AuthorizationStatus.VALID
        use_key = (nonce, account.username.casefold(), cnonce)
        fingerprint = self._register_fingerprint(request, addr, transport) if request.method == "REGISTER" else ()
        previous = self.nonce_uses.get(use_key)
        if previous is not None:
            previous_count, previous_fingerprint = previous
            if nonce_count < previous_count:
                return _AuthorizationStatus.STALE
            if nonce_count == previous_count:
                return (
                    _AuthorizationStatus.VALID
                    if request.method == "REGISTER" and fingerprint == previous_fingerprint
                    else _AuthorizationStatus.STALE
                )
        if use_key not in self.nonce_uses and len(self.nonce_uses) >= MAX_NONCE_USE_RECORDS:
            # Forget a counter only when its nonce is no longer usable.
            oldest_nonce = next(iter(self.nonce_uses))[0]
            self.nonces.pop(oldest_nonce, None)
            self._prune_nonces()
            if nonce == oldest_nonce:
                return _AuthorizationStatus.STALE
        self.nonce_uses[use_key] = (nonce_count, fingerprint)
        return _AuthorizationStatus.VALID

    @staticmethod
    def _legacy_fingerprint(request: sip.SipMessage, addr: tuple[str, int], transport: str) -> bytes:
        """Bind every signed/retransmitted byte and the authenticated flow."""
        return hashlib.sha256(repr((request.method, request.uri, tuple(request.headers),
            request.body, str(addr[0]), int(addr[1]), transport.upper())).encode()).digest()

    def authorize_invite(self, request: sip.SipMessage, addr: tuple[str, int],
                         transport: str) -> tuple[SipAccount | None, str, str]:
        """Authenticate an initial INVITE independently of REGISTER bindings."""
        if self.source_block_remaining(addr[0]):
            return None, "", sip.make_tag()
        header = request.header("Authorization")
        params = parse_digest_challenge(header)
        account = self.accounts.get(params.get("username", "").casefold())
        challenge_account = account
        if challenge_account is None:
            try:
                # This untrusted identity selects a challenge, never a principal.
                claimed = sip.parse_sip_uri(_extract_uri(request.header("From"))).user
                challenge_account = self.accounts.get(claimed.casefold())
            except (TypeError, ValueError, sip.SipError):
                pass
        status = _AuthorizationStatus.INVALID
        if (self.enabled and account is not None and account.enabled and header.lower().startswith("digest ")
                and len(request.header_values("Authorization")) == 1):
            status = self._check_authorization(request, account, addr, transport)
            if status is _AuthorizationStatus.VALID:
                return account, "", ""
        self._failed_authentication(request, addr, transport, status)
        source = f"{transport.upper()}:{addr[0]}"
        stale = status is _AuthorizationStatus.STALE
        nonce, challenge = self._challenge(
            source, stale=stale, force_new=stale, account=challenge_account,
            request=request, addr=addr, transport=transport,
        )
        # A stateless rejection has a repeatable To tag and retains no INVITE,
        # dialog, SDP, media ports or retransmission task (RFC 3261, 8.2.7).
        transaction = (request.header("Call-ID"), request.header("CSeq"), request.header("Via"),
                       request.header("From"), request.header("To"))
        tag = hmac.new(nonce.encode(), repr(transaction).encode(), hashlib.sha256).hexdigest()[:24]
        return None, challenge, tag

    def account_for_source(
        self,
        addr: tuple[str, int],
        transport: str,
        *,
        username: str | None = None,
    ) -> SipAccount | None:
        """Resolve an unambiguous enabled identity registered on this flow."""

        self.expire()
        candidates = [
            account for account in self.accounts.values()
            if account.enabled
            and (username is None or account.username.casefold() == username.casefold())
            and self.registration_matches_source(account.username, addr[0], addr[1], transport)
        ]
        return candidates[0] if len(candidates) == 1 else None

    async def handle_register(self, request: sip.SipMessage, addr: tuple[str, int], transport: str) -> SipRegisterResult:
        self._prune_nonces()
        context = self._nonce_contexts.get(parse_digest_challenge(request.header("Authorization")).get("nonce", ""))
        account = self.accounts.get(context.account) if context is not None else None
        if (self.enabled and account is not None and account.enabled
                and account.digest_mode is AccountDigestMode.LEGACY_2069
                and context is not None and context.legacy and context.register_result is not None
                and context.used_fingerprint == self._legacy_fingerprint(request, addr, transport)):
            # Return the original response without extending the lease or
            # repeating Contact mutation, including unregister/query requests.
            return context.register_result
        result = await self._handle_register(request, addr, transport)
        if (context is not None and context.legacy
                and context.used_fingerprint == self._legacy_fingerprint(request, addr, transport)):
            context.register_result = result
        return result

    async def _handle_register(self, request: sip.SipMessage, addr: tuple[str, int], transport: str) -> SipRegisterResult:
        self.last_sip_event = "REGISTER"
        if not self.enabled:
            return self._result(405, "Method Not Allowed")
        remaining = self.source_block_remaining(addr[0])
        if remaining:
            return self._result(403, "Forbidden", (("Retry-After", str(remaining)),))
        try:
            sip.parse_sip_uri(request.uri)
            username = _extract_register_username(request)
        except Exception:
            return self._result(400, "Bad Request")
        account = self.accounts.get(username.casefold())
        source_key = f"{str(transport or '').upper()}:{addr[0]}"
        authorization_status = (
            (_AuthorizationStatus.STALE if (nonce := parse_digest_challenge(
                request.header("Authorization")).get("nonce")) and not self._valid_nonce(nonce)
                else _AuthorizationStatus.INVALID)
            if account is None or not account.enabled
            else self._check_authorization(request, account, addr, transport)
        )
        if (
            account is None
            or not account.enabled
            or authorization_status is not _AuthorizationStatus.VALID
        ):
            remaining = self._failed_authentication(request, addr, transport, authorization_status)
            if remaining:
                return self._result(403, "Forbidden", (("Retry-After", str(remaining)),))
            stale = authorization_status is _AuthorizationStatus.STALE
            _nonce, challenge = self._challenge(
                source_key,
                force_new=stale,
                stale=stale,
                account=account, request=request, addr=addr, transport=transport,
            )
            return self._result(
                401,
                "Unauthorized",
                (("WWW-Authenticate", challenge),),
            )

        try:
            cseq = _register_cseq(request)
        except (TypeError, ValueError):
            return self._bad_request("invalid CSeq")
        call_id = request.header("Call-ID").strip()
        if not call_id:
            return self._bad_request("missing Call-ID")

        self.expire()
        raw_contacts = [
            value.strip() for value in request.header_values("Contact") if value.strip()
        ]
        if not raw_contacts:
            return self._result(
                200,
                "OK",
                self._contact_response_headers(account.username),
            )

        contacts = _register_contacts(request)
        # Contact parsing is atomic at the registrar boundary. The public
        # helper remains tolerant for phonebook parsing, but a REGISTER cannot
        # partially apply only its syntactically valid bindings.
        if not contacts or len(contacts) != len(raw_contacts):
            return self._bad_request("invalid Contact")
        wildcard = [contact for contact in contacts if contact[0] == "*"]
        if wildcard and (
            len(contacts) != 1
            or request.header("Expires").strip() != "0"
        ):
            return self._bad_request("invalid wildcard Contact")

        prepared: list[_PreparedContact] = []
        seen_contacts: set[str] = set()
        for advertised_contact_uri, expires, raw_contact in contacts:
            if 0 < expires < self.policy.min_expires:
                return self._result(423, "Interval Too Brief",
                    (("Min-Expires", str(self.policy.min_expires)),))
            expires = min(expires, self.policy.max_expires)
            if advertised_contact_uri == "*":
                prepared.append(_PreparedContact("*", 0, "", 1.0))
                continue
            try:
                q = _contact_q(raw_contact)
                instance_id, reg_id, outbound = _outbound_contact(
                    request,
                    raw_contact,
                )
                contact_uri = (
                    _contact_for_source_flow(
                        advertised_contact_uri,
                        addr,
                        transport,
                    )
                    if expires > 0
                    else ""
                )
            except (TypeError, ValueError, sip.SipError) as err:
                return self._bad_request(str(err) or "invalid Contact parameters")
            identity = (
                f"{instance_id.casefold()}:{reg_id}"
                if outbound
                else advertised_contact_uri.casefold()
            )
            if identity in seen_contacts:
                return self._bad_request("duplicate Contact")
            seen_contacts.add(identity)
            prepared.append(
                _PreparedContact(
                    advertised_contact_uri,
                    expires,
                    contact_uri,
                    q,
                    instance_id,
                    reg_id,
                    outbound,
                )
            )

        current_bindings = self._registrations(account.username)
        for contact in prepared:
            if contact.advertised_uri == "*":
                continue
            current = next(
                (
                    registration
                    for registration in current_bindings
                    if _registration_matches_contact(registration, contact)
                ),
                None,
            )
            if current is None or current.call_id != call_id:
                continue
            if cseq < current.cseq:
                return self._result(
                    500,
                    "Server Internal Error",
                    (("Retry-After", "0"),),
                )
            if cseq == current.cseq:
                # An authenticated retransmission returns the current complete
                # binding set without extending expiration or re-notifying HA.
                return self._result(
                    200,
                    "OK",
                    self._contact_response_headers(account.username),
                )

        if not wildcard:
            added = removed = 0
            for contact in prepared:
                exists = any(_registration_matches_contact(binding, contact) for binding in current_bindings)
                added += int(contact.expires > 0 and not exists)
                removed += int(contact.expires <= 0 and exists)
            if added and len(current_bindings) + added - removed > self.policy.contact_limit:
                return self._result(403, "Too Many Contacts")

        was_registered = bool(current_bindings)
        next_registrations = dict(self.registrations)
        wanted = account.username.casefold()
        if wildcard:
            next_registrations = {
                key: registration
                for key, registration in next_registrations.items()
                if registration.username.casefold() != wanted
            }
        else:
            now = time.time()
            for contact in prepared:
                key = next(
                    (
                        candidate_key
                        for candidate_key, registration in next_registrations.items()
                        if registration.username.casefold() == wanted
                        and _registration_matches_contact(registration, contact)
                    ),
                    None,
                )
                if contact.expires <= 0:
                    if key is not None:
                        next_registrations.pop(key, None)
                    continue
                if key is None:
                    key = self._new_binding_key(
                        next_registrations,
                        account.username,
                    )
                epoch = public_gruu = temporary_gruu = ""
                if contact.instance_id and "gruu" in sip.option_tags(request, "Supported"):
                    from ...core.sip_gruu import GruuTokens
                    if self._gruu_tokens is None:
                        self._gruu_tokens = GruuTokens()
                    previous_binding = next_registrations.get(key)
                    reset_temporary = previous_binding is not None and previous_binding.call_id != call_id
                    epoch = (token_hex(16) if reset_temporary else
                             next((item.gruu_epoch for item in next_registrations.values()
                                   if item.username.casefold() == account.username.casefold()
                                   and item.instance_id == contact.instance_id and item.gruu_epoch), token_hex(16)))
                    aor = sip.parse_sip_uri(request.header("To"))
                    location = sip.parse_sip_uri(request.uri)
                    aor = replace(aor, port=aor.port or location.port or self.local_sip_port)
                    public_gruu, temporary_gruu = self._gruu_tokens.issue(aor, contact.instance_id, epoch)
                    for binding_key, binding in tuple(next_registrations.items()):
                        if binding.username.casefold() == account.username.casefold() and binding.instance_id == contact.instance_id:
                            next_registrations[binding_key] = replace(binding, gruu_epoch=epoch,
                                public_gruu=public_gruu, temporary_gruu=temporary_gruu)
                previous_binding = next_registrations.get(key)
                updated_binding = SipRegistration(
                    username=account.username,
                    contact_uri=contact.contact_uri,
                    source_host=addr[0],
                    source_port=int(addr[1]),
                    transport=transport,
                    expires_at=now + contact.expires,
                    advertised_contact_uri=contact.advertised_uri,
                    user_agent=request.header("User-Agent"),
                    call_id=call_id,
                    cseq=cseq,
                    q=contact.q,
                    instance_id=contact.instance_id,
                    reg_id=contact.reg_id,
                    outbound=contact.outbound,
                    gruu_epoch=epoch, public_gruu=public_gruu, temporary_gruu=temporary_gruu,
                )
                if previous_binding is not None and previous_binding.flow_key == updated_binding.flow_key:
                    updated_binding.capability_generation = previous_binding.capability_generation
                    if previous_binding.user_agent == updated_binding.user_agent:
                        updated_binding.capabilities = previous_binding.capabilities
                        updated_binding.capability_observed_at = previous_binding.capability_observed_at
                        updated_binding.capability_valid_until = previous_binding.capability_valid_until
                        updated_binding.capability_probe_due = previous_binding.capability_probe_due
                        updated_binding.capability_source_generation = previous_binding.capability_source_generation
                        updated_binding.capability_source_flow = previous_binding.capability_source_flow
                        updated_binding.capability_source_user_agent = previous_binding.capability_source_user_agent
                        updated_binding.capability_observation_id = previous_binding.capability_observation_id
                        if updated_binding.capability_valid_until:
                            now = time.monotonic()
                            lease = max(0, updated_binding.expires_at - time.time())
                            updated_binding.capability_valid_until = min(updated_binding.capability_valid_until, now + lease)
                            updated_binding.schedule_capability_renewal(now, lease)
                next_registrations[key] = updated_binding

        self.registrations = next_registrations
        self._contacts_changed({account.username})
        is_registered = bool(self._registrations(account.username))
        if was_registered != is_registered:
            self._notify_registration_change(account.username, is_registered)
        if is_registered:
            _LOGGER.debug(
                "SIP registrar updated user=%s transport=%s active_contacts=%s request_contacts=%s",
                account.username,
                transport.upper(),
                len(self._registrations(account.username)),
                len(prepared),
            )
        else:
            _LOGGER.info(
                "SIP registrar unregistered final contact user=%s transport=%s",
                account.username,
                transport.upper(),
            )
        return self._result(
            200,
            "OK",
            self._contact_response_headers(account.username),
        )

    def _contact_response_headers(
        self,
        username: str,
    ) -> tuple[tuple[str, str], ...]:
        now = time.time()
        registrations = self.registered_contacts(username)
        headers = [
            (
                "Contact",
                f"<{registration.advertised_contact_uri or registration.contact_uri}>"
                f";expires={max(0, math.ceil(registration.expires_at - now))}"
                f";q={registration.q:g}",
            )
            for registration in registrations
        ]
        for index, registration in enumerate(registrations):
            key, value = headers[index]
            if registration.outbound or registration.public_gruu:
                value += f';+sip.instance="<{registration.instance_id}>"'
            if registration.outbound:
                value += f";reg-id={registration.reg_id}"
            if registration.public_gruu:
                value += f';pub-gruu="{registration.public_gruu}";temp-gruu="{registration.temporary_gruu}"'
            headers[index] = key, value
        if any(item.public_gruu for item in registrations):
            headers.append(("Supported", "gruu"))
        if any(registration.outbound for registration in registrations):
            headers.extend(
                (("Require", "outbound"), ("Supported", "outbound"), ("Flow-Timer", "25"))
            )
        return tuple(headers)

    def _result(self, status: int, reason: str, headers: tuple[tuple[str, str], ...] = ()) -> SipRegisterResult:
        self.last_sip_status_code = int(status)
        self.last_sip_reason = reason
        return SipRegisterResult(status, reason, headers)

    def _bad_request(self, detail: str) -> SipRegisterResult:
        _LOGGER.warning("SIP registrar rejected REGISTER: %s", detail)
        return self._result(400, "Bad Request")

    def expire(self) -> bool:
        now = time.time()
        monotonic = time.monotonic()
        previously_registered = {
            registration.username.casefold(): registration.username
            for registration in self.registrations.values()
        }
        old = self.registrations
        self.registrations = {key: reg for key, reg in self.registrations.items() if reg.expires_at > now}
        expired = old.keys() - self.registrations.keys()
        stale = set()
        for binding in self.registrations.values():
            if binding.capability_valid_until and binding.capability_valid_until <= monotonic:
                binding.capabilities = None
                binding.capability_observed_at = binding.capability_valid_until = 0
                binding.capability_refresh_at = 0
                binding.capability_probe_due = True
                stale.add(binding.username)
            elif binding.capability_refresh_at and binding.capability_refresh_at <= monotonic:
                binding.capability_refresh_at = 0
                binding.capability_probe_due = True
        if expired or stale:
            self._contacts_changed({old[key].username for key in expired} | stale)
        still_registered = {
            registration.username.casefold() for registration in self.registrations.values()
        }
        for wanted, username in previously_registered.items():
            if wanted not in still_registered:
                _LOGGER.info("SIP registrar expired final binding user=%s", username)
                self._notify_registration_change(username, False)
        return bool(expired)

    def next_expiration_at(self) -> float | None:
        """Return the nearest live Contact expiry, if registrations exist."""

        self.expire()
        now, monotonic = time.time(), time.monotonic()
        deadlines = [registration.expires_at for registration in self.registrations.values()]
        deadlines.extend(now + max(0, registration.capability_valid_until - monotonic)
                         for registration in self.registrations.values() if registration.capability_valid_until)
        deadlines.extend(now + max(0, registration.capability_refresh_at - monotonic)
                         for registration in self.registrations.values() if registration.capability_refresh_at)
        return min(deadlines, default=None)

    def options_source_current(self, evidence: ContactOptionsEvidence) -> bool:
        """Only the still-current observation may narrow a new initial offer."""
        return any(binding.contact_uri == evidence.uri
                   and binding.capability_generation == evidence.generation
                   and binding.flow_key == evidence.flow_key and binding.user_agent == evidence.user_agent
                   and binding.capabilities_fresh and binding.capability_observation_id == evidence.observation_id
                   for binding in self.registered_contacts(evidence.username))

    def options_binding_current(self, evidence: ContactOptionsEvidence) -> bool:
        """Baseline retry needs the same live flow, not a still-trusted catalog."""
        return any(binding.contact_uri == evidence.uri
                   and binding.capability_generation == evidence.generation
                   and binding.flow_key == evidence.flow_key
                   for binding in self.registered_contacts(evidence.username))

    def incoming_contact(self, username: str, host: str, port: int, transport: str,
                         *, contact_uri: str = "") -> RosterEntry | None:
        """Resolve facts only inside the authenticated source flow, never its sibling."""
        bindings = [binding for binding in self.registered_contacts(username)
                    if binding.source_host == host and binding.source_port == int(port)
                    and binding.transport.upper() == transport.upper()]
        if contact_uri:
            bindings = [binding for binding in bindings if binding.contact_uri == contact_uri
                        or binding.advertised_contact_uri == contact_uri]
        if len(bindings) != 1:
            return None
        binding = bindings[0]
        account = self.accounts.get(username.casefold())
        if account is None or not account.enabled:
            return None
        return self.entry_for_bindings(account, (binding,))

    def discard_options(self, evidence: ContactOptionsEvidence) -> None:
        for binding in self.registered_contacts(evidence.username):
            if (binding.contact_uri == evidence.uri and binding.capability_generation == evidence.generation
                    and binding.flow_key == evidence.flow_key and binding.user_agent == evidence.user_agent
                    and binding.capability_observation_id == evidence.observation_id):
                binding.capabilities = None
                binding.capability_observed_at = binding.capability_valid_until = 0
                binding.capability_refresh_at = 0
                binding.capability_probe_due = False
                self._contacts_changed({binding.username})
                return

    def roster_entries(self) -> list[RosterEntry]:
        return self.registered_roster_entries()

    def registered_roster_entries(self, *, instance_uri: sip.SipUri | None = None) -> list[RosterEntry]:
        self.expire()
        selected = self.resolve_gruu(instance_uri) if instance_uri is not None else None
        selected_user = selected[0].username.casefold() if selected else ""
        entries: list[RosterEntry] = []
        registered_usernames = sorted(
            {registration.username.casefold() for registration in self.registrations.values()}
        )
        for username in registered_usernames:
            account = self.accounts.get(username)
            if account is None or not account.enabled:
                continue
            registrations = (selected if selected_user == username else self.registered_contacts(account.username))
            if not registrations:
                continue
            entries.append(self.entry_for_bindings(account, tuple(registrations)))
        return entries

    def entry_for_bindings(self, account: SipAccount,
                           registrations: tuple[SipRegistration, ...]) -> RosterEntry:
        """Project one account once, also for a single authenticated incoming Contact."""
        registration = registrations[0]
        return RosterEntry(
            id=account.username,
            account_username=account.username,
            name=account.roster_name,
            sip_uri=registration.contact_uri,
            contact_leases=tuple(ContactLease(account.username, binding.contact_uri, binding.capability_generation)
                                 for binding in registrations),
            extension=account.extension,
            metadata={
                **registration.capability_fields(),
                "sip_transport": registration.transport.lower(),
                "registered": True,
                "user_agent": registration.user_agent,
                "sip_profile": (
                    "dahua"
                    if supports_dahua_pcm(registration.user_agent)
                    else ""
                ),
                "conference_group": account.conference_group,
                "conference_ring": bool(account.conference_ring),
                "ring_group": account.ring_group,
                "sip_contacts": [
                    {
                        **binding.capability_fields(),
                        "uri": binding.contact_uri,
                        "transport": binding.transport.lower(),
                        "q": binding.q,
                        "user_agent": binding.user_agent,
                        "sip_profile": (
                            "dahua"
                            if supports_dahua_pcm(binding.user_agent)
                            else ""
                        ),
                    }
                    for binding in registrations
                ],
            },
        )

    def snapshot(self) -> dict[str, Any]:
        self.expire()
        registered_users = {
            registration.username.casefold() for registration in self.registrations.values()
        }
        return {
            "registrar_enabled": self.enabled,
            "registrar_accounts": len(self.accounts),
            "registrar_registered": len(registered_users),
            "registrar_binding_count": len(self.registrations),
            "registrar_bindings": [reg.snapshot() for reg in self.registrations.values()],
            "registrar_last_sip_event": self.last_sip_event,
            "registrar_last_sip_status_code": self.last_sip_status_code,
            "registrar_last_sip_reason": self.last_sip_reason,
        }
