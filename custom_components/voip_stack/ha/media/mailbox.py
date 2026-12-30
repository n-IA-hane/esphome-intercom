# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Call-owned voicemail archive, media references and mailbox removal."""

from ..runtime.entry import integration_services as _integration_services

from ...pbx.call.causes import TerminalReason


import asyncio
from urllib.parse import quote

from homeassistant.exceptions import ServiceValidationError

from ...core.media_archive import ArchiveError, MediaArchive
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from ..runtime.storage_paths import archive_path, media_directory
from ..configuration.account_records import phone_subentry_by_endpoint_id
from ..configuration.phone_config import update_phone_subentry
from ..runtime.entry import require_runtime_data
from ..configuration.entry import config_entry
from ..configuration.const import EVENT_VOICEMAIL_CHANGED

CONF_ESPHOME_MAILBOXES = "esphome_mailboxes"


async def get_archive(hass) -> MediaArchive:
    runtime = require_runtime_data(hass)
    owner = runtime.sip
    archive = _integration_services(hass).get("media_archive") if owner is not None else None
    # Publication follows load, but the first opener still holds this lock
    # while synchronizing repair quarantine. Once that finishes, a cached
    # lookup must not yield merely to other first-open waiters: call takeover
    # validates its revision across preparation, before retiring old SIP legs.
    if archive is not None and not runtime.archive_lock.locked():
        return archive
    async with runtime.archive_lock:
        owner = runtime.sip
        if owner is None:
            raise ServiceValidationError("VoIP Stack is not ready")
        archive = _integration_services(hass).get("media_archive")
        if archive is None:
            path = archive_path(hass)
            if path is None:
                raise ServiceValidationError("Configure a Home Assistant media directory before recording audio")
            from ..runtime.archive_quarantine import async_sync_archive_record_issues, quarantined_archive_records
            from ..configuration.entry import config_entry

            entry = config_entry(hass)
            archive = MediaArchive(path, hass.async_add_executor_job)
            await archive.load(keep=quarantined_archive_records(hass, entry))
            if runtime.sip is not owner or owner.phase.value != "active":
                await archive.close()
                raise ServiceValidationError("VoIP Stack stopped while opening the media archive")
            _integration_services(hass).adopt("media_archive", archive, closer=archive.close)
            await async_sync_archive_record_issues(hass, entry, archive.recovery_faults)
        return archive


def message_duration(message) -> float:
    """Include gaps between segments and preserve partial recordings."""
    return max((part["start"] + part["frames"] / part["sample_rate"]
                for part in message["segments"]), default=0.0)


def message_audio_reference(hass, archive, message):
    """Expose the existing message file through HA's existing media source."""
    media = media_directory(hass)
    if media is None or archive.root != archive_path(hass) or len(message["segments"]) != 1:
        raise ServiceValidationError("The message's media directory is unavailable")
    path = archive.segment_path(message["id"], message["mailbox_id"])
    return {"file_path": str(path), "media_source_id":
            f"media-source://media_source/{quote(media[0], safe='')}/{path.relative_to(archive.root.parent).as_posix()}"}


async def async_remove_mailbox(hass, endpoint_id):
    """Permanently remove one phone's mailbox after its applications release it."""
    runtime = require_runtime_data(hass)
    services = runtime.services
    key = f"mailbox-removal:{endpoint_id}"
    task = services.get(key)
    if task is None:
        # A removal commits disk, settings and the notification together. The
        # entry drains the same operation on unload or concurrent removal.
        entry = config_entry(hass)
        owner = phone_subentry_by_endpoint_id(entry, endpoint_id) if entry is not None else None
        task = create_deferred_task(_remove_mailbox(hass, runtime, endpoint_id,
            owner.subentry_id if owner is not None else None),
            name=f"voip-mailbox-remove-{endpoint_id}")
        try:
            services.adopt(key, task, closer=lambda: async_wait_for_cleanup(task))
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        task.add_done_callback(lambda completed: services.release(key, completed))
    try:
        await async_wait_for_cleanup(task)
    except (OSError, ArchiveError) as error:
        raise ServiceValidationError("The mailbox could not be deleted. Restore access to the media directory and try again.") from error


async def _remove_mailbox(hass, runtime, endpoint_id, expected_owner):
    from ...pbx.call.termination import TerminationIntent
    from ...apps.voicemail import VoicemailDeposit

    entry = config_entry(hass)

    def verify_owner():
        if require_runtime_data(hass) is not runtime:
            raise ServiceValidationError("VoIP Stack restarted during mailbox removal")
        current = phone_subentry_by_endpoint_id(entry, endpoint_id) if entry is not None else None
        if current is not None and current.subentry_id != expected_owner:
            raise ServiceValidationError("The mailbox now belongs to another account")
        return current

    verify_owner()
    owner = runtime.sip
    if owner is None:
        return
    barriers = []
    for session in tuple(owner.sessions.values()):
        application = owner.resource_for(session.call_id, "voicemail")
        if application is not None and application.policy.mailbox_id == endpoint_id:
            # A remote BYE may already own termination while its writer is
            # finishing. Mark every affected deposit before awaiting any one.
            if isinstance(application.policy, VoicemailDeposit):
                application.policy.removed = True
            barrier = owner.request_termination(session.call_id, TerminationIntent(TerminalReason.PHONE_REMOVED), generation=session.generation)
            if barrier is not None:
                barriers.append(barrier)
    if barriers:
        await asyncio.gather(*barriers)
    archive = runtime.services.get("media_archive")
    path = archive_path(hass)
    if archive is None and path is not None:
        verify_owner()
        archive = await get_archive(hass)
    if archive is not None:
        verify_owner()
        await archive.remove_mailbox(endpoint_id)
    if verify_owner() is not None:
        update_phone_subentry(hass, entry, endpoint_id, {"voicemail": {}})
    hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": endpoint_id, "removed": True})


async def async_remove_entry_mailboxes(hass, entry):
    """Remove this entry's mailboxes after normal integration shutdown."""
    from ..configuration.account_records import phone_endpoint_id, phone_subentries

    path = archive_path(hass)
    identities = {phone_endpoint_id(item) for item in phone_subentries(entry)}
    identities.update(entry.data.get(CONF_ESPHOME_MAILBOXES, {}))
    identities.discard("")
    if path is None or not identities:
        return

    async def remove():
        owner = getattr(getattr(entry, "runtime_data", None), "sip", None)
        if owner is not None:
            from ...apps.voicemail import VoicemailDeposit

            for _call_id, application in owner.resource_items("voicemail"):
                if isinstance(application.policy, VoicemailDeposit):
                    application.policy.removed = True
            await owner.shutdown()
        archive = MediaArchive(path, hass.async_add_executor_job)
        await archive.load()
        for identity in identities:
            await archive.remove_mailbox(identity)

    # HA owns permanent removal after the config entry has unloaded.
    await async_wait_for_cleanup(hass.async_create_task(remove(), "voip-mailboxes-remove-entry"))
