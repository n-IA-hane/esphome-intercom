# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Human-readable Logbook entries for completed VoIP calls."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
from typing import Any

from homeassistant.components.logbook import (
    LOGBOOK_ENTRY_CONTEXT_ID,
    LOGBOOK_ENTRY_ENTITY_ID,
    LOGBOOK_ENTRY_ICON,
    LOGBOOK_ENTRY_MESSAGE,
    LOGBOOK_ENTRY_NAME,
)
from homeassistant.core import Event, HomeAssistant, callback

from .ha.configuration.const import DOMAIN, SIP_CALL_ENDED_EVENT, QUEUE_EVENT

from .ha.runtime.entity_identity import shared_entity_ids
from .ha.runtime.counterpart_display import counterpart_display


def _party(data: Mapping[str, Any], *keys: str) -> str:
    """Return the first useful human-facing party label."""

    for key in keys:
        value = str(data.get(key) or "").strip()
        if not value:
            continue
        return counterpart_display(value)
    return ""


def _format_duration(value: Any) -> str:
    """Format a recorded call duration without locale-dependent ambiguity."""

    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(numeric) or numeric < 0:
        return ""
    seconds = round(numeric)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes:02d} min {seconds:02d} s"
    if minutes:
        return f"{minutes} min {seconds:02d} s"
    return f"{seconds} s"


def _route_destination(data: Mapping[str, Any]) -> str:
    """Return the last explicit PBX destination selected for the call."""

    history = data.get("route_history")
    if not isinstance(history, list):
        return ""
    for item in reversed(history):
        if not isinstance(item, Mapping):
            continue
        destination = str(item.get("destination") or "").strip()
        if destination:
            return destination
    return ""


def _sip_code(data):
    """Read a result only from this call occurrence, never global diagnostics."""
    value = data.get("sip_status_code")
    if isinstance(value, bool):
        return ""
    try:
        code = int(value)
    except (ValueError, TypeError):
        return ""
    return f" · SIP {code}" if 100 <= code <= 699 else ""


def _logical_calls(phone):
    result = {}
    for row in (phone or {}).get("calls", ()):
        call_id = str(row.get("call_id") or "")
        if not call_id or row.get("state") == "terminated":
            continue
        key = (call_id, row.get("generation", 0))
        if row.get("state") == "confirmed":
            phase = "held" if row.get("held") else "answered"
        else:
            phase = "calling" if row.get("direction") == "initiator" else "ringing"
        current = result.get(key)
        # One account can have several contacts for the same Call. An active
        # confirmed contact wins over held contacts, which win over early ones.
        if (current is None or phase == "answered"
                or phase == "held" and current[0] not in {"answered", "held"}):
            result[key] = (phase, row)
    return result


def account_call_details(data, endpoint_id="", row=None):
    """Read this occurrence's counterpart relative to one account.

    The direction and the connected peer describe participation, never which
    person requested termination. Dialog rows are scoped by the caller to the
    same Call-ID and generation.
    """
    row = row or {}
    source = str(data.get("source_endpoint_id") or "")
    destinations = {str(data.get(key) or "") for key in ("dest_endpoint_id", "target_endpoint_id")}
    # An invited conference phone is also the mixer's audio source. The
    # participant dialog retains the invitation direction and room identity.
    if endpoint_id and endpoint_id == source and endpoint_id in destinations:
        if row.get("direction") == "recipient":
            return "incoming", _party(row, "peer_name") or _party(data, "caller")
        if data.get("endpoint_id") == endpoint_id and data.get("direction") == "incoming":
            return "incoming", _party(data, "caller", "peer_name")
    if endpoint_id and endpoint_id == source:
        direction = "outgoing"
    elif endpoint_id and endpoint_id in destinations:
        direction = "incoming"
    elif row.get("direction") in {"initiator", "recipient"}:
        direction = "outgoing" if row["direction"] == "initiator" else "incoming"
    elif not endpoint_id or endpoint_id == data.get("endpoint_id"):
        direction = str(data.get("direction") or "")
    else:
        direction = ""
    if direction == "outgoing":
        peer = counterpart_display(_party(data, "connected_party", "answered_by"),
                                  fallback=_party(data, "callee", "dialed_target", "called_number"),
                                  name=_party(row, "peer_name", "peer_user"), updated=bool(data.get("connected_uri")),
                                  display_name=data.get("connected_display_name", ""))
        peer = peer or _party(row, "peer_name", "peer_user")
        peer = peer or _party(data, "callee", "dialed_target", "called_number", "peer_name")
    elif direction == "incoming":
        peer = _party(data, "caller") or _party(row, "peer_name", "peer_user")
    else:
        peer = _party(row, "peer_name", "peer_user") or _party(
            data, "connected_party", "peer_name", "callee", "dialed_target", "called_number", "caller")
    return direction, peer


