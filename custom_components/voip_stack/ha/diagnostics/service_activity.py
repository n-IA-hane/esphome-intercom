# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish completed HA actions against the accounts selected by their handlers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import logging

from homeassistant.core import ServiceCall

from ...core.trace import format_call_message, call_progress
from ..runtime.entry import runtime_data

_LOGGER = logging.getLogger(__name__)
_selected: ContextVar[set[str] | None] = ContextVar("voip_service_accounts", default=None)


def observe_service_account(identity: str) -> None:
    accounts = _selected.get()
    if accounts is not None and identity:
        accounts.add(identity)


@contextmanager
def account_service_activity(call: ServiceCall) -> Iterator[None]:
    """Capture resolved identities for this invocation, including implicit targets."""
    runtime = runtime_data(call.hass)
    if runtime is None or call.service.startswith(("get_", "list_", "find_")):
        yield
        return

    accounts: set[str] = set()
    call_id = str(call.data.get("call_id") or "")
    session = runtime.sip.get_session(call_id) if call_id and runtime.sip is not None else None
    snapshot = session.committed_state if session is not None else None
    token = _selected.set(accounts)
    try:
        yield
    finally:
        _selected.reset(token)
    if not accounts and snapshot is not None:
        from .pbx_trace import participating_accounts

        accounts.update(participating_accounts(snapshot))
    if not accounts or runtime_data(call.hass) is not runtime:
        return

    from ...logbook import async_publish_pbx_activity

    # Arguments may contain PINs, digits, speech or private routing data.
    if call.service in {"answer", "call", "hangup", "forward", "transfer", "park", "pickup",
                        "wait_for_dtmf", "tts_say", "ask_question", "play_media", "wait_unanswered"}:
        # The call journal owns the actual outcome, including pending and failed offers.
        return
    action = {
        "set_voicemail_settings": "Voicemail settings updated",
        "set_dnd": "Do not disturb updated",
        "set_auto_answer": "Auto answer updated",
        "set_phone_settings": "Phone settings updated",
        "send_to_voicemail": "Sent to voicemail",
        "start_recording": "Recording started",
        "stop_recording": "Recording stopped",
        "set_external_call_access": "External call access updated",
    }.get(call.service, call.service.replace("_", " ").capitalize())
    names = ", ".join(sorted(endpoint.name for identity in accounts
        if (endpoint := runtime.endpoints.get(identity)) is not None))
    message = format_call_message("%s: %s", action, names)
    call_progress(_LOGGER, session.generation if session else 0, "%s", message)
    async_publish_pbx_activity(call.hass, runtime, message, sorted(accounts), call.context)
