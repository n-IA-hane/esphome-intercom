# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Repair issue lifecycle for actionable VoIP Stack conditions."""

from __future__ import annotations

from .core.legacy_identifiers import (
    LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID,
)

from .ha.configuration.device_identifiers import device_identifier_values
from .ha.runtime.entry import integration_services as _integration_services


from collections.abc import Mapping
from copy import deepcopy
import logging
import math
import voluptuous as vol

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (BooleanSelector, DeviceSelector, SelectSelector, SelectSelectorConfig,
    NumberSelector, NumberSelectorConfig, TextSelector, TextSelectorConfig, TextSelectorType)

from .ha.configuration.const import DOMAIN
from .ha.configuration.account_issues import (
    async_sync_phone_identity_issue,
    async_sync_account_route_issue,
    async_sync_account_migration_issue,
    async_report_account_migration_failure,
)
from .ha.runtime.archive_quarantine import async_sync_archive_record_issues
from .ha.diagnostics.storage_issues import async_sync_ldap_record_issue
from .ha.configuration.trunk_config import async_sync_trunk_migration_source_issue


_LOGGER = logging.getLogger(__name__)


def _legacy_call_state_retirement_pair(hass, entry):
    """Identify only the obsolete singleton and its proven native replacement."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from .ha.configuration.phone_config import phone_endpoint_id

    if entry.state is not ConfigEntryState.MIGRATION_ERROR or entry.disabled_by:
        return None
    entities = er.async_get(hass)
    identity = entities.async_get_entity_id("sensor", DOMAIN, LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID)
    legacy = entities.async_get(identity) if identity else None
    if legacy is None or legacy.config_entry_id != entry.entry_id or not legacy.config_subentry_id:
        return None
    row = entry.subentries.get(legacy.config_subentry_id)
    if (row is None or row.subentry_type != "phone"
            or row.data.get("kind") not in ("browser", "sip_account")
            or row.data.get("managed_esphome")):
        return None
    try:
        references = {phone_endpoint_id(row), str(row.data.get("username") or "")}
    except (HomeAssistantError, ValueError):
        return None
    references.discard("")
    candidates = [record for record in er.async_entries_for_config_entry(entities, entry.entry_id)
                  if record.domain == "sensor" and record.platform == DOMAIN
                  and record.unique_id in {f"phone_endpoint_{key}_call_state" for key in references}]
    if len(candidates) != 1:
        return None
    current = candidates[0]
    device = dr.async_get(hass).async_get(legacy.device_id) if legacy.device_id else None
    if (device is None or current.device_id != device.id
            or current.config_subentry_id != row.subentry_id
            or device.config_entry_id != entry.entry_id
            or device.config_subentry_id != row.subentry_id):
        return None
    native_keys = {value.removeprefix("phone_endpoint:") for value in device_identifier_values(device, DOMAIN)
                   if value.startswith("phone_endpoint:")}
    if not native_keys or not native_keys <= references:
        return None
    return legacy, current, device, deepcopy(row.as_dict())


class AccountMigrationRepairFlow(ConfirmRepairFlow):
    """Edit a conflicting native account even while its entry cannot load."""

    def __init__(self, entry_id: str) -> None:
        self.entry_id = entry_id
        self.subentry_id = ""
        self._legacy = {}
        self._legacy_retirement = None

    def _conflict_details(self):
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, "phone_identity_conflict_" + self.entry_id)
        values = issue.translation_placeholders if issue is not None else {}
        return {key: str((values or {}).get(key, "")) for key in ("phone", "canonical", "legacy")}

    async def async_step_init(self, user_input=None):
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        pair = _legacy_call_state_retirement_pair(self.hass, entry)
        details = self._conflict_details()
        if pair is not None:
            legacy, current = pair[:2]
            if ({details["phone"], details["legacy"]} == {legacy.entity_id, current.entity_id}
                    or (details["phone"] == legacy.entity_id and details["legacy"] == legacy.unique_id)):
                self._legacy_retirement = pair
                return await self.async_step_retire_legacy_sensor()
        rows = [row for row in entry.subentries.values() if row.subentry_type == "phone"]
        choices = [{"value": row.subentry_id, "label": row.title} for row in rows]
        self._legacy = {}
        if entry.version < 3:
            for index, raw in enumerate(entry.data.get('sip_accounts', ())):
                if isinstance(raw, dict):
                    identity = f'legacy_account:{index}'
                    self._legacy[identity] = (index, str(raw.get('username') or raw.get('id') or ''))
                    choices.append({'value': identity, 'label': str(raw.get('display_name') or raw.get('name') or raw.get('username') or 'SIP account')})
            if not any(row.unique_id in {'default', 'phone:default'} or row.data.get('endpoint_id') == 'default' for row in rows):
                self._legacy['legacy_ha_default'] = (None, '')
                choices.append({'value': 'legacy_ha_default', 'label': str(self.hass.config.location_name or 'Home Assistant phone')})
        if not choices:
            return await self.async_step_confirm()
        if user_input is not None and "account" in user_input:
            self.subentry_id = user_input["account"]
            return await self.async_step_edit_account()
        return self.async_show_form(step_id="init", description_placeholders=self._conflict_details(), data_schema=vol.Schema({
            vol.Required("account", default=self.subentry_id if self.subentry_id in {row['value'] for row in choices} else choices[0]['value']): SelectSelector(
                SelectSelectorConfig(options=choices, mode="dropdown")),
        }))

    async def async_step_retire_legacy_sensor(self, user_input=None):
        """Retire the displayed legacy record only after explicit confirmation."""
        from homeassistant.helpers import entity_registry as er

        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        pair = self._legacy_retirement
        if entry is None:
            return self.async_create_entry(data={})
        if pair is None:
            return self.async_abort(reason="retirement_selection_changed")
        errors = {}
        if user_input is not None:
            if user_input.get("confirm_retirement") is not True:
                errors["base"] = "confirm_retirement_required"
            elif _legacy_call_state_retirement_pair(self.hass, entry) != pair:
                errors["base"] = "retirement_selection_changed"
            else:
                # Revalidation and removal do not yield: consent applies only
                # to this exact native registry record and account owner.
                er.async_get(self.hass).async_remove(pair[0].entity_id)
                result = await self.async_step_confirm({})
                if result["type"] == "form":
                    result["errors"] = {"base": "sensor_retired_migration_failed"}
                return result
        return self.async_show_form(step_id="retire_legacy_sensor", errors=errors,
            description_placeholders={"legacy_entity": pair[0].entity_id, "current_entity": pair[1].entity_id,
                "phone": pair[2].name_by_user or pair[2].name or entry.title},
            data_schema=vol.Schema({vol.Required("confirm_retirement", default=False): BooleanSelector()}))

    async def async_step_edit_account(self, user_input=None):
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is not None and self.subentry_id in self._legacy:
            return await self._async_edit_legacy_account(entry, user_input)
        row = entry.subentries.get(self.subentry_id) if entry is not None else None
        if row is None:
            return await self.async_step_init()
        values = {"name": row.data.get("name") or row.title,
                  "username": row.data.get("username", ""), "extension": row.data.get("extension", "")}
        errors = {}
        if user_input is not None:
            retrying_migration = entry.state is ConfigEntryState.MIGRATION_ERROR
            values.update(user_input)
            data = {**row.data, **values, 'username_source': 'user'}
            from homeassistant.helpers import entity_registry as er
            if (not entry.data.get('legacy_phone_references', {}).get('default')
                    and er.async_get(self.hass).async_get_entity_id('sensor', DOMAIN, LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID)):
                bindings = list(data.get('ha_bindings') or ())
                if not any(binding.get('reference') == 'legacy_ha_phone:default' for binding in bindings):
                    bindings.append({'source': 'migration', 'reference': 'legacy_ha_phone:default'})
                data['ha_bindings'] = bindings
            if row.unique_id:
                data["endpoint_id"] = row.unique_id.removeprefix("phone:")
            try:
                from .ha.configuration.sip_account_identity import async_migrate_account_identities
                if entry.version < 7 or entry.minor_version < 4:
                    # The original migration owner must preflight missing
                    # logins and references before changing account keys.
                    if row.unique_id:
                        data.pop('endpoint_id', None)
                    from .ha.configuration.sip_account_identity import MIGRATION_PREVIOUS_USERNAME
                    if row.data.get('username') and row.data['username'] != values['username']:
                        data.setdefault(MIGRATION_PREVIOUS_USERNAME, row.data['username'])
                    self.hass.config_entries.async_update_subentry(entry, row, data=data, title=values['name'])
                else:
                    await async_migrate_account_identities(self.hass, entry, account_updates={row.subentry_id: data})
                if retrying_migration:
                    await self.hass.config_entries.async_retry_migration(self.entry_id)
            except (HomeAssistantError, ValueError, TypeError) as error:
                from .ha.configuration.account_records import PhoneIdentityConflict, PhoneRouteConflict
                if isinstance(error, (PhoneIdentityConflict, PhoneRouteConflict)):
                    async_report_account_migration_failure(self.hass, entry, error)
                errors["base"] = "migration_retry_failed"
            else:
                if entry.state is not ConfigEntryState.MIGRATION_ERROR:
                    async_sync_phone_identity_issue(self.hass, entry)
                    async_sync_account_route_issue(self.hass, entry)
                    if entry.state is ConfigEntryState.LOADED and not retrying_migration:
                        self.hass.config_entries.async_schedule_reload(entry.entry_id)
                    return self.async_create_entry(data={})
                errors["base"] = "migration_retry_failed"
        return self.async_show_form(step_id="edit_account", errors=errors,
            description_placeholders=self._conflict_details(), data_schema=vol.Schema({
            vol.Required("name", default=values["name"]): TextSelector(),
            vol.Required("username", default=values["username"]): TextSelector(),
            vol.Optional("extension", default=values["extension"]): TextSelector(),
        }))

    async def _async_edit_legacy_account(self, entry, user_input):
        """Edit supported pre-subentry data through its existing config entry owner."""
        from .ha.configuration.phone_config import initial_account_data
        from .drivers.sip.sip_registrar import generate_password, normalize_username
        from homeassistant.config_entries import ConfigSubentry

        index, original_username = self._legacy[self.subentry_id]
        accounts = list(entry.data.get('sip_accounts', ()))
        if index is not None and (index >= len(accounts) or not isinstance(accounts[index], dict)):
            return await self.async_step_init()
        raw = accounts[index] if index is not None and index < len(accounts) else {}
        default_row = next((row for row in entry.subentries.values() if row.subentry_type == 'phone'
                            and row.unique_id == 'phone:default'), None) if index is None else None
        defaults = (dict(default_row.data) if default_row is not None else
                    initial_account_data(self.hass, entry, endpoint_id='default')) if index is None else raw
        values = {'name': defaults.get('display_name') or defaults.get('name') or defaults.get('username') or entry.title,
                  'username': defaults.get('username') or defaults.get('name') or entry.title,
                  'extension': defaults.get('extension', '')}
        errors = {}
        if user_input is not None:
            values.update(user_input)
            try:
                username = normalize_username(values['username'])
                name = str(values['name']).strip()
                extension = str(values['extension']).strip()
                if not name or len(name.encode()) > 1024 or any(ord(char) < 32 or ord(char) == 127 for char in name + extension):
                    raise ValueError('Invalid account label or extension')
                if index is None:
                    data = {**defaults, 'name': name, 'username': username, 'extension': extension,
                            'username_source': 'user', 'password': defaults.get('password') or generate_password()}
                    if default_row is not None:
                        self.hass.config_entries.async_update_subentry(entry, default_row, data=data, title=name)
                    else:
                        self.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type='phone',
                            title=name, unique_id='phone:default', data=data))
                else:
                    if str(raw.get('username') or raw.get('id') or '') != original_username:
                        raise ValueError('The selected account changed while editing')
                    accounts[index] = {**raw, 'display_name': name, 'username': username,
                                       'extension': extension, 'username_source': 'user'}
                    self.hass.config_entries.async_update_entry(entry, data={**entry.data, 'sip_accounts': accounts})
                await self.hass.config_entries.async_retry_migration(self.entry_id)
            except (HomeAssistantError, ValueError, TypeError):
                errors['base'] = 'migration_retry_failed'
            else:
                if entry.state is not ConfigEntryState.MIGRATION_ERROR:
                    async_sync_phone_identity_issue(self.hass, entry)
                    async_sync_account_route_issue(self.hass, entry)
                    return self.async_create_entry(data={})
                errors['base'] = 'migration_retry_failed'
        return self.async_show_form(step_id='edit_account', errors=errors,
            description_placeholders=self._conflict_details(), data_schema=vol.Schema({
            vol.Required('name', default=values['name']): TextSelector(),
            vol.Required('username', default=values['username']): TextSelector(),
            vol.Optional('extension', default=values['extension']): TextSelector(),
        }))

    async def async_step_confirm(self, user_input=None):
        """Keep the issue open until the native migration succeeds."""
        if user_input is None:
            return await super().async_step_confirm()
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        retrying_migration = entry.state is ConfigEntryState.MIGRATION_ERROR
        try:
            if retrying_migration:
                await self.hass.config_entries.async_retry_migration(self.entry_id)
            else:
                from .ha.configuration.sip_account_identity import async_migrate_account_identities
                await async_migrate_account_identities(self.hass, entry)
        except (HomeAssistantError, OSError, ValueError, TypeError, RuntimeError):
            pass
        else:
            if entry.state is not ConfigEntryState.MIGRATION_ERROR:
                async_sync_phone_identity_issue(self.hass, entry)
                async_sync_account_route_issue(self.hass, entry)
                async_sync_account_migration_issue(self.hass, entry)
                if entry.state is ConfigEntryState.LOADED and not retrying_migration:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_create_entry(data={})
        result = await super().async_step_confirm()
        result["errors"] = {"base": "migration_retry_failed"}
        return result


class AccountMigrationRetryRepairFlow(AccountMigrationRepairFlow):
    """Retry a failed migration without pretending an account edit will fix it."""

    async def async_step_init(self, user_input=None):
        return await self.async_step_confirm(user_input)


class TrunkMigrationSourceRepairFlow(RepairsFlow):
    """Retain both static definitions while explicitly disabling one source owner."""

    def __init__(self, entry_id):
        self.entry_id = entry_id
        self._snapshot = None

    async def async_step_init(self, user_input=None):
        from .ha.configuration.trunk_config import legacy_trunk_source_conflicts

        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        conflicts = legacy_trunk_source_conflicts(entry)
        if not conflicts:
            async_sync_trunk_migration_source_issue(self.hass, entry)
            return self.async_create_entry(data={})
        snapshot = deepcopy((dict(entry.data), {row.subentry_id: dict(row.data)
                                               for row in entry.subentries.values()}))
        choices = [{"value": "legacy", "label": entry.title},
                   *({"value": row.subentry_id, "label": row.title} for row in conflicts)]
        errors = {}
        if user_input is not None and "line" in user_input:
            if snapshot != self._snapshot or user_input.get("line") not in {row["value"] for row in choices}:
                errors["base"] = "configuration_changed"
            else:
                try:
                    if user_input["line"] == "legacy":
                        self.hass.config_entries.async_update_entry(entry,
                            data={**entry.data, "trunk_enabled": False})
                    else:
                        row = entry.subentries[user_input["line"]]
                        self.hass.config_entries.async_update_subentry(entry, row,
                            data={**row.data, "trunk_enabled": False})
                except (HomeAssistantError, OSError, ValueError, TypeError, RuntimeError):
                    errors["base"] = "save_failed"
                else:
                    return await self.async_step_confirm({})
        self._snapshot = snapshot
        return self.async_show_form(step_id="init", errors=errors, data_schema=vol.Schema({
            vol.Required("line"): SelectSelector(SelectSelectorConfig(options=choices, mode="dropdown")),
        }), description_placeholders={"entry": entry.title})

    async def async_step_confirm(self, user_input=None):
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        errors = {}
        if user_input is not None:
            try:
                if entry.state is ConfigEntryState.MIGRATION_ERROR:
                    await self.hass.config_entries.async_retry_migration(entry.entry_id)
                elif entry.state is ConfigEntryState.NOT_LOADED:
                    await self.hass.config_entries.async_setup(entry.entry_id)
                else:
                    await self.hass.config_entries.async_reload(entry.entry_id)
            except (HomeAssistantError, OSError, ValueError, TypeError, RuntimeError):
                errors["base"] = "migration_retry_failed"
            else:
                if entry.state is ConfigEntryState.LOADED:
                    async_sync_trunk_migration_source_issue(self.hass, entry)
                    return self.async_create_entry(data={})
                errors["base"] = "migration_retry_failed"
        return self.async_show_form(step_id="confirm", errors=errors, data_schema=vol.Schema({}),
                                    description_placeholders={"entry": entry.title})


def _repair_number(value, *, integer=False):
    """Return a safe numeric display value; never reflect arbitrary saved text."""
    if isinstance(value, bool):
        return None
    try:
        if integer:
            number = int(value)
            return number if number == float(value) and math.isfinite(number) else None
        return value if isinstance(value, (int, float)) and math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _repair_field_constraints(kind, field):
    """Read the canonical validators' bounds without initializing a policy."""
    from .pbx.plan.durations import SERVICE_TIMEOUT_LIMITS
    from .ha.configuration.mailbox_config import MAILBOX_MAX_SECONDS_LIMITS
    from .ha.configuration.parking_config import PARKING_DURATION_LIMITS
    from .apps.queue.policy import QUEUE_DURATION_LIMITS
    from .pbx.plan.ringing_policy import RINGING_TIMEOUT_LIMITS, RING_STEP_TIMEOUT_MINIMUM
    from .drivers.sip.sip_registration_policy import (
        AUDIO_RTCP_INTERVAL_FIELD, AUDIO_RTCP_MIN_INTERVAL,
        LOCAL_REDIRECT_HOPS_FIELD, LOCAL_REDIRECT_MAX_HOPS,
        REGISTRAR_POLICY_FIELDS, TRUNK_OPTIONS_FIELD, SIP_INVITE_TIMEOUT, SIP_INVITE_TIMEOUT_FIELD,
    )

    name = field.path[-1]
    if kind in {"service", "contact"}:
        minimum, maximum = SERVICE_TIMEOUT_LIMITS[field.name]
    elif kind in {"advanced", "trunk"}:
        policy_field = (TRUNK_OPTIONS_FIELD if kind == "trunk" else
            SIP_INVITE_TIMEOUT_FIELD if name == SIP_INVITE_TIMEOUT else
            AUDIO_RTCP_INTERVAL_FIELD if name == AUDIO_RTCP_MIN_INTERVAL else
            LOCAL_REDIRECT_HOPS_FIELD if name == LOCAL_REDIRECT_MAX_HOPS else REGISTRAR_POLICY_FIELDS[name])
        return policy_field.minimum, policy_field.maximum, True, False
    elif kind == "ring":
        if name == "step_timeout":
            return RING_STEP_TIMEOUT_MINIMUM, None, False, True
        minimum, maximum = RINGING_TIMEOUT_LIMITS
    elif kind == "queue":
        minimum, maximum = QUEUE_DURATION_LIMITS[name]
    elif kind == "parking":
        minimum, maximum = PARKING_DURATION_LIMITS[name]
    elif kind == "mailbox":
        minimum, maximum = MAILBOX_MAX_SECONDS_LIMITS
    elif kind == "paging":
        minimum, maximum = (SERVICE_TIMEOUT_LIMITS["announcement_timeout"]
                            if name == "timeout" else RINGING_TIMEOUT_LIMITS)
    else:
        raise ValueError("Unknown duration owner")
    return minimum, maximum, False, False


