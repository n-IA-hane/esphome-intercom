"""Adapter for HA mobile_app registration and the active Local Push channel.

Only this module sees HA's private channel index. Using the precise registration
avoids a name-based notify service accidentally targeting a different handset.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from homeassistant.helpers import device_registry as dr


@dataclass(frozen=True)
class Phone:
    device_id: str
    registration: str
    user_id: str
    name: str
    channel: object | None = field(repr=False)


def phones(hass):
    result = {}
    seen = set()
    mobile = hass.data.get("mobile_app", {})
    channels = mobile.get("push_channel", {})
    registry = dr.async_get(hass)
    for webhook, entry in tuple(mobile.get("config_entries", {}).items()):
        data = entry.data
        if entry.disabled_by or not data.get("user_id") or not data.get("device_id"):
            continue
        if data.get("app_data", {}).get("native_calls") != 1:
            continue
        device = registry.async_get_device(identifiers={("mobile_app", data["device_id"])})
        if not device or device.disabled_by or entry.entry_id not in device.config_entries:
            continue
        if device.id in seen:
            result.pop(device.id, None)
            continue
        seen.add(device.id)
        result[device.id] = Phone(device.id, entry.entry_id, data["user_id"],
                                  device.name_by_user or device.name or entry.title, channels.get(webhook))
    return result


def push(phone, action, key, failed):
    """The random reference alone never authorizes control or contains caller data."""
    if phone.channel is None:
        raise ConnectionError("Companion Local Push disconnected")
    phone.channel.async_send_notification(
        {"message": "command_call", "data": {"call_action": action, "call_id": key,
                                             "call_path": f"/api/companion_phone/call/{key}"}},
        failed,
    )
