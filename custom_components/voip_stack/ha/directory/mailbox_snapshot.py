# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read the configured account mailbox and current message counts."""

from __future__ import annotations

from ..configuration.mailbox_config import mailbox_settings
from ..configuration.voicemail_config import mailbox_codes, mailbox_routes_available
from ..runtime.entry import runtime_data


def mailbox_snapshot(hass, endpoint_id):
    """One mailbox state projected to HA phones and standard SIP MWI."""
    runtime = runtime_data(hass)
    owner = runtime.sip if runtime is not None else None
    archive = runtime.services.get("media_archive") if owner is not None else None
    new, old = archive.counts(endpoint_id) if archive is not None else (0, 0)
    available = mailbox_routes_available(hass)
    access_code = mailbox_codes(hass).own
    return {"available": available, "enabled": bool(available and mailbox_settings(hass, endpoint_id).get("enabled")),
            "new": new, "old": old, "total": new + old,
            **({"access_code": access_code} if access_code != "*97" else {})}
