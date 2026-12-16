# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authorize document request receipts at the HA protocol boundary."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Callable
import json

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..runtime.command_receipts import CommandReceiptError, CommandReceipts, CommandScope


async def execute_document_request[Result](
    call: ServiceCall,
    endpoint_id: str,
    receipts: CommandReceipts[Result],
    work: Callable[[], Coroutine[object, object, Result]],
) -> Result:
    """Validate the live authenticated contact, then join its accepted task."""
    from ..runtime.tasks import create_runtime_task
    from ..runtime.entry import require_runtime_data

    document_id = str(call.data.get("media_client_id") or "")
    user_id = call.context.user_id or ""
    runtime = require_runtime_data(call.hass)
    if not any(contact.document_id == document_id and contact.user_id == user_id
               for contact in runtime.browser_documents.documents_for(endpoint_id)):
        raise ServiceValidationError("The browser document is no longer connected to this account")
    scope = CommandScope(user_id, document_id, endpoint_id)
    # Service schemas already validate these protocol values. Normalize the
    # account selector so device aliases cannot create a second occurrence.
    intention = {key: value for key, value in call.data.items()
                 if key not in {"request_id", "device_id", "line"}}
    fingerprint = json.dumps({"service": call.service, "account": endpoint_id,
                              "intention": intention}, sort_keys=True, separators=(",", ":"))
    try:
        task = receipts.admit(scope, str(call.data["request_id"]), fingerprint,
            work, lambda coroutine: create_runtime_task(call.hass, coroutine))
    except CommandReceiptError as error:
        raise ServiceValidationError(str(error)) from error
    return await asyncio.shield(task)
