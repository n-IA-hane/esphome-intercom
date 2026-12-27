# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Present the existing mailbox settings and archive counts to phones and SIP MWI."""

from __future__ import annotations

from ..configuration.mailbox_config import mailbox_settings
from ..directory.mailbox_snapshot import message_counts


def mailbox_state(hass, endpoint_id, archive=None, *, counts=None):
    enabled = bool(mailbox_settings(hass, endpoint_id).get("enabled"))
    new, old = message_counts(hass, endpoint_id, archive=archive, counts=counts) if enabled else (0, 0)
    return {"enabled": enabled, "waiting": bool(new), "new": new, "old": old}
