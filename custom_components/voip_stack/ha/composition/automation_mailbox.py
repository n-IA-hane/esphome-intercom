"""Deposit an outgoing automation's own announcements in the selected mailbox."""

from __future__ import annotations

from contextlib import aclosing
from dataclasses import dataclass

from homeassistant.exceptions import ServiceValidationError

from ...apps.voicemail import DepositSettings, VoicemailDeposit
from ...core.audio_format import LOCAL_PCM_FORMAT
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.answer import claim_runtime_answer
from ...pbx.call.causes import TerminalReason
from ...pbx.call.session import CleanupStage
from ...pbx.call.termination import TerminationIntent
from ...pbx.plan.directory import MailboxMode
from ..automation.automation_call import AutomationCall
from ..configuration.duration_policy import resolve_service_timeout
from ..media.mailbox import get_archive
from ..runtime.entry import endpoint_directory
from ..services.mailbox_services import MailboxServices
from .voicemail import _validated_application_settings


@dataclass(slots=True)
class MailboxOutput:
    """The ordinary voicemail writer is also visible to mailbox removal."""
    policy: VoicemailDeposit

    async def close(self, reason):
        self.policy.stopping(reason)
        await self.policy.close()


class OutgoingAnnouncement(AutomationCall):
    """Keep the original controller when a mailbox answers instead of a phone."""

    deposit: VoicemailDeposit | None = None

    async def open_mailbox(self, decision):
        target = decision.entry.mailbox if decision.entry else None
        if target is None or target.mode is not MailboxMode.DEPOSIT:
            raise ServiceValidationError("Select an enabled voicemail destination")
        hass, session = self.hass, self.session
        endpoint = endpoint_directory(hass).get(target.endpoint_id)
        _validated_application_settings(hass, endpoint, target.mode)
        archive = await get_archive(hass)
        self.require_current()
        if endpoint_directory(hass).get(target.endpoint_id) is not endpoint:
            raise ServiceValidationError("The mailbox owner changed during admission")
        settings = _validated_application_settings(hass, endpoint, target.mode)
        call = self.policy.call
        services = MailboxServices(hass, archive, {}, generation=session.generation, party=session.caller)
        deposit = VoicemailDeposit(call, services, target.endpoint_id,
            DepositSettings(settings["max_seconds"], resolve_service_timeout(hass, "voicemail_greeting_timeout"),
                account_name=endpoint.name),
            recorded_caller=session.caller, caller_number=self.contact.extension,
            caller_name=session.caller, caller_origin=session.routing_origin.ingress)
        output = MailboxOutput(deposit)
        session.add_resource(f"voicemail:{session.call_id}", output, output.close, stage=CleanupStage.RESERVATION)
        writer = await call.spawn(deposit.open_writer(), name="voicemail-writer")
        call.require_current()
        if not session.claim_answer(session.token, lambda: claim_runtime_answer(
                session.state_runtime, session, owner=self.owner, caller=session.caller,
                callee=endpoint.name, route_kind="voicemail", dest_endpoint_id="")):
            raise ServiceValidationError("The mailbox can no longer accept this call")
        self.deposit = deposit
        self.answered = True
        session.record_activity(CallActivityKind.VOICEMAIL_RECORDING, activity_account=target.endpoint_id)

        async def monitor():
            try:
                await call.wait_operation(call.spawn(writer.failed.wait(), name="voicemail-writer-failure"),
                    timeout=settings["max_seconds"] or None)
            except TimeoutError:
                call.finish(TerminationIntent(TerminalReason.COMPLETED, detail="voicemail_complete"))
            else:
                call.finish(TerminationIntent(TerminalReason.APPLICATION_FAILED, detail="voicemail_unavailable"))

        call.spawn(monitor(), name="voicemail-limit")

    async def _play_announcement(self, call, stream_factory):
        if self.deposit is None:
            return await super()._play_announcement(call, stream_factory)
        writer = self.deposit.writer

        async def record():
            fmt = LOCAL_PCM_FORMAT
            pending = bytearray()
            async with aclosing(stream_factory()) as chunks:
                async for chunk in chunks:
                    pending.extend(chunk)
                    while len(pending) >= fmt.nominal_frame_bytes:
                        self.require_current()
                        if not writer.offer(bytes(pending[:fmt.nominal_frame_bytes]), fmt):
                            raise ServiceValidationError("The voicemail recording stopped accepting audio")
                        del pending[:fmt.nominal_frame_bytes]
                        await self.policy.call.delay(fmt.frame_ms / 1000)
                if pending and not writer.offer(bytes(pending), fmt):
                    raise ServiceValidationError("The voicemail recording stopped accepting audio")

        await self.run_operation(call, record,
            timeout=resolve_service_timeout(self.hass, "media_timeout", call.data.get("timeout")))
