# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant service schemas and registration for VoIP Stack."""

from __future__ import annotations

import math

import voluptuous as vol

from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import MediaSelector

from ..web.authorization import async_require_service_admin
from .service_dispatch import ActionHandlerFactory, ServiceHandlers, bind_service_handlers
from ..configuration.const import DOMAIN
from ...pbx.plan.durations import validate_duration
from ...pbx.plan.feature_address import PersonRoute
from ...pbx.call.dtmf import DEFAULT_MENU_INPUT
from ..configuration.mailbox_config import MAILBOX_MAX_SECONDS_LIMITS
from ...apps.queue.policy import QUEUE_CRITERIA, QUEUE_DURATION_LIMITS, QUEUE_EXCLUSIONS, QUEUE_PROMPTS


SIP_FAILURE_STATUS = vol.All(vol.Coerce(int), vol.Range(min=300, max=699))
SIP_FAILURE_STATUS_OR_DEFAULT = vol.All(
    vol.Coerce(int), vol.Any(0, vol.Range(min=300, max=699))
)
SHORT_TEXT = vol.All(cv.string, vol.Length(max=256))
IDENTIFIER_TEXT = vol.All(cv.string, vol.Length(max=128))
# A message name: account folder, caller and date.
MESSAGE_ID = vol.All(cv.string, vol.Length(max=255))
ACCOUNT_PERSON = vol.Any(None, "", vol.All(cv.entity_id, vol.Match(r"^person\.[a-z0-9_]+$")))
DOCUMENT_REQUEST_ID = vol.All(cv.string, vol.Length(max=128),
    vol.Match(r"^[1-9][0-9]{0,15}:[A-Za-z0-9._-]{1,96}$"))
URI_TEXT = vol.All(cv.string, vol.Length(max=2048))
REASON_TEXT = vol.All(cv.string, vol.Length(max=512))
PASSWORD_TEXT = vol.All(cv.string, vol.Length(max=256))
ROSTER_JSON_TEXT = vol.All(cv.string, vol.Length(max=256 * 1024))
FORMAT_TEXT = vol.All(cv.string, vol.Length(max=128))
FORMAT_LIST = vol.All([FORMAT_TEXT], vol.Length(max=32))
PORT = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))
SAMPLE_RATE = vol.All(vol.Coerce(int), vol.Range(min=8000, max=192000))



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


def _inbound_fallback(data):
    if data.get("fallback_to_original") and data.get("fallback_destination", "").strip():
        raise vol.Invalid("Choose the original destination or a fallback destination")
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


phone_selector_fields = {vol.Optional("device_id"): IDENTIFIER_TEXT,
                         vol.Optional("line_id"): IDENTIFIER_TEXT}


