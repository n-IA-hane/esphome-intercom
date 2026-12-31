# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Config flow for VoIP Stack."""

from .ha.configuration.form_fields import SectionedSchema, _port_selector
from .ha.configuration.phone_flow import PhoneSubentryFlowHandler
from .ha.runtime.entry import integration_services as _integration_services


from collections.abc import Mapping
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigSubentryFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    MediaSelector,
    AssistPipelineSelector,
    NumberSelector,
    NumberSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
)

from .ha.configuration.config_validation import entry_route_mappings as _entry_route_mappings
from .ha.configuration.codec_settings import without_codec_preferences
from homeassistant.data_entry_flow import Optional as visible_optional, Required as visible_required, section
from .pbx.plan.feature_address import CODE_SETTINGS, FeatureCodes
from .pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS
from .ha.configuration.config_validation import (
    extension_conflicts,
    route_namespace_conflicts,
    mailbox_conflicting_route,
    mailbox_namespace_conflicts,
)
from .ha.configuration.entry import CONTACTS_KIND, is_contacts_entry, is_pbx_entry
from .ha.configuration.phone_config import PHONE_SUBENTRY_TYPE
from .ha.configuration.remote_phones import public_host, remote_phone_config
from .ha.configuration.const import (
    CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES,
    DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES,
    CONF_ASSIST_ADVANCED_CALL_CONTEXT,
    CONF_ASSIST_ENDPOINT_ENABLED,
    CONF_ASSIST_EXTENSION,
    CONF_ASSIST_PIPELINE,
    CONF_ASSIST_INTENTS,
    CONF_DEBUG_MODE,
    CONF_MEDIA_CAPTURE,
    CONF_SIP_VIDEO,
    CONF_VIDEO_CAMERA_SEND,
    CONF_VIDEO_TRANSCODING,
    CONF_PHONEBOOK_CONTACTS,
    CONF_VOICEMAIL_STT_ENTITY_ID,
    CONF_VOICEMAIL_STT_LANGUAGE,
    CONF_REGISTRAR_ENABLED,
    DOMAIN,
    VOIP_STACK_RTP_PORT,
    VOIP_STACK_SIP_PORT,
)


def _pbx_advanced_fields(existing):
    """Keep technical policy values in one collapsed native form section."""
    from .ha.configuration.duration_config import initial_service_timeouts
    from .pbx.plan.durations import SERVICE_TIMEOUT_LIMITS
    from .drivers.sip.sip_registration_policy import (REGISTRAR_POLICY_FIELDS, AUDIO_RTCP_MIN_INTERVAL, AUDIO_RTCP_INTERVAL_FIELD,
        LOCAL_REDIRECT_MAX_HOPS, LOCAL_REDIRECT_HOPS_FIELD, SIP_INVITE_TIMEOUT, SIP_INVITE_TIMEOUT_FIELD)
    values = initial_service_timeouts(existing.get("service_timeouts"))
    fields = {vol.Required(key, default=values[key]): NumberSelector(NumberSelectorConfig(
        min=limits[0], max=limits[1], step=0.1, mode="box", unit_of_measurement="s"))
        for key, limits in SERVICE_TIMEOUT_LIMITS.items()}
    fields.update({vol.Required(key, default=existing.get(key, field.default)): NumberSelector(NumberSelectorConfig(
        min=field.minimum, max=field.maximum, step=1, mode="box"))
        for key, field in REGISTRAR_POLICY_FIELDS.items()})
    field = SIP_INVITE_TIMEOUT_FIELD
    fields[vol.Required(SIP_INVITE_TIMEOUT, default=existing.get(SIP_INVITE_TIMEOUT, field.default))] = NumberSelector(
        NumberSelectorConfig(min=field.minimum, max=field.maximum, step=1, mode="box", unit_of_measurement="s"))
    field = AUDIO_RTCP_INTERVAL_FIELD
    fields[vol.Required(AUDIO_RTCP_MIN_INTERVAL, default=existing.get(AUDIO_RTCP_MIN_INTERVAL, field.default))] = NumberSelector(
        NumberSelectorConfig(min=field.minimum, max=field.maximum, step=1, mode="box", unit_of_measurement="s"))
    field = LOCAL_REDIRECT_HOPS_FIELD
    fields[vol.Required(LOCAL_REDIRECT_MAX_HOPS, default=existing.get(LOCAL_REDIRECT_MAX_HOPS, field.default))] = NumberSelector(
        NumberSelectorConfig(min=field.minimum, max=field.maximum, step=1, mode="box"))
    for key in ("sip_public_host", "sip_public_dns", "sip_ipv6_address"):
        fields[vol.Optional(key, default=existing.get(key, ""))] = TextSelector()
    fields[vol.Optional("sip_local_networks", default=existing.get("sip_local_networks", []))] = TextSelector(
        TextSelectorConfig(multiple=True))
    return fields


def _apply_pbx_advanced(user_input, existing):
    """Materialize choices at the form boundary, never in runtime readers."""
    from .ha.configuration.duration_config import initial_service_timeouts
    from .drivers.sip.sip_registration_policy import (registrar_policy_defaults, validate_registrar_policy,
        AUDIO_RTCP_MIN_INTERVAL, AUDIO_RTCP_INTERVAL_FIELD, LOCAL_REDIRECT_MAX_HOPS, LOCAL_REDIRECT_HOPS_FIELD,
        SIP_INVITE_TIMEOUT, SIP_INVITE_TIMEOUT_FIELD)
    advanced = user_input.pop("advanced", {})
    if not isinstance(advanced, Mapping):
        raise ValueError("Invalid advanced settings")
    settings = {**initial_service_timeouts(existing.get("service_timeouts")),
                **{key: value for key, value in advanced.items() if key in initial_service_timeouts()}}
    user_input["service_timeouts"] = initial_service_timeouts(settings)
    policy = {**registrar_policy_defaults(), **existing, **advanced}
    user_input.update(remote_phone_config({**policy, **user_input}))
    user_input.update(FeatureCodes.from_data(existing).as_data())
    user_input[SIP_INVITE_TIMEOUT] = SIP_INVITE_TIMEOUT_FIELD.validate(
        policy.get(SIP_INVITE_TIMEOUT, SIP_INVITE_TIMEOUT_FIELD.default))
    validated = validate_registrar_policy(policy)
    user_input.update(validated)
    user_input[AUDIO_RTCP_MIN_INTERVAL] = AUDIO_RTCP_INTERVAL_FIELD.validate(
        advanced.get(AUDIO_RTCP_MIN_INTERVAL, existing.get(AUDIO_RTCP_MIN_INTERVAL, AUDIO_RTCP_INTERVAL_FIELD.default)))
    user_input[LOCAL_REDIRECT_MAX_HOPS] = LOCAL_REDIRECT_HOPS_FIELD.validate(
        advanced.get(LOCAL_REDIRECT_MAX_HOPS, existing.get(LOCAL_REDIRECT_MAX_HOPS, LOCAL_REDIRECT_HOPS_FIELD.default)))


