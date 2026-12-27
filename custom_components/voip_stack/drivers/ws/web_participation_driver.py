# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Permanent HA document leg driver over frame media and HA signaling."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal

from ...core.clock import sleep_until
from ...core.transactions import preserve
from ...pbx.bridge.participation import ParticipantDriver
from ...pbx.call.answer import AnswerCommitResult, claim_runtime_answer
from ...pbx.call.causes import TerminalReason
from ...pbx.call.leg_driver import DriverCapability
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from .frame_ports import document_audio_port

if TYPE_CHECKING:
    from ...pbx.call.media import MediaStreamOwner
    from ...pbx.call.media_capabilities import SourceMediaCapabilities
    from ...pbx.call.session import CallLeg, CallSession, SessionHandoff
    from ...pbx.runtime.registry import CallRegistry
    from .document_reparent import PreparedDocumentReparent
    from .frame_audio_port import FrameAudioPort
    from .hold import DocumentHold
    from .services import DocumentServices
    from .web_leg_retirement import WebLegRetirement
    from .browser_application_source import BrowserApplicationSource, PreparedBrowserApplication


# Allow a page reload or short transport interruption independently of the
# account's presence lease and the initial media preparation timeout.
AUDIO_RESUME_SECONDS = 5.0


class WebLegDriver(ParticipantDriver):
    capabilities = frozenset({DriverCapability.DOCUMENT_CONTROL, DriverCapability.ANSWER, DriverCapability.INDICATE,
        DriverCapability.APPLICATION, DriverCapability.VIDEO})

    def __init__(self, services: DocumentServices, registry: CallRegistry, session: CallSession, leg: CallLeg) -> None:
        super().__init__(registry, session, leg)
        self.services = services
        self._source: BrowserApplicationSource | None = None
        self.local_hold: DocumentHold | None = None

    def audio_attached(self) -> None:
        """Only an admitted replacement audio lease cancels this driver's deadline."""
        name = f"document-resume:{id(self)}"
        pending = self.registry.task_for(self.session.call_id, name)
        if pending is not None and self.session.release_task_name(name, pending):
            pending.cancel()

    def audio_detached(self, port: FrameAudioPort) -> None:
        """Retain the participant across a reload, including changes of application."""
        session, document = self.session, self.leg.media_client_id
        if not self.current() or port.document is not None or port.closed or port.quiesced:
            return
        clock = self.registry.clock
        deadline = clock.time() + AUDIO_RESUME_SECONDS

        async def expire():
            await sleep_until(deadline, clock=clock)
            if (self.session is not session or not self.current() or self.leg.media_client_id != document
                    or document_audio_port(self.leg) is not port or port.document is not None
                    or port.closed or port.quiesced):
                return
            # An unanswered candidate is still owned by Dial. The caller
            # and adopted participants use the same exit policy as SIP.
            if self.answered or session.participants.source_endpoint_id == self.endpoint_id:
                await self.report_termination(TerminationIntent(TerminalReason.MEDIA_ERROR,
                    initiator=TerminationInitiator.MEDIA, actor_endpoint_id=self.endpoint_id,
                    detail="browser_audio_disconnected"))

        session.create_task(expire(), name=f"document-resume:{id(self)}")

    @property
    def bound_source(self) -> BrowserApplicationSource | None:
        return self._source

    def bind_source(self, source: BrowserApplicationSource) -> None:
        self.require_current()
        if (source.session is not self.session or source.leg is not self.leg
                or source.call.caller_endpoint_id != self.endpoint_id
                or source.call.caller_media_owner_id != self.leg.media_client_id):
            raise RuntimeError("The web source belongs to a different participation")
        preserve(self, "_source")
        self._source = source

    def restore_document_source(self, previous: BrowserApplicationSource | None, *,
                                withdrawn_descriptor: object) -> None:
        """Retire only the source bound to the exact withdrawn descriptor."""
        self.require_current()
        if self._source is None or self._source.media is not withdrawn_descriptor:
            return
        if previous is not None and (previous.session is not self.session or previous.leg is not self.leg):
            raise RuntimeError("The predecessor belongs to a different participation")
        preserve(self, "_source")
        self._source = previous

    def bind_media(self, kind: Literal["audio", "video"], stream: MediaStreamOwner) -> None:
        """Publish accepted frame facts in the same port admission transaction."""
        self.require_current()
        if kind == "audio":
            if document_audio_port(self.leg) is not stream:
                raise ValueError("The document driver cannot bind another audio port")
            from .hold import adopt_document_media

            adopt_document_media(self)

    def reparent(self, session: CallSession) -> None:
        super().reparent(session)
        if self._source is not None:
            self._source.reparent(session)

    def document_source(self) -> BrowserApplicationSource:
        """Resolve the admitted source on this exact driver; allocate no new grant."""
        self.require_current()
        if self._source is None:
            from .browser_application_source import BrowserApplicationSource
            return BrowserApplicationSource.from_leg(self)
        self._source.validate_application_source()
        return self._source

    async def acquire_source(self) -> BrowserApplicationSource:
        return self.document_source()

    def media_source(self) -> BrowserApplicationSource:
        if self._source is None:
            raise RuntimeError("The web participation has not acquired its document")
        return self._source

    @property
    def media_capabilities(self) -> SourceMediaCapabilities:
        return self.media_source().media_capabilities

    @property
    def advertise_address(self) -> str:
        return ""

    def application_context(self) -> dict[str, BrowserApplicationSource | WebLegDriver]:
        return {"local_source": self.media_source(), "source_driver": self}

    def prepare_reparent(self, target_session: CallSession) -> PreparedDocumentReparent:
        from .document_reparent import PreparedDocumentReparent
        return PreparedDocumentReparent(self, target_session)

    def prepare_retirement(self, *, transaction: asyncio.Future[object] | None = None) -> WebLegRetirement:
        from .web_leg_retirement import WebLegRetirement
        return WebLegRetirement(self)

    def preserve_membership(self, handoff: SessionHandoff) -> None:
        self.media_source().preserve_handoff(handoff)

    def publish_route_source(self) -> None:
        """Select this document as the current application source."""
        self.require_current()
        source = self.media_source()
        previous = self.registry.resource_for(self.session.call_id, "browser_source")
        if previous is not source:
            if previous is not None:
                self.registry.release_resource(self.session.call_id,
                    f"browser_source:{self.session.call_id}", value=previous)
            self.registry.own_resource(self.session.call_id,
                f"browser_source:{self.session.call_id}", source, None,
                generation=self.session.generation)

    def publish_membership(self) -> None:
        self.publish_route_source()
        self.registry.set_pending_invite(self.session.call_id, self.media_source().invite)

    def activate_membership(self) -> None:
        if self.current():
            self.media_source().connected(self.session.callee, self.session.route_kind)

    async def prepare_application(self, on_complete: Callable[[TerminationIntent], Awaitable[None]], *,
                                  validate_source: Callable[[], object] | None = None,
                                  caller: str | None = None) -> PreparedBrowserApplication:
        source = await self.acquire_source()
        if validate_source is not None:
            validate_source()
        prepared = await source.prepare_application(on_complete, caller=caller)
        try:
            self.require_current()
            if validate_source is not None:
                validate_source()
        except BaseException:
            await prepared.rollback()
            raise
        return prepared

    async def prepare_answer(self) -> None:
        await self.document_source().prepare_answer()
        self.require_current()

    async def answer(self, *, connected_party: str, route_kind: str,
                     owner: str | None = None, media: object | None = None) -> AnswerCommitResult:
        from ...pbx.call.observations import CallState

        self.require_current()
        source = self.media_source()

        def claim() -> bool:
            if not claim_runtime_answer(self.registry, self.session,
                owner=route_kind if owner is None else owner, caller=source.invite.caller, callee=connected_party,
                route_kind=route_kind, endpoint_id=self.endpoint_id,
                source_endpoint_id=self.endpoint_id,
                media_client_id=self.leg.media_client_id):
                return False
            self.registry.observe_leg(self.session.call_id, self.leg,
                role=self.leg.role, endpoint_id=self.endpoint_id,
                state=CallState.IN_CALL, generation=self.session.generation)
            return True

        with self.session.mutation_transaction():
            if not (claim() if self.session.answer_committed
                    else self.session.claim_answer(self.session.token, claim)):
                raise RuntimeError("The document lost its answer claim")
            source.connected(connected_party, route_kind)
            self.registry.update_media(self.session.call_id, provisional=True,
                final_response_sent=True)
        return AnswerCommitResult(True, False)

    async def indicate(self, indication: Literal["ringing", "forwarded", "queued", "progress"], *,
                       media: object | None = None) -> bool:
        from ...pbx.call.observations import CallState

        self.require_current()
        if indication not in {"ringing", "forwarded", "queued", "progress"}:
            raise ValueError("Unsupported document progress indication")
        if indication == "ringing" and not self.answered:
            self.registry.observe_leg(self.session.call_id, self.leg,
                role=self.leg.role, endpoint_id=self.endpoint_id,
                state=CallState.REMOTE_RINGING, generation=self.session.generation)
        else:
            self.session.state_changed()
        return True

    async def send_dtmf(self, digit: str, *, duration_ms: int) -> bool:
        self.require_current()
        # Document input reaches the current media consumer. The browser has
        # no remote-keypad output protocol or tone renderer to acknowledge.
        return False
