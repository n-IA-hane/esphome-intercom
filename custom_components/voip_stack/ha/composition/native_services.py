# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose native Home Assistant actions from their existing command handlers."""

from functools import partial

from homeassistant.core import HomeAssistant

from ..runtime.phonebook import async_refresh_directory
from ..services.service_handlers import PHONE_COMMANDS


async def register_native_services(hass: HomeAssistant) -> None:
    """Register HA services for SIP phone control."""
    from ..services.account_services import build_account_service_handlers
    from ..services.contact_services import build_contact_service_handlers
    from ..services.phonebook_services import build_phonebook_service_handlers
    from ..services.services import async_register_services

    account_handlers = build_account_service_handlers(async_refresh_directory)
    phonebook_handlers = {**build_phonebook_service_handlers(async_refresh_directory),
                          **build_contact_service_handlers(async_refresh_directory)}
    from ..automation.automation_call import async_play_media, async_tts_say, async_wait_for_dtmf, async_wait_unanswered
    from ..automation.question import async_ask_question
    from ..automation.dtmf_action import async_send_dtmf
    from ..services.external_call_access import async_set_external_call_access
    from ..services.messaging import async_send_message
    from ..services.mailbox_commands import async_set_voicemail_settings
    from .voicemail import async_send_to_voicemail
    from ..services.mailbox_commands import async_transcribe_voicemail, async_get_voicemail
    from ..services.browser_hold import async_set_hold
    from ..services.parking import async_park_call
    from .parking import park_call
    from ..services.phone_state import async_get_phone_state
    from ..services.pickup import async_pickup_call
    from ..services.call_recording import async_start_recording, async_stop_recording, async_get_recording, async_delete_recording
    from ..services.group_membership_commands import async_set_phone_queues, async_set_phone_memberships_service
    from ..services.queue import async_set_queue_agent_state, async_get_queue_state, async_configure_queue
    from ..services.queue import async_get_queue_activity_service, async_get_queue_metrics_service
    from ..services.paging import async_announce, async_stop_announcement

    await async_register_services(
        hass,
        {
            **PHONE_COMMANDS,
            **phonebook_handlers,
            "set_external_call_access": async_set_external_call_access,
            "send_message": async_send_message,
            "set_voicemail_settings": async_set_voicemail_settings,
            "send_to_voicemail": async_send_to_voicemail,
            "transcribe_voicemail": async_transcribe_voicemail,
            "get_voicemail": async_get_voicemail,
            "tts_say": async_tts_say,
            "ask_question": async_ask_question,
            "play_media": async_play_media,
            "wait_for_dtmf": async_wait_for_dtmf,
            "send_dtmf": async_send_dtmf,
            "wait_unanswered": async_wait_unanswered,
            "hold": async_set_hold,
            "resume": async_set_hold,
            "park": partial(async_park_call, deposit=park_call),
            "get_phone_state": async_get_phone_state,
            "set_phone_queues": async_set_phone_queues,
            "set_phone_memberships": async_set_phone_memberships_service,
            "set_queue_agent_state": async_set_queue_agent_state,
            "get_queue_state": async_get_queue_state,
            "get_queue_activity": async_get_queue_activity_service,
            "get_queue_metrics": async_get_queue_metrics_service,
            "configure_queue": async_configure_queue,
            "announce": async_announce,
            "stop_announcement": async_stop_announcement,
            "pickup": async_pickup_call,
            "start_recording": async_start_recording,
            "stop_recording": async_stop_recording,
            "get_recording": async_get_recording,
            "delete_recording": async_delete_recording,
            **account_handlers,
        },
    )
