# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Constants for VoIP Stack integration."""

from ...core.legacy_identifiers import (
    LEGACY_INITIAL_ACCOUNT_CONFERENCE_GROUP_KEY as LEGACY_INITIAL_ACCOUNT_CONFERENCE_GROUP_KEY,
    LEGACY_INITIAL_ACCOUNT_CONFERENCE_RING_KEY as LEGACY_INITIAL_ACCOUNT_CONFERENCE_RING_KEY,
    LEGACY_INITIAL_ACCOUNT_DEVICE_ID as LEGACY_INITIAL_ACCOUNT_DEVICE_ID,
    LEGACY_INITIAL_ACCOUNT_DND_KEY as LEGACY_INITIAL_ACCOUNT_DND_KEY,
    LEGACY_INITIAL_ACCOUNT_EXTENSION_KEY as LEGACY_INITIAL_ACCOUNT_EXTENSION_KEY,
    LEGACY_INITIAL_ACCOUNT_RING_GROUP_KEY as LEGACY_INITIAL_ACCOUNT_RING_GROUP_KEY,
)

from ..runtime.version import INTEGRATION_VERSION as INTEGRATION_VERSION

from ...core.media.ports import DEFAULT_RTP_PORT
from ...pbx.plan.trunk_policy import CONF_TRUNK_INBOUND_DEFAULT_TARGET as CONF_TRUNK_INBOUND_DEFAULT_TARGET

from .. import DOMAIN as DOMAIN

VOIP_STACK_RTP_PORT = DEFAULT_RTP_PORT
EVENT_SIP_MESSAGE = f"{DOMAIN}_sip_message"
EVENT_SIP_PRESENCE = f"{DOMAIN}_sip_presence"
SIP_CALL_ENDED_EVENT = "voip_stack.call_ended"
PARKING_CHANGED = "voip_stack.parking_changed"
EVENT_VOICEMAIL_RECEIVED = "voip_stack_voicemail_received"
EVENT_VOICEMAIL_TRANSCRIBED = "voip_stack_voicemail_transcribed"
EVENT_VOICEMAIL_CHANGED = "voip_stack_voicemail_changed"
EVENT_QUEUE_CHANGED = "voip_stack.queue_changed"
ESP_LINES_UPDATED = f"{DOMAIN}_esphome_lines_updated"
QUEUE_EVENT = "voip_stack.queue_event"
CONF_VOICEMAIL_STT_ENTITY_ID = "voicemail_stt_entity_id"
CONF_VOICEMAIL_STT_LANGUAGE = "voicemail_stt_language"
CONF_ASSIST_INTENTS = "assist_intents"
CONF_ASSIST_ENDPOINT_ENABLED = "assist_endpoint_enabled"
CONF_ASSIST_EXTENSION = "assist_extension"
CONF_ASSIST_PIPELINE = "assist_pipeline"
CONF_ASSIST_ADVANCED_CALL_CONTEXT = "assist_advanced_call_context"
CONF_DEBUG_MODE = "debug_mode"
CONF_MEDIA_CAPTURE = "media_capture"
CONF_PREFERRED_PHONE_DEVICE_ID = "preferred_phone_device_id"
CONF_INITIAL_PHONE_CREATED = "initial_phone_created"
# Keep the persisted key stable for configured entries created before the SIP
# video profile graduated from preview status.
CONF_SIP_VIDEO = "experimental_sip_video"
CONF_VIDEO_TRANSCODING = "video_transcoding_enabled"
CONF_VIDEO_CAMERA_SEND = "video_camera_send_enabled"
CONF_REGISTRAR_ENABLED = "sip_registrar_enabled"
CONF_SIP_ACCOUNTS = "sip_accounts"
CONF_PHONEBOOK_CONTACTS = "phonebook_contacts"
CONF_TRUNK_ENABLED = "trunk_enabled"
CONF_TRUNK_TRANSPORT = "trunk_transport"
CONF_TRUNK_SERVER = "trunk_server"
CONF_TRUNK_PORT = "trunk_port"
CONF_TRUNK_LOCAL_PORT = "trunk_local_port"
CONF_TRUNK_DOMAIN = "trunk_domain"
CONF_TRUNK_USERNAME = "trunk_username"
CONF_TRUNK_AUTH_USERNAME = "trunk_auth_username"
CONF_TRUNK_PASSWORD = "trunk_password"
CONF_TRUNK_EXPIRES = "trunk_register_expires"
CONF_TRUNK_OUTBOUND_PROXY = "trunk_outbound_proxy"
CONF_TRUNK_INBOUND_MODE = "trunk_inbound_mode"
CONF_AUTOMATION_ROUTING_ENABLED = "automation_routing_enabled"
CONF_TRUNK_DTMF_ENABLED = "trunk_dtmf_enabled"
CONF_TRUNK_DTMF_TIMEOUT_MS = "trunk_dtmf_timeout_ms"
CONF_TRUNK_DTMF_TERMINATOR = "trunk_dtmf_terminator"
TRUNK_INBOUND_MODE_DIRECT = "direct"
TRUNK_INBOUND_MODE_DTMF = "dtmf"

# Frontend URL base for serving the Lovelace card
URL_BASE = "/voip-stack"
INITIAL_ACCOUNT_CALL_STATE_ENTITY_ID = "sensor.voip_stack_call_state"

VOIP_STACK_SIP_PORT = 5060

CONF_TRUNK_REGISTER = "trunk_register"
CONF_TRUNK_ALLOWED_IPS = "trunk_allowed_ips"

# Native Home Assistant events shared by call owners and protocol adapters.
CALL_EVENT = "voip_stack.call_event"
ACCOUNT_STATE_EVENT = "voip_stack.account_state"
SIP_CALL_STATE_EVENT = "voip_stack.call_state"
SIP_INCOMING_CALL_EVENT = "voip_stack.incoming_call"
SIP_ROUTE_REQUEST_EVENT = "voip_stack.route_request"
SIP_DTMF_EVENT = "voip_stack.dtmf"

# Dialog subscription leases are separate from SIP registration availability.
CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES = "max_dialog_subscription_expires"
DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES = 60