def _account_call_label(data, endpoint_id="", row=None):
    direction, peer = account_call_details(data, endpoint_id, row)
    if direction == "outgoing":
        return "Outgoing call" + (" to " + peer if peer else "")
    if direction == "incoming":
        return "Incoming call" + (" from " + peer if peer else "")
    return "Call" + (" with " + peer if peer else "")


def _account_activity(data):
    """Derive one logical phase per account without remembering Contact events."""
    before, after = _logical_calls(data.get("previous")), _logical_calls(data.get("phone"))
    account = data.get("phone") or data.get("previous") or {}
    name = str(account.get("name") or "SIP account")
    occurrence = data.get("call") or {}
    occurrence_key = (str(occurrence.get("call_id") or ""), occurrence.get("generation", 0))
    entries = []
    for key, (phase, row) in after.items():
        if key in before and before[key][0] == phase:
            continue
        details = occurrence if key == occurrence_key else {}
        if phase == "held":
            message = _account_call_label(details, data.get("endpoint_id", ""), row) + " on hold"
        elif phase == "answered" and key in before and before[key][0] == "held":
            message = _account_call_label(details, data.get("endpoint_id", ""), row) + " resumed"
        elif phase == "answered":
            winner = _party(details, "answered_by", "connected_party")
            message = _account_call_label(details, data.get("endpoint_id", ""), row) + " answered"
            if winner and winner != account_call_details(details, data.get("endpoint_id", ""), row)[1]:
                message += " by " + winner
        else:
            target = account_call_details(details, data.get("endpoint_id", ""), row)[1]
            message = ("Calling " if phase == "calling" else "Incoming call from ") + (target or "unknown party")
        entries.append({LOGBOOK_ENTRY_NAME: name, LOGBOOK_ENTRY_MESSAGE: message, "phase": phase})
    terminal = (str(occurrence.get("type") or "") in {"ended", "failed", "missed"}
                or str(occurrence.get("pbx_phase") or "") in {"terminating", "terminated"})
    if terminal and occurrence_key in before and occurrence_key not in after:
        entries.append({LOGBOOK_ENTRY_NAME: name, LOGBOOK_ENTRY_MESSAGE: _account_terminal_message(
            occurrence, data.get("endpoint_id", ""), before[occurrence_key][1]), "phase": "terminal"})
    return entries


def _busy_activity(hass, kind, *, caller="", destination=""):
    """Read the installed HA language without changing the technical event."""
    if hass is None:
        return ""
    from homeassistant.helpers.translation import async_get_cached_translations

    catalog = async_get_cached_translations(hass, hass.config.language, "common", DOMAIN)
    template = catalog.get(f"component.{DOMAIN}.common.activity_busy_{kind}", "")
    return template.format(caller=caller, destination=destination)


