# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Offer managed ESPHome handsets in the SIP account's physical phone editor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.helpers import device_registry as dr

from ..runtime.esphome_inventory import (
    device_info, normalize_mac, runtime_for_entry, slugify_route_id, verified_action_names,
)
from .account_records import phone_endpoint_id, sip_account_subentries
from .managed_phones import (
    CONF_ESPHOME_ENROLLMENTS,
    EXTRA_LINE, EXTRA_LINE_IDS, MANAGED_ACCOUNT_ID, MANAGED_ACTIONS,
    additional_accounts, bound_handset,
    ManagedPhone,
    managed_account_subentries,
    managed_enrollment,
    managed_records,
    without_managed_hardware,
)

_REASSIGN_ACTIONS = MANAGED_ACTIONS | {"reset_account", "select_line"}
MULTILINE_ACTIONS = _REASSIGN_ACTIONS | {"get_sip_accounts", "register_account", "unregister_account"}


def verified_handset(hass, device_id, receipt, *, required=_REASSIGN_ACTIONS):
    """Match the durable HA device, the ESPHome owner and its verified API inventory."""
    origin_id = receipt["origin_entry_id"]
    device = dr.async_get(hass).async_get(device_id)
    origin = hass.config_entries.async_get_entry(origin_id)
    if (device is None or device.config_entry_id != origin_id or device.disabled_by
            or origin is None or origin.domain != "esphome" or origin.disabled_by):
        return None
    info = device_info(runtime_for_entry(origin))
    if info is None:
        return None
    mac = next((normalize_mac(address) for kind, address in device.connections if kind == dr.CONNECTION_NETWORK_MAC
                and required <= (verified_action_names(origin, address) or set())), None)
    if mac is None or receipt.get("release_mac", mac) != mac:
        return None
    return device, origin, info, mac


def _line_use(entry, device_id, owner, receipt):
    """Return the next free line, or how many are taken when the handset reported them all in use.

    Manual accounts and saved assignments count, including disabled ones.
    """
    coordinator = entry.runtime_data.phone_provisioning
    capacity = getattr(coordinator, "line_capacity", {}).get(device_id, 0)
    used = set(additional_accounts(entry, device_id))
    if capacity:
        used.update(row["id"] for row in coordinator.line_inventory[device_id])
    if owner is None:
        # Legacy devices reserve the original line even without an inventory.
        if "endpoint_id" in receipt:
            return None, None
        if not capacity or MANAGED_ACCOUNT_ID in used or len(used) < capacity:
            return MANAGED_ACCOUNT_ID, None
    else:
        if receipt.get("endpoint_id") != phone_endpoint_id(owner):
            return None, None
        used.add(MANAGED_ACCOUNT_ID)
    if capacity and len(used) >= capacity:
        return None, (len(used), capacity)
    return next((line for line in EXTRA_LINE_IDS[:max(0, capacity - 1)] if line not in used), None), None


def esp_binding_options(hass, entry, subentry, full_label) -> list[tuple[str, str, bool, tuple[str, str]]]:
    """Keep offline assignments editable. Only offer extra lines on verified firmware.

    A handset without a free line stays in the list and says so.
    """
    owners = managed_account_subentries(entry)
    options = []
    for device_id, receipt in entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}).items():
        if subentry is not None and bound_handset(subentry.data) == device_id:
            link = subentry.data.get(EXTRA_LINE, subentry.data)
            device = dr.async_get(hass).async_get(device_id)
            name = (device.name_by_user or device.name) if device else None
            options.append((device_id, name or subentry.title, True,
                            (link.get("origin_entry_id", ""), link.get("mac", ""))))
            continue
        owner = owners.get(device_id)
        line, full = _line_use(entry, device_id, owner, receipt)
        if not line and not full:
            continue
        candidate = verified_handset(hass, device_id, receipt, required=MULTILINE_ACTIONS if owner else _REASSIGN_ACTIONS)
        if candidate is not None:
            device, origin, info, mac = candidate
            if owner and (owner.data.get("mac"), owner.data.get("origin_entry_id")) != (mac, origin.entry_id):
                continue
            name = device.name_by_user or device.name or info.friendly_name or info.name
            if full:
                name = full_label.format(name=name, used=full[0], total=full[1])
            options.append((device_id, name, False, (origin.entry_id, mac)))
    return options


