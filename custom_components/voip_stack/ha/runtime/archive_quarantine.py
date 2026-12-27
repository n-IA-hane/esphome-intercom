# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Keep retained archive metadata faults and the live archive quarantine in sync."""

from pathlib import Path

from homeassistant.helpers import issue_registry as ir

from .. import DOMAIN
from .entry import integration_services
from .storage_paths import archive_path


def quarantined_archive_records(hass, entry):
    prefix = 'archive_record_' + entry.entry_id + '_'
    return {issue_id[len(prefix):].removesuffix('.json').removesuffix('.pending')
            for domain, issue_id in ir.async_get(hass).issues
            if domain == DOMAIN and issue_id.startswith(prefix)}


async def async_sync_archive_record_issues(hass, entry, faults):
    """Report retained archive files without changing their payload or ownership."""
    prefix = 'archive_record_' + entry.entry_id + '_'
    registry = ir.async_get(hass)
    root = archive_path(hass)
    filenames = {issue_id[len(prefix):] for domain, issue_id in registry.issues
                 if domain == DOMAIN and issue_id.startswith(prefix)} | set(faults)
    if root is not None and filenames:
        # A repaired but still present record needs explicit confirmation. Only
        # an actual missing file closes its stale issue and quarantine entry.
        def missing_files():
            try:
                if not root.is_dir():
                    return set()
            except OSError:
                return set()
            missing = set()
            for filename in filenames:
                if Path(filename).is_absolute() or '..' in Path(filename).parts:
                    continue
                try:
                    (root / filename).lstat()
                except FileNotFoundError:
                    missing.add(filename)
                except OSError:
                    continue
            try:
                return missing if root.is_dir() else set()
            except OSError:
                return set()
        missing = await hass.async_add_executor_job(missing_files)
        for filename in missing:
            ir.async_delete_issue(hass, DOMAIN, prefix + filename)
        faults = {filename: reason for filename, reason in faults.items() if filename not in missing}
    for filename in faults:
        ir.async_create_issue(hass, DOMAIN, prefix + filename, config_entry_id=entry.entry_id,
            is_fixable=True, is_persistent=True,
            severity=ir.IssueSeverity.ERROR, translation_key='archive_record_invalid',
            translation_placeholders={'filename': filename}, data={'entry_id': entry.entry_id, 'filename': filename})
    retained = quarantined_archive_records(hass, entry)
    runtime = getattr(entry, 'runtime_data', None)
    owner = getattr(runtime, 'sip', None)
    archive = integration_services(hass).get('media_archive') if owner is not None else None
    if archive is not None:
        archive.quarantine_records(retained)
