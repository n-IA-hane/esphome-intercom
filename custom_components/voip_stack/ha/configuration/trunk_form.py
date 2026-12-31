# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA form and persisted input normalization for a native trunk subentry."""

from collections.abc import Mapping
from typing import Any
import voluptuous as vol
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from .config_validation import entry_route_mappings as _entry_route_mappings
from ...core.codec_policy import (
    AUDIO_CODECS, DEFAULT_AUDIO_CODECS, VIDEO_CODECS, normalize_codecs,
)
from ...core.sip_invite_size import (
    TRUNK_ALLOW_LARGE_INVITE_TCP,
    TRUNK_PATH_MTU,
    normalized_invite_size_config,
)
from ...drivers.sip.trunk_identity import LocalSipPortError, normalized_trunk_local_port, trusted_networks
from .const import (
    CONF_AUTOMATION_ROUTING_ENABLED,
    CONF_PHONEBOOK_CONTACTS,
    CONF_TRUNK_REGISTER,
    CONF_TRUNK_ALLOWED_IPS,
    CONF_TRUNK_AUTH_USERNAME,
    CONF_TRUNK_DOMAIN,
    CONF_TRUNK_ENABLED,
    CONF_TRUNK_EXPIRES,
    CONF_TRUNK_INBOUND_DEFAULT_TARGET,
    CONF_TRUNK_LOCAL_PORT,
    CONF_TRUNK_OUTBOUND_PROXY,
    CONF_TRUNK_PASSWORD,
    CONF_TRUNK_PORT,
    CONF_TRUNK_SERVER,
    CONF_TRUNK_TRANSPORT,
    CONF_TRUNK_USERNAME,
    DOMAIN,
    VOIP_STACK_SIP_PORT,
)
from .form_fields import SectionedSchema, _group_route_values, flatten_form_sections
from ...pbx.plan.inbound_numbers import BLOCKS, EXACT, UNASSIGNED

TRUNK_FORM_SECTIONS = {
    "connection": {CONF_TRUNK_TRANSPORT, CONF_TRUNK_PORT, CONF_TRUNK_LOCAL_PORT, CONF_TRUNK_DOMAIN,
                   CONF_TRUNK_AUTH_USERNAME, CONF_TRUNK_EXPIRES, CONF_TRUNK_OUTBOUND_PROXY},
    "incoming": {"ringtone_id", BLOCKS, EXACT, UNASSIGNED, "preview_dids", "trunk_did_source", "trunk_did_header", "trunk_did_fixed",
                 "trunk_did_fallbacks", "trunk_did_prefix_rules", "trunk_inbound_account",
                 CONF_TRUNK_ALLOWED_IPS, CONF_AUTOMATION_ROUTING_ENABLED},
    "identity": {"trunk_caller_id_policy", "trunk_caller_id", "trunk_caller_name"},
    "media": {"trunk_media_nat", "trunk_outbound_media_address", "trunk_audio_codecs", "trunk_video_codecs"},
    "advanced": {"trunk_options_interval", TRUNK_ALLOW_LARGE_INVITE_TCP, TRUNK_PATH_MTU},
}


class _LocalSipPortSelector(NumberSelector):
    """Reject booleans before HA converts them to port 1 or automatic mode."""

    def __call__(self, data):
        if isinstance(data, bool):
            raise vol.Invalid("trunk_local_port_invalid")
        return super().__call__(data)


def _trunk_codec_values(existing):
    """Keep storage order in the editor; runtime negotiation owns its own rank."""
    return {key: list(normalize_codecs(existing.get(key) if existing.get(key) is not None else default, supported,
                    allow_empty=key == "trunk_video_codecs"))
            for key, supported, default in (("trunk_audio_codecs", AUDIO_CODECS, DEFAULT_AUDIO_CODECS),
                                           ("trunk_video_codecs", VIDEO_CODECS, VIDEO_CODECS))}


