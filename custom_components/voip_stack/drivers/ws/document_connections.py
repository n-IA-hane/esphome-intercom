# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare document media before a Dial offer may commit its participation.

The account/document grant, permanent frame port and READY descriptor have one
owner. Preparation leaves the current conversation attached; the winning Dial
commits its replacement without yielding and retires only captured resources.
"""

from __future__ import annotations

from .frame_ports import bind_document_audio, document_audio_port


from .participants import bind_document_controller, find_document_participant


import asyncio
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import TYPE_CHECKING

from .web_participation_driver import WebLegDriver

if TYPE_CHECKING:
    from .browser_application_source import BrowserApplicationSource
    from .dial import FrameReceiver
    from ...pbx.call.route_selection import DestinationSelection
    from ...pbx.account.browser_documents import BrowserDocument, BrowserDocuments
    from ...pbx.call.facts import CallDocumentControllerBinding
    from ...pbx.call.media import MediaLeg
    from ...pbx.call.observations import CallState
    from ...pbx.call.session import CallLeg, CallSession, CallToken
    from ...pbx.dial.dial_attempt import DialAttempt
    from ...pbx.dial.participations import CommittedParticipants
    from ...pbx.call.operations import CallOperation
    from ...pbx.runtime.registry import CallRegistry

from .browser_playback import BrowserPlayback, BROWSER_MEDIA_START_TIMEOUT
from ...pbx.call.activity import CallActivityKind
from ...core.audio_format import BROWSER_CAPTURE_FORMAT, BROWSER_PLAYBACK_FORMAT
from ...core.transactions import after_commit, on_rollback, preserve
from ...pbx.call.session import CleanupStage, SessionHandoff
from ...pbx.call.phases import LegKind, LegPhase
from ...pbx.call.causes import TerminalReason
from .frame_audio_port import FrameAudioPort


@dataclass(frozen=True, slots=True)
class DocumentAdmission:
    """The exact pending operation, independently of call generation."""

    session: CallSession
    attempt: DialAttempt
    operation: CallOperation

    @classmethod
    def capture(cls, session: CallSession, *, required: bool = False) -> DocumentAdmission | None:
        attempt = session.artifacts.dial_attempt
        if attempt is None:
            if required:
                raise RuntimeError("The document offer has no admitted Dial")
            return None
        result = cls(session, attempt, attempt.operation)
        result.validate()
        return result

    def validate(self) -> None:
        if self.session.artifacts.dial_attempt is not self.attempt:
            raise RuntimeError("The document's Dial has been replaced")
        self.operation.require_current()


@dataclass(slots=True)
class PreparedDocumentEndpoint:
    """A reversible grant and descriptor on one permanent document leg."""

    document_current: Callable[[BrowserDocument], bool]
    registry: CallRegistry
    session: CallSession
    token: CallToken
    leg: CallLeg
    audio: FrameAudioPort
    media_owner: MediaLeg
    descriptor: dict[str, object]
    playback: BrowserPlayback
    presence: BrowserDocument | FrameReceiver
    admission: DocumentAdmission | None
    controller_binding: CallDocumentControllerBinding
    previous_descriptor: dict[str, object] | None
    previous_playback: BrowserPlayback | None
    previous_document: str
    previous_media_owner: str
    previous_leg_state: tuple[CallState, LegPhase, str, str] | None
    previous_driver_source: BrowserApplicationSource | None
    created_leg: bool
    created_audio: bool
    created_claim: bool
    created_playback: bool
    committed: bool = False
    retired: bool = False
    _restored_controller_binding: CallDocumentControllerBinding | None = field(default=None, init=False, repr=False)

    @property
    def descriptor_name(self):
        return f"softphone_media_endpoint:{self.leg.endpoint_id}:{self.session.call_id}"

    @property
    def playback_name(self):
        return f"document_playback:{self.leg.endpoint_id}:{self.session.call_id}"

    def validate(self, *, check_admission=True):
        session, registry, leg = self.session, self.registry, self.leg
        if check_admission and self.admission is not None:
            self.admission.validate()
        if (self.retired or self.committed
                or registry.get_session(session.call_id) is not session
                or not session.owns(self.token)
                or session.legs.get(leg.leg_id) is not leg
                or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or document_audio_port(leg) is not self.audio
                or registry.get_leg_media(session.call_id, leg.leg_id) is not self.media_owner
                or self.media_owner.audio is not self.audio
                or leg.media_client_id != self.descriptor["media_client_id"]
                or session.media_owner_for(leg.endpoint_id) != leg.media_client_id
                or session.controllers.document_grant_for(leg.leg_id) is not self.controller_binding.grant
                or registry.resource_for(session.call_id,
                    f"softphone_media_endpoint:{leg.endpoint_id}") is not self.descriptor
                or not self._contact_current()):
            raise RuntimeError("The prepared document participation changed")
        self.audio.validate_binding()

    def _contact_current(self):
        from ...pbx.account.browser_documents import BrowserDocument
        if isinstance(self.presence, BrowserDocument):
            return self.document_current(self.presence)
        return self.presence.current()

    async def wait_ready(self):
        from ...pbx.account.browser_documents import BrowserDocument
        self.validate()
        # A receiver negotiated in-process has its own connection deadline.
        # The enclosing Dial still cancels it when its ringing budget expires.
        browser = isinstance(self.presence, BrowserDocument)
        if not browser:
            self.presence.attach(self)
        async with asyncio.timeout(BROWSER_MEDIA_START_TIMEOUT if browser else None):
            await self.playback.wait_ready(fail_on_detach=True)
        self.validate()

    def adopt(self) -> None:
        self.validate()
        preserve(self, "committed")
        self.committed = True

    def adopt_committed(self, receipt):
        """Accept the exact application receipt after it superseded Dial control."""
        receipt.require_current()
        self.validate(check_admission=False)
        # A PCM application owns the consumer, while a room owns the port directly.
        direct = receipt.media is self.audio and getattr(receipt.application, "driver", None) is self.leg.driver
        consumer = (getattr(receipt.application, "source_driver", None) is self.leg.driver
            and getattr(receipt.media, "audio_leg", None) is self.audio
            and self.audio.attachment is not None and self.audio.attachment.current
            and self.audio.attachment.owner is receipt.media)
        if (receipt.session is not self.session or self.leg.driver is None or not (direct or consumer)
                or self.leg.driver.session is not self.session
                or self.leg.driver.leg is not self.leg):
            raise RuntimeError("The application did not adopt this prepared document")
        self.publish_controller(check_admission=False)
        preserve(self, "committed")
        self.committed = True

        def undo():
            if (self.committed and not self.retired
                    and self.session.legs.get(self.leg.leg_id) is self.leg
                    and document_audio_port(self.leg) is self.audio
                    and self.session.controllers.document_grant_for(self.leg.leg_id) is self.controller_binding.grant
                    and self.registry.resource_for(self.session.call_id,
                        f"softphone_media_endpoint:{self.leg.endpoint_id}") is self.descriptor):
                self.committed = False
        return undo

    def adopt_connection(self, receipt: CommittedParticipants):
        """Adopt a generic topology receipt, independent of the retired Dial."""
        receipt.require_current()
        self.validate(check_admission=False)
        if (receipt.session is not self.session
                or not any(leg is self.leg for leg in receipt.participants)
                or not any(attachment is self.audio.attachment for attachment in receipt.attachments)
                or self.leg.driver is None or self.leg.driver.session is not self.session
                or self.leg.driver.leg is not self.leg):
            raise RuntimeError("The topology did not adopt this prepared document")
        self.publish_controller(check_admission=False)
        preserve(self, "committed")
        self.committed = True

        def undo():
            if (self.committed and not self.retired
                    and self.session.legs.get(self.leg.leg_id) is self.leg
                    and document_audio_port(self.leg) is self.audio
                    and self.session.controllers.document_grant_for(self.leg.leg_id) is self.controller_binding.grant
                    and self.registry.resource_for(self.session.call_id,
                        f"softphone_media_endpoint:{self.leg.endpoint_id}") is self.descriptor):
                self.committed = False
        return undo

    def publish_controller(self, *, check_admission=True):
        """Commit ordinary sticky account control with the winning topology."""
        self.validate(check_admission=check_admission)
        session, registry = self.session, self.registry
        source_id = session.participants.source_endpoint_id
        if source_id and source_id != self.leg.endpoint_id and not session.controllers.scoped:
            registry.scope_controllers_by_endpoint(session.call_id, source_id)
        registry.bind_controller(session.call_id, endpoint_id=self.leg.endpoint_id,
            user_id=self.presence.user_id)

    def controller_rollback_current(self, grant):
        """Recognize only this preparation's committed controller restoration."""
        binding, admission = self._restored_controller_binding, self.admission
        session, leg = self.session, self.leg
        return bool(binding is not None and binding is self.controller_binding
            and binding.session is session and binding.grant is grant
            and binding.grant.leg is leg and self.retired and not self.committed
            and admission is not None and admission.session is session
            and session.artifacts.dial_attempt is admission.attempt
            and session.control is admission.operation.control
            and self.registry.get_session(session.call_id, generation=self.token.generation) is session
            and session.owns(self.token) and session.legs.get(leg.leg_id) is leg
            and session.controllers.document_grant_for(leg.leg_id) is binding.previous)

    async def rollback(self):
        if self.retired or self.committed:
            return
        self.retired = True
        session, registry, leg = self.session, self.registry, self.leg
        close_audio = close_owner = close_playback = False
        # All ownership changes precede the first await. A stale completion
        # cannot clear the document/grant or the transport of its successor.
        owns = (registry.get_session(session.call_id) is session and session.owns(self.token)
            and session.legs.get(leg.leg_id) is leg
            and document_audio_port(leg) is self.audio
            and leg.media_client_id == self.descriptor["media_client_id"]
            and session.controllers.document_grant_for(leg.leg_id) is self.controller_binding.grant
            and registry.resource_for(session.call_id,
                f"softphone_media_endpoint:{leg.endpoint_id}") is self.descriptor)
        if owns:
            with registry.state_operation():
                registry.release_resource(session.call_id, self.descriptor_name, value=self.descriptor)
                if self.previous_descriptor is not None:
                    registry.own_resource(session.call_id, self.descriptor_name,
                        self.previous_descriptor, None, generation=self.token.generation)
                if self.created_playback:
                    registry.release_resource(session.call_id, self.playback_name, value=self.playback)
                    close_playback = True
                    if self.previous_playback is not None:
                        registry.own_resource(session.call_id, self.playback_name,
                            self.previous_playback, self.previous_playback.close,
                            stage=CleanupStage.MEDIA, generation=self.token.generation)
                binding = self.controller_binding
                if registry.restore_document_controller(binding):
                    # A failed outer publication must never authorize later
                    # settlement through the previous document grant.
                    after_commit(lambda: setattr(self, "_restored_controller_binding", binding))
                leg.media_client_id = self.previous_document
                if session.media_owner_for(leg.endpoint_id) == self.descriptor["media_client_id"]:
                    session.bind_media_owner(leg.endpoint_id, self.previous_media_owner)
                if isinstance(leg.driver, WebLegDriver):
                    leg.driver.restore_document_source(self.previous_driver_source,
                        withdrawn_descriptor=self.descriptor)
                if self.created_claim:
                    registry.release_endpoint_claim(session.call_id, leg.endpoint_id,
                        retain_participant=True)
                    session.record_activity(CallActivityKind.PARTICIPANT_RELEASED,
                        endpoint_id=leg.endpoint_id, cause=TerminalReason.CANCELLED)
                if self.created_leg:
                    registry.remove_leg(session.call_id, leg.leg_id)
                elif self.previous_leg_state is not None:
                    registry.restore_leg_state(session.call_id, leg, self.previous_leg_state,
                        generation=self.token.generation)
                if self.created_audio and self.audio.attachment is None:
                    if document_audio_port(leg) is self.audio:
                        leg.replace_media_port(self.audio, None)
                    if self.media_owner.audio is self.audio:
                        self.media_owner.audio = None
                    close_audio = True
                    close_owner = self.media_owner.audio is None and self.media_owner.video is None
                    if close_owner and leg.media is self.media_owner:
                        leg.media = None
                    if close_owner:
                        registry.release_empty_leg_media(session.call_id, leg.leg_id,
                            self.media_owner)
                session.state_changed()
        if close_playback:
            await self.playback.close("withdrawn")
        if close_audio:
            await self.audio.close()
        if close_owner:
            await self.media_owner.close()


