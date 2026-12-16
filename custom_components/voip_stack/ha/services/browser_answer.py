# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA answer commands for an exact document offer owned by the current Dial."""

from __future__ import annotations

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..configuration.config import transport_config
from ..configuration.const import CONF_VIDEO_CAMERA_SEND
from ...pbx.call.route_selection import RouteChoice
from ..runtime.errors import service_error
from .browser_commands import BrowserCallCommand


async def async_answer_browser_call(hass: HomeAssistant, call: ServiceCall,
                                    command: BrowserCallCommand) -> None:
    """Submit a document response and await its committed, answered receipt.

    Source and destination drivers prepare their own ports. This command never
    installs media, sends a SIP answer, selects a winner or claims Call control.
    """
    endpoint_id, call_id, registry = command.endpoint_id, command.call_id, command.registry
    session = registry.control_session(call_id) if call_id else None
    dial = session.artifacts.dial_attempt if session is not None else None
    if dial is None:
        identity = call_id or "(current)"
        raise service_error(f"Call {identity} is no longer ringing on this phone",
            "call_not_ringing", call_id=identity)
    if (call.data.get("expected_generation", session.generation) != session.generation
            or call.data.get("dial_id", dial.operation.operation_id) != dial.operation.operation_id):
        raise ServiceValidationError("The Dial changed before this document responded")
    document_id = str(call.data.get("media_client_id") or "")
    accept_video = bool(call.data.get("accept_video", True)
        and (command.endpoint is None or command.endpoint.supports("video")))
    send_video = bool(accept_video and call.data.get("send_video", False)
        and transport_config(hass).get(CONF_VIDEO_CAMERA_SEND, False))
    try:
        user_id = str(getattr(call.context, "user_id", "") or "")
        if f"browser:{endpoint_id}:{document_id}" not in dial.offers.pending:
            from ..runtime.entry import require_runtime_data
            documents = require_runtime_data(hass).browser_documents
            record = next((row for row in documents.documents_for(endpoint_id)
                if row.document_id == document_id and row.user_id == user_id), None)
            if record is None:
                raise RuntimeError("The responding document has no live account contact")
            dial.offers.admit_document(record, user_id, command.endpoint)
        dial.offers.require_user(endpoint_id, document_id, user_id)
        accepted = dial.offers.respond(RouteChoice(action="answer_ha", endpoint_id=endpoint_id,
            media_client_id=document_id, send_video=send_video, accept_video=accept_video))
    except RuntimeError as error:
        if not dial.accepting:
            raise service_error(
                f"Call {call_id} is no longer ringing on this phone",
                "call_not_ringing", call_id=call_id,
            ) from error
        raise ServiceValidationError("The document's pending Dial candidate has ended") from error
    if not accepted:
        raise ServiceValidationError("This document has no pending answer offer")
    try:
        await dial.offers.wait_for_adoption(endpoint_id, document_id)
    except RuntimeError as error:
        raise ServiceValidationError(str(error)) from error