def _trunk_target_choices(hass, entry, existing):
    """Return available trunk destinations and the configured default."""
    from ..runtime.entry import runtime_data, preferred_browser_phone
    from ...pbx.plan.trunk_policy import inbound_trunk_destination

    runtime = runtime_data(hass)
    names = set()
    if runtime is not None:
        names.update(endpoint.name for endpoint in runtime.endpoints.endpoints)
    if runtime is not None:
        from .quick_contacts import list_filter

        offered = list_filter(runtime)
    for item in _entry_route_mappings(entry, entry.data if entry is not None else existing):
        flags = item.get("metadata") or {}
        if (not flags.get("directory_shared", True)
                or runtime is not None and not offered(str(item.get("id") or ""), flags)):
            continue
        name = str(item.get("name") or item.get("id") or "").strip()
        if name:
            names.add(name)
        names.update(_group_route_values(item.get("ring_group"), item.get("conference_group")))
    selected = inbound_trunk_destination(existing, default="")
    if (CONF_TRUNK_INBOUND_DEFAULT_TARGET not in existing
            and existing.get("trunk_inbound_unknown_target") != "reject"):
        preferred = preferred_browser_phone(hass) if runtime is not None else None
        selected = preferred.name if preferred is not None else ""
    elif selected.casefold() == "ha" and selected not in names:
        from ..runtime.local_identity import home_phone_name

        initial_name = home_phone_name(hass)
        if initial_name in names:
            selected = initial_name
    return sorted(names, key=str.casefold), selected


def _disabled_trunk_data(data: dict, existing: Mapping[str, Any]) -> dict:
    """Return entry data with trunk explicitly disabled."""
    from ...drivers.sip.outbound_identity import normalized_outbound_identity_config
    from ...drivers.sip.inbound_identity import normalized_did_config
    from ...pbx.plan.inbound_numbers import number_plan
    from ...pbx.plan.trunk_policy import inbound_trunk_destination

    def legacy_value(key: str, default: Any) -> Any:
        """Replace empty values written by older flows with a safe default."""
        value = existing.get(key)
        return default if value in (None, "") else value

    from ...drivers.sip.sip_registration_policy import TRUNK_OPTIONS_INTERVAL, TRUNK_OPTIONS_FIELD
    data.update(
        {
            TRUNK_OPTIONS_INTERVAL: TRUNK_OPTIONS_FIELD.validate(existing.get(TRUNK_OPTIONS_INTERVAL, TRUNK_OPTIONS_FIELD.default)),
            **normalized_invite_size_config(existing),
            **normalized_did_config(existing),
            **number_plan(existing),
            **normalized_outbound_identity_config(existing),
            **({"ringtone_id": existing["ringtone_id"]} if existing.get("ringtone_id") else {}),
            "trunk_inbound_account": existing.get("trunk_inbound_account", ""),
            "trunk_outbound_media_address": existing.get("trunk_outbound_media_address", ""),
            "trunk_media_nat": existing.get("trunk_media_nat") or (
                "manual" if existing.get("trunk_outbound_media_address") else "auto"
            ),
            CONF_TRUNK_ENABLED: False,
            CONF_TRUNK_REGISTER: legacy_value(CONF_TRUNK_REGISTER, True),
            CONF_TRUNK_ALLOWED_IPS: legacy_value(CONF_TRUNK_ALLOWED_IPS, []),
            CONF_TRUNK_TRANSPORT: legacy_value(CONF_TRUNK_TRANSPORT, "udp"),
            CONF_TRUNK_SERVER: legacy_value(CONF_TRUNK_SERVER, ""),
            CONF_TRUNK_PORT: int(legacy_value(CONF_TRUNK_PORT, VOIP_STACK_SIP_PORT)),
            CONF_TRUNK_LOCAL_PORT: legacy_value(CONF_TRUNK_LOCAL_PORT, 0),
            CONF_TRUNK_DOMAIN: legacy_value(CONF_TRUNK_DOMAIN, ""),
            CONF_TRUNK_USERNAME: legacy_value(CONF_TRUNK_USERNAME, ""),
            CONF_TRUNK_AUTH_USERNAME: legacy_value(CONF_TRUNK_AUTH_USERNAME, ""),
            CONF_TRUNK_PASSWORD: legacy_value(CONF_TRUNK_PASSWORD, ""),
            CONF_TRUNK_EXPIRES: int(legacy_value(CONF_TRUNK_EXPIRES, 300)),
            CONF_TRUNK_OUTBOUND_PROXY: legacy_value(CONF_TRUNK_OUTBOUND_PROXY, ""),
            CONF_TRUNK_INBOUND_DEFAULT_TARGET: inbound_trunk_destination(existing),
            CONF_AUTOMATION_ROUTING_ENABLED: legacy_value(
                CONF_AUTOMATION_ROUTING_ENABLED, False
            ),
            "sip_accounts": legacy_value("sip_accounts", []),
            CONF_PHONEBOOK_CONTACTS: legacy_value(CONF_PHONEBOOK_CONTACTS, []),
        }
    )
    for key, value in _trunk_codec_values(existing).items():
        if existing.get(key) is not None:
            data[key] = value
        else:
            data.pop(key, None)
    return data


