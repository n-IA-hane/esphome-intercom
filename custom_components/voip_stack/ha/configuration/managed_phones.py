# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Private, config-entry-backed ownership of managed ESPHome SIP accounts."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field

from ..runtime.esphome_inventory import device_info, normalize_mac, verified_action_names
from ...drivers.sip.sip_registrar import validate_managed_username
from ...pbx.account.membership import normalize_phone_queues

CONF_MANAGED_PHONES = "managed_esphome_phones"
CONF_ESPHOME_ENROLLMENTS = "esphome_sip_enrollments"
MANAGED_ACCOUNT_ID = "ha"
# Manual IDs cannot contain a colon. Additional accounts never claim the
# unique device/route identity used by the handset's original HA line.
EXTRA_LINE_IDS = ("ha:2", "ha:3", "ha:4")
EXTRA_LINE = "esphome_line"
REGISTER_HA_ACCOUNT = "register_ha_account"
MANAGED_ACTIONS = frozenset({"set_ha_display_name", "set_account", REGISTER_HA_ACCOUNT})
_UNSET = object()


class ManagedNameError(ValueError):
    """A firmware or configuration change is needed before enrollment."""

    def __init__(self, issue, *, value=None):
        super().__init__(issue)
        self.issue = issue
        self.value = value


def managed_device_username(native) -> str:
    """Use ESPHome's effective friendly name, whose native suffix is already applied."""
    info = device_info(native)
    try:
        return validate_managed_username(info.friendly_name or info.name)
    except ValueError as exc:
        raise ManagedNameError("esphome_account_name") from exc


@dataclass(frozen=True, slots=True)
class ManagedPhone:
    """A credential and its physical owner, never a public directory record."""

    device_id: str
    origin_entry_id: str
    mac: str
    password: str = field(repr=False)
    username: str
    endpoint_id: str = ""
    display_name: str = ""
    route_id: str = ""
    api_host: str = ""
    extension: str = ""
    ring_group: str = ""
    queues: tuple[str, ...] = ()
    conference_group: str = ""
    conference_ring: bool = False
    active: bool = True

    def __post_init__(self):
        object.__setattr__(self, "queues", normalize_phone_queues(self.queues))
        mac = normalize_mac(self.mac)
        username = validate_managed_username(self.username)
        endpoint_id = self.endpoint_id or username
        if (not all(isinstance(value, str) for value in (self.display_name, self.extension, self.route_id,
                self.api_host, self.ring_group, self.conference_group))
                or len(self.display_name.encode()) > 1024
                or len(self.extension.encode()) > 1024
                or any(ord(char) < 32 or ord(char) == 127 for char in self.display_name + self.extension)):
            raise ValueError('Invalid managed phone settings')
        if (not isinstance(self.device_id, str) or not self.device_id
                or not isinstance(self.origin_entry_id, str) or not self.origin_entry_id
                or not isinstance(self.password, str) or not 1 <= len(self.password) <= 128
                or not isinstance(endpoint_id, str)
                or not 1 <= len(endpoint_id) <= 255 or endpoint_id != endpoint_id.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in endpoint_id)):
            raise ValueError("Invalid managed phone ownership")
        object.__setattr__(self, "mac", mac)
        object.__setattr__(self, "username", username)
        object.__setattr__(self, "endpoint_id", endpoint_id)

    def record(self) -> dict:
        record = asdict(self)
        record["queues"] = list(self.queues)
        return record


def without_managed_hardware(data):
    """Detach the transport while keeping account-owned policy and credentials."""
    fields = {EXTRA_LINE, "device_id", "origin_entry_id", "mac", "route_id", "api_host", "active",
              "membership_pending", "membership_observed", "managed_esphome", "managed_exclusive"}
    return {key: value for key, value in data.items() if key not in fields}


def bound_handset(data):
    return data.get("device_id") if data.get("managed_esphome") else data.get(EXTRA_LINE, {}).get("device_id")


def additional_accounts(entry, device_id):
    """The secondary SIP account owns its line and its own credentials."""
    return {link["id"]: row for row in entry.subentries.values()
            if row.subentry_type == "phone" and (link := row.data.get(EXTRA_LINE))
            and link.get("device_id") == device_id and link.get("id") in EXTRA_LINE_IDS}


def managed_account_subentries(entry):
    """Index native SIP accounts whose physical owner is an ESPHome device."""
    return {device_id: row for row in getattr(entry, "subentries", {}).values()
            if row.subentry_type == "phone" and (row.data.get("kind") == "esphome" or row.data.get("managed_esphome"))
            and isinstance(device_id := row.data.get("device_id"), str) and device_id}


def is_managed_esp(entry, endpoint) -> bool:
    """True for an ESPHome endpoint, or a native account owned by an ESPHome device."""
    from ...pbx.account.phone_endpoint import EndpointKind

    if endpoint.kind is EndpointKind.ESPHOME:
        return True
    from .account_records import phone_subentry_by_endpoint_id

    row = phone_subentry_by_endpoint_id(entry, endpoint.endpoint_id)
    device_id = bound_handset(row.data) if row else None
    if device_id and row in additional_accounts(entry, device_id).values():
        return device_id in managed_records(entry)
    return any(
        phone.endpoint_id.casefold() == endpoint.endpoint_id.casefold()
        for phone in managed_records(entry).values()
    )


