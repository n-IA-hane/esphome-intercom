# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Use the existing PBX application host for an authenticated live announcement."""

from ...pbx.call.causes import TerminalReason
from ...pbx.plan.directory import DirectoryService
from ...pbx.plan.plan import ApplicationResult
from ..configuration.duration_policy import resolve_service_timeout
from ..media.live_announcement import LiveAnnouncement, player_status
from ..media.local_application import rollback_application_preparation
from ..runtime.entry import require_runtime_data
from .application_host import attach_application_policy
from .paging import verified_paging_source


async def enter_media_application(hass, request, local_ip):
    if verified_paging_source(hass, request.source, session=request.session,
            local_source=request.participant, source_driver=request.source_driver) is None:
        return ApplicationResult.refused(TerminalReason.FORBIDDEN, "internal_caller_required")
    contact = request.decision.entry
    target = contact.service_identity(DirectoryService.MEDIA) if contact is not None else ""
    if not target:
        return ApplicationResult.refused(TerminalReason.NOT_FOUND)
    entity = "media_player." + target.removeprefix("media.")
    pages = require_runtime_data(hass).media_pages
    if entity in pages:
        return ApplicationResult.refused(TerminalReason.BUSY, "announcement_in_progress")
    refusal, _ = player_status(hass, entity)
    if refusal is not None:
        return ApplicationResult.refused(refusal, "media_player_unavailable")
    duration = resolve_service_timeout(hass, "announcement_timeout")
    application = attach_application_policy("media",
        lambda call: LiveAnnouncement(call, hass, entity, pages, duration),
        hass, request.session, request.source, contact, local_ip,
        previous=request.previous, local_source=request.participant, source_driver=request.source_driver,
        membership_change=request.membership_change)
    pages[entity] = application.policy
    try:
        application.start("media-announcement-call")
        if request.previous:
            await application.wait_answered()
            await request.previous.retire_for_route()
        return (ApplicationResult.accepted(application) if application.answered
                else ApplicationResult.deferred(application))
    except BaseException:
        await application.close("application_preparation_failed")
        rollback_application_preparation(application)
        raise
