# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind archive changes and entry refreshes to the phone's existing mailbox projection."""

from __future__ import annotations

from ..configuration.account_records import phone_subentries
from ..configuration.const import EVENT_VOICEMAIL_CHANGED
from ..configuration.entry import config_entry
from ..configuration.parking_config import parking_settings
from ..configuration.voicemail_config import mailbox_routes_available
from ..directory.mailbox_snapshot import mailbox_counts
from ..media.mailbox import get_archive
from ..presentation.browser_phone_runtime import publish_browser_mailbox
from ..runtime.entry import require_runtime_data


async def async_setup_mailboxes(hass, entry):
    """Observe persistent ownership and publish state without an idle polling task."""
    from homeassistant.core import callback

    runtime = require_runtime_data(hass)

    @callback
    def changed(event):
        endpoint = runtime.endpoints.get(str(event.data.get("endpoint_id") or ""))
        if endpoint is not None and endpoint.supports_ha_client:
            publish_browser_mailbox(hass, endpoint.endpoint_id,
                revision=event.context.id if event.data.get("message_id") else None)

    entry.async_on_unload(hass.bus.async_listen(EVENT_VOICEMAIL_CHANGED, changed))
    await async_refresh_mailbox_state(hass)


async def async_refresh_mailbox_state(hass):
    runtime = require_runtime_data(hass)
    if runtime.sip is None:
        return
    entry = config_entry(hass)
    if entry is not None and any(child.data.get("voicemail", {}).get("enabled") for child in phone_subentries(entry)):
        await get_archive(hass)
    # Reconciliation can invalidate the parking cache. Validate both route
    # namespaces once after the last await, only for this synchronous batch.
    identities = [ep.endpoint_id for ep in runtime.endpoints.endpoints if ep.supports_ha_client]
    if not identities:
        return
    counts = mailbox_counts(hass)
    available = mailbox_routes_available(hass)
    parking = parking_settings(hass)
    for identity in identities:
        publish_browser_mailbox(hass, identity, counts=counts, available=available, parking=parking)
