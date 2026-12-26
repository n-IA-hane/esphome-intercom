# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Permanent SIP leg driver; UAC/UAS are private signaling details."""

from __future__ import annotations

import asyncio
from time import monotonic
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from ...core.sdp import RemoteMediaTarget, build_answer_directional
from ...pbx.call.answer import AnswerCommitResult
from .inbound_answer import async_commit_runtime_answer
from ...pbx.call.leg_driver import DriverCapability
from ...pbx.bridge.participation import ParticipantDriver
from ...pbx.call.termination import TerminationIntent, TerminationInitiator
from ...pbx.call.phases import LegPhase
from .termination import parse_sip_terminal

if TYPE_CHECKING:
    from .leg_ports import SipLegPorts, SipMediaEndpoint
    from ...core.sdp import RtpVideoFormat
    from ...core.sip_transfer import SipReferTarget
    from ...pbx.call.application import ApplicationMedia, PreparedApplication
    from ...pbx.call.leg_driver import LegDriver, PreparedParticipationRetirement
    from ...pbx.call.media import MediaStreamOwner
    from ...pbx.call.session import CallLeg, CallSession, SessionHandoff
    from ...pbx.call.termination import TerminationPreparation
    from ...pbx.call.leg_driver import ParticipantFailure
    from ...pbx.call.operations import CallOperation
    from ...pbx.runtime.registry import CallRegistry
    from .sip_client import SipCallClient
    from .progress import SipOfferProgress
    from .sip_leg_control import SipLegControl
    from .termination import SipResponseObservation
    from .audio_media_leg import AudioMediaLeg
    from .audio_acquisition import SipAudioAcquisition
    from ...pbx.call.media_capabilities import SourceMediaCapabilities
    from .sip_client_types import SipDialog
    from .sip_server_state import SipInvite


@runtime_checkable
class _SourceAnswerDescription(Protocol):
    def source_answer_sdp(self, local_ip: str) -> str: ...


@runtime_checkable
class _AcceptedSourceConsumer(Protocol):
    def update_source(self, invite: SipInvite) -> None: ...