def prepare_document_endpoint(
    registry: CallRegistry, documents: BrowserDocuments, document_current: Callable[[BrowserDocument], bool],
    session: CallSession, endpoint_id: str, media_client_id: str, *, selection: DestinationSelection | None,
    admission: DocumentAdmission | None, state: str, send_camera: bool, receive_video: bool,
    receiver: FrameReceiver | None = None,
) -> PreparedDocumentEndpoint:
    """Prepare document media on the exact admitted account and presence."""
    session.ensure_live()
    if admission is not None:
        admission.validate()
    if not endpoint_id or not media_client_id:
        raise ValueError("A document participation requires account and document identities")
    if receiver is not None:
        offer = (admission.attempt.offers.pending.get(f"browser:{endpoint_id}:{media_client_id}")
                 if admission is not None else None)
        if (offer is None or offer.leg.receiver is not receiver or receiver.client_id != media_client_id
                or not receiver.current() or send_camera or receive_video):
            raise RuntimeError("The audio receiver no longer owns this offer")
        presence = receiver
    else:
        presence = next((row for row in documents.documents_for(endpoint_id)
            if row.document_id == media_client_id), None)
    if presence is None:
        raise RuntimeError("The selected document disconnected")
    leg = find_document_participant(session, endpoint_id)
    previous_document = leg.media_client_id if leg is not None else ""
    previous_media_owner = session.media_owner_for(endpoint_id)
    if any(value and value != media_client_id for value in (previous_document, previous_media_owner)):
        raise RuntimeError("Another document owns this account participation")
    leg_id = leg.leg_id if leg is not None else f"browser:{endpoint_id}"
    if leg is None and leg_id in session.legs:
        # A retired participation is history, never a new command alias.
        suffix = admission.operation.operation_id if admission is not None else session.revision
        leg_id = f"{leg_id}:{suffix}"
        if leg_id in session.legs:
            raise RuntimeError("The document participation identity is already in use")
    previous_leg_state = ((leg.state, leg.phase, leg.role, leg.endpoint_id) if leg is not None else None)
    previous_source = leg.driver.bound_source if leg is not None and isinstance(leg.driver, WebLegDriver) else None
    previous_descriptor = registry.resource_for(session.call_id, f"softphone_media_endpoint:{endpoint_id}")
    previous_playback = registry.resource_for(session.call_id, f"document_playback:{endpoint_id}")
    created_leg = leg is None
    created_claim = endpoint_id not in session.endpoint_claims
    with SessionHandoff(registry, session):
        if created_claim and not registry.claim_endpoint(session.call_id, endpoint_id, role="candidate"):
            raise RuntimeError("The document account could not acquire this participation")
        # Acquiring a browser transport must preserve the role already
        # assigned to this caller or destination by the membership operation.
        role = leg.role if leg is not None else 'browser_phone'
        if not registry.observe_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role=role, endpoint_id=endpoint_id,
                projects_account=(leg_id == f"browser:{endpoint_id}"),
                state=state, generation=session.generation, selection=selection):
            raise RuntimeError("The document participation could not be admitted")
        leg = session.legs[leg_id]
        leg.media_client_id = media_client_id
        session.bind_media_owner(endpoint_id, media_client_id)
        controller_binding = bind_document_controller(registry, session.call_id,
            leg_id=leg.leg_id, document_id=media_client_id, user_id=presence.user_id)
        audio = document_audio_port(leg)
        created_audio = audio is None
        if audio is None:
            audio = bind_document_audio(
                leg,
                FrameAudioPort(
                    input_format=BROWSER_CAPTURE_FORMAT,
                    output_format=BROWSER_PLAYBACK_FORMAT,
                ),
            )

            def discard_audio():
                # The journal detaches the exact index/participation before
                # this deferred close can run. A later preparation may already
                # have installed a different port under the same leg ID.
                audio.quiesce()
                session.create_cleanup_task(audio.close(),
                    name=f"unpublished_document_audio:{session.call_id}:{leg_id}")

            on_rollback(discard_audio)
        if not isinstance(audio, FrameAudioPort):
            raise RuntimeError("The document participation has an incompatible permanent port")
        media_owner = registry.attach_leg_media(session.call_id, leg_id, "audio", audio)
        existing = previous_descriptor
        if existing is None:
            canonical = registry.resource_for(session.call_id, "softphone_media")
            if isinstance(canonical, dict) and canonical.get("endpoint_id") == endpoint_id:
                existing = canonical
        playback = ((existing or {}).get("browser_playback")
            if isinstance(existing, dict) and existing.get("frame_audio") is audio
            and existing.get("media_client_id") == media_client_id else None)
        created_playback = playback is None
        playback = playback or BrowserPlayback()
        if created_playback:
            def discard_playback():
                playback.quiesce()
                session.create_cleanup_task(playback.close("publication_failed"),
                    name=f"unpublished_document_playback:{session.call_id}:{leg_id}")

            on_rollback(discard_playback)
        descriptor = {"frame_audio": audio, "endpoint_id": endpoint_id, "leg_id": leg_id,
            "media_client_id": media_client_id, "browser_playback": playback,
            "media_transport": "websocket", "video_direction": "inactive", "leg_grant": True,
            "camera_send_authorized": send_camera, "video_receive_authorized": receive_video,
            "video_requested": send_camera or receive_video}
        if receiver is not None:
            descriptor["in_process_receiver"] = True
            descriptor["media_transport"] = "webrtc"
        descriptor_name = f"softphone_media_endpoint:{endpoint_id}:{session.call_id}"
        if previous_descriptor is not None:
            registry.release_resource(session.call_id, descriptor_name, value=previous_descriptor)
        registry.own_resource(session.call_id, descriptor_name, descriptor, None,
            generation=session.generation)
        playback_name = f"document_playback:{endpoint_id}:{session.call_id}"
        if previous_playback is not None and previous_playback is not playback:
            registry.release_resource(session.call_id, playback_name, value=previous_playback)
        registry.own_resource(session.call_id, playback_name, playback, playback.close,
            stage=CleanupStage.MEDIA, generation=session.generation)
        prepared = PreparedDocumentEndpoint(document_current, registry, session, session.token, leg, audio,
            media_owner, descriptor, playback, presence, admission, controller_binding,
            previous_descriptor, previous_playback,
            previous_document, previous_media_owner, previous_leg_state, previous_source,
            created_leg, created_audio, created_claim, created_playback)
        on_rollback(lambda: setattr(prepared, "retired", True))
        session.state_changed()
    return prepared