def _account_terminal_message(occurrence, endpoint_id="", row=None, *, hass=None):
    failed = occurrence.get("type") in {"failed", "missed"} or occurrence.get("state") in {"failed", "error", "declined"}
    message = _account_call_label(occurrence, endpoint_id, row) + (" failed" if failed else " ended")
    reason = str(occurrence.get("terminal_reason") or occurrence.get("reason") or "").strip()
    if reason == "busy" and endpoint_id:
        if endpoint_id == occurrence.get("dest_endpoint_id"):
            caller = _party(occurrence, "caller") or "unknown caller"
            if localized := _busy_activity(hass, "incoming", caller=caller):
                return localized
            message = "Missed call from " + caller
        elif endpoint_id == occurrence.get("source_endpoint_id"):
            destination = account_call_details(occurrence, endpoint_id, row)[1]
            if destination and (localized := _busy_activity(hass, "outgoing", destination=destination)):
                return localized
    if reason:
        message += " · " + reason.replace("_", " ")
    message += _sip_code(occurrence)
    return message


@callback
def async_publish_pbx_activity(hass, runtime, message, accounts, context):
    """Use native Recorder/Activity for the PBX and affected account devices.

    The committed trace is already ordered and deduplicated. Do not retain
    another history or publish an entry without a registered entity identity.
    """
    from homeassistant.components.logbook import async_log_entry
    from homeassistant.helpers import entity_registry as er

    if entity_id := shared_entity_ids(hass)["call_event"]:
        async_log_entry(hass, "VoIP Stack", message, domain=DOMAIN,
                        entity_id=entity_id, context=context)
    registry = er.async_get(hass)
    for identity in accounts:
        endpoint = runtime.endpoints.get(identity)
        if endpoint is None or not endpoint.supports_ha_client:
            continue
        entity_id = registry.async_get_entity_id("sensor", DOMAIN,
            f"phone_endpoint_{identity}_call_state")
        if entity_id:
            async_log_entry(hass, endpoint.name, message, domain=DOMAIN,
                            entity_id=entity_id, context=context)


