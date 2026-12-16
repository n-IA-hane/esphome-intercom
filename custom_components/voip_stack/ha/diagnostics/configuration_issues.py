# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Report current PBX configuration, retired settings and duplicate extensions."""

from __future__ import annotations


from homeassistant.core import HomeAssistant

from ..runtime.entry import runtime_data
from homeassistant.helpers import issue_registry as ir

from .. import DOMAIN


MEDIA_CAPTURE_ISSUE_ID = "media_capture_enabled"


def async_sync_runtime_issues(hass: HomeAssistant) -> None:
    """Expose private media capture while enabled and clear stale warnings."""

    async_sync_pbx_configuration_issues(hass)
    runtime = runtime_data(hass)
    if runtime is not None and runtime.media_capture:
        ir.async_create_issue(
            hass,
            DOMAIN,
            MEDIA_CAPTURE_ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=MEDIA_CAPTURE_ISSUE_ID,
        )
        return
    ir.async_delete_issue(hass, DOMAIN, MEDIA_CAPTURE_ISSUE_ID)


def async_sync_trunk_default_issue(hass, configs, default_id) -> None:
    """Make a missing global line choice actionable without provider failover."""
    if configs and default_id not in configs:
        ir.async_create_issue(hass, DOMAIN, 'default_trunk_missing', is_fixable=False,
            is_persistent=False, severity=ir.IssueSeverity.WARNING,
            translation_key='default_trunk_missing')
    else:
        ir.async_delete_issue(hass, DOMAIN, 'default_trunk_missing')


def async_sync_extension_issues(hass: HomeAssistant, entries) -> None:
    """Report conflicting extensions in the complete discovered phonebook."""
    from ...pbx.plan.roster import duplicate_numeric_extensions

    async_sync_pbx_configuration_issues(hass)
    conflicts = duplicate_numeric_extensions(entries)
    issue_id = "duplicate_extensions"
    if not conflicts:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass, DOMAIN, issue_id, is_fixable=False, is_persistent=False,
        severity=ir.IssueSeverity.ERROR, translation_key=issue_id,
        translation_placeholders={"conflicts": "; ".join(
            f"{extension}: {', '.join(names)}"
            for extension, names in sorted(conflicts.items())
        )},
    )


def async_sync_pbx_configuration_issues(hass: HomeAssistant) -> None:
    """Leave existing routes intact while exposing application prerequisites."""
    from ..configuration.parking_config import parking_settings
    from ..configuration.voicemail_config import mailbox_routes_available
    from ..configuration.entry import config_entry

    if config_entry(hass) is None:
        return
    parking = parking_settings(hass)
    for issue_id, failed in (
        ("parking_configuration", not parking.get("enabled")),
        ("mailbox_route_conflict", not mailbox_routes_available(hass)),
    ):
        if failed:
            ir.async_create_issue(hass, DOMAIN, issue_id, is_fixable=False,
                is_persistent=False, severity=ir.IssueSeverity.ERROR,
                translation_key=issue_id)
        else:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
