# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Browser paging through the existing call and WebSocket owners."""

from __future__ import annotations

from ...pbx.call.phases import LegKind
from ...drivers.ws.participants import bind_document_controller


import asyncio
from dataclasses import dataclass
from typing import Protocol

from homeassistant.core import HomeAssistant

from ...drivers.ws.browser_playback import BrowserPlayback
from ...drivers.ws.paging import BrowserPagingMedia
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.call.session import CallLeg, CallSession, CleanupStage
from ...pbx.dial.dial_attempt import DialAttempt
from ..runtime.entry import require_runtime_data


class PagingDocuments(Protocol):
    """The admitted Dial and the document outputs in its paging application."""

    hass: HomeAssistant
    session: CallSession
    endpoint_id: str
    two_way: bool
    outputs: dict[str, PreparedPagingOutput]
    dial_attempt: DialAttempt | None

    def require_current(self) -> None: ...

    def output_for(self, document_id: str) -> PreparedPagingOutput | None: ...

    def adopt_output(self, output: PreparedPagingOutput) -> None: ...


@dataclass(slots=True)
class PreparedPagingOutput:
    """One exact document's reversible playback attachment."""

    application: PagingDocuments
    candidate: object
    participant: CallLeg
    media: BrowserPagingMedia
    playback: BrowserPlayback
    descriptor: dict
    operation: object
    controller_grant: object
    committed: bool = False
    retired: bool = False
    _close_task: object = None

    @property
    def document_id(self):
        return self.candidate.media_client_id

    @property
    def resource_name(self):
        return (f"softphone_media_document:{self.candidate.endpoint_id}:"
            f"{self.document_id}:{self.application.session.call_id}")

    def validate(self):
        application = self.application
        application.require_current()
        session, registry = application.session, call_registry(application.hass)
        self.operation.require_current()
        if (self.retired or self.committed
                or session.artifacts.dial_attempt is not application.dial_attempt
                or application.outputs.get(self.document_id) is not self
                or session.legs.get(self.participant.leg_id) is not self.participant
                or self.participant.media_client_id != self.document_id
                or registry.resource_for(session.call_id,
                    f"softphone_media_document:{application.endpoint_id}:{self.document_id}") is not self.descriptor
                or not application.dial_attempt.offers.current(self.candidate)):
            raise RuntimeError("The paging document preparation changed")

    def commit(self):
        self.validate()
        self.application.adopt_output(self)
        return self.media

    async def rollback(self):
        if not self.committed:
            await self.close("paging_offer_withdrawn")

    async def close(self, reason="paging_output_ended"):
        from ...core.task_cleanup import async_wait_for_cleanup

        if self._close_task is None:
            self._close_task = self.application.session.create_cleanup_task(
                self._close(reason), name=f"paging-output-retire:{self.participant.leg_id}")
        await async_wait_for_cleanup(self._close_task)

    async def _close(self, reason):
        self.retired = True
        from ...drivers.ws.browser_playback import BROWSER_MEDIA_START_TIMEOUT

        application, participant = self.application, self.participant
        session, registry = application.session, call_registry(application.hass)
        runtime = require_runtime_data(application.hass)
        key = f"{application.endpoint_id}|{session.call_id}|{self.document_id}"
        owner = runtime.media.owners_for("audio").get(key)
        # Capture before waking READY: a reconnect cannot become this output's drain target.
        await self.playback.close(reason)
        try:
            if owner is not None and not await runtime.media.retire_owner(
                    "audio", key, owner, timeout=BROWSER_MEDIA_START_TIMEOUT):
                raise ConnectionError("The paging document media owner did not release")
        finally:
            # A socket that failed to acknowledge revocation cannot retain the
            # attachment or its grant. These are the captured output resources,
            # never a descriptor installed by a later call/document owner.
            try:
                await self.media.stop(reason)
            finally:
                if application.outputs.get(self.document_id) is self:
                    application.outputs.pop(self.document_id)
                if registry.get_session(session.call_id) is session and session.live:
                    if session.legs.get(participant.leg_id) is participant and not participant.closed:
                        await registry.close_leg(session.call_id, participant, reason=reason)
                    if session.live:
                        with registry.state_operation():
                            registry.restore_document_controller(self.controller_grant)
                            registry.release_resource(session.call_id, self.resource_name, value=self.descriptor)
                            registry.release_resource(session.call_id,
                                f"paging_output:{participant.leg_id}:{session.call_id}", value=self)
                            if session.legs.get(participant.leg_id) is participant and participant.closed:
                                registry.remove_leg(session.call_id, participant.leg_id)
                            session.state_changed()


async def prepare_browser_paging_output(application, candidate, _choice):
    """The driver publishes one document grant before waiting for its READY."""
    from ...drivers.ws.browser_playback import BROWSER_MEDIA_START_TIMEOUT
    from ...pbx.call.session import SessionHandoff
    from ...core.transactions import on_rollback

    application.require_current()
    session, registry = application.session, call_registry(application.hass)
    dial = application.dial_attempt
    if dial is None or not dial.accepting or not dial.offers.current(candidate):
        raise RuntimeError("The paging document is no longer available")
    if application.output_for(candidate.media_client_id) is not None:
        raise RuntimeError("This document already has a paging output")
    playback = BrowserPlayback()
    media = BrowserPagingMedia(playback, two_way=application.two_way)
    leg_id = candidate.candidate_id
    with SessionHandoff(registry, session):
        registry.observe_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role='browser_phone',
            endpoint_id=candidate.endpoint_id, state="connecting", generation=session.generation,
            selection=candidate.selection)
        participant = session.legs[leg_id]
        participant.media_client_id = candidate.media_client_id
        controller_grant = bind_document_controller(registry, session.call_id, leg_id=leg_id,
            document_id=candidate.media_client_id, user_id=candidate.presence_record.user_id)
        descriptor = {"endpoint_id": candidate.endpoint_id,
            "media_client_id": candidate.media_client_id, "leg_id": leg_id,
            "application_playback": media, "browser_playback": playback,
            "media_transport": "websocket", "document_scoped": True,
            "audio_direction": media.direction, "video_direction": "inactive"}
        output = PreparedPagingOutput(application, candidate, participant, media, playback,
            descriptor, dial.operation, controller_grant)
        application.outputs[candidate.media_client_id] = output
        def undo_output():
            if application.outputs.get(candidate.media_client_id) is output:
                application.outputs.pop(candidate.media_client_id)
        on_rollback(undo_output)
        registry.own_resource(session.call_id, output.resource_name, descriptor, None,
            generation=session.generation)
        registry.own_resource(session.call_id, f"paging_output:{leg_id}:{session.call_id}",
            output, output.close, stage=CleanupStage.MEDIA, generation=session.generation)
        session.state_changed()
    try:
        dial.offers.bind_participant(candidate, participant, controller_grant.grant)
        async with asyncio.timeout(BROWSER_MEDIA_START_TIMEOUT):
            await media.while_open(playback.wait_ready(fail_on_detach=True))
        output.validate()
        return output
    except BaseException:
        await output.rollback()
        raise
