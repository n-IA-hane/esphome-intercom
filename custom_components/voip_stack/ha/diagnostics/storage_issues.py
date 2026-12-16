# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Report and quarantine existing archive and directory records through native HA issues."""

from __future__ import annotations

from homeassistant.helpers import issue_registry as ir

from .. import DOMAIN


def async_sync_ldap_record_issue(hass, entry, faults):
    """Publish one actionable configuration fault per directory generation."""
    issue_id = 'ldap_record_invalid_' + entry.entry_id
    if not faults:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    names = ', '.join(str(name)[:160] for name in list(faults.values())[:5])
    ir.async_create_issue(hass, DOMAIN, issue_id, config_entry_id=entry.entry_id, is_fixable=True, is_persistent=False,
        severity=ir.IssueSeverity.ERROR, translation_key='directory_record_invalid',
        translation_placeholders={'objects': names, 'count': str(len(faults))},
        learn_more_url='/config/integrations/integration/' + DOMAIN,
        data={'entry_id': entry.entry_id})
