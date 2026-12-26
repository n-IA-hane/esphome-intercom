# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Send plain text to an authorized account's current SIP clients."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.exceptions import ServiceValidationError

from ...core.trace import call_progress
from ..configuration.account_references import resolve_service_phone
from ..configuration.const import DOMAIN
from ..runtime.entry import require_runtime_data, sip_endpoint_manager, sip_registrar
from .mailbox_commands import selected_message
from .service_endpoints import async_require_phone_service_control

_LOGGER = logging.getLogger(__name__)


async def async_send_message(call):
    """Use only the registrar's live contacts, never a caller-provided URI."""
    hass = call.hass
    runtime = require_runtime_data(hass)
    phone = resolve_service_phone(runtime.endpoints, call.data["device_id"], hass=hass)
    if phone is None or not phone.username:
        raise ServiceValidationError("Select an existing SIP account")
    await async_require_phone_service_control(hass, call, endpoint=phone)
    if "message" in call.data:
        if "mailbox" in call.data or "message_id" in call.data:
            raise ServiceValidationError("Choose either text or a saved voicemail transcript")
        text = call.data["message"]
    else:
        _, message = await selected_message(call)
        transcript = message.get("transcription") or {}
        if transcript.get("status") != "complete":
            raise ServiceValidationError("This voicemail has no completed transcript")
        text = transcript.get("text", "")
    try:
        body = text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ServiceValidationError("Enter valid UTF-8 message text") from error
    if not text.strip() or len(body) > 4096 or b"\x00" in body:
        raise ServiceValidationError("Enter a nonempty message of up to 4096 UTF-8 bytes")
    registrar = sip_registrar(hass)
    manager = sip_endpoint_manager(hass)
    if registrar is None or manager is None or not registrar.enabled:
        raise ServiceValidationError("The SIP registrar is unavailable")
    username = phone.username.casefold()
    account = registrar.accounts.get(username)
    if account is None or not account.enabled or runtime.endpoints.get(phone.endpoint_id) is not phone:
        raise ServiceValidationError("The SIP account changed or is disabled")
    contacts = registrar.registered_contacts(username)
    if not contacts:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="message_no_sip_client")

    async def deliver(contact):
        def current():
            return (sip_registrar(hass) is registrar and sip_endpoint_manager(hass) is manager
                    and registrar.enabled and registrar.accounts.get(username) is account and account.enabled
                    and any(item.flow_key == contact.flow_key
                            and item.capability_generation == contact.capability_generation
                            for item in registrar.registered_contacts(username)))

        return await manager.async_message(contact, body, active=current)

    async with asyncio.TaskGroup() as group:
        requests = [group.create_task(deliver(contact)) for contact in contacts]
    statuses = [request.result() for request in requests]
    accepted = sum(200 <= status < 300 for status in statuses)
    call_progress(_LOGGER, 0, "SIP message: %s | Accepted by %s of %s clients",
                  phone.name, accepted, len(statuses))
    if not accepted:
        raise ServiceValidationError("No phone accepted the message (SIP " +
                                     ", ".join(str(code) for code in statuses) + ")")
    # A PBX service has no originating SIP account. Record one received
    # message for the recipient even when several registered clients replied.
    from ..configuration.entry import config_entry
    from ..media.messages import history, owner_id

    entry = config_entry(hass)
    if runtime.endpoints.get(phone.endpoint_id) is phone and (key := owner_id(entry, phone)):
        await history(hass, runtime, entry).append([(key, "received", "Home Assistant")], text)
    return {"accepted": accepted, "total": len(statuses), "statuses": statuses}