INITIAL_RINGING_TIMEOUT = 120
GENERAL_FORM_SECTIONS = {
    "network": {"sip_port", "rtp_port", "advertise_host", CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES},
    "diagnostics": {CONF_DEBUG_MODE, "show_sensitive_data", CONF_MEDIA_CAPTURE},
}


class VoipStackConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for VoIP Stack."""

    VERSION = 7
    MINOR_VERSION = 7
    _base_input: dict | None = None

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Expose the native Add phone flow on the integration entry."""
        if is_contacts_entry(config_entry):
            return {}
        from .ha.configuration.contact_flow import ContactSubentryFlowHandler
        from .ha.configuration.trunk_flow import TrunkSubentryFlowHandler
        from .ha.configuration.paging_flow import PagingSubentryFlowHandler
        from .ha.configuration.assist_flow import AssistPhoneFlow
        from .ha.configuration.ringtone_flow import RingtoneFlow
        from .ha.configuration.group_flow import GroupSubentryFlowHandler
        from .ha.contacts.address_book_flow import AddressBookSubentryFlowHandler

        result = {PHONE_SUBENTRY_TYPE: PhoneSubentryFlowHandler, "contact": ContactSubentryFlowHandler,
                "assist_phone": AssistPhoneFlow, "ringtone": RingtoneFlow,
                "trunk": TrunkSubentryFlowHandler, "paging": PagingSubentryFlowHandler,
                "group": GroupSubentryFlowHandler, "address_book": AddressBookSubentryFlowHandler}
        from .ha.configuration.physical_phone import PHYSICAL_PHONE_SUBENTRY_TYPE, provisioning_enabled
        if provisioning_enabled(config_entry):
            from .ha.configuration.physical_phone_flow import PhysicalPhoneSubentryFlowHandler
            result[PHYSICAL_PHONE_SUBENTRY_TYPE] = PhysicalPhoneSubentryFlowHandler
        return result

    def _current_entry(self) -> ConfigEntry | None:
        if self.source == SOURCE_RECONFIGURE:
            return self._get_reconfigure_entry()
        return next((entry for entry in self._async_current_entries() if is_pbx_entry(entry)), None)

    def _current_entry_data(self) -> tuple[ConfigEntry | None, Mapping[str, Any]]:
        current_entry = self._current_entry()
        return current_entry, current_entry.data if current_entry is not None else {}

    def _store_entry(self, data: dict):
        registrar_choice = data.get(CONF_REGISTRAR_ENABLED)
        current_entry, _existing = self._current_entry_data()
        if current_entry is not None:
            data = {**current_entry.data, **data}
        data = without_codec_preferences(data)
        for feature in ("parking", "voicemail"):
            if feature in data:
                settings = dict(data[feature])
                settings.pop("enabled", None)
                data[feature] = settings
        if current_entry is None or current_entry.version >= 6:
            data.pop(CONF_PHONEBOOK_CONTACTS, None)
        from .ha.configuration.duration_config import initialize_duration_config
        data = initialize_duration_config(data)
        if current_entry is not None:
            # Phone permissions are managed by their action, not this wizard.
            # Read the current entry so an action run while the form was open
            # is preserved rather than replaced by an older form snapshot.
            if EXTERNAL_CALL_BLOCKED_ENDPOINTS in current_entry.data:
                data[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = list(
                    current_entry.data[EXTERNAL_CALL_BLOCKED_ENDPOINTS]
                )
            else:
                data.pop(EXTERNAL_CALL_BLOCKED_ENDPOINTS, None)
            return self.async_update_and_abort(
                current_entry,
                data=data,
                options={**current_entry.options, **({CONF_REGISTRAR_ENABLED: bool(registrar_choice)}
                    if registrar_choice is not None and CONF_REGISTRAR_ENABLED in current_entry.options else {})},
                reason="reconfigure_successful",
            )
        from .ha.configuration.duration_config import initialize_duration_config
        return self.async_create_entry(title="VoIP Stack", data=initialize_duration_config(data))

    async def async_step_reconfigure(self, user_input=None):
        """Reconfigure the existing VoIP Stack entry from HA's native menu."""
        if is_contacts_entry(self._get_reconfigure_entry()):
            return self.async_abort(reason="contacts_no_settings")
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=[
                "user", "feature_codes", "parking", "voicemail", "voicemail_transcription",
                "phone_services", "phone_provisioning", "esphome_enrollment",
            ],
        )

    async def async_step_esphome_enrollment(self, user_input=None):
        """Explicitly re-enroll an ESP whose managed account was removed."""
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers.selector import DeviceSelector, DeviceSelectorConfig
        from .ha.configuration.managed_phones import CONF_ESPHOME_ENROLLMENTS

        entry = self._current_entry()
        errors = {}
        if user_input is not None and entry is not None:
            device_id = user_input["device_id"]
            receipts = dict(entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}))
            receipt = receipts.get(device_id)
            device = dr.async_get(self.hass).async_get(device_id)
            if (device is None or not isinstance(receipt, dict) or "endpoint_id" in receipt
                    or device.config_entry_id != receipt.get("origin_entry_id")):
                errors["base"] = "managed_esphome_missing"
            else:
                if receipt.get("release_mac"):
                    receipts[device_id] = {**receipt, "reenroll": True}
                else:
                    receipts.pop(device_id)
                result = self.async_update_and_abort(entry,
                    data_updates={CONF_ESPHOME_ENROLLMENTS: receipts}, reason="reconfigure_successful")
                runtime = getattr(entry, "runtime_data", None)
                if runtime is not None and runtime.phone_provisioning is not None:
                    runtime.phone_provisioning.schedule()
                return result
        return self.async_show_form(step_id="esphome_enrollment", errors=errors, data_schema=vol.Schema({
            vol.Required("device_id"): DeviceSelector(DeviceSelectorConfig(integration="esphome")),
        }))

    async def async_step_phone_provisioning(self, user_input=None):
        """Download an optional index only after explicit opt-in."""
        from .ha.configuration.physical_phone import CONF_PHONE_PROVISIONING, discovery_enabled
        entry = self._current_entry()
        if entry is None:
            return self.async_abort(reason="configure_pbx_first")
        values = dict(entry.data.get(CONF_PHONE_PROVISIONING, {}))
        values.setdefault("discovery_enabled", discovery_enabled(entry))
        errors = {}
        if user_input is not None:
            previous = dict(values)
            values.update(user_input)
            provisioning_changed = not previous.get("enabled", False) or any(
                values.get(key, default) != previous.get(key, default)
                for key, default in (("base_url", ""), ("allow_insecure_http", False)))
            if values.get("enabled") and provisioning_changed:
                from .ha.configuration.physical_phone import provisioning_base_url
                from .ha.runtime.entry import phone_profile_catalog
                try:
                    provisioning_base_url(self.hass, entry, config=values)
                except ValueError as error:
                    errors["base"] = str(error)
                if not errors:
                    try:
                        await phone_profile_catalog(self.hass).async_manifest()
                    except Exception:
                        errors["base"] = "phone_catalog_unavailable"
            if not errors:
                return self.async_update_and_abort(entry,
                    data_updates={CONF_PHONE_PROVISIONING: values}, reason="reconfigure_successful")
        return self.async_show_form(step_id="phone_provisioning", errors=errors, data_schema=vol.Schema({
            vol.Required("discovery_enabled", default=values["discovery_enabled"]): BooleanSelector(),
            vol.Required("enabled", default=bool(values.get("enabled", False))): BooleanSelector(),
            vol.Optional("base_url", default=values.get("base_url", "")): TextSelector(),
            vol.Required("allow_insecure_http", default=bool(values.get("allow_insecure_http", False))): BooleanSelector(),
        }))

    async def async_step_dhcp(self, discovery_info):
        """Admit a native DHCP hint into the same physical-phone proposal."""
        from .ha.configuration.physical_phone import discovery_enabled, physical_phone_records
        from .ha.configuration.phone_enrollment import dhcp_address, dhcp_identity
        from .ha.runtime.entry import runtime_data

        try:
            mac, _host = dhcp_address(discovery_info)
        except ValueError:
            return self.async_abort(reason="invalid_phone_discovery")
        entry = self._current_entry()
        runtime = runtime_data(self.hass) if entry else None
        if entry:
            for identity, phone in physical_phone_records(entry).items():
                if phone["mac"] == mac:
                    # At startup the authenticated SIP registration and the
                    # profile can both be ready before HA sees the MAC again.
                    owner = getattr(runtime, "physical_phones", None)
                    if owner and owner.owned() and not phone.get("host") and phone.get("enabled", True):
                        owner.schedule({identity}, eager_start=False)
                    return self.async_abort(reason="already_configured")
        try:
            dhcp_identity(discovery_info)
        except ValueError:
            return self.async_abort(reason="invalid_phone_discovery")
        if entry is None:
            return self.async_abort(reason="configure_pbx_first")
        discovery = getattr(runtime, "phone_discovery", None)
        if not discovery_enabled(entry) or discovery is None or not discovery.owned():
            return self.async_abort(reason="phone_discovery_expired")
        candidate = discovery.observe_dhcp(discovery_info, start_flow=False)
        if candidate is None:
            return self.async_abort(reason="invalid_phone_discovery")
        result = await self.async_step_integration_discovery({"discovery_candidate": candidate.public()})
        if result["type"] == "form":
            candidate.flow_id, candidate._flow_context = self.flow_id, self.context
        return result

    async def async_step_integration_discovery(self, discovery_info):
        """Native discovery card chains into the existing PBX's child editor."""
        if discovery_info == {"kind": CONTACTS_KIND}:
            return await self.async_step_contacts()
        candidate = discovery_info.get("discovery_candidate", {}) if isinstance(discovery_info, Mapping) else {}
        if not isinstance(candidate, Mapping):
            return self.async_abort(reason="invalid_phone_discovery")
        mac = str(candidate.get("mac") or "")
        if not re.fullmatch(r"[0-9a-f]{12}", mac):
            return self.async_abort(reason="invalid_phone_discovery")
        await self.async_set_unique_id("physical_phone:" + mac)
        self._abort_if_unique_id_configured()
        self._physical_candidate_mac = mac
        entry = self._current_entry()
        if entry is None:
            return self.async_abort(reason="configure_pbx_first")
        self._physical_entry_id = entry.entry_id
        return await self.async_step_phone_discovered()

    async def async_step_contacts(self, user_input=None):
        """Show the shared phonebook as devices, next to the one PBX."""
        if (pbx := self._current_entry()) is None:
            return self.async_abort(reason="configure_pbx_first")
        # Adding it by hand also works while the proposal is waiting.
        await self.async_set_unique_id(CONTACTS_KIND, raise_on_progress=self.source != SOURCE_USER)
        self._abort_if_unique_id_configured(error="single_instance_allowed")
        if user_input is None:
            return self.async_show_form(step_id="contacts")
        labels = await async_get_translations(self.hass, self.hass.config.language, "common", [DOMAIN])
        label = labels.get(f"component.{DOMAIN}.common.contacts", "Contacts")
        return self.async_create_entry(title=f"{pbx.title} · {label}", data={"kind": CONTACTS_KIND})

    def _observed_phone_candidate(self):
        """Read the current owner and announcement without allocating a draft."""
        from .ha.configuration.physical_phone import discovery_enabled, physical_phone_records
        from .ha.runtime.entry import runtime_data
        entry = self._current_entry()
        if entry is None:
            return None, None, "configure_pbx_first"
        if entry.entry_id != getattr(self, "_physical_entry_id", None) or not discovery_enabled(entry):
            return entry, None, "phone_discovery_expired"
        mac = getattr(self, "_physical_candidate_mac", "")
        if any(phone["mac"] == mac for phone in physical_phone_records(entry).values()):
            return entry, None, "already_configured"
        runtime = runtime_data(self.hass)
        discovery = getattr(runtime, "phone_discovery", None)
        observed = discovery.candidates.get(mac) if discovery and not getattr(discovery, "_closed", False) else None
        if observed is None or time.monotonic() - observed.seen >= 86400:
            return entry, None, "phone_discovery_expired"
        confirmed = getattr(self, "_confirmed_phone_host", None)
        if confirmed is not None and observed.current_host(self.hass) != confirmed:
            return entry, None, "phone_discovery_expired"
        return entry, observed, None

    async def async_step_phone_discovered(self, user_input=None):
        from .ha.configuration.physical_phone import phone_candidate_name, provisioning_enabled
        entry, observed, error = self._observed_phone_candidate()
        if error:
            return self.async_abort(reason=error)
        name = phone_candidate_name(observed.vendor, observed.model) or observed.mac
        self.context["title_placeholders"] = {"name": name}
        host = observed.current_host(self.hass)
        if host:
            observed.host = host
        if user_input is None or not provisioning_enabled(entry) or not host:
            errors = {}
            if not host:
                errors["base"] = "phone_discovery_waiting"
            elif user_input is not None:
                errors["base"] = "phone_provisioning_disabled"
            return self.async_show_form(step_id="phone_discovered", data_schema=vol.Schema({}),
                errors=errors,
                description_placeholders={"name": name, "mac": ":".join(observed.mac[i:i + 2] for i in range(0, 12, 2)),
                    "host": observed.host, "vendor": observed.vendor or "-", "model": observed.model or "-"})
        if not hasattr(self, "_phone_editor"):
            from .ha.configuration.physical_phone_flow import DiscoveredPhoneEditor
            if observed.last_pnp and not observed.pnp_host:
                self._confirmed_phone_host = host
            self._phone_editor = DiscoveredPhoneEditor(self, entry, observed)
            return await self._phone_editor.async_step_user({"discovery_candidate": observed.setup_data()})
        return await self._phone_editor.async_step_user(user_input)

    async def async_step_phone_user(self, user_input=None):
        return await self._phone_editor.async_step_user(user_input)

    async def async_step_phone_language(self, user_input=None):
        return await self._phone_editor.async_step_language(user_input)

    async def async_step_phone_bindings(self, user_input=None):
        return await self._phone_editor.async_step_bindings(user_input)

    async def async_step_phone_quick_preview(self, user_input=None):
        return await self._phone_editor.async_step_quick_preview(user_input)

    async def async_step_phone_account(self, user_input=None):
        return await self._phone_editor.async_step_account(user_input)

    async def async_step_user(self, user_input=None):
        """Handle install/reconfigure of the single VoIP Stack entry.

        SIP is the only HA call-control protocol. HA is always both a
        softphone and SIP router/B2BUA, and it listens on both SIP/UDP and
        SIP/TCP like a normal SIP endpoint.
        """
        from .ha.configuration.assist_profiles import ASSIST_LIMIT, DEFAULT_ASSIST_LIMIT, MAX_ASSIST_LIMIT, call_limit, profiles
        _current_entry, existing = self._current_entry_data()
        if _current_entry is not None and self.source == SOURCE_USER:
            return await self.async_step_contacts()
        defaults = {
            "default_ringing_timeout": existing.get("default_ringing_timeout", INITIAL_RINGING_TIMEOUT),
            CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES: existing.get(CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES),
            "sip_port": existing.get("sip_port", VOIP_STACK_SIP_PORT),
            "rtp_port": existing.get("rtp_port", VOIP_STACK_RTP_PORT),
            "advertise_host": existing.get("advertise_host", ""),
            CONF_ASSIST_INTENTS: existing.get(CONF_ASSIST_INTENTS, False),
            CONF_ASSIST_ENDPOINT_ENABLED: existing.get(
                CONF_ASSIST_ENDPOINT_ENABLED, False
            ),
            CONF_DEBUG_MODE: existing.get(CONF_DEBUG_MODE, False),
            CONF_MEDIA_CAPTURE: existing.get(CONF_MEDIA_CAPTURE, False),
            CONF_SIP_VIDEO: existing.get(CONF_SIP_VIDEO, False),
            CONF_REGISTRAR_ENABLED: existing.get(CONF_REGISTRAR_ENABLED, False),
        }
        schema = vol.Schema(
            {
                vol.Required(
                    "sip_port", default=defaults["sip_port"]
                ): _port_selector(),
                vol.Required(
                    "rtp_port", default=defaults["rtp_port"]
                ): _port_selector(),
                vol.Optional("advertise_host", default=defaults["advertise_host"]): str,
                vol.Required("sip_remote_phones", default=existing.get("sip_remote_phones", False)): BooleanSelector(),
                vol.Required(
                    CONF_ASSIST_INTENTS,
                    default=defaults[CONF_ASSIST_INTENTS],
                ): BooleanSelector(),
                vol.Required(
                    CONF_ASSIST_ENDPOINT_ENABLED,
                    default=defaults[CONF_ASSIST_ENDPOINT_ENABLED],
                ): BooleanSelector(),
                **({vol.Optional(ASSIST_LIMIT, default=existing.get(ASSIST_LIMIT, DEFAULT_ASSIST_LIMIT)): NumberSelector(
                    NumberSelectorConfig(min=1, max=MAX_ASSIST_LIMIT, step=1, mode="box"))}
                   if any(profile.receptionist for profile in profiles(_current_entry)) else {}),
                vol.Required(
                    CONF_DEBUG_MODE, default=defaults[CONF_DEBUG_MODE]
                ): BooleanSelector(),
                vol.Required(
                    "show_sensitive_data", default=existing.get("show_sensitive_data", False)
                ): BooleanSelector(),
                vol.Required(
                    CONF_MEDIA_CAPTURE, default=defaults[CONF_MEDIA_CAPTURE]
                ): BooleanSelector(),
                vol.Required(
                    CONF_SIP_VIDEO,
                    default=defaults[CONF_SIP_VIDEO],
                ): BooleanSelector(),
                vol.Required(
                    CONF_REGISTRAR_ENABLED, default=defaults[CONF_REGISTRAR_ENABLED]
                ): BooleanSelector(),
                vol.Required("default_ringing_timeout", default=defaults["default_ringing_timeout"]): NumberSelector(
                    NumberSelectorConfig(min=0, max=3600, step=0.1, mode="box", unit_of_measurement="s")),
                vol.Required(CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, default=defaults[CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES]): NumberSelector(
                    NumberSelectorConfig(min=60, max=3600, step=1, mode="box", unit_of_measurement="s")),
                vol.Optional("advanced"): section(vol.Schema(_pbx_advanced_fields(existing)), {"collapsed": True}),
            }
        )
        errors: dict[str, str] = {}
        placeholders = {}

        if user_input is not None:
            submitted = user_input
            user_input = without_codec_preferences(user_input)
            if ASSIST_LIMIT in user_input:
                try:
                    user_input[ASSIST_LIMIT] = call_limit(user_input[ASSIST_LIMIT])
                except ValueError:
                    errors[ASSIST_LIMIT] = "invalid_assist_limit"
            try:
                _apply_pbx_advanced(user_input, existing)
                if user_input["sip_remote_phones"] and not public_host(self.hass, user_input):
                    errors["advanced"] = "invalid_sip_public_address"
            except (ValueError, TypeError, OverflowError) as error:
                errors["advanced"] = str(error) if str(error) in {
                    "invalid_sip_public_address", "invalid_sip_ipv6_address", "invalid_sip_local_networks",
                } else "advanced_policy_invalid"
            from .pbx.plan.ringing_policy import validate_ringing_timeout
            try:
                user_input["default_ringing_timeout"] = validate_ringing_timeout(
                    user_input.get("default_ringing_timeout", defaults["default_ringing_timeout"]))
            except ValueError:
                errors["default_ringing_timeout"] = "phone_policy_invalid"
            lease = user_input.get(CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, defaults[CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES])
            if isinstance(lease, bool) or not isinstance(lease, (int, float)) or not 60 <= lease <= 3600 or int(lease) != lease:
                errors[CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES] = "subscription_expiry_invalid"
            else:
                user_input[CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES] = int(lease)
            # Number selectors hand floats; coerce to int once on the boundary.
            for k in ("sip_port", "rtp_port"):
                user_input[k] = int(user_input[k])
            for k in ("advertise_host",):
                user_input[k] = (user_input.get(k) or "").strip()
            if user_input["sip_port"] == user_input["rtp_port"]:
                errors["base"] = "sip_rtp_port_conflict"
            elif _current_entry is not None and user_input["sip_port"] != defaults["sip_port"]:
                from .drivers.sip.trunk_identity import LocalSipPortError
                from .ha.configuration.trunk_config import entry_trunk_configs

                try:
                    entry_trunk_configs(_current_entry, sip_port=user_input["sip_port"])
                except LocalSipPortError:
                    errors["sip_port"] = "trunk_local_port_in_use"

            if not errors:
                self._base_input = dict(user_input)
                if user_input[CONF_SIP_VIDEO]:
                    return await self.async_step_video()
                self._base_input[CONF_VIDEO_TRANSCODING] = False
                self._base_input[CONF_VIDEO_CAMERA_SEND] = False
                if user_input[CONF_ASSIST_ENDPOINT_ENABLED]:
                    return await self.async_step_assist()
                self._base_input[CONF_ASSIST_EXTENSION] = str(
                    existing.get(CONF_ASSIST_EXTENSION) or ""
                ).strip()
                self._base_input[CONF_ASSIST_PIPELINE] = str(
                    existing.get(CONF_ASSIST_PIPELINE) or ""
                ).strip()
                self._base_input[CONF_ASSIST_ADVANCED_CALL_CONTEXT] = bool(
                    existing.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)
                )
                data = dict(self._base_input)
                current_entry, _existing = self._current_entry_data()
                if current_entry is None:
                    await self.async_set_unique_id(DOMAIN)
                    self._abort_if_unique_id_configured()
                return await self._finish_optional_features(data)

            schema = self.add_suggested_values_to_schema(schema, submitted)
            if "advanced" in errors:
                schema.schema["advanced"].options["collapsed"] = False
        schema = SectionedSchema(schema, GENERAL_FORM_SECTIONS, errors=errors)
        if errors.get("base") == "sip_rtp_port_conflict":
            schema.schema["network"].options["collapsed"] = False
        # Never conceal active logging of sensitive input or audio capture.
        if any((user_input or existing).get(key) for key in GENERAL_FORM_SECTIONS["diagnostics"]):
            schema.schema["diagnostics"].options["collapsed"] = False
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_video(self, user_input=None):
        """Configure optional browser video features without affecting audio."""

        _current_entry, existing = self._current_entry_data()
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_VIDEO_TRANSCODING,
                    default=bool(existing.get(CONF_VIDEO_TRANSCODING, False)),
                ): BooleanSelector(),
                vol.Required(
                    CONF_VIDEO_CAMERA_SEND,
                    default=bool(existing.get(CONF_VIDEO_CAMERA_SEND, False)),
                ): BooleanSelector(),
            }
        )
        if user_input is not None:
            assert self._base_input is not None
            self._base_input[CONF_VIDEO_TRANSCODING] = bool(
                user_input[CONF_VIDEO_TRANSCODING]
            )
            self._base_input[CONF_VIDEO_CAMERA_SEND] = bool(
                user_input[CONF_VIDEO_CAMERA_SEND]
            )
            if self._base_input[CONF_ASSIST_ENDPOINT_ENABLED]:
                return await self.async_step_assist()
            self._base_input[CONF_ASSIST_EXTENSION] = str(
                existing.get(CONF_ASSIST_EXTENSION) or ""
            ).strip()
            self._base_input[CONF_ASSIST_PIPELINE] = str(
                existing.get(CONF_ASSIST_PIPELINE) or ""
            ).strip()
            self._base_input[CONF_ASSIST_ADVANCED_CALL_CONTEXT] = bool(
                existing.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)
            )
            data = dict(self._base_input)
            current_entry, _existing = self._current_entry_data()
            if current_entry is None:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
            return await self._finish_optional_features(data)
        return self.async_show_form(step_id="video", data_schema=schema)

    async def async_step_assist(self, user_input=None):
        """Configure the optional local Assist pipeline extension."""
        current_entry, existing = self._current_entry_data()
        suggested = str(existing.get(CONF_ASSIST_EXTENSION) or "").strip()
        pipeline = str(existing.get(CONF_ASSIST_PIPELINE) or "").strip()
        advanced_call_context = bool(
            existing.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)
        )
        extension_key = (
            vol.Required(CONF_ASSIST_EXTENSION, default=suggested)
            if suggested
            else vol.Required(CONF_ASSIST_EXTENSION)
        )
        # HA's native selector represents "Preferred assistant" as an empty
        # selection, while named pipelines carry their concrete pipeline ID.
        pipeline_key = (
            vol.Optional(
                CONF_ASSIST_PIPELINE, description={"suggested_value": pipeline}
            )
            if pipeline and pipeline != "preferred"
            else vol.Optional(CONF_ASSIST_PIPELINE)
        )
        schema = vol.Schema(
            {
                extension_key: TextSelector(),
                pipeline_key: AssistPipelineSelector(),
                vol.Required(
                    CONF_ASSIST_ADVANCED_CALL_CONTEXT,
                    default=advanced_call_context,
                ): BooleanSelector(),
            }
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            extension = str(user_input.get(CONF_ASSIST_EXTENSION) or "").strip()
            if not extension.isdigit() or not 1 <= len(extension) <= 255:
                errors["base"] = "assist_extension_invalid"
            elif (
                extension_conflicts(extension, existing)
                or route_namespace_conflicts(
                    candidate_routes=(extension,),
                    existing=_entry_route_mappings(
                        current_entry,
                        {**existing, **(self._base_input or {})},
                        include_assist=False,
                    ),
                )
            ):
                errors["base"] = "assist_extension_conflict"
            if not errors:
                assert self._base_input is not None
                self._base_input[CONF_ASSIST_EXTENSION] = extension
                self._base_input[CONF_ASSIST_PIPELINE] = str(
                    user_input.get(CONF_ASSIST_PIPELINE) or "preferred"
                ).strip()
                self._base_input[CONF_ASSIST_ADVANCED_CALL_CONTEXT] = bool(
                    user_input.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)
                )
                data = dict(self._base_input)
                current_entry, _existing = self._current_entry_data()
                if current_entry is None:
                    await self.async_set_unique_id(DOMAIN)
                    self._abort_if_unique_id_configured()
                return await self._finish_optional_features(data)
        return self.async_show_form(step_id="assist", data_schema=schema, errors=errors)


    async def _finish_optional_features(self, data):
        return self._store_entry(data)

    async def async_step_voicemail_transcription(self, user_input=None):
        """Set the shared STT pair independently of the telephone menu voice."""
        from homeassistant.components import stt
        from homeassistant.exceptions import ServiceValidationError
        from homeassistant.helpers.selector import LanguageSelector
        from homeassistant.util.language import matches

        from .ha.configuration.account_records import phone_subentries
        from .ha.configuration.voicemail_config import transcription_provider

        entry = self._get_reconfigure_entry()
        errors = {}
        engines = {}
        if stt.DATA_COMPONENT in self.hass.data:
            for entity_id in self.hass.states.async_entity_ids(stt.DOMAIN):
                engine = stt.async_get_speech_to_text_entity(self.hass, entity_id)
                if engine is not None and engine.available:
                    engines[entity_id] = set(engine.supported_languages)
        previous = entry.data.get(CONF_VOICEMAIL_STT_ENTITY_ID), entry.data.get(CONF_VOICEMAIL_STT_LANGUAGE)
        if user_input is not None:
            if user_input.get("voicemail_stt_clear"):
                user_input = {}
            entity = user_input.get(CONF_VOICEMAIL_STT_ENTITY_ID, "")
            language = user_input.get(CONF_VOICEMAIL_STT_LANGUAGE, "").strip()
            data = dict(entry.data)
            if bool(entity) != bool(language):
                errors["base"] = "voicemail_stt_pair"
            elif len(language) > 64:
                errors["base"] = "voicemail_stt_unsupported"
            elif entity:
                if (entity, language) != previous and entity in engines and language not in engines[entity]:
                    errors[CONF_VOICEMAIL_STT_LANGUAGE] = "phone_language_unsupported"
                elif (entity, language) != previous:
                    try:
                        transcription_provider(self.hass, entity, language)
                    except ServiceValidationError:
                        errors["base"] = "voicemail_stt_unsupported"
                data[CONF_VOICEMAIL_STT_ENTITY_ID] = entity
                data[CONF_VOICEMAIL_STT_LANGUAGE] = language
            else:
                for account in phone_subentries(entry):
                    mailbox = account.data.get("voicemail", {})
                    if (mailbox.get("enabled") and mailbox.get("transcription_enabled")
                            and "stt_entity_id" not in mailbox and "stt_language" not in mailbox):
                        errors["base"] = "voicemail_stt_in_use"
                        break
                data.pop(CONF_VOICEMAIL_STT_ENTITY_ID, None)
                data.pop(CONF_VOICEMAIL_STT_LANGUAGE, None)
            if not errors:
                return self.async_update_and_abort(entry, data=data, reason="reconfigure_successful")

        suggested = dict(entry.data if user_input is None else user_input)
        if user_input is None and not any(previous) and len(engines) == 1:
            provider, supported = next(iter(engines.items()))
            suggested[CONF_VOICEMAIL_STT_ENTITY_ID] = provider
            if preferred := matches(self.hass.config.language, sorted(supported), self.hass.config.country):
                suggested[CONF_VOICEMAIL_STT_LANGUAGE] = preferred[0]

        # HA renders localized language names and submits the provider's exact
        # tag. Retain the saved pair even if the engine is temporarily offline.
        selected = suggested.get(CONF_VOICEMAIL_STT_ENTITY_ID)
        languages = set(engines[selected]) if selected in engines else set().union(*engines.values())
        if previous[1]:
            languages.add(previous[1])
        fields = {
            vol.Optional(CONF_VOICEMAIL_STT_ENTITY_ID): EntitySelector(EntitySelectorConfig(domain="stt")),
            vol.Optional(CONF_VOICEMAIL_STT_LANGUAGE): LanguageSelector({"languages": sorted(languages)}),
        }
        if any(previous):
            # The native language selector has no clear button.
            fields[vol.Optional("voicemail_stt_clear")] = BooleanSelector()
        return self.async_show_form(
            step_id="voicemail_transcription",
            errors=errors,
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), suggested),
        )

    async def async_step_voicemail(self, user_input=None):
        """Configure the shared IVR voice independently of basic phone setup."""
        from .ha.configuration.voicemail_config import voice_engine, prompt_languages

        _entry, existing = self._current_entry_data()
        self._base_input = self._base_input or {}
        current = existing.get("voicemail", {})
        errors = {}
        if user_input is not None:
            identity = str(user_input.get("tts_entity_id") or "")
            entity = voice_engine(self.hass, identity)
            if entity is None:
                errors["tts_entity_id"] = "voicemail_tts_unavailable"
            elif not prompt_languages(entity):
                errors["tts_entity_id"] = "voicemail_language_unsupported"
            else:
                self._voicemail_tts = identity
                return await self.async_step_voicemail_language()
        return self.async_show_form(step_id="voicemail", errors=errors, data_schema=vol.Schema({
            vol.Required("tts_entity_id", default=current.get("tts_entity_id", "")):
                EntitySelector(EntitySelectorConfig(domain="tts")),
        }))

    async def async_step_voicemail_language(self, user_input=None):
        from homeassistant.helpers.selector import LanguageSelector
        from homeassistant.util.language import matches

        from .ha.configuration.voicemail_config import voice_engine, prompt_languages

        entity = voice_engine(self.hass, self._voicemail_tts)
        if entity is None:
            return await self.async_step_voicemail({"tts_entity_id": self._voicemail_tts})
        languages = prompt_languages(entity)
        _entry, existing = self._current_entry_data()
        previous = existing.get("voicemail", {}).get("language")
        preferred = matches(self.hass.config.language, languages, self.hass.config.country)
        default = previous if previous in languages else preferred[0] if preferred else entity.default_language
        if default not in languages:
            default = next(iter(languages), "")
        errors = {}
        if user_input is not None:
            language = str(user_input.get("language") or "")
            if language not in languages:
                errors["language"] = "voicemail_language_unsupported"
            elif mailbox_namespace_conflicts(_entry_route_mappings(_entry, existing)):
                errors["base"] = "voicemail_route_conflict"
            else:
                self._base_input["voicemail"] = {"tts_entity_id": self._voicemail_tts,
                                                  "language": language}
                voices = getattr(entity, "async_get_supported_voices", lambda _language: None)(language)
                if voices:
                    return await self.async_step_voicemail_voice()
                return self._store_entry(dict(self._base_input))
        return self.async_show_form(step_id="voicemail_language", errors=errors, data_schema=vol.Schema({
            vol.Required("language", default=default or ""):
                LanguageSelector({"languages": languages}),
        }))


    async def async_step_voicemail_voice(self, user_input=None):
        """Select a voice from the existing HA TTS provider's catalog."""
        from .ha.configuration.voicemail_config import voice_engine

        settings = self._base_input["voicemail"]
        entity = voice_engine(self.hass, settings["tts_entity_id"])
        if entity is None:
            return await self.async_step_voicemail()
        voices = getattr(entity, "async_get_supported_voices", lambda _language: None)(settings["language"]) or []
        choices = [{"value": "", "label": "TTS default voice"},
                   *({"value": voice.voice_id, "label": voice.name} for voice in voices)]
        valid = {choice["value"] for choice in choices}
        _entry, existing = self._current_entry_data()
        current = str(existing.get("voicemail", {}).get("voice") or "")
        errors = {}
        if user_input is not None:
            voice = str(user_input.get("voice") or "")
            if voice not in valid:
                errors["voice"] = "voicemail_voice_unavailable"
            elif mailbox_namespace_conflicts(_entry_route_mappings(_entry, existing)):
                errors["base"] = "voicemail_route_conflict"
            else:
                if voice:
                    settings["voice"] = voice
                else:
                    settings.pop("voice", None)
                return self._store_entry(dict(self._base_input))
        return self.async_show_form(step_id="voicemail_voice", errors=errors, data_schema=vol.Schema({
            vol.Required("voice", default=current if current in valid else ""):
                SelectSelector(SelectSelectorConfig(options=choices, mode="dropdown")),
        }))


    async def async_step_phone_services(self, user_input=None):
        """Configure the integration-owned standard LDAP directory."""
        from .ha.configuration.directory_service import CONF_PHONE_SERVICES, settings, validate_settings

        entry, _existing = self._current_entry_data()
        current = settings(entry)
        errors = {}
        if user_input is not None:
            current = {**current, **user_input, "ldap_port": int(user_input["ldap_port"])}
            for name in ("listen_host", "base_dn", "certificate", "private_key"):
                current[name] = current[name].strip()
            try:
                validate_settings(current)
            except ValueError as error:
                errors["base"] = str(error)
            else:
                return self._store_entry({CONF_PHONE_SERVICES: current})
        return self.async_show_form(step_id="phone_services", errors=errors, data_schema=vol.Schema({
            vol.Required("enabled", default=current["enabled"]): BooleanSelector(),
            vol.Required("listen_host", default=current["listen_host"]): str,
            vol.Required("ldap_port", default=current["ldap_port"]): _port_selector(),
            vol.Required("base_dn", default=current["base_dn"]): str,
            vol.Required("allow_anonymous", default=current["allow_anonymous"]): BooleanSelector(),
            vol.Required("tls", default=current["tls"]): BooleanSelector(),
            visible_optional("certificate", default=current["certificate"], visible={"field": "tls", "value": True}): str,
            visible_optional("private_key", default=current["private_key"], visible={"field": "tls", "value": True}): str,
        }))

    async def async_step_feature_codes(self, user_input=None):
        """Choose numeric aliases. The function names never change."""
        entry, existing = self._current_entry_data()
        saved = FeatureCodes.from_data(existing).as_data()
        errors, placeholders = {}, {}
        if user_input is not None:
            # The frontend omits an optional field after the user empties it.
            submitted = {key: str(user_input.get(key, "")).strip() for key in saved}
            codes = FeatureCodes.from_data(submitted)
            try:
                codes.validate()
            except ValueError as error:
                errors["base"] = str(error)
            else:
                route = mailbox_conflicting_route(_entry_route_mappings(entry, {**existing, **submitted}))
                if route is None:
                    return self._store_entry({**(self._base_input or {}), **submitted})
                errors["base"] = "voicemail_code_in_use"
                placeholders["route"] = route
            saved = submitted
        return self.async_show_form(step_id="feature_codes", errors=errors, description_placeholders=placeholders,
            data_schema=vol.Schema({
                (vol.Required if getattr(FeatureCodes(), field) else vol.Optional)(
                    key, description={"suggested_value": saved[key]}): TextSelector()
                for field, key in CODE_SETTINGS.items()}))

    async def async_step_parking(self, user_input=None):
        from .pbx.plan.parking_address import DEFAULT_SLOTS
        from .ha.configuration.parking_config import PARKING_DURATION_LIMITS, normalize_parking_config, parking_namespace_conflicts
        from .ha.runtime.entry import runtime_data

        entry, existing = self._current_entry_data()
        self._base_input = self._base_input or {}
        current = existing.get("parking", {})
        slots = current.get("slots") or DEFAULT_SLOTS
        options = [{"value": "", "label": "Phone that parked the call"}]
        runtime = runtime_data(self.hass)
        if runtime is not None:
            options.extend({"value": phone.endpoint_id, "label": phone.name} for phone in runtime.endpoints.endpoints)
        errors = {}
        if user_input is not None:
            try:
                candidate = normalize_parking_config({
                    "access": user_input["access"],
                    "slots": str(user_input["slots"]).replace("\n", ",").split(","),
                    "timeout": user_input["timeout"], "return_timeout": (None if user_input.get("inherit_ringing_timeout")
                        else user_input.get("return_timeout", current.get("return_timeout"))),
                    "return_destination": user_input.get("return_destination", ""),
                    "hold_media": "" if user_input.get("clear_hold_media") else
                        user_input.get("hold_media", {}).get("media_content_id", current.get("hold_media", "")),
                })
                mappings = _entry_route_mappings(entry, existing)
                owner = runtime.sip if runtime is not None else None
                lot = _integration_services(self.hass).get("parking") if owner is not None else None
                if lot is not None and any(slot not in candidate["slots"] for slot in lot.calls):
                    errors["base"] = "parking_slots_in_use"
                elif parking_namespace_conflicts(candidate, mappings):
                    errors["base"] = "parking_route_conflict"
                else:
                    self._base_input["parking"] = candidate
                    return self._store_entry(dict(self._base_input))
            except (TypeError, ValueError):
                errors["base"] = "parking_configuration_invalid"
        return self.async_show_form(step_id="parking", errors=errors, data_schema=vol.Schema({
            vol.Required("access", default=current.get("access", "700")): str,
            vol.Required("slots", default=", ".join(slots)): TextSelector(TextSelectorConfig(multiline=True)),
            vol.Required("timeout", default=current.get("timeout", 180)): NumberSelector(NumberSelectorConfig(
                min=PARKING_DURATION_LIMITS["timeout"][0], max=PARKING_DURATION_LIMITS["timeout"][1],
                mode="box", unit_of_measurement="s")),
            vol.Required("inherit_ringing_timeout", default=current.get("return_timeout") is None): BooleanSelector(),
            visible_required("return_timeout",
                default=current.get("return_timeout") if current.get("return_timeout") is not None else existing.get("default_ringing_timeout", 0),
                visible={"field": "inherit_ringing_timeout", "value": False}): NumberSelector(
                    NumberSelectorConfig(min=0, max=3600, mode="box", unit_of_measurement="s")),
            vol.Optional("return_destination", default=current.get("return_destination", "")): SelectSelector(SelectSelectorConfig(options=options, custom_value=True, mode="dropdown")),
            vol.Optional("hold_media"): MediaSelector({"accept": ["audio/*"]}),
            vol.Optional("clear_hold_media", default=False): BooleanSelector(),
        }))
