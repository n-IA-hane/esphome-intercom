# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native account identity and migration issue reporting."""

from __future__ import annotations

from inspect import signature
import logging
from pathlib import Path
from homeassistant.helpers import issue_registry as ir

from .. import DOMAIN


_LOGGER = logging.getLogger("custom_components.voip_stack.repairs")


def async_sync_phone_identity_issue(hass, entry, error=None) -> None:
    """Expose an inconsistent identity without guessing or rewriting either ID."""
    issue_id = "phone_identity_conflict_" + entry.entry_id
    if error is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ownership = {"config_entry_id": entry.entry_id}
    subentry_id = str(getattr(error, "subentry_id", "") or "")
    if subentry_id in entry.subentries and "config_subentry_id" in signature(ir.async_create_issue).parameters:
        ownership["config_subentry_id"] = subentry_id
    ir.async_create_issue(hass, DOMAIN, issue_id, **ownership, is_fixable=True,
        is_persistent=False, severity=ir.IssueSeverity.ERROR,
        translation_key="phone_identity_conflict", translation_placeholders={
            "phone": str(getattr(error, "phone", entry.title)),
            "canonical": str(getattr(error, "canonical", "")),
            "legacy": str(getattr(error, "legacy", "")),
        }, data={"entry_id": entry.entry_id})


def async_sync_account_route_issue(hass, entry, error=None) -> None:
    """Identify the routing conflict that blocks the account upgrade."""
    issue_id = "account_route_conflict_" + entry.entry_id
    if error is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(hass, DOMAIN, issue_id, config_entry_id=entry.entry_id,
        is_fixable=True, is_persistent=False, severity=ir.IssueSeverity.ERROR,
        translation_key="account_route_conflict",
        translation_placeholders={"phone": error.phone, "route": error.route},
        data={"entry_id": entry.entry_id})


def _migration_error_origin(error) -> str:
    """Name code locations, never exception values which may contain credentials."""
    pending, origins = [error], []
    while pending and len(origins) < 4:
        current = pending.pop(0)
        if isinstance(current, BaseExceptionGroup):
            pending[0:0] = current.exceptions[:4]
            continue
        trace = current.__traceback__
        if trace is None:
            origins.append(type(current).__name__)
            continue
        while trace.tb_next is not None:
            trace = trace.tb_next
        code = trace.tb_frame.f_code
        origins.append(f"{type(current).__name__} at {Path(code.co_filename).name}:{trace.tb_lineno} ({code.co_name})")
    return "; ".join(origins)


def async_sync_account_migration_issue(hass, entry, error=None) -> None:
    """Keep storage/programming failures separate from proven identity conflicts."""
    issue_id = "account_migration_failed_" + entry.entry_id
    if error is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(hass, DOMAIN, issue_id, config_entry_id=entry.entry_id,
        is_fixable=True, is_persistent=False, severity=ir.IssueSeverity.ERROR,
        translation_key="account_migration_failed", translation_placeholders={
            "error_type": type(error).__name__, "source": _migration_error_origin(error),
        }, data={"entry_id": entry.entry_id})


def async_report_account_migration_failure(hass, entry, error) -> None:
    """Publish the matching repair and bounded, non-secret diagnostic fields."""
    from .account_records import PhoneIdentityConflict, PhoneRouteConflict

    identity = isinstance(error, PhoneIdentityConflict)
    route = isinstance(error, PhoneRouteConflict)
    async_sync_phone_identity_issue(hass, entry, error if identity else None)
    async_sync_account_route_issue(hass, entry, error if route else None)
    async_sync_account_migration_issue(hass, entry, None if identity or route else error)
    if identity:
        _LOGGER.error("Cannot migrate SIP account identities entry=%s: phone=%r native=%r previous=%r subentry=%r",
            entry.entry_id, error.phone, error.canonical, error.legacy, error.subentry_id)
    elif route:
        _LOGGER.error("Cannot migrate SIP account routes entry=%s: account=%r route=%r",
            entry.entry_id, error.phone, error.route)
    else:
        _LOGGER.error("Cannot migrate SIP accounts entry=%s: %s; no identity conflict was established",
            entry.entry_id, _migration_error_origin(error))


def async_sync_managed_record_issues(hass, entry, invalid):
    """Retain each damaged payload and expose its existing native object for repair."""
    prefix = 'managed_record_' + entry.entry_id + '_'
    registry = ir.async_get(hass)
    from homeassistant.helpers import device_registry as dr
    for domain, issue_id in tuple(registry.issues):
        if domain == DOMAIN and issue_id.startswith(prefix) and issue_id[len(prefix):] not in invalid:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    for hardware in invalid:
        device = dr.async_get(hass).async_get(hardware)
        ir.async_create_issue(hass, DOMAIN, prefix + hardware, config_entry_id=entry.entry_id,
            is_fixable=True, is_persistent=False,
            severity=ir.IssueSeverity.ERROR, translation_key='managed_record_invalid',
            translation_placeholders={'phone': (device.name_by_user or device.name or 'Saved phone account')
                if device is not None else 'Saved phone account'},
            data={'entry_id': entry.entry_id, 'hardware': hardware,
                  **({'membership_reference': invalid[hardware]['membership_reference']}
                     if isinstance(invalid[hardware], dict) and 'membership_reference' in invalid[hardware] else {})})


def async_sync_esphome_account_setup_issue(hass, entry, device_id, *, capability: bool | None):
    """Report missing actions only when the native inventory verifies their absence."""
    issue_id = 'esphome_account_setup_' + entry.entry_id + '_' + device_id
    if capability is not False:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    from homeassistant.helpers import device_registry as dr
    device = dr.async_get(hass).async_get(device_id)
    ir.async_create_issue(hass, DOMAIN, issue_id, config_entry_id=entry.entry_id, is_fixable=False, is_persistent=False,
        severity=ir.IssueSeverity.ERROR, translation_key='esphome_account_setup_required',
        translation_placeholders={'phone': (device.name_by_user or device.name or entry.title)
            if device is not None else entry.title},
        learn_more_url='/config/devices/device/' + device_id)