class DurationMigrationRepairFlow(ConfirmRepairFlow):
    """Correct saved duration fields even when migration prevents PBX setup."""

    def __init__(self, entry_id: str) -> None:
        self.entry_id = entry_id
        self._selected = None
        self._messages = {}
        self._owner_names = {}
        self._saved = ""

    async def _async_load_messages(self):
        from homeassistant.helpers.translation import async_get_translations

        if self._messages:
            return
        prefix = f"component.{DOMAIN}.issues.duration_configuration_invalid."
        translated = await async_get_translations(self.hass, self.hass.config.language, "issues", {DOMAIN})
        self._messages = {key.removeprefix(prefix): text for key, text in translated.items() if key.startswith(prefix)}
        prefix = f"component.{DOMAIN}.selector.repair_policy_owner.options."
        translated = await async_get_translations(self.hass, self.hass.config.language, "selector", {DOMAIN})
        self._owner_names = {key.removeprefix(prefix): text for key, text in translated.items() if key.startswith(prefix)}

    def _message(self, key, **values):
        return self._messages["fix_flow.error." + key].format(**values)

    def _field_name(self, field):
        return self._messages["fix_flow.step.edit_durations.data." + field.name]

    def _owner_name(self, entry, owner):
        """Use configured names, never the repair model's internal path label."""
        row = entry.subentries.get(owner.subentry_id) if owner.subentry_id else None
        if row is not None:
            name = row.title
        elif owner.kind in {"service", "advanced", "parking", "trunk"}:
            name = entry.title
        elif owner.path[:1] == ("sip_accounts",):
            account = entry.data["sip_accounts"][owner.path[1]]
            name = account.get("display_name") or account.get("name") or account.get("username") or entry.title
        else:
            name = owner.data.get("name") or owner.data.get("id") or (
                owner.path[-1] if owner.kind == "mailbox" else entry.title)
        return f"{self._owner_names[owner.kind]} · {name}"

    def _field_guidance(self, field, constraints):
        minimum, maximum, integer, exclusive = constraints
        key = ("positive_seconds" if exclusive else "range_count" if not field.unit
               else "range_integer_seconds" if integer else "range_seconds")
        return self._message(key, field=self._field_name(field), minimum=minimum, maximum=maximum)

    def _explain_values(self, owner, values):
        from .ha.configuration.duration_repair import _at_path

        problems = []
        numbers = {}
        for field in owner.fields:
            value = values.get(field.name, _at_path(owner.data, field.path))
            constraints = _repair_field_constraints(owner.kind, field)
            minimum, maximum, integer, exclusive = constraints
            number = _repair_number(value, integer=integer)
            numbers[field.name] = number
            if (number is None or number < minimum or (exclusive and number == minimum)
                    or (maximum is not None and number > maximum)):
                problems.append(self._field_guidance(field, constraints))
        if not problems and owner.kind == "advanced":
            minimum, maximum = numbers.get("registrar_min_expires"), numbers.get("registrar_max_expires")
            if minimum is not None and maximum is not None and minimum > maximum:
                labels = {field.name: self._field_name(field) for field in owner.fields}
                problems.append(self._message("expiry_order", minimum=labels["registrar_min_expires"],
                    maximum=labels["registrar_max_expires"]))
        if not problems and owner.kind == "ring":
            def effective(key):
                return "nested_" + key if "nested_" + key in numbers else key
            step = effective("step_timeout")
            overall = effective("overall_timeout")
            if overall not in numbers:
                overall = effective("ring_timeout")
            if numbers.get(overall) and numbers.get(step) is not None and numbers[step] > numbers[overall]:
                labels = {field.name: self._field_name(field) for field in owner.fields}
                problems.append(self._message("step_order", step=labels[step], overall=labels[overall]))
        if not problems:
            problems = [self._field_guidance(field, _repair_field_constraints(owner.kind, field))
                        for field in owner.fields]
        return "\n".join("- " + message for message in problems)

    async def async_step_init(self, user_input=None):
        from .ha.configuration.duration_repair import duration_repair_owners

        await self._async_load_messages()
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        owners = duration_repair_owners(entry)
        if not owners:
            return await self.async_step_confirm()
        errors = {}
        if user_input is not None and "owner" in user_input:
            self._selected = next((owner for owner in owners if owner.identity == user_input.get("owner")), None)
            if self._selected is not None:
                return await self.async_step_edit_durations()
            errors["base"] = "configuration_changed"
        return self.async_show_form(step_id="init", errors=errors, data_schema=vol.Schema({
            vol.Required("owner", default=owners[0].identity): SelectSelector(SelectSelectorConfig(
                options=[{"value": owner.identity, "label": self._owner_name(entry, owner)} for owner in owners], mode="dropdown")),
        }), description_placeholders={"entry": entry.title,
            "saved": self._message("saved_owner", owner=self._saved) if self._saved else ""})

    async def async_step_edit_durations(self, user_input=None):
        from .ha.configuration.duration_repair import _at_path, duration_repair_owners, duration_repair_update

        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        if self._selected is None:
            return await self.async_step_init()
        errors = {}
        supplied = user_input.get("advanced", user_input) if user_input is not None else {}
        values = dict(supplied) if isinstance(supplied, Mapping) else {}
        if user_input is not None:
            try:
                row, data = duration_repair_update(entry, self._selected, supplied)
            except RuntimeError:
                self._selected = None
                result = await self.async_step_init()
                if result["type"] == "form":
                    result["errors"] = {"base": "configuration_changed"}
                return result
            except (ValueError, TypeError, KeyError, OverflowError):
                errors["base"] = "invalid_duration"
                _LOGGER.debug("Invalid PBX repair input entry=%s owner=%s", self.entry_id,
                    self._selected.identity, exc_info=True)
            else:
                try:
                    if row is None:
                        self.hass.config_entries.async_update_entry(entry, data=data)
                    else:
                        self.hass.config_entries.async_update_subentry(entry, row, data=data)
                except (HomeAssistantError, OSError, ValueError, TypeError, RuntimeError):
                    errors["base"] = "save_failed"
                    _LOGGER.debug("Cannot save PBX policy repair entry=%s", self.entry_id, exc_info=True)
                else:
                    self._saved = self._owner_name(entry, self._selected)
                    self._selected = None
                    if duration_repair_owners(entry):
                        return await self.async_step_init()
                    return await self.async_step_confirm({})
        schema = {}
        for field in self._selected.fields:
            value = values.get(field.name, _at_path(self._selected.data, field.path))
            integer = _repair_field_constraints(self._selected.kind, field)[2]
            numeric = _repair_number(value, integer=integer)
            required = vol.Required(field.name, **({"default": numeric} if numeric is not None else {}))
            schema[required] = NumberSelector(NumberSelectorConfig(mode="box", step=1 if integer else "any",
                **({"unit_of_measurement": field.unit} if field.unit else {})))
        return self.async_show_form(step_id="edit_durations", errors=errors, data_schema=vol.Schema({
                vol.Optional("advanced"): section(vol.Schema(schema), {"collapsed": True}),
            }), description_placeholders={"owner": self._owner_name(entry, self._selected),
                "error": self._explain_values(self._selected, values)})

    def _diagnostic(self, entry):
        """Explain a structural blocker without exposing exception text or data."""
        from .ha.configuration.duration_config import duration_migration_plan

        try:
            duration_migration_plan(entry)
        except (ValueError, TypeError, KeyError, OSError, RuntimeError, OverflowError):
            _LOGGER.warning("PBX migration structure needs review entry=%s", self.entry_id, exc_info=True)
            return self._message("structure_invalid")
        return self._message("ready_to_retry")

    async def async_step_confirm(self, user_input=None):
        from .ha.configuration.duration_repair import duration_repair_owners

        await self._async_load_messages()
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        if duration_repair_owners(entry):
            return await self.async_step_init()
        if user_input is None:
            return self.async_show_form(step_id="confirm", data_schema=vol.Schema({}),
                description_placeholders={"entry": entry.title, "error": self._diagnostic(entry)})
        try:
            if entry.state is ConfigEntryState.MIGRATION_ERROR:
                await self.hass.config_entries.async_retry_migration(self.entry_id)
            else:
                from .ha.configuration.migrations import async_migrate_entry

                await async_migrate_entry(self.hass, entry)
        except (HomeAssistantError, OSError, ValueError, TypeError, RuntimeError, OverflowError):
            _LOGGER.debug("PBX migration retry failed entry=%s", self.entry_id, exc_info=True)
        else:
            from .ha.configuration.duration_config import duration_migration_plan
            try:
                data, updates = duration_migration_plan(entry)
            except (ValueError, TypeError, KeyError, OSError, RuntimeError, OverflowError):
                data, updates = None, [None]
            if entry.version == 7 and entry.minor_version >= 7 and data == entry.data and not updates:
                if entry.state is ConfigEntryState.SETUP_ERROR:
                    await self.hass.config_entries.async_reload(self.entry_id)
                return self.async_create_entry(data={})
        return self.async_show_form(step_id="confirm", data_schema=vol.Schema({}),
            errors={"base": "migration_retry_failed"},
            description_placeholders={"entry": entry.title, "error": self._diagnostic(entry)})


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data) -> RepairsFlow:
    """Create the native retry flow only for an account migration conflict."""
    if issue_id.startswith("trunk_migration_source_conflict_") and data is not None:
        return TrunkMigrationSourceRepairFlow(str(data["entry_id"]))
    if issue_id.startswith("duration_configuration_invalid_") and data is not None:
        return DurationMigrationRepairFlow(str(data["entry_id"]))
    if issue_id.startswith("account_migration_failed_") and data is not None:
        return AccountMigrationRetryRepairFlow(str(data["entry_id"]))
    if issue_id.startswith('managed_record_') and data is not None:
        return ManagedRecordRepairFlow(str(data['entry_id']), str(data['hardware']),
                                       membership_reference=data.get('membership_reference'))
    if issue_id.startswith('archive_record_') and data is not None:
        return ArchiveRecordRepairFlow(str(data['entry_id']), str(data['filename']))
    if issue_id.startswith('ldap_record_invalid_') and data is not None:
        return LdapRecordRepairFlow(str(data['entry_id']))
    if issue_id.startswith(("account_route_conflict_", "phone_identity_conflict_")) and data is not None:
        return AccountMigrationRepairFlow(str(data["entry_id"]))
    return ConfirmRepairFlow()