def _register_queue_and_announcement_services(hass: HomeAssistant, handler_for: ActionHandlerFactory) -> None:
    hass.services.async_register(DOMAIN, "set_phone_queues", handler_for("set_phone_queues"),
        schema=vol.Schema({vol.Required("phone"): IDENTIFIER_TEXT,
                           vol.Required("queues"): vol.Any(SHORT_TEXT, [IDENTIFIER_TEXT])}, extra=vol.PREVENT_EXTRA))
    hass.services.async_register(DOMAIN, "set_phone_memberships", handler_for("set_phone_memberships"),
        schema=vol.Schema({vol.Required("phone"): IDENTIFIER_TEXT,
            vol.Required("field"): vol.In(["queues", "ring_group", "conference_group", "paging_groups"]),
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
            vol.Optional("join_wait"): vol.All(_finite_duration, vol.Range(min=0, max=120)),
            vol.Optional("join_when"): vol.In(QUEUE_CRITERIA),
            vol.Optional("stay_when"): vol.In(QUEUE_CRITERIA),
            vol.Optional("join_exclude"): [vol.In(QUEUE_EXCLUSIONS)],
            vol.Optional("stay_exclude"): [vol.In(QUEUE_EXCLUSIONS)],
            vol.Optional("exit_key"): vol.In(["", *"0123456789*#"]),
            vol.Optional("agent_levels"): vol.All([{
                vol.Required("phone"): IDENTIFIER_TEXT, vol.Required("level"): vol.All(_finite_duration, vol.Range(min=1, max=16))
            }], vol.Length(max=128)),
            vol.Optional("escalate_after"): vol.All(_finite_duration, vol.Range(min=0, max=3600)),
            vol.Optional("skip_empty_levels"): cv.boolean,
            vol.Optional("announcement_interval"): vol.All(_finite_duration, vol.Range(min=1, max=3600)),
            vol.Optional("announcement_tts"): vol.Any("", cv.entity_id),
            vol.Optional("announcement_language"): SHORT_TEXT,
            vol.Optional("announcements"): vol.All([{
                vol.Required("event"): vol.In(QUEUE_PROMPTS),
                vol.Optional("message"): vol.All(cv.string, vol.Length(max=1024)),
                vol.Optional("media"): vol.Any(URI_TEXT, MediaSelector({"accept": ["audio/*"]})),
                vol.Optional("position"): vol.All(_finite_duration, vol.Range(min=0, max=64)),
            }], vol.Length(max=len(QUEUE_PROMPTS) + 64)),
            vol.Optional("retry_delay"): vol.All(_finite_duration, vol.Range(min=0.1, max=120)),
            vol.Optional("wrap_up"): vol.All(_finite_duration, vol.Range(min=0, max=3600)),
            vol.Optional("fallback"): SHORT_TEXT,
            vol.Optional("hold_media"): vol.Any(URI_TEXT, MediaSelector({"accept": ["audio/*"]})),
            vol.Optional("waiting_tone"): cv.boolean,
            vol.Optional("strategy"): vol.In(["ring_all", "round_robin", "longest_idle", "ordered"]),
            vol.Optional("agent_order"): vol.All([IDENTIFIER_TEXT], vol.Length(max=128)),
            vol.Optional("auto_pause_after"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
            **{vol.Optional(f"fallback_{reason}"): SHORT_TEXT for reason in
               ("full", "timeout", "no_agents", "disabled", "removed", "join_empty", "key")}}, extra=vol.PREVENT_EXTRA))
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


def _register_phone_policy_and_mailbox_services(hass: HomeAssistant, handler_for: ActionHandlerFactory) -> None:
    set_phone_settings_schema = vol.Schema({
        vol.Required("device_id"): IDENTIFIER_TEXT,
        vol.Optional("forward_to"): URI_TEXT,
        vol.Optional("busy_to"): URI_TEXT,
        vol.Optional("unavailable_to"): URI_TEXT,
        vol.Optional("ringing_timeout"): vol.Any(None, vol.All(vol.Coerce(float), vol.Range(min=0, max=3600))),
        **{vol.Optional(field + "_action"): vol.In(["none", "hangup", "forward", "voicemail", "number"])
           for field in ("forward", "busy", "unavailable", "no_answer")},
        vol.Optional("no_answer_to"): URI_TEXT,
        vol.Optional("outbound_trunk"): IDENTIFIER_TEXT,
    }, extra=vol.PREVENT_EXTRA)
    voicemail_settings_schema = vol.Schema({
        vol.Required("device_id"): IDENTIFIER_TEXT,
        vol.Optional("enabled"): cv.boolean,
        vol.Optional("pin"): PASSWORD_TEXT,
        vol.Optional("max_seconds"): vol.All(_finite_duration, vol.Range(
            min=MAILBOX_MAX_SECONDS_LIMITS[0], max=MAILBOX_MAX_SECONDS_LIMITS[1])),
        vol.Optional("audio_format"): vol.In(["wav", "opus"]),
        vol.Optional("transcription_enabled"): cv.boolean,
        vol.Optional("stt_entity_id"): cv.entity_id,
        vol.Optional("stt_language"): SHORT_TEXT,
        vol.Exclusive("greeting_text", "greeting"): vol.All(cv.string, vol.Length(min=1, max=500)),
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

    hass.services.async_register(DOMAIN, "send_message", handler_for("send_message"),
        schema=vol.Schema({
            vol.Required("device_id"): IDENTIFIER_TEXT,
            vol.Optional("message"): vol.All(str, vol.Length(min=1, max=4096)),
            vol.Optional("mailbox"): IDENTIFIER_TEXT,
            vol.Optional("message_id"): MESSAGE_ID,
        }, extra=vol.PREVENT_EXTRA), supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "set_phone_settings", handler_for("set_phone_settings"), schema=set_phone_settings_schema)
    hass.services.async_register(DOMAIN, "set_voicemail_settings", handler_for("set_voicemail_settings"), schema=voicemail_settings_schema)
    hass.services.async_register(DOMAIN, "send_to_voicemail", handler_for("send_to_voicemail"), schema=send_voicemail_schema)
    hass.services.async_register(
        DOMAIN, "transcribe_voicemail", handler_for("transcribe_voicemail"),
        schema=vol.Schema({
            vol.Optional("mailbox"): IDENTIFIER_TEXT,
            vol.Optional("message_id"): MESSAGE_ID,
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
            vol.Optional("message_id"): MESSAGE_ID,
            vol.Optional("include_transcription"): cv.boolean,
            vol.Optional("include_details"): cv.boolean,
        }, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.ONLY,
    )


def _register_call_services(hass: HomeAssistant, handler_for: ActionHandlerFactory) -> None:
    sip_answer_schema = vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("expected_generation"): SEQUENCE,
            vol.Optional("dial_id"): SEQUENCE,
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
            vol.Optional("expected_generation"): SEQUENCE,
            vol.Optional("dial_id"): SEQUENCE,
            vol.Optional("media_client_id", default=""): IDENTIFIER_TEXT,
            vol.Optional("status", default=603): SIP_FAILURE_STATUS,
            vol.Optional("reason", default="Decline"): REASON_TEXT,
            vol.Optional("decline_reason", default=""): REASON_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    for action in ("hold", "resume"):
        hass.services.async_register(DOMAIN, action, handler_for(action), schema=vol.Schema({
            vol.Required("device_id"): IDENTIFIER_TEXT,
            vol.Optional("call_id"): SHORT_TEXT,
            vol.Optional("expected_generation"): SEQUENCE,
            vol.Optional("media_client_id"): IDENTIFIER_TEXT,
        }, extra=vol.PREVENT_EXTRA))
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
            vol.Optional("request_id"): DOCUMENT_REQUEST_ID,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Required("destination"): URI_TEXT,
            vol.Optional("source_automation"): vol.All(cv.string, vol.Length(min=1, max=255)),
            vol.Optional("return_result"): cv.boolean,
            vol.Optional("trunk_id"): IDENTIFIER_TEXT,
            # Like the browser identity below, this belongs to a call from a card.
            vol.Optional("direct_number"): cv.boolean,
            vol.Optional("answer_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),
            vol.Optional("ha_bridge", default=False): cv.boolean,
            vol.Optional("send_video", default=False): cv.boolean,
            vol.Optional("receive_video"): cv.boolean,
            vol.Optional("media_client_id", default=""): IDENTIFIER_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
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


def _validate_keypad_prompt(data):
    """Keep an ordinary wait unchanged and admit at most one complete prompt."""
    speech = any(field in data for field in ("tts_entity_id", "message", "language", "options"))
    if speech and "media" in data:
        raise vol.Invalid("Choose either a spoken message or an audio file for the keypad prompt")
    if speech and (not data.get("tts_entity_id") or not data.get("message", "").strip()):
        raise vol.Invalid("Select a text-to-speech provider and enter a message for the keypad prompt")
    return data


def _register_prompt_and_keypad_services(hass: HomeAssistant, handler_for: ActionHandlerFactory) -> None:
    from ..automation.question import validate_answers
    from ...pbx.call.dtmf import DTMF_DIGITS

    question_schema = vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Required("message"): vol.All(cv.string, str.strip, vol.Length(min=1, max=4096)),
        vol.Required("answers"): vol.All([{
            vol.Required("id"): vol.All(SHORT_TEXT, str.strip, vol.Length(min=1)),
            vol.Required("sentences"): vol.All([vol.All(cv.string, vol.Length(min=1, max=4096))], vol.Length(min=1)),
            vol.Optional("digit"): vol.All(cv.string, str.upper, vol.In(["", *DTMF_DIGITS])),
        }], vol.Length(min=1), validate_answers),
        vol.Optional("timeout", default=10): vol.All(_finite_duration, vol.Range(min=0.1, max=300)),
        vol.Optional("retries", default=1): vol.All(_finite_duration, vol.In([0, 1, 2, 3]), vol.Coerce(int)),
        vol.Optional("pipeline_id", default="preferred"): SHORT_TEXT,
    }, extra=vol.PREVENT_EXTRA)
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
    dtmf_wait_schema = vol.All(vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Optional("timeout"): _duration("dtmf_timeout"),
        vol.Optional("message"): vol.All(cv.string, vol.Length(min=1, max=4096)),
        vol.Optional("tts_entity_id"): vol.All(cv.entity_id, vol.Match(r"^tts\.")),
        vol.Optional("language"): SHORT_TEXT,
        vol.Optional("options"): dict,
        vol.Optional("media"): MediaSelector({"accept": ["audio/*"]}),
        vol.Optional("max_digits", default=DEFAULT_MENU_INPUT.maximum): vol.All(vol.Coerce(int), vol.Range(min=1, max=32)),
        vol.Optional("inter_digit_timeout", default=DEFAULT_MENU_INPUT.inter_digit_timeout): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=300)),
        vol.Optional("terminator", default=DEFAULT_MENU_INPUT.terminator): vol.In(["", "#", "*"]),
    }, extra=vol.PREVENT_EXTRA), _validate_keypad_prompt)
    dtmf_send_schema = vol.Schema({
        **phone_selector_fields,
        vol.Optional("call_id", default=""): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Required("digits"): vol.All(cv.string, vol.Length(min=1, max=32), vol.Match(r"^[0-9A-Da-d*#]+$")),
        vol.Optional("duration_ms", default=160): vol.All(vol.Coerce(int), vol.Range(min=40, max=5000)),
        vol.Optional("gap_ms", default=100): vol.All(vol.Coerce(int), vol.Range(min=50, max=2000)),
    }, extra=vol.PREVENT_EXTRA)

    hass.services.async_register(DOMAIN, "play_media", handler_for("play_media"), schema=play_media_schema)
    hass.services.async_register(DOMAIN, "ask_question", handler_for("ask_question"),
        schema=question_schema, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "tts_say", handler_for("tts_say"), schema=tts_say_schema)
    hass.services.async_register(DOMAIN, "wait_unanswered", handler_for("wait_unanswered"), schema=unanswered_wait_schema)
    hass.services.async_register(DOMAIN, "wait_for_dtmf", handler_for("wait_for_dtmf"), schema=dtmf_wait_schema, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "send_dtmf", handler_for("send_dtmf"), schema=dtmf_send_schema, supports_response=SupportsResponse.OPTIONAL)