class TrunkFormMixin:
    """Registered/static forms for native trunk entries."""

    def _stored_trunk_password(self, existing):
        """Legacy entry editors retain their existing opaque credential."""
        return str(existing.get(CONF_TRUNK_PASSWORD) or "")

    async def async_step_trunk_mode(self, user_input=None):
        _entry, existing = self._current_entry_data()
        if user_input is not None:
            self._trunk_register = bool(user_input[CONF_TRUNK_REGISTER])
            return await self.async_step_trunk()
        return self.async_show_form(
            step_id="trunk_mode",
            last_step=False,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TRUNK_REGISTER,
                        default=existing.get(CONF_TRUNK_REGISTER, True),
                    ): BooleanSelector(),
                }
            ),
        )

    async def async_step_trunk(self, user_input=None, *, local_port_error=None):
        from ...pbx.plan.inbound_numbers import number_plan
        from .inbound_identity_form import did_form_fields, validate_did_form
        from .trunk_identity_form import trunk_identity_fields, validate_trunk_identity_form

        _current_entry, existing = self._current_entry_data()
        stored_password = self._stored_trunk_password(existing)
        codecs = _trunk_codec_values(existing)
        target_choices, target_default = _trunk_target_choices(self.hass, _current_entry, existing)
        from .trunk_destination_selector import trunk_destination_projection, trunk_destination_value
        if (CONF_TRUNK_INBOUND_DEFAULT_TARGET not in existing
                and existing.get("trunk_inbound_unknown_target") != "reject"):
            from ..runtime.entry import preferred_browser_phone, runtime_data
            preferred = preferred_browser_phone(self.hass) if runtime_data(self.hass) is not None else None
            if preferred is not None:
                target_default = preferred.username or preferred.extension or preferred.name
        target_choices, target_references = trunk_destination_projection(
            self.hass, _current_entry, target_choices, target_default)
        from .mailbox_config import mailbox_options
        deposits = await mailbox_options(self.hass, _current_entry, self.context.get("language"))
        target_choices.extend(row for row in deposits if not any(
            choice["value"] == row["value"] for choice in target_choices))
        register = getattr(
            self, "_trunk_register", existing.get(CONF_TRUNK_REGISTER, True)
        )
        defaults = {
            CONF_TRUNK_TRANSPORT: existing.get(CONF_TRUNK_TRANSPORT, "udp"),
            CONF_TRUNK_SERVER: existing.get(CONF_TRUNK_SERVER, ""),
            CONF_TRUNK_PORT: existing.get(CONF_TRUNK_PORT, VOIP_STACK_SIP_PORT),
            CONF_TRUNK_LOCAL_PORT: existing.get(CONF_TRUNK_LOCAL_PORT, 0) if register else 0,
            CONF_TRUNK_DOMAIN: existing.get(CONF_TRUNK_DOMAIN, ""),
            CONF_TRUNK_USERNAME: existing.get(CONF_TRUNK_USERNAME, ""),
            CONF_TRUNK_AUTH_USERNAME: existing.get(CONF_TRUNK_AUTH_USERNAME, ""),
            CONF_TRUNK_PASSWORD: "",
            CONF_TRUNK_EXPIRES: existing.get(CONF_TRUNK_EXPIRES, 300),
            CONF_TRUNK_OUTBOUND_PROXY: existing.get(CONF_TRUNK_OUTBOUND_PROXY, ""),
            CONF_TRUNK_INBOUND_DEFAULT_TARGET: target_default,
            CONF_AUTOMATION_ROUTING_ENABLED: existing.get(
                CONF_AUTOMATION_ROUTING_ENABLED, False
            ),
        }
        from ...drivers.sip.sip_registration_policy import TRUNK_OPTIONS_INTERVAL, TRUNK_OPTIONS_FIELD
        schema = vol.Schema(
            {
                vol.Required(TRUNK_OPTIONS_INTERVAL, default=existing.get(TRUNK_OPTIONS_INTERVAL, TRUNK_OPTIONS_FIELD.default)):
                    NumberSelector(NumberSelectorConfig(min=TRUNK_OPTIONS_FIELD.minimum,
                        max=TRUNK_OPTIONS_FIELD.maximum, step=1, mode="box", unit_of_measurement="s")),
                vol.Required(TRUNK_ALLOW_LARGE_INVITE_TCP, default=existing.get(TRUNK_ALLOW_LARGE_INVITE_TCP, False)):
                    BooleanSelector(),
                vol.Required(TRUNK_PATH_MTU, default=existing.get(TRUNK_PATH_MTU, 0)):
                    NumberSelector(NumberSelectorConfig(min=0, max=65535, step=1, mode="box", unit_of_measurement="B")),
                **did_form_fields(existing, target_choices),
                vol.Optional("trunk_media_nat", default=existing.get("trunk_media_nat") or (
                    "manual" if existing.get("trunk_outbound_media_address") else "auto"
                )): SelectSelector(SelectSelectorConfig(
                    options=["auto", "direct", "manual"], translation_key="trunk_media_nat",
                )),
                vol.Optional(
                    "trunk_outbound_media_address",
                    default=existing.get("trunk_outbound_media_address", ""),
                ): TextSelector(),
                vol.Required("trunk_audio_codecs", default=codecs["trunk_audio_codecs"]):
                    SelectSelector(SelectSelectorConfig(options=list(AUDIO_CODECS), multiple=True,
                        translation_key="trunk_audio_codecs")),
                vol.Required("trunk_video_codecs", default=codecs["trunk_video_codecs"]):
                    SelectSelector(SelectSelectorConfig(options=list(VIDEO_CODECS), multiple=True,
                        translation_key="trunk_video_codecs")),
                vol.Required(
                    CONF_TRUNK_TRANSPORT, default=defaults[CONF_TRUNK_TRANSPORT]
                ): SelectSelector(
                    SelectSelectorConfig(options=["udp", "tcp", "tls"] if register else ["udp", "tcp"])
                ),
                vol.Required(
                    CONF_TRUNK_SERVER, default=defaults[CONF_TRUNK_SERVER]
                ): TextSelector(),
                vol.Required(
                    CONF_TRUNK_PORT, default=defaults[CONF_TRUNK_PORT]
                ): NumberSelector(NumberSelectorConfig(min=0, max=65535, step=1, mode="box")),
                vol.Optional(
                    CONF_TRUNK_LOCAL_PORT, default=defaults[CONF_TRUNK_LOCAL_PORT]
                ): _LocalSipPortSelector(NumberSelectorConfig(min=0, max=65535, step=1, mode="box")),
                vol.Optional(
                    CONF_TRUNK_DOMAIN, default=defaults[CONF_TRUNK_DOMAIN]
                ): TextSelector(),
                vol.Required(
                    CONF_TRUNK_USERNAME, default=defaults[CONF_TRUNK_USERNAME]
                ): TextSelector(),
                vol.Optional(
                    CONF_TRUNK_AUTH_USERNAME, default=defaults[CONF_TRUNK_AUTH_USERNAME]
                ): TextSelector(),
                (vol.Optional if stored_password else vol.Required)(
                    CONF_TRUNK_PASSWORD, default=defaults[CONF_TRUNK_PASSWORD]
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Required(
                    CONF_TRUNK_EXPIRES, default=defaults[CONF_TRUNK_EXPIRES]
                ): NumberSelector(
                    NumberSelectorConfig(min=60, max=3600, step=30, mode="box")
                ),
                vol.Optional(
                    CONF_TRUNK_OUTBOUND_PROXY,
                    default=defaults[CONF_TRUNK_OUTBOUND_PROXY],
                ): TextSelector(),
                vol.Optional(
                    CONF_TRUNK_INBOUND_DEFAULT_TARGET,
                    **({"default": target_default} if target_default else {}),
                ): SelectSelector(SelectSelectorConfig(
                    options=target_choices, custom_value=True, mode="dropdown",
                )),
                vol.Required(
                    CONF_AUTOMATION_ROUTING_ENABLED,
                    default=defaults[CONF_AUTOMATION_ROUTING_ENABLED],
                ): BooleanSelector(),
            }
        )
        if not register:
            fields = {
                key: value
                for key, value in schema.schema.items()
                if key.schema not in {
                    CONF_TRUNK_USERNAME, CONF_TRUNK_PASSWORD, CONF_TRUNK_EXPIRES, CONF_TRUNK_LOCAL_PORT
                }
            }
            fields[vol.Optional(CONF_TRUNK_USERNAME, default=defaults[CONF_TRUNK_USERNAME])] = TextSelector()
            fields[vol.Optional(CONF_TRUNK_PASSWORD, default=defaults[CONF_TRUNK_PASSWORD])] = TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            )
            fields[vol.Optional(CONF_TRUNK_ALLOWED_IPS, default=existing.get(CONF_TRUNK_ALLOWED_IPS, []))] = TextSelector(
                TextSelectorConfig(multiple=True)
            )
            schema = vol.Schema(fields)
        from .ringtones import ringtone_fields
        schema = schema.extend(await ringtone_fields(self.hass, _current_entry, existing.get("ringtone_id", ""), self.context.get("language")))
        schema = schema.extend(trunk_identity_fields(_current_entry, existing))
        errors: dict[str, str] = {}
        if local_port_error:
            errors[CONF_TRUNK_LOCAL_PORT] = f"trunk_local_port_{local_port_error}"
        if user_input is not None:
            user_input = dict(user_input)
            if any(name in user_input for name in TRUNK_FORM_SECTIONS):
                try:
                    user_input = flatten_form_sections(user_input, TRUNK_FORM_SECTIONS)
                except ValueError as error:
                    errors[str(error)] = "trunk_section_invalid"
                    user_input = {key: value for key, value in user_input.items()
                                  if key not in TRUNK_FORM_SECTIONS}
            for key, default in defaults.items():
                user_input.setdefault(key, default)
            try:
                user_input[TRUNK_OPTIONS_INTERVAL] = TRUNK_OPTIONS_FIELD.validate(
                    user_input.get(TRUNK_OPTIONS_INTERVAL,
                        existing.get(TRUNK_OPTIONS_INTERVAL, TRUNK_OPTIONS_FIELD.default)))
            except (ValueError, TypeError, AttributeError):
                errors[TRUNK_OPTIONS_INTERVAL] = "advanced_policy_invalid"
            try:
                invite_size_values = {
                    key: user_input.get(key, existing.get(key, default))
                    for key, default in ((TRUNK_ALLOW_LARGE_INVITE_TCP, False), (TRUNK_PATH_MTU, 0))
                }
                mtu = invite_size_values[TRUNK_PATH_MTU]
                if isinstance(mtu, float) and mtu.is_integer():
                    invite_size_values[TRUNK_PATH_MTU] = int(mtu)
                user_input.update(normalized_invite_size_config(invite_size_values))
            except (ValueError, TypeError, AttributeError):
                errors[TRUNK_PATH_MTU] = "advanced_policy_invalid"
            try:
                user_input[CONF_TRUNK_INBOUND_DEFAULT_TARGET] = trunk_destination_value(
                    user_input.get(CONF_TRUNK_INBOUND_DEFAULT_TARGET, target_default),
                    target_references)
            except ValueError:
                errors[CONF_TRUNK_INBOUND_DEFAULT_TARGET] = "trunk_destination_invalid"
            errors.update(validate_did_form(user_input, existing))
            errors.update(validate_trunk_identity_form(
                user_input, existing, _current_entry, trunk_id=getattr(self, "_identity", ""),
            ))
            user_input[CONF_TRUNK_REGISTER] = register
            try:
                user_input[CONF_TRUNK_LOCAL_PORT] = normalized_trunk_local_port(
                    user_input[CONF_TRUNK_LOCAL_PORT], register=register,
                    transport=user_input[CONF_TRUNK_TRANSPORT], inbound_account=user_input["trunk_inbound_account"],
                )
            except LocalSipPortError as error:
                errors[CONF_TRUNK_LOCAL_PORT] = f"trunk_local_port_{error.code}"
            user_input.setdefault(CONF_TRUNK_EXPIRES, defaults[CONF_TRUNK_EXPIRES])
            if not register and not user_input.get("trunk_inbound_account"):
                try:
                    user_input[CONF_TRUNK_ALLOWED_IPS] = [
                        str(network)
                        for network in trusted_networks(user_input.get(CONF_TRUNK_ALLOWED_IPS))
                    ]
                except ValueError:
                    errors[CONF_TRUNK_ALLOWED_IPS] = "trunk_allowed_ips_invalid"
            elif register:
                user_input[CONF_TRUNK_ALLOWED_IPS] = []
            else:
                # A peer bound to a SIP account proves Digest on every incoming
                # call. Source IP ranges are not a second admission path.
                user_input[CONF_TRUNK_ALLOWED_IPS] = []
            for k in (CONF_TRUNK_PORT, CONF_TRUNK_EXPIRES):
                user_input[k] = int(user_input[k])
            for k in (
                CONF_TRUNK_SERVER,
                CONF_TRUNK_DOMAIN,
                CONF_TRUNK_USERNAME,
                CONF_TRUNK_AUTH_USERNAME,
                CONF_TRUNK_OUTBOUND_PROXY,
                CONF_TRUNK_INBOUND_DEFAULT_TARGET,
            ):
                user_input[k] = (user_input.get(k) or "").strip()
            # SIP digest credentials are opaque. Leading/trailing whitespace is
            # uncommon but valid and must survive a reconfigure unchanged.
            user_input[CONF_TRUNK_PASSWORD] = str(
                user_input.get(CONF_TRUNK_PASSWORD) or stored_password
            )
            if not user_input[CONF_TRUNK_SERVER]:
                errors["base"] = "trunk_server_required"
            elif register and not user_input[CONF_TRUNK_USERNAME]:
                errors["base"] = "trunk_username_required"
            elif register and not user_input[CONF_TRUNK_PASSWORD]:
                errors["base"] = "trunk_password_required"
            from ipaddress import ip_address
            media_address = str(user_input.get(
                "trunk_outbound_media_address",
                existing.get("trunk_outbound_media_address", ""),
            ) or "").strip()
            if media_address:
                try:
                    address = ip_address(media_address)
                    if address.is_unspecified or address.is_multicast or address.is_loopback or address.is_link_local or "%" in media_address:
                        raise ValueError("not a unicast media address")
                    media_address = str(address)
                except ValueError:
                    errors["trunk_outbound_media_address"] = "trunk_media_address_invalid"
            user_input["trunk_outbound_media_address"] = media_address
            media_mode = str(user_input.get("trunk_media_nat") or existing.get("trunk_media_nat") or (
                "manual" if media_address else "auto"
            ))
            if media_mode not in {"auto", "direct", "manual"}:
                errors["trunk_media_nat"] = "trunk_media_nat_invalid"
            elif media_mode == "manual" and not media_address:
                errors["trunk_outbound_media_address"] = "trunk_media_address_invalid"
            user_input["trunk_media_nat"] = media_mode
            for key, supported, default in (("trunk_audio_codecs", AUDIO_CODECS, DEFAULT_AUDIO_CODECS),
                                             ("trunk_video_codecs", VIDEO_CODECS, VIDEO_CODECS)):
                try:
                    selected = list(normalize_codecs(
                        user_input.get(key, existing.get(key, default)), supported,
                        allow_empty=key == "trunk_video_codecs"))
                    if existing.get(key) is None and selected == list(default):
                        # Closing an untouched form must not create an explicit
                        # filter where the saved trunk kept automatic selection.
                        user_input.pop(key, None)
                    else:
                        user_input[key] = selected
                except ValueError:
                    errors[key] = "trunk_codecs_invalid"
                user_input.pop(key + "_inherit", None)
            if not errors:
                review = user_input.pop("preview_dids", False)
                data = dict(self._base_input or {})
                data[CONF_TRUNK_ENABLED] = True
                data.setdefault("sip_accounts", existing.get("sip_accounts", []))
                data.setdefault(
                    CONF_PHONEBOOK_CONTACTS, existing.get(CONF_PHONEBOOK_CONTACTS, [])
                )
                data.update(user_input)
                current_entry, _existing = self._current_entry_data()
                if current_entry is None:
                    await self.async_set_unique_id(DOMAIN)
                    self._abort_if_unique_id_configured()
                if review or (number_plan(existing) != number_plan(data) and (data[BLOCKS] or data[EXACT])):
                    self._did_candidate = data
                    return await self.async_step_did_preview()
                return await self._async_store_trunk(data)
        display_errors = dict(errors)
        for field, error in errors.items():
            for name, fields in TRUNK_FORM_SECTIONS.items():
                if field in fields:
                    display_errors.setdefault(name, error)
        if errors and user_input is not None:
            # Keep editable suggestions while never sending a stored credential back.
            schema = self.add_suggested_values_to_schema(schema, {
                key: value for key, value in user_input.items() if key != CONF_TRUNK_PASSWORD
            })
        return self.async_show_form(step_id="trunk", data_schema=SectionedSchema(
            schema, TRUNK_FORM_SECTIONS, errors=display_errors, error_key="trunk_section_invalid"),
            errors=display_errors)


    async def async_step_did_preview(self, user_input=None):
        """Review the number block without restarting or registering the line."""
        from functools import cache
        from .inbound_identity_form import did_preview
        from .mailbox_config import mailbox_destinations
        from .config import configured_number_route
        from .queue_config import resolve_queue_agent_route
        from ..runtime.entry import runtime_data
        from homeassistant.helpers.translation import async_get_translations

        data = self._did_candidate
        values = user_input or {}
        if values.get("choice") == "save":
            self._did_candidate = None
            return await self._async_store_trunk(data)
        if values.get("choice") == "edit":
            # Never return a password to the browser or keep an unsaved secret.
            self._draft = {key: value for key, value in data.items() if key != CONF_TRUNK_PASSWORD}
            self._did_candidate = None
            return await self.async_step_trunk()
        errors = {}
        language = self.context.get("language") or self.hass.config.language
        labels = await async_get_translations(self.hass, language, "selector", [DOMAIN])
        runtime = runtime_data(self.hass)
        entries = list(runtime.directory.snapshot()) if runtime and runtime.directory else []
        entry, _ = self._current_entry_data()
        mailboxes = mailbox_destinations(entry, labels.get(
            f"component.{DOMAIN}.selector.phone_route.options.mailbox_for", "Voicemail for {name}"))

        @cache
        def resolve(target):
            # Several examples can share a fallback. Resolve it once per preview.
            return resolve_queue_agent_route(self.hass, target) or configured_number_route(
                self.hass, target, entries, incoming_trunk=True)

        prefix = f"component.{DOMAIN}.selector.did_preview.options."
        sample = str(values.get("number") or "").strip()
        try:
            summary = did_preview(data, entries, sample, resolve=resolve, mailboxes=mailboxes,
                unassigned=labels.get(prefix + "unassigned", "Unassigned"),
                rejected=labels.get(prefix + "rejected", "Call rejected"),
                offline=labels.get(prefix + "offline", "Offline"),
                unavailable=labels.get(prefix + "unavailable", "Unavailable"),
                unchanged=labels.get(prefix + "unchanged", "Normal routing"))
        except ValueError:
            errors["number"] = "trunk_number_plan_invalid"
            summary = ""
        return self.async_show_form(step_id="did_preview", description_placeholders={"preview": summary},
            errors=errors, data_schema=vol.Schema({
                vol.Optional("number", default=sample): TextSelector(),
                vol.Required("choice", default="save"): SelectSelector({
                    "options": ["save", "test", "edit"], "translation_key": "did_preview", "mode": "list"}),
            }))

    async def _async_store_trunk(self, data):
        return self._store_entry(data)
