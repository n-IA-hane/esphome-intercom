"""Home Assistant service schemas and registration for VoIP Stack."""

from __future__ import annotations

from copy import deepcopy
import math

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import MediaSelector

from .authorization import (
    async_require_service_admin,
    async_require_service_control,
)
from .const import DOMAIN
from .duration_policy import configured_service_timeout, validate_duration
from .mailbox_config import MAILBOX_MAX_SECONDS_LIMITS
from .queue_policy import QUEUE_DURATION_LIMITS


SIP_FAILURE_STATUS = vol.All(vol.Coerce(int), vol.Range(min=300, max=699))
SIP_FAILURE_STATUS_OR_DEFAULT = vol.All(
    vol.Coerce(int), vol.Any(0, vol.Range(min=300, max=699))
)
SHORT_TEXT = vol.All(cv.string, vol.Length(max=256))
IDENTIFIER_TEXT = vol.All(cv.string, vol.Length(max=128))
URI_TEXT = vol.All(cv.string, vol.Length(max=2048))
REASON_TEXT = vol.All(cv.string, vol.Length(max=512))
PASSWORD_TEXT = vol.All(cv.string, vol.Length(max=256))
ROSTER_JSON_TEXT = vol.All(cv.string, vol.Length(max=256 * 1024))
FORMAT_TEXT = vol.All(cv.string, vol.Length(max=128))
FORMAT_LIST = vol.All([FORMAT_TEXT], vol.Length(max=32))
PORT = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))
SAMPLE_RATE = vol.All(vol.Coerce(int), vol.Range(min=8000, max=192000))
ACTION_DURATION_FIELDS = {
    "tts_say": ("timeout", "media_timeout"),
    "play_media": ("timeout", "media_timeout"),
    "wait_for_dtmf": ("timeout", "dtmf_timeout"),
    "add_contact": ("timeout", "automation_timeout"),
    "announce": ("timeout", "announcement_timeout"),
    "wait_unanswered": ("duration", "unanswered_wait"),
    "transcribe_voicemail": ("timeout", "transcription_timeout"),
    "start_recording": ("max_seconds", "recording_timeout"),
}


def _duration(key):
    """Validate a supplied action override without filling an omitted value."""
    def validate(value):
        try:
            if isinstance(value, bool):
                raise ValueError("A duration must be a number")
            return validate_duration(float(value), key)
        except (TypeError, ValueError, OverflowError) as error:
            raise vol.Invalid(str(error)) from error
    return validate


def _forward_destination_selection(data):
    """Choose an explicit destination or this execution's collected input."""
    if data.get("allow_external_numbers") and not data.get("use_collected_digits"):
        raise vol.Invalid("Allow external numbers requires collected keypad input")
    if data.get("use_collected_digits"):
        if data.get("destination"):
            raise vol.Invalid("Choose a destination or collected keypad input, not both")
    elif "destination" not in data:
        raise vol.Invalid("Choose a destination or enable collected keypad input")
    return data


def _finite_duration(value):
    """Keep booleans and nonfinite values out of per-object duration updates."""
    try:
        if isinstance(value, bool):
            raise ValueError("A duration must be a number")
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("A duration must be finite")
        return result
    except (TypeError, ValueError, OverflowError) as error:
        raise vol.Invalid(str(error)) from error


def _populate_duration_prefill(hass, name, fields):
    """Show the live stored policy as the editor prefill, including nested fields."""
    from .store import config_entry

    selected = ACTION_DURATION_FIELDS.get(name)
    entry = config_entry(hass)
    if selected is None or entry is None:
        return
    field_name, setting_name = selected
    try:
        duration = configured_service_timeout(entry.data, setting_name)
    except ValueError:
        # An invalid owner must not present the shipped initial value as current.
        duration = None

    def populate(nested):
        for key, field in nested.items():
            if "fields" in field:
                populate(field["fields"])
            if key == field_name:
                if duration is None:
                    field.pop("default", None)
                else:
                    field["default"] = duration

    populate(fields)