class SipLegDriver(ParticipantDriver):
    capabilities = frozenset({DriverCapability.ANSWER, DriverCapability.INDICATE,
        DriverCapability.DTMF, DriverCapability.APPLICATION, DriverCapability.REFER,
        DriverCapability.VIDEO})

    def __init__(self, ports: SipLegPorts, registry: CallRegistry, session: CallSession, leg: CallLeg, *,
                 local_ip: Callable[[], str], incoming_invite: Callable[[str], SipInvite | None],
                 audio_acquisition: SipAudioAcquisition | None = None) -> None:
        super().__init__(registry, session, leg)
        self.ports = ports
        self.local_ip = local_ip
        self._incoming_invite = incoming_invite
        self._audio_acquisition = audio_acquisition
        self._incoming_contract: SipInvite | None = None
        self._originating_account_user = ""
        self._admitted_video_formats: tuple[RtpVideoFormat, ...] | None = None
        self._source: SipMediaEndpoint | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._offer_progress: SipOfferProgress | None = None
        self.terminal_observation: SipResponseObservation | None = None

    @property
    def lifetime_task(self) -> asyncio.Task[None] | None:
        return self._watcher

    @property
    def lifetime_name(self) -> str:
        return f"leg_lifetime:{self.leg_id}"

    def bind_originating_account(self, user: str) -> None:
        """A callback Contact may use a GRUU unrelated to its logical SIP account."""
        self.require_current()
        if (self.client is None or not user
                or self._originating_account_user and self._originating_account_user != user):
            raise RuntimeError("The originating SIP account cannot be replaced")
        self._originating_account_user = user

    def reparent(self, session: CallSession) -> None:
        previous = self.session
        super().reparent(session)
        watcher = self._watcher
        if previous is not session and watcher is not None and not watcher.done():
            previous.release_task(watcher)
            session.own_task(watcher, name=self.lifetime_name)
        if self._source is not None:
            self._source.session_call_id = session.call_id

    def ensure_watcher(self) -> asyncio.Task[None] | None:
        """Observe an adopted UAC dialog once for this permanent leg."""
        self.require_current()
        if self.client is None:
            return None
        self.client.on_refer = self._receive_refer
        if self._watcher is None or self._watcher.cancelled():
            self._watcher = self.session.create_task(self._watch_dialog(self.client),
                name=self.lifetime_name)
        return self._watcher

    async def _receive_refer(self, target: SipReferTarget) -> int:
        """Resolve the permanent leg's current owner after every reparent."""
        self.require_current()
        handler = self.registry.refer_call
        if handler is None:
            return 503
        return await handler(self.leg.sip_call_id or self.leg_id, target,
            source_client=self.client)

    def signaling_control(self, *, transaction: asyncio.Future[object] | None = None) -> SipLegControl:
        from .sip_leg_control import SipLegControl
        self.require_current()
        return SipLegControl(
            self.registry, self.session, self.leg,
            servers=self.ports.servers() if self.client is None else (), transaction=transaction,
        )

    def prepare_failure(self, intent: TerminationIntent, outcome: ParticipantFailure | None = None) -> TerminationPreparation | None:
        """Map an offer result and capture this call's exact SIP owners."""
        from .dial_result import ReceivedFinalResponse
        from .outcomes import forward_failure_response
        from .termination import prepare_termination
        self.require_current()
        return prepare_termination(self.session, intent, servers=self.ports.servers(),
            response=forward_failure_response(intent, outcome),
            observation=outcome.observation if isinstance(outcome, ReceivedFinalResponse) else None)

    def bind_offer_progress(self, source_driver: LegDriver, *, operation: CallOperation) -> SipOfferProgress:
        from .progress import SipOfferProgress
        self.require_current()
        self._offer_progress = SipOfferProgress(self, source_driver, operation)
        return self._offer_progress

    async def _watch_dialog(self, client: SipCallClient) -> None:
        try:
            reason = await client.wait_for_dialog_termination()
        except asyncio.CancelledError:
            raise
        except Exception:
            reason = "signaling_failed"
        # A transferor's BYE may arrive before its REFER cutover completes.
        # The signaling transaction settles before the core reads membership.
        transaction = getattr(client, "_incoming_refer_task", None)
        if (transaction is not None and transaction is not asyncio.current_task()
                and not transaction.done()):
            try:
                await asyncio.shield(transaction)
            except asyncio.CancelledError:
                if not transaction.cancelled():
                    raise
            except Exception:
                pass
        if self.client is client:
            remote = reason == "remote_hangup"
            outcome = parse_sip_terminal(reason,
                initiator=TerminationInitiator.REMOTE_PEER if remote else TerminationInitiator.INTERNAL,
                status=getattr(client, "last_sip_status_code", 0),
                phrase=getattr(client, "last_sip_reason", ""), call_id=self.leg.sip_call_id)
            self.terminal_observation = outcome.observation
            await self.report_termination(outcome.intent)

    @property
    def client(self) -> SipCallClient | None:
        return self.leg.dialog

    @property
    def answered(self) -> bool:
        # A confirmed outgoing dialog may precede the final common bridge
        # publication, while its peer starts an attended consultation.
        return super().answered or (self.client is not None and self.client.dialog is not None)

    def bind_media(self, kind: Literal["audio", "video"], stream: MediaStreamOwner) -> None:
        """Keep the SIP client's exact media reference in the outer journal."""
        from .audio_media_leg import AudioMediaLeg
        from ...core.transactions import on_rollback
        from .dialog_signaling import LegMediaSignaling, bind_audio_signaling

        self.require_current()
        if kind != "audio":
            return
        binding = self.leg.signaling
        if not isinstance(stream, AudioMediaLeg):
            raise TypeError("A SIP audio participation requires its permanent RTP audio owner")
        if binding is not None:
            if not isinstance(binding, LegMediaSignaling):
                raise TypeError("The SIP audio dispatcher belongs to another protocol")
            bind_audio_signaling(stream, binding)
        client = self.client
        if client is None:
            return
        previous = client.audio_media
        previous_owner = client.participation_media
        owner = self.leg.media

        def restore() -> None:
            if client.audio_media is stream and client.participation_media is owner:
                client.audio_media = previous
                client.participation_media = previous_owner

        on_rollback(restore)
        client.audio_media = stream
        client.participation_media = owner
        if client.dialog is not None and self.leg.accepted_media is None:
            from .hold import adopt_sip_media

            adopt_sip_media(self, client.dialog)

    def owns_signaling_contract(self, contract: SipDialog | SipInvite) -> bool:
        """Identify the negotiated description still installed on this exact wire."""
        if not self.current():
            return False
        client = self.client
        if client is not None:
            return client.dialog is contract
        return self._incoming_invite(self.leg.sip_call_id or self.leg_id) is contract

    def bind_incoming_contract(self, contract: SipInvite) -> None:
        self.require_current()
        if self.client is not None or contract.call_id != (self.leg.sip_call_id or self.leg_id):
            raise RuntimeError("The incoming contract belongs to another participation")
        from ...core.transactions import preserve
        preserve(self, "_incoming_contract")
        self._incoming_contract = contract
        if contract.initial_response_sent and self.leg.media is not None:
            from .hold import adopt_sip_media

            adopt_sip_media(self, contract)

    def prepare_delayed_offer_media(self, contract: SipInvite) -> None:
        """Admit this UAS owner's advertised allocation after its SDP answer."""
        from ...core.transactions import preserve
        from .delayed_offer import take_delayed_offer_ports
        from ...pbx.call.session import SessionHandoff

        self.require_current()
        if (self.client is not None
                or contract.call_id != (self.leg.sip_call_id or self.leg_id)
                or not contract.initial_response_sent):
            raise RuntimeError("The delayed answer belongs to another participation")
        session = self.session
        reservation = session.artifacts.delayed_offer_ports
        if reservation is None or reservation.released:
            raise RuntimeError("The delayed offer no longer owns its advertised ports")
        with SessionHandoff(self.registry, session):
            preserve(session.artifacts, "delayed_offer_ports")
            ports = take_delayed_offer_ports(self.registry, session.call_id)
            if ports is not reservation:
                raise RuntimeError("The delayed offer allocation changed before admission")
            self.registry.attach_media(session.call_id, {
                "invite": contract,
                "final_response_sent": True,
                "local_rtp_port": ports.ports[0],
                "rtp_reservation": ports,
            }, provisional=True)

    async def acquire_source(self) -> SipMediaEndpoint:
        from .application_source import application_source_from_client
        self.require_current()
        client = self.client
        if client is not None:
            if not await client.async_wait_for_media_idle():
                raise RuntimeError("The SIP media negotiation has not settled")
            self.require_current()
            if client.dialog is None:
                raise RuntimeError("The SIP dialog has ended")
            if self._offer_progress is not None:
                await self._offer_progress.accept_final()
                self.require_current()
            audio = self.acquire_audio()
            contract = application_source_from_client(client,
                call_id=self.leg.sip_call_id or self.leg_id,
                caller=self.session.caller, target=self.session.callee,
                trunk_id=self.leg.trunk_id, allow_video=True)
            if self._originating_account_user:
                contract = replace(contract, routing_caller=self._originating_account_user)
            source = self.ports.create_media_endpoint(self.session.call_id,
                self.leg_id, audio, contract)
        else:
            contract = self._incoming_invite(self.leg.sip_call_id or self.leg_id)
            if contract is None:
                contract = self._incoming_contract
            if contract is None:
                candidate = self.session.artifacts.pending_invite or self.session.artifacts.caller_invite
                if candidate is not None and candidate.call_id in {
                        self.leg.sip_call_id, self.leg_id, self.session.call_id}:
                    contract = candidate
            if contract is None:
                raise RuntimeError("The incoming SIP participation has no negotiated source")
            if self._admitted_video_formats is None:
                # The first incoming contract has already passed ingress
                # policy. A later audio-only answer belongs to its consumer;
                # it must not erase the peer's admitted offer capabilities.
                self._admitted_video_formats = tuple(dict.fromkeys(fmt for fmt in (
                    getattr(contract, "send_video_format", None),
                    getattr(contract, "recv_video_format", None)) if fmt is not None))
            source = await self.ports.acquire_incoming(self.session.call_id,
                contract, already_answered=(self.leg.phase in {LegPhase.ANSWERED, LegPhase.HELD}
                    or bool(getattr(contract, "initial_response_sent", False))),
                source_leg_id=self.leg_id)
        self.require_current()
        self._source = source
        # A preanswered UAS can be attached after the listener has published
        # its final SDP. Keep its installed contract even when the original
        # offer object predates publication of the final response.
        if (client is not None or contract.initial_response_sent
                or (self.session.answer_committed and self.answered
                    and self.owns_signaling_contract(contract))):
            from .hold import adopt_sip_media

            adopt_sip_media(self, client.dialog if client is not None else contract)
        return source

    def acquire_audio(self, contract: SipDialog | None = None) -> AudioMediaLeg:
        """Acquire this exact participant through its composed technical port."""
        self.require_current()
        client = self.client
        acquisition = self._audio_acquisition
        if client is None or acquisition is None:
            raise RuntimeError("The SIP participant has no composed outgoing audio admission")
        return acquisition.acquire_client(client, call_id=self.session.call_id,
            contract=contract)

    def media_source(self) -> SipMediaEndpoint:
        if self._source is None:
            raise RuntimeError("The participation's media has not been acquired")
        return self._source

    @property
    def admitted_video_formats(self) -> tuple[RtpVideoFormat, ...]:
        self.require_current()
        if self.client is not None:
            return self.client.admitted_video_formats
        return self._admitted_video_formats or ()

    @property
    def media_capabilities(self) -> SourceMediaCapabilities:
        """Describe this current owner's PCM and exact encoded offer constraints."""
        from ...pbx.call.media_capabilities import SourceMediaCapabilities
        from ...core.media.bridge_video import RetainedVideoOffer

        self.require_current()
        source = self.media_source()
        contract = source.invite
        send_video = contract.send_video_format if contract.video_format is not None else None
        receive_video = contract.recv_video_format if contract.video_format is not None else None
        video_offer = None
        if send_video is not None and receive_video is not None:
            video_offer = RetainedVideoOffer(
                send_video,
                receive_video,
                self.ports.video_direction(
                    contract,
                    call_id=self.session.call_id,
                    source_leg=self.leg,
                ),
            )
        elif self.client is None and self._admitted_video_formats:
            # A menu or queue can answer audio only before it knows the
            # recipient. Plan the next offer from the admitted UAS formats
            # and current peer intent. Only a later re-INVITE can restore
            # video on the source, so its accepted formats remain unchanged.
            direction = self.ports.video_direction(
                contract, call_id=self.session.call_id, source_leg=self.leg)
            if direction != "inactive":
                video_offer = RetainedVideoOffer(
                    self._admitted_video_formats[0], self._admitted_video_formats[-1], direction)
        return SourceMediaCapabilities(
            (source.audio_leg.input_format,),
            (source.audio_leg.output_format,),
            video_send=(send_video,) if send_video is not None else (),
            video_receive=(receive_video,) if receive_video is not None else (),
            video_offer=video_offer,
        )

    @property
    def advertise_address(self) -> str:
        return self.local_ip()

    def application_context(self) -> dict[str, SipCallClient | SipLegDriver | None]:
        return {"source_client": self.client, "source_driver": self}

    def prepare_retirement(self, *, transaction: asyncio.Future[object] | None = None) -> PreparedParticipationRetirement:
        from .sip_leg_control import PreparedLegRetirement
        self.require_current()
        if self.client is not None and self.client.dialog is None:
            from .retirement import PreparedDestinationRetirement

            return PreparedDestinationRetirement.capture(
                self.registry,
                self.session,
                self.leg_id,
                self.client,
                self.endpoint_id,
            )
        return PreparedLegRetirement(self.signaling_control(transaction=transaction))

    def preserve_membership(self, handoff: SessionHandoff) -> None:
        return

    def publish_membership(self) -> None:
        self.require_current()
        source = self.media_source()
        self.registry.set_pending_invite(self.session.call_id, source.invite)

    def activate_membership(self) -> None:
        if self.current():
            self.ensure_watcher()

    async def prepare_application(self, on_complete: Callable[[TerminationIntent], Awaitable[None]], *,
                                  validate_source: Callable[[], object] | None = None,
                                  caller: str | None = None) -> PreparedApplication[ApplicationMedia]:
        source = await self.acquire_source()

        def validate() -> None:
            self.require_current()
            if validate_source is not None:
                validate_source()

        return await source.prepare_application(on_complete, validate_source=validate, caller=caller)

    async def prepare_answer(self) -> None:
        self.require_current()
        source = self.media_source()
        await source.audio_leg.start()
        self.require_current()
        if self.client is None and not self.session.answer_committed:
            deadline = source.invite.video_answer_not_before
            if deadline and (remaining := deadline - monotonic()) > 0:
                # The connection is still provisional here. CANCEL can retire
                # it without exposing an accepted call or holding up teardown.
                try:
                    async with asyncio.timeout(remaining):
                        await self.session.termination_started.wait()
                except TimeoutError:
                    pass
                self.require_current()

    def source_answer_sdp(self, media: object | None = None, *, local_ip: str | None = None) -> str:
        """Describe this permanent leg's accepted port for a SIP response."""
        self.require_current()
        address = self.local_ip() if local_ip is None else local_ip
        if isinstance(media, _SourceAnswerDescription):
            return media.source_answer_sdp(address)
        source = self.media_source()
        contract = source.invite
        return build_answer_directional(address, address, source.audio_leg.local_port,
            contract.send_format, contract.recv_format,
            recv_formats=contract.recv_formats, send_formats=contract.send_formats,
            audio_rtcp=contract.audio_rtcp_min_interval > 0, remote_sdp=contract.remote_sdp,
            dtmf_direction=contract.dtmf_direction)

    async def answer(self, *, connected_party: str, route_kind: str,
                     owner: str | None = None, media: object | None = None) -> AnswerCommitResult:
        self.require_current()
        if self.session.answer_committed and self.answered:
            # The common connection has already committed the new membership.
            # A retained dialog is not a new incoming answer and cannot replay
            # its original caller or owner over those current facts.
            return AnswerCommitResult(True, False)
        source = self.media_source()
        contract = source.invite
        already_answered = self.session.answer_committed or self.client is not None or contract.initial_response_sent
        answer = "" if already_answered else self.source_answer_sdp(media)
        result = await async_commit_runtime_answer(self.registry, self.session.call_id,
            answer, send_final_response=self.ports.send_response,
            owner=route_kind if owner is None else owner, caller=contract.caller, callee=connected_party,
            route_kind=route_kind, response_already_sent=already_answered,
            media_contract=contract,
            source_endpoint_id=self.session.participants.source_endpoint_id,
            endpoint_id=self.session.participants.endpoint_id)
        if not result.committed:
            raise RuntimeError("The caller ended before its answer could commit")
        self.require_current()
        if result.response_sent:
            from .sip_server_state import answered_media_contract
            accepted = answered_media_contract(contract, answer)
            if accepted.video_format is None:
                accepted = replace(accepted, **RemoteMediaTarget().as_remote_video_fields())
            source.invite = accepted
            if isinstance(media, _AcceptedSourceConsumer):
                media.update_source(accepted)
        accepted = self.client.dialog if self.client is not None else source.invite
        from .hold import PreparedSipHold, adopt_sip_media
        from .audio_contract import audio_contract_from_negotiated

        if source.audio_leg.contract == audio_contract_from_negotiated(accepted):
            adopt_sip_media(self, accepted)
        else:
            revision = PreparedSipHold(self, source.audio_leg, accepted)

            async def apply_accepted() -> None:
                revision.commit()
                revision.commit_accepted(accepted)

            try:
                await revision.guarded(apply_accepted)()
            finally:
                revision.discard()
        self.registry.update_media(self.session.call_id, provisional=True,
            final_response_sent=True, early_answer_sdp=answer,
            audio_leg=source.audio_leg, local_rtp_port=source.audio_leg.local_port,
            audio_rtp_source=source.audio_leg.sender)
        return result

    async def indicate(self, indication: Literal["ringing", "forwarded", "queued", "progress"], *,
                       media: object | None = None) -> bool:
        self.require_current()
        indications = {"ringing": (180, "Ringing"), "forwarded": (181, "Call Is Being Forwarded"),
                       "queued": (182, "Queued"), "progress": (183, "Session Progress")}
        if indication not in indications:
            raise ValueError("Unsupported SIP progress indication")
        if self.answered:
            return False
        if self.client is None:
            answer_sdp = ""
            if media is not None:
                answer_sdp = self.source_answer_sdp(media)
            return self.ports.send_response(self.leg.sip_call_id or self.leg_id,
                *indications[indication],
                answer_sdp=answer_sdp,
                media_contract=self.media_source().invite if answer_sdp else None,
                expected_generation=self.session.generation)
        return False

    async def send_dtmf(self, digit: str, *, duration_ms: int) -> bool:
        self.require_current()
        source = self._source
        if source is not None:
            async def fallback(digit: str, *, duration_ms: int) -> bool:
                return await self.send_signaling_dtmf(digit, duration_ms=duration_ms)
            task = source.audio_leg.schedule_dtmf(digit, duration_ms=duration_ms,
                connection=source.audio_leg.attachment, fallback=fallback,
                maximum_duration_ms=None)
            if task is not None:
                return bool(await task)
        return await self.send_signaling_dtmf(digit, duration_ms=duration_ms)

    async def send_signaling_dtmf(self, digit: str, *, duration_ms: int) -> bool:
        self.require_current()
        if self.client is not None:
            return bool(await self.client.send_dtmf_info(digit, duration_ms=duration_ms))
        from .sip_leg_control import send_inbound_digit
        return await send_inbound_digit(
            self.registry, self.ports.servers(), self.leg.sip_call_id or self.leg_id,
            digit, duration_ms=duration_ms,
        )

    async def request_video_keyframe(self) -> bool:
        """Send decoder feedback on this permanent leg's exact SIP dialog."""
        if not self.current():
            return False
        if self.client is not None:
            return await self.client.request_video_keyframe()
        return await self.ports.request_keyframe(self.leg.sip_call_id or self.leg_id)