class ManagedRecordRepairFlow(RepairsFlow):
    """Correct a retained malformed account through its native hardware association."""

    def __init__(self, entry_id, hardware, *, membership_reference=None):
        self.entry_id, self.hardware = entry_id, hardware
        self.membership_reference = membership_reference

    async def async_step_init(self, user_input=None):
        return await self.async_step_account()

    async def async_step_account(self, user_input=None):
        from .ha.runtime.esphome_inventory import device_info, normalize_mac, runtime_for_entry
        from .drivers.sip.sip_registrar import normalize_username
        from homeassistant.helpers import device_registry as dr
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        records = entry.data.get('esphome_phone_memberships' if self.membership_reference else 'managed_esphome_phones', {}) if entry is not None else {}
        record_key = self.membership_reference or self.hardware
        if entry is None or record_key not in records:
            return self.async_create_entry(data={})
        raw = records[record_key]
        saved = dict(raw) if isinstance(raw, dict) else {}
        from .pbx.account.membership import membership_names, normalize_phone_queues
        try:
            queues = list(normalize_phone_queues(saved.get('queues')))
        except ValueError:
            queues = []
        try:
            ring_groups = list(membership_names('ring_group', saved.get('ring_group')))
        except ValueError:
            ring_groups = []
        try:
            conference_groups = list(membership_names('ring_group', saved.get('conference_group')))
        except ValueError:
            conference_groups = []
        saved_name = saved.get('display_name') or saved.get('name') or ''
        saved_username = saved.get('username', '')
        values = {'device_id': self.hardware, 'username': saved_username if isinstance(saved_username, str) else '',
                  'name': saved_name if isinstance(saved_name, str) else '',
                  'queues': queues, 'ring_group': ring_groups, 'conference_group': conference_groups,
                  'conference_ring': saved.get('conference_ring') if isinstance(saved.get('conference_ring'), bool) else False,
                  'extension': saved.get('extension') if isinstance(saved.get('extension'), str) else ''}
        errors = {}
        if user_input is not None:
            values.update(user_input)
            try:
                device = dr.async_get(self.hass).async_get(values['device_id'])
                original_device = dr.async_get(self.hass).async_get(self.hardware)
                origin = self.hass.config_entries.async_get_entry(device.config_entry_id) if device is not None else None
                info = device_info(runtime_for_entry(origin))
                mac = normalize_mac(info.mac_address if info is not None else '')
                if (origin is None or origin.domain != 'esphome' or (original_device is not None and device.id != self.hardware)
                        or not any(kind == dr.CONNECTION_NETWORK_MAC and normalize_mac(value) == mac
                                   for kind, value in device.connections)):
                    raise ValueError('Choose the original native hardware owner')
                from .ha.runtime.esphome_inventory import slugify_route_id
                from .drivers.sip.sip_registrar import generate_password
                password = user_input.get('password') or saved.get('password')
                if self.membership_reference and not password:
                    password = generate_password()
                if not isinstance(password, str):
                    raise ValueError('Provide a valid replacement credential')
                old = saved.get('endpoint_id')
                if (not isinstance(old, str) or not 1 <= len(old) <= 255 or old != old.strip()
                        or any(ord(char) < 32 or ord(char) == 127 for char in old)):
                    old = 'esphome:' + self.hardware
                corrected = {**saved, 'device_id': device.id, 'origin_entry_id': origin.entry_id, 'mac': mac,
                    'username': normalize_username(values['username']), 'username_source': 'user',
                    'display_name': str(values['name']).strip() or normalize_username(values['username']),
                    'password': password, 'endpoint_id': old, 'queues': list(normalize_phone_queues(values['queues'])),
                    'ring_group': ', '.join(membership_names('ring_group', values['ring_group'])),
                    'extension': str(values['extension']), 'route_id': slugify_route_id(info.name),
                    'conference_group': ', '.join(membership_names('ring_group', values['conference_group'])),
                    'conference_ring': bool(values['conference_ring']),
                    'api_host': str(origin.data.get('host') or '')}
                from .ha.configuration.managed_phones import ManagedPhone
                ManagedPhone(**{key: value for key, value in corrected.items() if key in ManagedPhone.__dataclass_fields__})
                if self.membership_reference:
                    memberships = dict(entry.data['esphome_phone_memberships'])
                    memberships.pop(self.membership_reference)
                    records = {**entry.data.get('managed_esphome_phones', {}), device.id: corrected}
                    self.hass.config_entries.async_update_entry(entry, data={**entry.data,
                        'esphome_phone_memberships': memberships, 'managed_esphome_phones': records})
                else:
                    records = {**entry.data['managed_esphome_phones']}
                    records.pop(self.hardware)
                    records[device.id] = corrected
                    self.hass.config_entries.async_update_entry(entry, data={**entry.data, 'managed_esphome_phones': records})
                if entry.state is ConfigEntryState.MIGRATION_ERROR:
                    await self.hass.config_entries.async_retry_migration(entry.entry_id)
                else:
                    from .ha.configuration.sip_account_identity import async_migrate_account_identities
                    await async_migrate_account_identities(self.hass, entry)
                    if entry.state is ConfigEntryState.LOADED:
                        self.hass.config_entries.async_schedule_reload(entry.entry_id)
            except (HomeAssistantError, ValueError, TypeError):
                errors['base'] = 'migration_retry_failed'
            else:
                if self.hardware not in entry.data.get('managed_esphome_phones', {}):
                    return self.async_create_entry(data={})
                errors['base'] = 'migration_retry_failed'
        return self.async_show_form(step_id='account', errors=errors, data_schema=vol.Schema({
            vol.Required('device_id', default=values['device_id']): DeviceSelector({'integration': 'esphome'}),
            vol.Required('name', default=values['name']): TextSelector(),
            vol.Required('username', default=values['username']): TextSelector(),
            vol.Optional('password'): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Optional('queues', default=values['queues']): SelectSelector({'options': [], 'multiple': True, 'custom_value': True}),
            vol.Optional('ring_group', default=values['ring_group']): SelectSelector({'options': [], 'multiple': True, 'custom_value': True}),
            vol.Optional('extension', default=values['extension']): TextSelector(),
            vol.Optional('conference_group', default=values['conference_group']): SelectSelector({'options': [], 'multiple': True, 'custom_value': True}),
            vol.Optional('conference_ring', default=values['conference_ring']): BooleanSelector(),
        }))


