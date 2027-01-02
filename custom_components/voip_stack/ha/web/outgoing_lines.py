# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Offer the outgoing lines of one phone for the next call of an authorized card."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.exceptions import ServiceValidationError

from ..configuration.account_references import resolve_service_phone
from ..configuration.entry import config_entry
from ..configuration.trunk_config import trunk_identity, trunk_subentries
from ..runtime.entry import runtime_data
from ..sip.direct_number import shows_direct_number
from ..sip.trunk_selection import select_call_trunk
from .authorization import POLICY_CONTROL, require_user_endpoint_permission, require_websocket_authenticated


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/outgoing_lines",
    vol.Required("device_id"): vol.All(str, vol.Length(min=1, max=512)),
})
@websocket_api.async_response
async def websocket_outgoing_lines(hass, connection, msg):
    """List the lines and the one a normal call would use now."""
    require_websocket_authenticated(connection)
    entry, runtime = config_entry(hass), runtime_data(hass)
    if entry is None or runtime is None:
        connection.send_error(msg["id"], "not_loaded", "VoIP Stack is unavailable")
        return
    try:
        endpoint = resolve_service_phone(runtime.endpoints, msg["device_id"], hass=hass)
    except ServiceValidationError:
        endpoint = None
    if endpoint is None:
        connection.send_error(msg["id"], "not_found", "Select an existing VoIP phone")
        return
    require_user_endpoint_permission(hass, connection.user, endpoint, POLICY_CONTROL)
    lines = []
    for record in trunk_subentries(entry):
        line = select_call_trunk(hass, requested=trunk_identity(record), endpoint_id=endpoint.endpoint_id) \
            if trunk_identity(record) in runtime.trunk_configs else None
        if line is not None:
            lines.append({"id": line.identity, "name": record.title, "available": line.available,
                          "direct_number": shows_direct_number(line.config, endpoint)})
    connection.send_result(msg["id"], {
        "endpoint_id": endpoint.endpoint_id,
        "selected": select_call_trunk(hass, endpoint_id=endpoint.endpoint_id).identity,
        "lines": sorted(lines, key=lambda line: line["name"].casefold()),
    })