def _register_call_control_services(hass: HomeAssistant, handler_for: ActionHandlerFactory) -> None:
    sip_forward_schema = vol.All(vol.Schema(
        {
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("destination"): URI_TEXT,
            vol.Optional("use_collected_digits"): cv.boolean,
            vol.Optional("allow_external_numbers"): cv.boolean,
            vol.Optional("follow_account_forwarding", default=True): cv.boolean,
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
            vol.Optional("dial_id"): SEQUENCE,
            **phone_selector_fields,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Optional("expected_generation"): SEQUENCE,
            vol.Optional("destination", default=""): URI_TEXT,
            vol.Optional("replaces_call_id", default=""): SHORT_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    sip_deadline_schema = vol.Schema(
        {
            vol.Optional("dial_id"): SEQUENCE,
            vol.Optional("expected_generation"): SEQUENCE,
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
        {
            vol.Optional("dial_id"): SEQUENCE,
            vol.Optional("expected_generation"): SEQUENCE,
            vol.Optional("call_id", default=""): SHORT_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    sip_route_schema = vol.Schema(
        {
            vol.Optional("dial_id"): SEQUENCE,
            vol.Optional("expected_generation"): SEQUENCE,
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
    select_inbound_destination_schema = vol.All(vol.Schema(
        {
            vol.Optional("dial_id"): SEQUENCE,
            vol.Optional("expected_generation"): SEQUENCE,
            vol.Optional("call_id", default=""): SHORT_TEXT,
            vol.Required("destination"): URI_TEXT,
            vol.Optional("fallback_to_original"): cv.boolean,
            vol.Optional("fallback_destination"): URI_TEXT,
            vol.Optional("trunk_id"): IDENTIFIER_TEXT,
            vol.Optional("ringing_timeout"): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),
            vol.Optional("expected_state", default=""): IDENTIFIER_TEXT,
            vol.Optional("expected_sequence", default=0): SEQUENCE,
        },
        extra=vol.PREVENT_EXTRA,
    ), _inbound_fallback)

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
            vol.Optional("request_id"): DOCUMENT_REQUEST_ID,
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
                               vol.Required("recording_id"): MESSAGE_ID}, extra=vol.PREVENT_EXTRA),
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


def _register_contact_services(hass: HomeAssistant, handler_for: ActionHandlerFactory) -> None:
    phonebook_add_schema = vol.Schema(
        {
            vol.Required("name"): SHORT_TEXT,
            vol.Optional("type", default="contact"): vol.In(["contact", "automation", "media"]),
            vol.Optional("media_player"): cv.entity_id,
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
    phonebook_update_schema = vol.Schema(
        {
            vol.Required("contact"): IDENTIFIER_TEXT,
            vol.Optional("name"): SHORT_TEXT,
            vol.Optional("organization"): SHORT_TEXT,
            vol.Optional("email"): SHORT_TEXT,
            **{vol.Optional(route.value): IDENTIFIER_TEXT for route in PersonRoute if route is not PersonRoute.EXTENSION},
            vol.Optional("default_number"): IDENTIFIER_TEXT,
        },
        extra=vol.PREVENT_EXTRA,
    )
    phonebook_set_schema = vol.Schema(
        {vol.Required("roster_json"): ROSTER_JSON_TEXT}, extra=vol.PREVENT_EXTRA
    )

    hass.services.async_register(DOMAIN, "add_contact", handler_for("add_contact"), schema=phonebook_add_schema)
    hass.services.async_register(DOMAIN, "remove_contact", handler_for("remove_contact"), schema=phonebook_remove_schema)
    hass.services.async_register(DOMAIN, "update_contact", handler_for("update_contact"), schema=phonebook_update_schema)
    hass.services.async_register(
        DOMAIN,
        "find_contacts",
        handler_for("find_contacts"),
        schema=vol.Schema({vol.Required("query"): SHORT_TEXT}, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, "set_contacts", handler_for("set_contacts"), schema=phonebook_set_schema)
    hass.services.async_register(DOMAIN, "clear_contacts", handler_for("clear_contacts"))
    hass.services.async_register(
        DOMAIN,
        "export_phonebook",
        handler_for("export_phonebook"),
        schema=vol.Schema({vol.Optional("include_contacts"): cv.boolean}, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, "push_phonebook", handler_for("push_phonebook"))


def _register_account_services(hass: HomeAssistant, handler_for: ActionHandlerFactory) -> None:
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
    camera_selectors = {
        vol.Optional("call_id"): SHORT_TEXT,
        vol.Optional("expected_generation"): SEQUENCE,
        vol.Optional("media_client_id"): IDENTIFIER_TEXT,
    }
    set_send_video_schema = vol.Schema(
        {
            **phone_selector_fields,
            **camera_selectors,
            vol.Required("send_video"): cv.boolean,
        },
        extra=vol.PREVENT_EXTRA,
    )
    set_account_settings_schema = vol.Schema(
        {
            **phone_selector_fields,
            **camera_selectors,
            vol.Optional("person"): ACCOUNT_PERSON,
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
    sip_account_create_schema = vol.Schema(
        {
            vol.Required("username"): vol.All(cv.string, vol.Length(max=64)),
            vol.Optional("person"): ACCOUNT_PERSON,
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
        "set_account_settings",
        handler_for("set_account_settings"),
        schema=set_account_settings_schema,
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


async def async_register_services(hass: HomeAssistant, handlers: ServiceHandlers) -> None:
    async def reload_card_associations(call):
        """Re-read saved dashboards, including YAML, without reloading calls."""
        from homeassistant.exceptions import ServiceValidationError
        from ..runtime.entry import runtime_data

        await async_require_service_admin(hass, call)
        runtime = runtime_data(hass)
        if runtime is None or runtime.ha_bindings is None:
            raise ServiceValidationError("VoIP Stack account associations are not ready")
        await runtime.ha_bindings.async_reload()

    hass.services.async_register(
        DOMAIN, "reload_card_associations", reload_card_associations, schema=vol.Schema({})
    )
    handler_for = bind_service_handlers(hass, handlers)
    _register_queue_and_announcement_services(hass, handler_for)
    _register_phone_policy_and_mailbox_services(hass, handler_for)
    _register_call_services(hass, handler_for)
    _register_prompt_and_keypad_services(hass, handler_for)
    _register_call_control_services(hass, handler_for)
    _register_contact_services(hass, handler_for)
    _register_account_services(hass, handler_for)