async def async_update_duration_service_defaults(hass: HomeAssistant) -> None:
    """Refresh native action-editor prefills after a live PBX policy edit."""
    if not hass.services.has_service(DOMAIN, "call"):
        return
    from homeassistant.const import EVENT_SERVICE_REGISTERED
    from homeassistant.helpers.service import async_get_all_descriptions, async_set_service_schema

    descriptions = (await async_get_all_descriptions(hass)).get(DOMAIN, {})
    changed = False
    for name in ACTION_DURATION_FIELDS:
        description = descriptions.get(name)
        if description is None:
            continue
        updated = deepcopy(description)
        _populate_duration_prefill(hass, name, updated.get("fields", {}))
        if updated != description:
            async_set_service_schema(hass, DOMAIN, name, updated)
            changed = True
    if changed:
        hass.bus.async_fire(EVENT_SERVICE_REGISTERED, {"domain": DOMAIN, "service": "call"})


async def async_update_phone_service_selectors(hass: HomeAssistant, directory) -> None:
    """Populate dial destinations while preserving native device control selectors."""
    if not hass.services.has_service(DOMAIN, "call") or directory is None or directory.closed:
        return
    from homeassistant.helpers.service import async_get_all_descriptions, async_set_service_schema
    from homeassistant.const import EVENT_SERVICE_REGISTERED
    from .runtime_data import runtime_data

    generation = directory.generation
    rows = directory.snapshot()
    descriptions = (await async_get_all_descriptions(hass)).get(DOMAIN, {})
    runtime = runtime_data(hass)
    if (runtime is None or runtime.directory is not directory or directory.closed
            or directory.generation != generation):
        return
    destinations = {}
    for row in rows:
        if not row.enabled:
            continue
        phone = row.metadata.get("endpoint_kind") in {"esphome", "sip_account", "browser", "ha_softphone"}
        target = row.id if phone else row.extension or row.number or row.sip_uri or row.name
        if target:
            destinations.setdefault(target, row.display_name)
    destination_options = [{"value": target, "label": label}
                           for target, label in sorted(destinations.items(), key=lambda item: (item[1].casefold(), item[0].casefold()))]

    def populate(fields):
        for key, field in fields.items():
            if "fields" in field:
                populate(field["fields"])
            if key not in {"destination", "fallback_destination", "return_destination", "forward_to",
                           "busy_to", "unavailable_to", "no_answer_to", "fallback", "fallback_full",
                           "fallback_timeout", "fallback_no_agents", "fallback_disabled", "fallback_removed", "targets"}:
                continue
            field["selector"] = {"select": {"options": destination_options, "custom_value": True,
                                             "mode": "dropdown", "multiple": key == "targets"}}

    changed = False
    for name, description in descriptions.items():
        updated = deepcopy(description)
        populate(updated.get("fields", {}))
        _populate_duration_prefill(hass, name, updated.get("fields", {}))
        if updated != description:
            async_set_service_schema(hass, DOMAIN, name, updated)
            changed = True
    if changed:
        # The native frontend refreshes its cached action descriptions on this event.
        hass.bus.async_fire(EVENT_SERVICE_REGISTERED, {"domain": DOMAIN, "service": "call"})


def _activity_limit(value):
    """Keep integer limits compatible with HA's service validation adapter."""
    if isinstance(value, bool):
        raise vol.Invalid("Activity limit must be an integer between 1 and 1000")
    try:
        limit = int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise vol.Invalid("Activity limit must be an integer between 1 and 1000") from error
    if not 1 <= limit <= 1000 or (isinstance(value, float) and value != limit):
        raise vol.Invalid("Activity limit must be an integer between 1 and 1000")
    return limit
PAYLOAD_BYTES = vol.All(vol.Coerce(int), vol.Range(min=64, max=65507))
SEQUENCE = vol.All(vol.Coerce(int), vol.Range(min=0, max=2**31 - 1))