@callback
def async_setup_account_activity(hass, entry):
    """Use the existing Recorder/Logbook stream with this entry's callback owner."""
    from homeassistant.components.logbook import async_log_entry
    from homeassistant.helpers import entity_registry as er
    from .ha.runtime.event_types import PHONE_STATE_CHANGED
    from .ha.runtime.entry import runtime_data

    owner = entry.runtime_data
    def publish(endpoint, message, context):
        entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN,
            f"phone_endpoint_{endpoint.endpoint_id}_call_state")
        async_log_entry(hass, endpoint.name, message, domain=DOMAIN, entity_id=entity_id, context=context)

    @callback
    def changed(event):
        if runtime_data(hass) is not owner:
            return
        endpoint_id = event.data.get("endpoint_id", "")
        endpoint = owner.endpoints.get(endpoint_id)
        if endpoint is None or not endpoint.supports_ha_client:
            return
        for item in _account_activity(event.data):
            # The existing one-per-call terminal occurrence is authoritative,
            # including failures before any live phone dialog became visible.
            if item["phase"] != "terminal":
                publish(endpoint, item[LOGBOOK_ENTRY_MESSAGE], event.context)

    @callback
    def ended(event):
        if runtime_data(hass) is not owner or not event.data.get("call_id"):
            return
        participants = set(event.data.get("participant_endpoint_ids") or ())
        participants.update(str(event.data.get(key) or "") for key in (
            "endpoint_id", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id"))
        for identity in participants:
            endpoint = owner.endpoints.get(identity)
            if endpoint is not None and endpoint.supports_ha_client:
                publish(endpoint, _account_terminal_message(event.data, identity, hass=hass), event.context)
    entry.async_on_unload(hass.bus.async_listen(PHONE_STATE_CHANGED, changed))
    entry.async_on_unload(hass.bus.async_listen(SIP_CALL_ENDED_EVENT, ended))


def _describe_call(data: Mapping[str, Any], entity_id: str | None = None, *, hass=None) -> dict[str, Any]:
    """Build one durable summary from the terminal event payload."""

    caller = _party(data, "caller", "peer_name") or "Unknown caller"
    direction = str(data.get("direction") or "").strip().lower()
    destination_keys = (
        ("answered_by", "connected_party", "local_name", "callee", "dialed_target")
        if direction == "incoming"
        else ("answered_by", "connected_party", "callee", "dialed_target", "local_name")
    )
    route_destination = (
        _route_destination(data)
        if direction == "incoming"
        else ""
    )
    destination = _party(data, "answered_by", "connected_party") or route_destination or _party(data, *destination_keys)
    destination = destination or "unknown destination"
    event_type = str(data.get("type") or "ended").strip().lower()
    duration = _format_duration(data.get("duration_seconds"))
    state = str(data.get("state") or "").strip().lower()
    terminal_reason = str(
        data.get("terminal_reason") or data.get("reason") or ""
    ).strip().lower()
    declined = (
        event_type in {"decline", "declined"}
        or state == "declined"
        or terminal_reason in {"declined", "dnd"}
    )
    unanswered_incoming = (
        event_type == "ended"
        and (direction == "incoming" or (state == "busy" and data.get("dest_endpoint_id")))
        and not duration
        and not declined
    )

    busy = (_busy_activity(hass, "missed", caller=caller, destination=destination)
            if terminal_reason == "busy" and (event_type == "missed" or unanswered_incoming) else "")
    if busy:
        message = busy
    elif event_type == "failed":
        reason = str(
            data.get("terminal_reason") or data.get("reason") or "call failed"
        ).strip()
        message = f"Call from {caller} to {destination} failed"
        if reason:
            message += f" · {reason.replace('_', ' ')}"
    elif declined:
        message = f"Declined call from {caller} to {destination}"
    elif event_type == "missed" or unanswered_incoming:
        message = f"Missed call from {caller} to {destination}"
    else:
        message = f"{caller} called {destination}"
        if duration:
            message += f" · {duration}"
    if not busy and event_type != "failed" and terminal_reason and not declined:
        # A reason describes the accepted terminal result. It does not identify
        # the person who hung up, even when a connected peer is known.
        message += " · " + terminal_reason.replace("_", " ")
    if not busy:
        message += _sip_code(data)
    winner = _party(data, "answered_by")
    if winner and winner != destination:
        message += " · Answered by " + winner

    return {
        LOGBOOK_ENTRY_NAME: "VoIP Stack",
        LOGBOOK_ENTRY_MESSAGE: message,
        **({LOGBOOK_ENTRY_ENTITY_ID: entity_id} if entity_id else {}),
        LOGBOOK_ENTRY_ICON: "mdi:phone-log",
        **{key: data[key] for key in ("call_id", "generation", "sequence") if key in data},
    }


@callback
def describe_queue_event(event, translations=None):
    """Describe the raw queue occurrence without querying Recorder."""
    data = event.data
    name = data.get("queue_name") or data.get("queue_id") or "Queue"
    kind = str(data.get("event_type") or "changed")
    key = f"component.{DOMAIN}.entity.event.queue_activity.state_attributes.event_type.state.{kind}"
    action = (translations or {}).get(key, kind.replace("_", " "))
    reason = str(data.get("outcome") or data.get("reason") or "").replace("_", " ")
    return {"name": str(name), "message": action + (f": {reason}" if reason else ""), "icon": "mdi:account-clock"}


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[
        [str, str, Callable[[Event[dict[str, Any]]], dict[str, str]]], None
    ],
) -> None:
    """Describe completed calls without recording every signaling transition."""

    @callback
    def async_describe_call_event(
        event: Event[dict[str, Any]],
    ) -> dict[str, Any]:
        description = _describe_call(event.data, shared_entity_ids(hass)["call_event"], hass=hass)
        context_id = getattr(event, "context_id", None) or getattr(getattr(event, "context", None), "id", None)
        if context_id:
            description[LOGBOOK_ENTRY_CONTEXT_ID] = context_id
        return description

    async_describe_event(DOMAIN, SIP_CALL_ENDED_EVENT, async_describe_call_event)
    @callback
    def async_describe_queue(event):
        from homeassistant.helpers.translation import async_get_cached_translations

        catalog = async_get_cached_translations(hass, hass.config.language, "entity", DOMAIN)
        return describe_queue_event(event, catalog)

    async_describe_event(DOMAIN, QUEUE_EVENT, async_describe_queue)
