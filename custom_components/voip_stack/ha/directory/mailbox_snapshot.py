# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read the configured account mailbox and current message counts."""

from __future__ import annotations

from ..configuration.mailbox_config import mailbox_settings
from ..configuration.voicemail_config import mailbox_routes_available
from ..runtime.entry import runtime_data


def _archive(hass):
    runtime = runtime_data(hass)
    return runtime.services.get("media_archive") if runtime is not None and runtime.sip is not None else None


def mailbox_counts(hass):
    """Take a fresh snapshot for one synchronous roster update."""
    archive = _archive(hass)
    return archive.mailbox_counts() if archive is not None else {}


def message_counts(hass, endpoint_id, *, counts=None, archive=None):
    if counts is not None:
        return counts.get(endpoint_id, (0, 0))
    if archive is None:
        archive = _archive(hass)
    return archive.counts(endpoint_id) if archive is not None else (0, 0)


def mailbox_snapshot(hass, endpoint_id, *, counts=None, available=None):
    """One mailbox state projected to HA phones and standard SIP MWI."""
    new, old = message_counts(hass, endpoint_id, counts=counts)
    if available is None:
        available = mailbox_routes_available(hass)
    return {"available": available, "enabled": bool(available and mailbox_settings(hass, endpoint_id).get("enabled")),
            "new": new, "old": old, "total": new + old}
