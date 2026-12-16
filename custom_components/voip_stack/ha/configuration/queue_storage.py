# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Normalize persisted queue agent intent and operational history."""

from collections.abc import Mapping
import math

from ...apps.queue.coordinator import AGENT_STATES


def _storage_mapping(value):
    return value if isinstance(value, Mapping) else {}


def _storage_identity(value):
    return isinstance(value, str) and bool(value) and len(value) <= 256 and all(ord(char) >= 32 for char in value)


def _storage_timestamp(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        timestamp = float(value)
    except OverflowError:
        return None
    return timestamp if math.isfinite(timestamp) and timestamp >= 0 else None


def _normalized_agent_stats(value):
    value = _storage_mapping(value)
    misses = value.get("consecutive_misses", 0)
    misses = min(misses, 2**31 - 1) if isinstance(misses, int) and not isinstance(misses, bool) and misses >= 0 else 0
    reason = value.get("pause_reason", "")
    return {"consecutive_misses": misses, "pause_reason": reason[:256] if isinstance(reason, str) else "",
            "last_answered": _storage_timestamp(value.get("last_answered")),
            "last_ended": _storage_timestamp(value.get("last_ended"))}


def normalize_queue_operations(data):
    """Restore only known, bounded operational fields; preserve valid intent."""
    data = _storage_mapping(data)
    states = {queue_id: {endpoint_id: state if isinstance(state, str) and state in AGENT_STATES else "logged_out"
                        for endpoint_id, state in _storage_mapping(rows).items() if _storage_identity(endpoint_id)}
              for queue_id, rows in _storage_mapping(data.get("agent_states")).items() if _storage_identity(queue_id)}
    stats = {queue_id: {endpoint_id: _normalized_agent_stats(row)
                       for endpoint_id, row in _storage_mapping(rows).items() if _storage_identity(endpoint_id)}
             for queue_id, rows in _storage_mapping(data.get("agent_stats")).items() if _storage_identity(queue_id)}
    round_robin = {queue_id: endpoint_id for queue_id, endpoint_id in _storage_mapping(data.get("round_robin")).items()
                   if _storage_identity(queue_id) and _storage_identity(endpoint_id)}
    last_ended = {endpoint_id: timestamp for endpoint_id, value in _storage_mapping(data.get("last_ended")).items()
                  if _storage_identity(endpoint_id) and (timestamp := _storage_timestamp(value)) is not None}
    return {"agent_states": states, "agent_stats": stats, "round_robin": round_robin, "last_ended": last_ended}
