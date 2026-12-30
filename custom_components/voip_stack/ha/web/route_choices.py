# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane


"""Offer the call destinations of one phone to an authorized card."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.exceptions import ServiceValidationError

from ..configuration.account_references import resolve_service_phone
from ..configuration.account_records import phone_subentry_by_endpoint_id
from ..configuration.destination_visibility import viewer_id
from ..configuration.entry import config_entry
from ..configuration.phone_config import persisted_phone_policy
from ..configuration.route_choices import RULES, route_choices, route_rule
from ..runtime.entry import runtime_data
from .authorization import POLICY_CONTROL, require_user_endpoint_permission, require_websocket_authenticated


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/phonebook/route_choices",
    vol.Required("device_id"): vol.All(str, vol.Length(min=1, max=512)),
})
@websocket_api.async_response
async def websocket_route_choices(hass, connection, msg):
    """Use the phone selector and the permission of set_phone_settings."""
    require_websocket_authenticated(connection)
    entry, runtime = config_entry(hass), runtime_data(hass)
    if entry is None or runtime is None:
        connection.send_error(msg["id"], "not_loaded", "VoIP Stack is unavailable")
        return
    try:
        endpoint = resolve_service_phone(runtime.endpoints, msg["device_id"], hass=hass)
    except ServiceValidationError:
        endpoint = None
    record = phone_subentry_by_endpoint_id(entry, endpoint.endpoint_id) if endpoint is not None else None
    if record is None:
        connection.send_error(msg["id"], "not_found", "Select an existing VoIP phone")
        return
    require_user_endpoint_permission(hass, connection.user, endpoint, POLICY_CONTROL)
    choices = route_choices(entry, record.subentry_id, admin=connection.user.is_admin)
    policy = persisted_phone_policy(record.data)
    connection.send_result(msg["id"], {
        "endpoint_id": endpoint.endpoint_id,
        "choices": choices,
        "rules": {field: route_rule(entry, (endpoint.endpoint_id, endpoint.username), getattr(policy, slot), choices,
                                    viewer=viewer_id(entry, endpoint.endpoint_id)) for field, slot in RULES},
        "ringing_timeout": policy.ringing_timeout,
    })
