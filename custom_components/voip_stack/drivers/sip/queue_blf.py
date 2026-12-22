# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate queue membership into SIP dialog-event resources and states."""

def queue_agent_resource(address):
    queue_id, endpoint_id, control = address
    return f"queue-agent:{queue_id}:{control}:{endpoint_id}"


def queue_agent_snapshot(manager, address, *, login_available=False):
    from .dialog_info import DialogState, IndicatorState
    queue_id, endpoint_id, control = address
    queue = manager.resolve(queue_id) if manager is not None else None
    if queue is None or endpoint_id not in queue.members:
        return None
    state = manager.agent_states[queue_id][endpoint_id]
    if control == "login" and login_available:
        return (IndicatorState(queue_agent_resource(address),
                               "confirmed" if state == "available" else "terminated", "recipient"),)
    active = state == "logged_out" if control == "login" else state == "paused"
    return (DialogState(queue_agent_resource(address), "confirmed", "recipient"),) if active else ()


def parse_queue_agent_resource(value):
    if not str(value).startswith("queue-agent:"):
        return None
    parts = str(value).split(":", 3)
    if len(parts) != 4 or parts[2] not in {"login", "pause"}:
        return None
    return parts[1], parts[3], parts[2]
