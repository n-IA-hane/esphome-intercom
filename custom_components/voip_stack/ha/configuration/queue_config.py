# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Initial queue durations used only while creating or migrating configuration."""

from collections.abc import Mapping

from ...apps.queue.policy import QueuePolicy

INITIAL_QUEUE_DURATIONS = {
    "max_wait": 60,
    "no_agent_wait": 1,
    "retry_delay": 1,
    "wrap_up": 0,
}


def resolve_queue_agent_route(hass, target: str):
    """Check queue keys before interpreting an explicit outgoing line."""
    from ...pbx.plan.directory import QueueAgentDestination
    from ...pbx.plan.roster import RosterEntry
    from ...pbx.plan.routing import RouteAction, RouteDecision, RouteReason
    from .voicemail_config import mailbox_codes

    if (agent_key := QueueAgentDestination.parse(str(target or "").strip(), mailbox_codes(hass))) is not None:
        return RouteDecision(RouteAction.QUEUE_AGENT, target=str(target).strip(), queue_agent=agent_key,
            entry=RosterEntry("queue_agent", name="Queue membership"),
            reason=RouteReason.EXPLICIT_ROUTE)
    return None


def new_queue_defaults() -> dict:
    """Wait for a busy colleague, skip an unstaffed queue before answering."""
    excluded = ("paused", "offline", "dnd")
    return {"join_when": "custom", "stay_when": "custom",
            "join_exclude": list(excluded), "stay_exclude": list(excluded),
            "join_wait": 0, "no_agent_wait": 0}


def initial_queue_policy(data=None) -> dict:
    """Copy a policy, materialize absent durations, and preserve saved choices."""
    if data is not None and not isinstance(data, Mapping):
        raise ValueError("Invalid queue policy configuration")
    result = dict(data or {})
    for key, value in INITIAL_QUEUE_DURATIONS.items():
        result.setdefault(key, value)
    QueuePolicy.from_data(result)
    return result


def stored_prompts(rows):
    """Keep the media source ID, never the temporary UI metadata or a resolved URL."""
    if not isinstance(rows, (list, tuple)):
        raise ValueError("Choose queue announcements")
    result = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("Choose a queue announcement")
        item = dict(row)
        if isinstance(media := item.get("media"), Mapping):
            item["media"] = media["media_content_id"]
        result.append(item)
    return result


def prompt_rows(rows):
    """Reconstruct native media selectors when editing a saved policy."""
    result = []
    for row in rows:
        value = {key: item for key, item in row.items() if item}
        if isinstance(value.get("media"), str):
            value["media"] = {"media_content_id": value["media"], "media_content_type": "music"}
        result.append(value)
    return result
