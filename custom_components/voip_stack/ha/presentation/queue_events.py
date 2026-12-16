# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish committed queue activity on the public Home Assistant bus."""

import logging
import math
from uuid import uuid4

from homeassistant.core import callback

from ...apps.queue.coordinator import QueueEventKind
from ..configuration.const import QUEUE_EVENT
from ...core.trace import call_progress, trace_call
from ..runtime.entry import runtime_data

QUEUE_EVENT_VERSION = 1
QUEUE_EVENT_TYPES = tuple(kind.value for kind in QueueEventKind)
_LOGGER = logging.getLogger(__name__)
_TEXT_FIELDS = ("config_entry_id", "entry_id", "queue_id", "queue_name", "call_id", "endpoint_id", "disposition", "destination",
                "attempt_id", "reason", "outcome", "state", "previous_state", "caller_number", "called_number")


@callback
def emit_queue_event(hass, payload):
    """Publish one committed semantic occurrence; Recorder owns persistence."""
    kind = str(payload.get("event_type") or "")
    queue_id = str(payload.get("queue_id") or "")
    if kind not in QUEUE_EVENT_TYPES or not queue_id or (
        kind not in {"agent_state_changed", "policy_changed"} and not payload.get("entry_id")
    ):
        _LOGGER.warning("Queue activity omitted because its semantic identity is incomplete")
        return None
    event = {"schema_version": QUEUE_EVENT_VERSION, "event_type": kind, "event_id": uuid4().hex}
    for key in _TEXT_FIELDS:
        value = payload.get(key)
        if value is not None:
            event[key] = str(value)[:512]
    generation = payload.get("generation")
    if isinstance(generation, int) and not isinstance(generation, bool) and generation >= 0:
        event["generation"] = generation
    for key in ("wait_seconds", "talk_seconds"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            event[key] = float(value)
    queue = event.get("queue_name") or queue_id
    if kind == "entered":
        runtime = runtime_data(hass)
        owner = runtime.sip if runtime else None
        session = owner.get_session(event["call_id"]) if owner and event.get("call_id") else None
        caller = event.get("caller_number") or (session.caller if session else "") or "Caller"
        call_progress(_LOGGER, generation, 'Queued: %s -> "%s"', caller, queue)
    if kind == "exited" and event.get("destination") and event.get("disposition") != "completed":
        call_progress(_LOGGER, generation, 'Queue exit: "%s" -> %s | %s', queue,
                      event["destination"], str(event.get("disposition") or "Forwarded").replace("_", " "))
    if kind in {"offer_started", "offer_ended", "answered"} and event.get("call_id"):
        registry = runtime_data(hass)
        agent_id = event.get("endpoint_id")
        agent = registry.endpoints.get(agent_id) if registry and registry.endpoints and agent_id else None
        name = agent.name if agent else agent_id
        if kind == "answered":
            call_progress(_LOGGER, generation, 'Queue answered: "%s" -> %s | Waited %s s',
                          queue, name, round(event.get("wait_seconds", 0)))
        trace_call(_LOGGER, event["call_id"], "Queue %s: offer to %s (%s)",
                   event.get("queue_name") or queue_id, agent.name if agent else agent_id,
                   "ringing" if kind == "offer_started" else event.get("outcome"))
    hass.bus.async_fire(QUEUE_EVENT, event)
    return event