@dataclass(frozen=True, slots=True, repr=False)
class _BindingChange:
    hass: Any
    entry: Any
    previous: ManagedPhone | None
    receipts: dict
    previous_line: str

    def apply(self) -> None:
        """Commit beside the edited subentry before HA schedules its update listeners."""
        self.hass.config_entries.async_update_entry(self.entry, data={
            **self.entry.data, CONF_ESPHOME_ENROLLMENTS: self.receipts,
        })
        owner = self.entry.runtime_data.phone_provisioning
        owner.binding_changed(self.previous, self.previous_line)


def prepare_esp_binding(
    hass, entry, subentry, selected_id: str | None, data: dict, *, hardware_identity: tuple[str, str] | None,
):
    """Validate again on submit and put only hardware identity in the account draft."""
    runtime = getattr(entry, "runtime_data", None)
    if not getattr(runtime, "phone_provisioning", None):
        raise ValueError("esphome_binding_invalid")
    old_id = None
    identity = data["endpoint_id"]
    endpoint = runtime.endpoints.get(identity)
    if subentry is None:
        if endpoint or not selected_id:
            raise ValueError("esphome_binding_invalid")
    else:
        current = entry.subentries.get(subentry.subentry_id)
        if (current != subentry or current not in sip_account_subentries(entry)
                or not endpoint or endpoint.active_call_id or phone_endpoint_id(current) != identity
                or data.get("username") != current.data["username"]):
            raise ValueError("esphome_binding_invalid")
        old_id = bound_handset(current.data)
    if old_id == selected_id:
        return None
    if identity in runtime.endpoints.pending_removals:
        raise ValueError("esphome_binding_invalid")
    receipts = dict(entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}))
    records = managed_records(entry)
    previous_line = data.get(EXTRA_LINE, {}).get("id", MANAGED_ACCOUNT_ID)
    previous = records.get(old_id) if old_id else None
    if old_id and previous_line in EXTRA_LINE_IDS:
        link = subentry.data[EXTRA_LINE]
        previous = ManagedPhone(device_id=old_id, origin_entry_id=link["origin_entry_id"], mac=link["mac"],
            username=subentry.data["username"], password=subentry.data["password"], endpoint_id=identity)
    elif old_id:
        if previous is None or previous.endpoint_id != identity:
            raise ValueError("esphome_binding_invalid")
        released = {"origin_entry_id": previous.origin_entry_id, "release_mac": previous.mac}
        if retained := receipts.get(old_id, {}).get("line_macs"):
            released["line_macs"] = retained
        receipts[old_id] = released
    hardware = {}
    if selected_id:
        receipt = receipts.get(selected_id)
        owner = managed_account_subentries(entry).get(selected_id)
        line, full = _line_use(entry, selected_id, owner, receipt) if receipt else (None, None)
        if full:
            raise ValueError("esphome_binding_full")
        if not line or (not owner and runtime.endpoints.by_device_id(selected_id)):
            raise ValueError("esphome_binding_invalid")
        candidate = verified_handset(hass, selected_id, receipt, required=MULTILINE_ACTIONS if owner else _REASSIGN_ACTIONS)
        if candidate is None:
            raise ValueError("esphome_binding_invalid")
        device, origin, info, mac = candidate
        if ((origin.entry_id, mac) != hardware_identity
                or any(p.mac == mac and p.device_id != selected_id for p in records.values())
                or (owner and (owner.data.get("mac"), owner.data.get("origin_entry_id")) != (mac, origin.entry_id))):
            raise ValueError("esphome_binding_invalid")
        hardware = dict(device_id=device.id, origin_entry_id=origin.entry_id, mac=mac,
            route_id=slugify_route_id(info.name), api_host=str(origin.data.get("host") or ""),
            managed_esphome=True, managed_exclusive=False, username_source="user",
            active=bool(data.get("enabled", True)))
        # Require a valid native account before writing the association.
        phone = ManagedPhone(device_id=device.id, origin_entry_id=origin.entry_id, mac=mac,
            username=data["username"], password=data["password"], endpoint_id=identity)
        if line == MANAGED_ACCOUNT_ID:
            receipts[device.id] = managed_enrollment(phone, receipt)
        else:
            hardware = {EXTRA_LINE: {"id": line, "device_id": device.id,
                                     "origin_entry_id": origin.entry_id, "mac": mac}}
    updated = without_managed_hardware(data)
    data.clear()
    data.update(updated, **hardware)
    if subentry is None:
        # HA owns creation. Enrollment follows only after HA admits the new row.
        return None
    return _BindingChange(hass, entry, previous, receipts, previous_line)
