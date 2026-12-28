# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Mailbox metadata controls and private SIP message history."""

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.exceptions import ServiceValidationError

from .authorization import (
    require_websocket_endpoint_control, require_websocket_endpoint_read, websocket_can_control_endpoint,
)
from ..configuration.const import EVENT_VOICEMAIL_CHANGED
from ..configuration.entry import config_entry
from ...core.media_archive import ArchiveError
from ..media.mailbox import get_archive, message_duration
from ..media.messages import history, owner_id
from ..runtime.entry import require_runtime_data, runtime_data
from ...pbx.account.endpoint_registry import EndpointLookup
from ...pbx.plan.mailbox_address import message_address
from ..configuration.account_references import resolve_service_phone


def _endpoint(hass, selector):
    registry = require_runtime_data(hass).endpoints
    endpoint = resolve_service_phone(registry, selector, allow_internal=True, hass=hass,
                                     namespace=EndpointLookup.ENDPOINT_ID)
    if endpoint is None:
        raise ValueError("The selected phone is unavailable")
    return endpoint


def _voicemail(archive, identity, endpoint_id):
    message = archive.message(identity, endpoint_id)
    if message["kind"] != "voicemail":
        raise ArchiveError("The selected message is not a voicemail")
    return message


def _metadata(entry, *, preview=False):
    """List only a bounded preview, gated by the same permission as playback."""
    transcription = entry.get("transcription") if preview else None
    if transcription:
        transcription = {"status": transcription["status"],
                         "text": transcription.get("text", "")[:120]}
    return {"id": entry["id"], "address": message_address(entry["id"]),
            "caller": entry["caller"], "created_at": entry["created_at"],
            **({key: entry[key] for key in ("caller_name", "caller_number", "caller_origin") if entry.get(key)}
               if preview else {}),
            "read": entry["read"], "partial": entry["status"] == "partial",
            **({"transcription": transcription} if transcription else {}),
            "duration": message_duration(entry)}


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/voicemail/list",
    vol.Required("endpoint_id"): str,
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("limit", default=50): vol.All(int, vol.Range(min=1, max=100)),
    vol.Optional("message_id"): str,
})
@websocket_api.async_response
async def websocket_list(hass, connection, msg):
    try:
        endpoint = _endpoint(hass, msg["endpoint_id"])
        require_websocket_endpoint_read(hass, connection, endpoint)
        archive = await get_archive(hass)
        endpoint = _endpoint(hass, msg["endpoint_id"])
        require_websocket_endpoint_read(hass, connection, endpoint)
        preview = websocket_can_control_endpoint(hass, connection, endpoint)
        unread, read = archive.counts(endpoint.endpoint_id)
        messages = ([_voicemail(archive, msg["message_id"], endpoint.endpoint_id)] if msg.get("message_id")
                    else archive.list(endpoint.endpoint_id, offset=msg["offset"], limit=msg["limit"]))
        connection.send_result(msg["id"], {
            "unread": unread, "total": unread + read,
            "messages": [_metadata(item, preview=preview) for item in messages],
        })
    except (ValueError, ArchiveError, TimeoutError, ServiceValidationError) as err:
        connection.send_error(msg["id"], "mailbox_unavailable", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/voicemail/message",
    vol.Required("endpoint_id"): str,
    vol.Required("message_id"): str,
    vol.Required("action"): vol.In({"read", "delete"}),
    vol.Optional("include_text", default=False): bool,
})
@websocket_api.async_response
async def websocket_message(hass, connection, msg):
    try:
        endpoint = _endpoint(hass, msg["endpoint_id"])
        require_websocket_endpoint_control(hass, connection, endpoint)
        identity = endpoint.endpoint_id
        archive = await get_archive(hass)
        require_websocket_endpoint_control(hass, connection, _endpoint(hass, identity))
        entry = _voicemail(archive, msg["message_id"], identity)

        def changed():
            hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": identity, "message_id": entry["id"]})

        if msg["action"] == "delete":
            await archive.delete(entry["id"], identity, on_committed=changed)
        elif not entry["read"]:
            await archive.mark_read(entry["id"], identity, on_committed=changed)
        unread, read = archive.counts(identity)
        result = {"unread": unread, "total": unread + read}
        if msg["action"] == "read" and msg.get("include_text"):
            require_websocket_endpoint_control(hass, connection, _endpoint(hass, identity))
            result["text"] = _voicemail(archive, entry["id"], identity).get("transcription", {}).get("text", "")
        connection.send_result(msg["id"], result)
    except (ValueError, ArchiveError, OSError, ServiceValidationError) as err:
        connection.send_error(msg["id"], "mailbox_unavailable", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/messages/list",
    vol.Required("endpoint_id"): str,
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("limit", default=50): vol.All(int, vol.Range(min=1, max=100)),
})
@websocket_api.async_response
async def websocket_messages(hass, connection, msg):
    """Read each direction newest first, only for the same authorized account."""
    runtime = runtime_data(hass)
    endpoint = runtime.endpoints.get(msg["endpoint_id"]) if runtime else None
    require_websocket_endpoint_control(hass, connection, endpoint)
    entry = config_entry(hass)
    key = owner_id(entry, endpoint)
    if key:
        rows = await history(hass, runtime, entry).for_owner(key)
        if (runtime_data(hass) is runtime and config_entry(hass) is entry
                and runtime.endpoints.get(endpoint.endpoint_id) is endpoint and owner_id(entry, endpoint) == key):
            require_websocket_endpoint_control(hass, connection, endpoint)
            start = msg["offset"]
            connection.send_result(msg["id"], {
                direction: rows.get(direction, [])[start:start + msg["limit"]]
                for direction in ("received", "sent")
            })
            return
    connection.send_error(msg["id"], "messages_unavailable", "Message history is unavailable")


def async_register_mailbox_api(hass):
    websocket_api.async_register_command(hass, websocket_list)
    websocket_api.async_register_command(hass, websocket_message)
    websocket_api.async_register_command(hass, websocket_messages)