def managed_records(entry, *, subentries=None) -> dict[str, ManagedPhone]:
    """Read configured native account associations without admitting upgrade input."""
    candidates = {}
    rows = managed_account_subentries(entry) if subentries is None else subentries
    for device_id, row in rows.items():
        identity = getattr(row, "unique_id", None)
        if isinstance(identity, str) and identity.startswith("phone:") and identity[6:]:
            candidates[device_id] = {**row.data, "endpoint_id": identity[6:],
                "display_name": row.data.get("name") or row.data.get("display_name") or row.title,
                "active": bool(row.data.get("enabled", True) and row.data.get("active", True))}
    records = {}
    for key, raw in candidates.items():
        if not isinstance(raw, Mapping):
            continue
        try:
            from .group_records import project_phone_memberships
            raw = project_phone_memberships(entry, str(raw.get("endpoint_id") or raw.get("username") or ""), raw)
            phone = ManagedPhone(**{name: raw[name] for name in ManagedPhone.__dataclass_fields__ if name in raw})
            if phone.device_id != key:
                continue
            records[key] = phone
        except (TypeError, ValueError):
            continue
    return records


def managed_enrollment(phone: ManagedPhone, previous: Mapping | None) -> dict[str, object]:
    """Keep an unfinished reset with its original handset across account changes."""
    receipt: dict[str, object] = {"origin_entry_id": phone.origin_entry_id, "endpoint_id": phone.endpoint_id}
    if previous and previous.get("origin_entry_id") == phone.origin_entry_id:
        if previous.get("line_macs"):
            receipt["line_macs"] = previous["line_macs"]
        if "endpoint_id" not in previous or previous.get("select_ha"):
            receipt["select_ha"] = True
        if mac := previous.get("release_mac"):
            receipt["release_mac"] = mac
    return receipt


def save_managed_account(hass, entry, phone, *, username_source=None, row=_UNSET):
    """The subentry owns the credential. Its native unique ID owns the endpoint ID."""
    from types import MappingProxyType
    from homeassistant.config_entries import ConfigSubentry

    if row is _UNSET:
        row = managed_account_subentries(entry).get(phone.device_id)
    data = phone.record()
    unique_id = "phone:" + data.pop("endpoint_id")
    data["kind"] = "sip_account"
    data["name"] = phone.display_name or phone.username
    data["managed_esphome"] = True
    data["managed_exclusive"] = bool(row.data.get("managed_exclusive", True)) if row else True
    if row is not None:
        data = {**row.data, **data}
        for field in ('name', 'display_name'):
            if field in row.data:
                data[field] = row.data[field]
    if username_source is not None:
        data['username_source'] = username_source
    from ...pbx.account.membership import GROUP_MEMBERSHIP_VERSION
    if entry.data.get(GROUP_MEMBERSHIP_VERSION) == 1:
        data.pop("queues", None)
        data.pop("ring_group", None)
    title = phone.display_name or phone.username
    if row is None:
        from .mailbox_config import new_account_mailbox

        data["voicemail"] = new_account_mailbox(hass)
        row = ConfigSubentry(subentry_type="phone", title=title, unique_id=unique_id, data=MappingProxyType(data))
        hass.config_entries.async_add_subentry(entry, row)
        if phone.active:
            from .registration_policy import async_enable_registrar_for_new_account
            async_enable_registrar_for_new_account(hass, entry)
    elif row.data != data or row.unique_id != unique_id:
        # Hardware refreshes update the association, never the account label.
        hass.config_entries.async_update_subentry(entry, row, data=data, unique_id=unique_id)

    # HA permits deletion while this integration is unloaded. Keep enough history
    # to distinguish that choice from first discovery and purge the original endpoint.
    receipts = entry.data.get(CONF_ESPHOME_ENROLLMENTS, {})
    receipt = managed_enrollment(phone, receipts.get(phone.device_id))
    if receipts.get(phone.device_id) != receipt:
        hass.config_entries.async_update_entry(entry, data={**entry.data,
            CONF_ESPHOME_ENROLLMENTS: {**receipts, phone.device_id: receipt}})
    return row


def managed_phone_mode(_hass, origin, device_id: str, mac: str) -> bool | None:
    """Only a complete, MAC-verified native inventory can change firmware mode.

    ESPHome retains this inventory on disconnect. An incomplete replacement
    inventory cannot authorize provisioning RPC; SIP accounts remain independent.
    """
    actions = verified_action_names(origin, mac)
    return MANAGED_ACTIONS <= actions if actions is not None else None


def managed_route_mappings(entry) -> list[dict]:
    """Project native account routes without reading hardware-owned policy copies."""
    from .account_records import phone_endpoint_id
    from .group_records import project_phone_memberships

    result = []
    for row in managed_account_subentries(entry).values():
        data = project_phone_memberships(entry, phone_endpoint_id(row), row.data)
        result.append({"id": phone_endpoint_id(row), "name": data.get("name") or row.title,
            "username": data["username"], "extension": data.get("extension", ""),
            "ring_group": data.get("ring_group", ""), "conference_group": data.get("conference_group", ""),
            "voicemail": {"enabled": bool(data.get("voicemail", {}).get("enabled"))}})
    return result
