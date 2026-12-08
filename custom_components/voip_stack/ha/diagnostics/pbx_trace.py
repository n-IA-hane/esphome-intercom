"""Human-readable call decisions in Home Assistant's standard integration log."""

from __future__ import annotations

import logging

from ...core.trace import trace_call
from ...pbx.call.phases import SessionPhase

_LOGGER = logging.getLogger(__name__)

class CallStateTrace:
    """Log accepted state transitions from the same journal as HA views."""

    def __init__(self, registry):
        self.registry = registry
        self.states = {}
        self.unsubscribe = registry.subscribe_committed(self.changed)

    def changed(self, record):
        snapshot = record.snapshot
        token = (snapshot.call_id, snapshot.generation)
        if snapshot.phase is SessionPhase.TERMINATED:
            self.states.pop(token, None)
            return
        previous = self.states.get(token)
        self.states[token] = snapshot.state
        if (snapshot.state in {"calling", "ringing", "remote_ringing", "in_call"}
                and snapshot.state != previous):
            trace_call(_LOGGER, snapshot.call_id, "%s to %s: %s", snapshot.caller,
                snapshot.callee, snapshot.state.replace("_", " "))

    def close(self):
        self.unsubscribe()
        self.states.clear()
