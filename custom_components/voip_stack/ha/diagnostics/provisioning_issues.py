# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native ESPHome device configuration and provisioning issue reporting."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .. import DOMAIN


ESPHOME_ACTION_ISSUE_PREFIX = "esphome_actions_"


ESPHOME_ENDPOINT_COLLISION_ISSUE_PREFIX = "esphome_endpoint_collision_"


_PHONE_ACTIONS = {
    "start_call_on_line": (("dest", 3), ("line", 3), ("send_video", 0), ("receive_video", 0)),
    "answer_call": (), "decline_call": (("reason", 3),), "hangup_call": (),
}

_FIRMWARE_TEMPLATES = "https://github.com/n-IA-hane/esphome-intercom/blob/main/yamls/README.md"
_FIRMWARE_MODELS = {
    "freenove_esp32_s3_wroom": (
        "https://github.com/n-IA-hane/esphome-intercom/blob/main/"
        "yamls/full-experience/single-bus/generic-s3-full-aec-camera.yaml"
    ),
}


def async_sync_esphome_account_name_issue(hass, device_id, *, name="", error=None) -> None:
    """Clear the enrollment issue once this ESP can supply its SIP username."""
    issue_id = f"esphome_account_name_{device_id}"
    if error is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    placeholders = {"phone": str(name)}
    if error.value is not None:
        placeholders["username"] = error.value
    ir.async_create_issue(hass, DOMAIN, issue_id, is_fixable=False, is_persistent=False,
        severity=ir.IssueSeverity.WARNING, translation_key=error.issue, translation_placeholders=placeholders,
        learn_more_url=f"/config/devices/device/{device_id}")


def async_sync_esphome_endpoint_collision_issue(hass, device_id, *, name="", error=None) -> None:
    """Expose one rejected native identity without rewriting either owner."""
    issue_id = f"{ESPHOME_ENDPOINT_COLLISION_ISSUE_PREFIX}{device_id}"
    if error is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(hass, DOMAIN, issue_id, is_fixable=False,
        is_persistent=False, severity=ir.IssueSeverity.WARNING,
        translation_key="esphome_endpoint_collision",
        translation_placeholders={"phone": str(name), "field": error.field, "value": error.value},
        learn_more_url=f"/config/devices/device/{device_id}")


def async_sync_esphome_action_issue(hass: HomeAssistant, device: dict) -> None:
    """Report an incomplete ESP phone control surface without changing it."""

    device_id = str(device.get("device_id") or "").strip()
    if not device_id:
        return
    issue_id = f"{ESPHOME_ACTION_ISSUE_PREFIX}{device_id}"
    from homeassistant.helpers import device_registry as dr
    from ..runtime.esphome_inventory import device_info, normalize_mac, runtime_for_entry, verified_actions
    hardware = dr.async_get(hass).async_get(device_id)
    if hardware is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    origin = hass.config_entries.async_get_entry(str(hardware.config_entry_id or ""))
    native = runtime_for_entry(origin)
    info = device_info(native)
    if info is None or origin is None:
        return
    try:
        mac = normalize_mac(info.mac_address)
        owns_hardware = any(kind == dr.CONNECTION_NETWORK_MAC and normalize_mac(value) == mac
                            for kind, value in hardware.connections)
    except ValueError:
        return
    actions = verified_actions(origin, mac) if owns_hardware else None
    if actions is None:
        return
    services = {service.name: service for service in actions.values()}
    missing = tuple(name for name, expected in _PHONE_ACTIONS.items()
        if name not in services or tuple((arg.name, int(arg.type)) for arg in services[name].args) != expected)
    if not missing:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="esphome_actions_incomplete",
        translation_placeholders={
            "phone": str(hardware.name_by_user or device.get("name") or hardware.name
                         or info.friendly_name or info.name or "ESPHome"),
            "actions": ", ".join(missing),
            "configuration_url": _FIRMWARE_MODELS.get(info.model, _FIRMWARE_TEMPLATES),
        },
        learn_more_url=_FIRMWARE_MODELS.get(info.model, _FIRMWARE_TEMPLATES),
    )