async def async_register_services(hass: HomeAssistant, handlers: dict[str, object]) -> None:
    async def reload_card_associations(call):
        """Re-read saved dashboards, including YAML, without reloading calls."""
        from homeassistant.exceptions import ServiceValidationError
        from .runtime_data import runtime_data

        await async_require_service_admin(hass, call)
        runtime = runtime_data(hass)
        if runtime is None or runtime.ha_bindings is None:
            raise ServiceValidationError("VoIP Stack account associations are not ready")
        await runtime.ha_bindings.async_reload()

    hass.services.async_register(
        DOMAIN, "reload_card_associations", reload_card_associations, schema=vol.Schema({})
    )
    phone_selector_fields = {vol.Optional("device_id"): IDENTIFIER_TEXT,
                             vol.Optional("line_id"): IDENTIFIER_TEXT}
    sip_answer_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("send_video", default=False): cv.boolean,
            vol.Optional("accept_video", default=True): cv.boolean,
            vol.Optional("media_client_id", default=""): IDENTIFIER_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    sip_decline_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("status", default=603): SIP_FAILURE_STATUS,
            vol.Optional("reason", default="Decline"): REASON_TEXT,
            vol.Optional("decline_reason", default=""): REASON_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    sip_hangup_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("reason", default="local_hangup"): REASON_TEXT,
            vol.Optional("expected_generation"): SEQUENCE,
        },
        extra=vol.PREVENT_EXTRA,
    )
    sip_call_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Required("destination"): URI_TEXT,
            vol.Optional("source_automation"): vol.All(cv.string, vol.Length(min=1, max=255)),
            vol.Optional("trunk_id"): IDENTIFIER_TEXT,
            vol.Optional("answer_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),
            vol.Optional("ha_bridge", default=False): cv.boolean,
            vol.Optional("send_video", default=False): cv.boolean,
            vol.Optional("receive_video"): cv.boolean,
            vol.Optional("media_client_id", default=""): IDENTIFIER_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    tts_say_schema = vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Required("tts_entity_id"): cv.entity_id,
        vol.Required("message"): vol.All(cv.string, vol.Length(min=1, max=4096)),
        vol.Optional("language"): SHORT_TEXT,
        vol.Optional("options", default=dict): dict,
        vol.Optional("timeout"): _duration("media_timeout"),
    }, extra=vol.PREVENT_EXTRA)

    play_media_schema = vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Required("media"): MediaSelector({"accept": ["audio/*"]}),
        vol.Optional("timeout"): _duration("media_timeout"),
    }, extra=vol.PREVENT_EXTRA)
    unanswered_wait_schema = vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Optional("duration"): _duration("unanswered_wait"),
    }, extra=vol.PREVENT_EXTRA)
    dtmf_wait_schema = vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Optional("timeout"): _duration("dtmf_timeout"),
        vol.Optional("max_digits", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=32)),
        vol.Optional("inter_digit_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=300)),
        vol.Optional("terminator", default="#"): vol.In(["", "#", "*"]),
    }, extra=vol.PREVENT_EXTRA)
    dtmf_send_schema = vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Required("digits"): vol.All(cv.string, vol.Length(min=1, max=32), vol.Match(r"^[0-9A-Da-d*#]+$")),
        vol.Optional("duration_ms", default=160): vol.All(vol.Coerce(int), vol.Range(min=40, max=5000)),
        vol.Optional("gap_ms", default=100): vol.All(vol.Coerce(int), vol.Range(min=50, max=2000)),
    }, extra=vol.PREVENT_EXTRA)
    sip_forward_schema = vol.All(vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("destination"): URI_TEXT,
            vol.Optional("use_collected_digits"): cv.boolean,
            vol.Optional("allow_external_numbers"): cv.boolean,
            vol.Optional("trunk_id"): IDENTIFIER_TEXT,
            vol.Optional("ringing_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),
            vol.Optional("ha_bridge", default=False): cv.boolean,
            vol.Optional("on_failure", default="resume"): vol.In(
                ["resume", "terminate", "busy"]
            ),
            vol.Optional("expected_state", default=""): IDENTIFIER_TEXT,
            vol.Optional("expected_sequence", default=0): SEQUENCE,
            vol.Optional("expected_generation"): SEQUENCE,
        },
        extra=vol.PREVENT_EXTRA,
    ), _forward_destination_selection)
    sip_transfer_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("destination", default=""): URI_TEXT,
            vol.Optional("replaces_call_id", default=""): SHORT_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    sip_deadline_schema = vol.Schema(
        {
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Required("phase"): vol.In(["calling", "ringing"]),
            vol.Required("timeout"): vol.All(
                vol.Coerce(float), vol.Range(min=0.1, max=3600)
            ),
            vol.Optional("expected_state", default=""): IDENTIFIER_TEXT,
            vol.Optional("expected_sequence", default=0): SEQUENCE,
        },
        extra=vol.PREVENT_EXTRA,
    )
    sip_cancel_deadline_schema = vol.Schema(
        {vol.Optional("call_id", default=""): SHORT_TEXT},
        extra=vol.PREVENT_EXTRA,
    )
    sip_route_schema = vol.Schema(
        {
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("action", default="default"): vol.In(
                ["answer_ha", "decline", "busy", "forward", "bridge", "default", "cancel"]
            ),
            vol.Optional("destination"): URI_TEXT,
            vol.Optional("trunk_id"): IDENTIFIER_TEXT,
            vol.Optional("ringing_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),
            vol.Optional("status", default=0): SIP_FAILURE_STATUS_OR_DEFAULT,
            vol.Optional("reason", default=""): REASON_TEXT,
            vol.Optional("decline_reason", default=""): REASON_TEXT,
            vol.Optional("expected_state", default=""): IDENTIFIER_TEXT,
            vol.Optional("expected_sequence", default=0): SEQUENCE,
        },
        extra=vol.PREVENT_EXTRA,
    )
    select_inbound_destination_schema = vol.Schema(
        {
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Required("destination"): URI_TEXT,
            vol.Optional("trunk_id"): IDENTIFIER_TEXT,
            vol.Optional("ringing_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),
            vol.Optional("expected_state", default=""): IDENTIFIER_TEXT,
            vol.Optional("expected_sequence", default=0): SEQUENCE,
        },
        extra=vol.PREVENT_EXTRA,
    )
    phonebook_add_schema = vol.Schema(
        {
            vol.Required("name"): SHORT_TEXT,
            vol.Optional("type", default="contact"): vol.In(["contact", "automation"]),
            vol.Optional("fallback_destination", default=""): URI_TEXT,
            vol.Optional("timeout"): _duration("automation_timeout"),
            vol.Optional("id", default=""): SHORT_TEXT,
            vol.Optional("address", default=""): URI_TEXT,
            vol.Optional("sip_uri", default=""): URI_TEXT,
            vol.Optional("extension", default=""): IDENTIFIER_TEXT,
            vol.Optional("number", default=""): IDENTIFIER_TEXT,
            vol.Optional("sip_profile"): vol.In(["auto", "dahua"]),
            vol.Optional("dahua_audio"): vol.In(["auto", "standard", "pcm", "symmetric"]),
            vol.Optional("ha_bridge", default=False): cv.boolean,
            vol.Optional("transport", default=""): vol.Any(
                "", vol.In(["tcp", "tls", "udp"])
            ),
            vol.Optional("port"): PORT,
            vol.Optional("rtp_port"): PORT,
            vol.Optional("tx_rate"): vol.Any("auto", SAMPLE_RATE),
            vol.Optional("rx_rate"): vol.Any("auto", SAMPLE_RATE),
            vol.Optional("tx_formats"): vol.Any(FORMAT_TEXT, FORMAT_LIST),
            vol.Optional("rx_formats"): vol.Any(FORMAT_TEXT, FORMAT_LIST),
            vol.Optional("max_payload_bytes"): PAYLOAD_BYTES,
            vol.Optional("conference_group", default=""): SHORT_TEXT,
            vol.Optional("conference_ring", default=False): cv.boolean,
            vol.Optional("ring_group", default=""): SHORT_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    phonebook_remove_schema = vol.Schema(
        {vol.Required("name"): SHORT_TEXT}, extra=vol.PREVENT_EXTRA
    )
    phonebook_set_schema = vol.Schema(
        {vol.Required("roster_json"): ROSTER_JSON_TEXT}, extra=vol.PREVENT_EXTRA
    )
    external_call_access_schema = vol.Schema({
        vol.Required("device_id"): IDENTIFIER_TEXT,
        vol.Required("allowed"): cv.boolean,
    }, extra=vol.PREVENT_EXTRA)
    set_dnd_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Required("dnd"): cv.boolean,
        },
        extra=vol.PREVENT_EXTRA,
    )
    set_auto_answer_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Required("auto_answer"): cv.boolean,
        },
        extra=vol.PREVENT_EXTRA,
    )
    set_send_video_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Required("send_video"): cv.boolean,
        },
        extra=vol.PREVENT_EXTRA,
    )
    set_ha_softphone_settings_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("extension"): IDENTIFIER_TEXT,
            vol.Optional("ring_group"): SHORT_TEXT,
            vol.Optional("queues"): vol.Any(SHORT_TEXT, [IDENTIFIER_TEXT]),
            vol.Optional("conference_group"): SHORT_TEXT,
            vol.Optional("conference_ring"): cv.boolean,
            vol.Optional("auto_answer"): cv.boolean,
            vol.Optional("send_video"): cv.boolean,
        },
        extra=vol.PREVENT_EXTRA,
    )
    set_phone_settings_schema = vol.Schema({
        vol.Required("device_id"): IDENTIFIER_TEXT,
        vol.Optional("forward_to"): URI_TEXT,
        vol.Optional("busy_to"): URI_TEXT,
        vol.Optional("unavailable_to"): URI_TEXT,
        vol.Optional("ringing_timeout"): vol.Any(None, vol.All(vol.Coerce(float), vol.Range(min=0, max=3600))),
        vol.Optional("no_answer_action"): vol.In(["none", "hangup", "forward", "voicemail"]),
        vol.Optional("no_answer_to"): URI_TEXT,
        vol.Optional("outbound_trunk"): IDENTIFIER_TEXT,
    }, extra=vol.PREVENT_EXTRA)
    voicemail_settings_schema = vol.Schema({
        vol.Required("device_id"): IDENTIFIER_TEXT,
        vol.Optional("enabled"): cv.boolean,
        vol.Optional("pin"): PASSWORD_TEXT,
        vol.Optional("max_seconds"): vol.All(_finite_duration, vol.Range(
            min=MAILBOX_MAX_SECONDS_LIMITS[0], max=MAILBOX_MAX_SECONDS_LIMITS[1])),
        vol.Exclusive("greeting_media", "greeting"): MediaSelector({"accept": ["audio/*"]}),
        vol.Exclusive("clear_greeting", "greeting"): cv.boolean,
    }, extra=vol.PREVENT_EXTRA)
    send_voicemail_schema = vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Required("mailbox"): IDENTIFIER_TEXT,
        vol.Optional("skip_greeting", default=False): cv.boolean,
    }, extra=vol.PREVENT_EXTRA)
    sip_account_create_schema = vol.Schema(
        {
            vol.Required("username"): vol.All(cv.string, vol.Length(max=64)),
            vol.Optional("display_name", default=""): SHORT_TEXT,
            vol.Optional("password", default=""): PASSWORD_TEXT,
            vol.Optional("enabled", default=True): cv.boolean,
            vol.Optional("replace", default=False): cv.boolean,
            vol.Optional("extension", default=""): IDENTIFIER_TEXT,
            vol.Optional("conference_group", default=""): SHORT_TEXT,
            vol.Optional("conference_ring", default=False): cv.boolean,
            vol.Optional("ring_group", default=""): SHORT_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    sip_account_name_schema = vol.Schema(
        {vol.Required("username"): vol.All(cv.string, vol.Length(max=64))},
        extra=vol.PREVENT_EXTRA,
    )

    admin_services = {
        "set_external_call_access",
        "add_contact",
        "remove_contact",
        "set_contacts",
        "clear_contacts",
        "export_phonebook",
        "push_phonebook",
        "set_ha_softphone_settings",
        "create_account",
        "remove_account",
        "rotate_account_password",
        "enable_account",
        "disable_account",
        "list_accounts",
        # These mutate routing/timers without a phone selector. Internal HA
        # automations remain allowed; authenticated callers must be admins so
        # global event-entity control cannot affect another user's call.
        "tts_say",
        "play_media",
        "wait_for_dtmf",
        "wait_unanswered",
        "send_to_voicemail",
        "route",
        "select_inbound_destination",
        "set_deadline",
        "cancel_deadline",
        "configure_queue", "get_queue_state", "announce", "stop_announcement",
        "get_queue_activity", "get_queue_metrics",
    }

    def handler_for(name: str):
        async def _handle(call: ServiceCall) -> object:
            if name == "get_phone_state":
                from .authorization import async_require_service_read
                await async_require_service_read(hass, call)
            elif name in admin_services:
                await async_require_service_admin(hass, call)
            else:
                await async_require_service_control(hass, call)
            from .automation_context import bind_call_action
            from .sip_account_identity import canonical_ha_destination

            fields = {"destination", "fallback_destination", "return_destination", "forward_to", "busy_to",
                      "unavailable_to", "no_answer_to", "fallback", "fallback_full", "fallback_timeout",
                      "fallback_no_agents", "fallback_disabled", "fallback_removed", "endpoint_id",
                      "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id", "targets"}
            values = dict(call.data)
            identity_fields = {"endpoint_id", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id"}
            for field in fields & values.keys():
                value = values[field]
                if isinstance(value, str):
                    values[field] = canonical_ha_destination(hass, value, device_selector=field in identity_fields)
                elif isinstance(value, (list, tuple)):
                    values[field] = [canonical_ha_destination(hass, item, device_selector=field in identity_fields)
                                     if isinstance(item, str) else item for item in value]
            if values != dict(call.data):
                call = ServiceCall(hass, call.domain, call.service, values,
                                   context=call.context, return_response=call.return_response)
            call = bind_call_action(call)
            selected = tuple(str(call.data.get(field) or "").strip()
                             for field in ("call_id", "replaces_call_id"))
            if any(selected):
                from .endpoint_lifecycle import call_registry
                from .service_errors import service_error

                registry = call_registry(hass)
                for identity in selected:
                    if identity and registry.absorbed_into_call_id(identity):
                        raise service_error("The consultation was absorbed into another call",
                            "call_changed_during_operation", call_id=identity)
            if name == "forward":
                from .automation_context import bind_forward_selection

                call, selection = bind_forward_selection(call)
                return await handlers[name](call, selection=selection)
            return await handlers[name](call)

        return _handle

    hass.services.async_register(DOMAIN, "set_phone_queues", handler_for("set_phone_queues"),
        schema=vol.Schema({vol.Required("phone"): IDENTIFIER_TEXT,
                           vol.Required("queues"): vol.Any(SHORT_TEXT, [IDENTIFIER_TEXT])}, extra=vol.PREVENT_EXTRA))
    hass.services.async_register(DOMAIN, "set_phone_memberships", handler_for("set_phone_memberships"),
        schema=vol.Schema({vol.Required("phone"): IDENTIFIER_TEXT,
            vol.Required("field"): vol.In(["queues", "ring_group", "paging_groups"]),
            vol.Required("value"): vol.Any(SHORT_TEXT, [IDENTIFIER_TEXT])}, extra=vol.PREVENT_EXTRA))
    hass.services.async_register(DOMAIN, "set_queue_agent_state", handler_for("set_queue_agent_state"),
        schema=vol.Schema({vol.Required("queue"): IDENTIFIER_TEXT, vol.Required("phone"): IDENTIFIER_TEXT,
            vol.Required("state"): vol.In(["available", "paused", "logged_out"]), vol.Optional("reason"): SHORT_TEXT}, extra=vol.PREVENT_EXTRA))
    hass.services.async_register(DOMAIN, "get_queue_state", handler_for("get_queue_state"),
        schema=vol.Schema({vol.Required("queue"): IDENTIFIER_TEXT, vol.Optional("phone"): IDENTIFIER_TEXT}, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.ONLY)
    activity_window_fields = {vol.Required("queue"): IDENTIFIER_TEXT,
        vol.Optional("since"): SHORT_TEXT, vol.Optional("until"): SHORT_TEXT}
    hass.services.async_register(DOMAIN, "get_queue_activity", handler_for("get_queue_activity"),
        schema=vol.Schema({**activity_window_fields,
            vol.Optional("limit", default=100): _activity_limit,
            vol.Optional("cursor"): URI_TEXT}, extra=vol.PREVENT_EXTRA), supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "get_queue_metrics", handler_for("get_queue_metrics"),
        schema=vol.Schema(activity_window_fields, extra=vol.PREVENT_EXTRA), supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "configure_queue", handler_for("configure_queue"),
        schema=vol.Schema({vol.Required("queue"): IDENTIFIER_TEXT,
            vol.Optional("enabled"): cv.boolean,
            vol.Optional("max_waiting"): vol.All(vol.Coerce(int), vol.Range(min=1, max=64)),
            vol.Optional("max_wait"): vol.All(_finite_duration, vol.Range(
                min=QUEUE_DURATION_LIMITS["max_wait"][0], max=QUEUE_DURATION_LIMITS["max_wait"][1])),
            vol.Optional("ring_timeout"): vol.Any(None, vol.All(_finite_duration, vol.Range(min=0, max=3600))),
            vol.Optional("no_agent_wait"): vol.All(_finite_duration, vol.Range(min=0, max=120)),
            vol.Optional("retry_delay"): vol.All(_finite_duration, vol.Range(min=0.1, max=120)),
            vol.Optional("wrap_up"): vol.All(_finite_duration, vol.Range(min=0, max=3600)),
            vol.Optional("fallback"): SHORT_TEXT,
            vol.Optional("hold_media"): vol.Any(URI_TEXT, MediaSelector({"accept": ["audio/*"]})),
            vol.Optional("strategy"): vol.In(["ring_all", "round_robin", "longest_idle", "ordered"]),
            vol.Optional("agent_order"): vol.All([IDENTIFIER_TEXT], vol.Length(max=128)),
            vol.Optional("auto_pause_after"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
            **{vol.Optional(f"fallback_{reason}"): SHORT_TEXT for reason in
               ("full", "timeout", "no_agents", "disabled", "removed")}}, extra=vol.PREVENT_EXTRA))
    hass.services.async_register(DOMAIN, "announce", handler_for("announce"),
        schema=vol.Schema({vol.Required("targets"): vol.All([IDENTIFIER_TEXT], vol.Length(min=1, max=16)),
            vol.Optional("tts_entity_id"): cv.entity_id, vol.Optional("message"): vol.All(cv.string, vol.Length(min=1, max=4096)),
            vol.Optional("language"): SHORT_TEXT, vol.Optional("options", default=dict): dict,
            vol.Optional("media"): vol.Any(URI_TEXT, dict),
            vol.Optional("answer_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),
            vol.Optional("timeout"): _duration("announcement_timeout"),
            vol.Optional("busy_policy", default="skip"): vol.In(["skip"]), vol.Optional("wait", default=True): cv.boolean}, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "stop_announcement", handler_for("stop_announcement"),
        schema=vol.Schema({vol.Required("announcement_id"): IDENTIFIER_TEXT}, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "set_phone_settings", handler_for("set_phone_settings"), schema=set_phone_settings_schema)
    hass.services.async_register(DOMAIN, "set_voicemail_settings", handler_for("set_voicemail_settings"), schema=voicemail_settings_schema)
    hass.services.async_register(DOMAIN, "send_to_voicemail", handler_for("send_to_voicemail"), schema=send_voicemail_schema)
    hass.services.async_register(
        DOMAIN, "transcribe_voicemail", handler_for("transcribe_voicemail"),
        schema=vol.Schema({
            vol.Optional("mailbox"): IDENTIFIER_TEXT,
            vol.Optional("message_id"): IDENTIFIER_TEXT,
            vol.Required("stt_entity_id"): cv.entity_id,
            vol.Required("language"): SHORT_TEXT,
            vol.Optional("timeout"): _duration("transcription_timeout"),
        }, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "get_voicemail", handler_for("get_voicemail"),
        schema=vol.Schema({
            vol.Optional("mailbox"): IDENTIFIER_TEXT,
            vol.Optional("message_id"): IDENTIFIER_TEXT,
        }, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, "answer", handler_for("answer"), schema=sip_answer_schema)
    hass.services.async_register(DOMAIN, "decline", handler_for("decline"), schema=sip_decline_schema)
    hass.services.async_register(DOMAIN, "hangup", handler_for("hangup"), schema=sip_hangup_schema)
    hass.services.async_register(
        DOMAIN,
        "call",
        handler_for("call"),
        schema=sip_call_schema,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, "play_media", handler_for("play_media"), schema=play_media_schema)
    hass.services.async_register(DOMAIN, "tts_say", handler_for("tts_say"), schema=tts_say_schema)
    hass.services.async_register(DOMAIN, "wait_unanswered", handler_for("wait_unanswered"), schema=unanswered_wait_schema)
    hass.services.async_register(DOMAIN, "wait_for_dtmf", handler_for("wait_for_dtmf"), schema=dtmf_wait_schema, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "send_dtmf", handler_for("send_dtmf"), schema=dtmf_send_schema, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "forward", handler_for("forward"), schema=sip_forward_schema)
    hass.services.async_register(
        DOMAIN,
        "transfer",
        handler_for("transfer"),
        schema=sip_transfer_schema,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, "pickup", handler_for("pickup"),
        schema=vol.Schema({vol.Required("device_id"): IDENTIFIER_TEXT,
            vol.Optional("target_device_id", default=""): IDENTIFIER_TEXT,
            vol.Optional("slot", default=""): IDENTIFIER_TEXT,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("expected_generation"): SEQUENCE,
            vol.Optional("leg_id", default=""): SHORT_TEXT,
            vol.Optional("media_client_id", default=""): IDENTIFIER_TEXT,
            vol.Optional("send_video"): cv.boolean,
            vol.Optional("accept_video"): cv.boolean,
            vol.Optional("answer_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),
        }, extra=vol.PREVENT_EXTRA), supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "get_phone_state", handler_for("get_phone_state"),
        schema=vol.Schema({vol.Required("device_id"): IDENTIFIER_TEXT}, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "park", handler_for("park"),
        schema=vol.Schema({**phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("slot", default=""): IDENTIFIER_TEXT,
            vol.Optional("expected_generation"): SEQUENCE,
        }, extra=vol.PREVENT_EXTRA), supports_response=SupportsResponse.OPTIONAL)
    for action in ("start_recording", "stop_recording"):
        hass.services.async_register(DOMAIN, action, handler_for(action),
            schema=vol.Schema({**phone_selector_fields,
                vol.Optional("call_id", default=""): SHORT_TEXT,
                vol.Optional("expected_generation"): SEQUENCE,
                **({vol.Optional("max_seconds"): _duration("recording_timeout")}
                   if action == "start_recording" else {}),
            }, extra=vol.PREVENT_EXTRA), supports_response=SupportsResponse.OPTIONAL)
    for action in ("get_recording", "delete_recording"):
        hass.services.async_register(DOMAIN, action, handler_for(action),
            schema=vol.Schema({vol.Required("device_id"): IDENTIFIER_TEXT,
                               vol.Required("recording_id"): IDENTIFIER_TEXT}, extra=vol.PREVENT_EXTRA),
            supports_response=SupportsResponse.ONLY if action == "get_recording" else SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "route", handler_for("route"), schema=sip_route_schema)
    hass.services.async_register(
        DOMAIN,
        "select_inbound_destination",
        handler_for("select_inbound_destination"),
        schema=select_inbound_destination_schema,
    )
    hass.services.async_register(
        DOMAIN, "set_deadline", handler_for("set_deadline"), schema=sip_deadline_schema
    )
    hass.services.async_register(
        DOMAIN,
        "cancel_deadline",
        handler_for("cancel_deadline"),
        schema=sip_cancel_deadline_schema,
    )
    hass.services.async_register(DOMAIN, "add_contact", handler_for("add_contact"), schema=phonebook_add_schema)
    hass.services.async_register(DOMAIN, "remove_contact", handler_for("remove_contact"), schema=phonebook_remove_schema)
    hass.services.async_register(DOMAIN, "set_contacts", handler_for("set_contacts"), schema=phonebook_set_schema)
    hass.services.async_register(DOMAIN, "clear_contacts", handler_for("clear_contacts"))
    hass.services.async_register(
        DOMAIN,
        "export_phonebook",
        handler_for("export_phonebook"),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, "push_phonebook", handler_for("push_phonebook"))
    hass.services.async_register(
        DOMAIN, "set_external_call_access", handler_for("set_external_call_access"),
        schema=external_call_access_schema, supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, "set_dnd", handler_for("set_dnd"), schema=set_dnd_schema)
    hass.services.async_register(
        DOMAIN,
        "set_auto_answer",
        handler_for("set_auto_answer"),
        schema=set_auto_answer_schema,
    )
    hass.services.async_register(
        DOMAIN,
        "set_send_video",
        handler_for("set_send_video"),
        schema=set_send_video_schema,
    )
    hass.services.async_register(
        DOMAIN,
        "set_ha_softphone_settings",
        handler_for("set_ha_softphone_settings"),
        schema=set_ha_softphone_settings_schema,
    )
    hass.services.async_register(
        DOMAIN,
        "create_account",
        handler_for("create_account"),
        schema=sip_account_create_schema,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, "remove_account", handler_for("remove_account"), schema=sip_account_name_schema)
    hass.services.async_register(
        DOMAIN,
        "rotate_account_password",
        handler_for("rotate_account_password"),
        schema=sip_account_name_schema,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, "enable_account", handler_for("enable_account"), schema=sip_account_name_schema)
    hass.services.async_register(DOMAIN, "disable_account", handler_for("disable_account"), schema=sip_account_name_schema)
    hass.services.async_register(
        DOMAIN,
        "list_accounts",
        handler_for("list_accounts"),
        supports_response=SupportsResponse.ONLY,
    )