class ArchiveRecordRepairFlow(RepairsFlow):
    """Retry one restored recording with an explicitly selected native account."""

    def __init__(self, entry_id, filename):
        self.entry_id, self.filename = entry_id, filename

    async def async_step_init(self, user_input=None):
        return await self.async_step_recording()

    async def async_step_recording(self, user_input=None):
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        await async_sync_archive_record_issues(self.hass, entry, {})
        issue_id = 'archive_record_' + entry.entry_id + '_' + self.filename
        if ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id) is None:
            return self.async_create_entry(data={})
        errors = {}
        if user_input is not None:
            from .core.media_archive import ArchiveError, MediaArchive
            from .ha.runtime.storage_paths import archive_path
            from .ha.configuration.account_references import ha_account_username
            try:
                username = ha_account_username(self.hass, user_input['account'])
                path = archive_path(self.hass)
                if not username or path is None:
                    raise ValueError('Select an existing account and configured media archive')
                runtime = getattr(entry, 'runtime_data', None)
                owner = getattr(runtime, 'sip', None)
                archive = _integration_services(self.hass).get('media_archive') if owner is not None else None
                archive = archive or MediaArchive(path, self.hass.async_add_executor_job)
                identity = self.filename.removesuffix('.json').removesuffix('.pending')
                scan = await archive.prepare_account_rebind({}, load_from_storage=True, record_ids={identity})
                if self.filename in scan.faults:
                    raise ArchiveError('Restore the recording metadata and WAV segments before retrying')
                prepared = await archive.prepare_account_rebind({scan.recording_mailbox(identity): username},
                    load_from_storage=True, record_ids={identity})
                if self.filename in prepared.faults:
                    raise ArchiveError('Complete the interrupted recording recovery before retrying')
                await prepared.commit()
                ir.async_delete_issue(self.hass, DOMAIN, 'archive_record_' + entry.entry_id + '_' + self.filename)
                await async_sync_archive_record_issues(self.hass, entry, prepared.faults)
            except (ArchiveError, HomeAssistantError, OSError, ValueError, TypeError):
                errors['base'] = 'recording_recovery_failed'
            else:
                return self.async_create_entry(data={})
        return self.async_show_form(step_id='recording', errors=errors,
            description_placeholders={'filename': self.filename}, data_schema=vol.Schema({
                vol.Required('account'): DeviceSelector({'filter': [{'integration': DOMAIN, 'model': 'SIP account'}]}),
            }))


class LdapRecordRepairFlow(ConfirmRepairFlow):
    """Keep invalid configured directory rows visible until their source is corrected."""

    def __init__(self, entry_id):
        self.entry_id = entry_id

    async def async_step_confirm(self, user_input=None):
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        if user_input is not None:
            server = getattr(getattr(entry, 'runtime_data', None), 'ldap_server', None)
            if server is not None and not server.validate_records():
                async_sync_ldap_record_issue(self.hass, entry, {})
                return self.async_create_entry(data={})
        result = await super().async_step_confirm()
        if user_input is not None:
            result['errors'] = {'base': 'directory_record_invalid'}
        return result
