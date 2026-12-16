# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Present the existing mailbox settings and archive counts to phones and SIP MWI."""

from __future__ import annotations

from ..configuration.mailbox_config import mailbox_settings
from ..runtime.entry import require_runtime_data


def mailbox_state(hass, endpoint_id, archive=None):

    enabled = bool(
        mailbox_settings(hass, endpoint_id).get("enabled")
    )
    runtime = require_runtime_data(hass)
    if archive is None and runtime.sip is not None:
        archive = runtime.services.get("media_archive")
    new, old = (
        archive.counts(endpoint_id) if enabled and archive is not None else (0, 0)
    )
    return {"enabled": enabled, "waiting": bool(new), "new": new, "old": old}
