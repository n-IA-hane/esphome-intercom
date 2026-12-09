"""Publish completed HA actions against the accounts selected by their handlers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import logging

from homeassistant.core import ServiceCall

from ...core.trace import format_call_message, trace_call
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
    if runtime is None or call.service.startswith(("get_", "list_")):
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
    action = f"{call.domain}.{call.service}"
    names = ", ".join(sorted(endpoint.name for identity in accounts
        if (endpoint := runtime.endpoints.get(identity)) is not None))
    message = format_call_message("%s completed %s", names, action)
    if call_id:
        trace_call(_LOGGER, call_id, "%s completed %s", names, action, level=logging.INFO)
    else:
        _LOGGER.info("PBX | %s", message)
    async_publish_pbx_activity(call.hass, runtime, message, sorted(accounts), call.context)
