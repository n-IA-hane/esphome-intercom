# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare the negotiated sending stream for a single accepted SIP contact."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.core import HomeAssistant

from ...drivers.sip import calls as sip_calls
from ...drivers.sip.audio_acquisition import bind_invite_audio
from ...drivers.sip.dialog_observations import confirmed_outgoing_dialog
from .local_call_media import LocalCallMedia
from .media_connections import create_outbound_application_media
from ...drivers.sip.outbound_attempts import OutboundLeg, async_close_outbound_leg
from ...drivers.sip.outbound_dial import async_dial_outbound_leg
from ...pbx.call.observations import CallState
from ...pbx.call.session import CleanupStage
from ...pbx.dial.dial_fork import DialDisposition, DialOutcome
from ...pbx.call.application_receipt import ApplicationCommitReceipt
from ...pbx.runtime.registry import CallRegistry


@dataclass(slots=True)
class SipPagingContact:
    hass: HomeAssistant
    registry: CallRegistry
    owner: ApplicationCommitReceipt
    attempt: OutboundLeg
    media: LocalCallMedia | None = None

    @property
    def wire_id(self):
        return self.attempt.client.dialog_ids.call_id

    def stage(self) -> None:
        session = self.owner.session
        attempt = self.attempt
        self.registry.own_resource(session.call_id, f"automation_ports:{self.wire_id}", attempt.ports,
            lambda _reason: attempt.ports.release(), stage=CleanupStage.RESERVATION, generation=session.generation)

        sip_calls.attach_sip_client(self.registry, session.call_id, self.wire_id, attempt.client,
            role="callee", state="calling", endpoint_id=attempt.endpoint_id, selection=attempt.selection)

    @property
    def participant(self):
        return sip_calls.client_leg_for(self.registry, self.attempt.client, call_id=self.owner.session.call_id)

    async def dial(self, name: str, timeout: float, *, two_way: bool = False) -> DialOutcome:
        session = self.owner.session
        client = self.attempt.client
        participant = self.participant
        if participant is None:
            return DialOutcome(DialDisposition.UNAVAILABLE, reason="participant_ended")

        def state_changed(state):
            if state == CallState.REMOTE_RINGING:
                self.registry.observe_leg(session.call_id, participant, role="callee",
                    state=CallState.REMOTE_RINGING, generation=session.generation)

        bind_invite_audio(client, self.attempt.ports)
        outcome = await async_dial_outbound_leg(self.attempt, display_name=name,
            ringing_timeout=timeout, deadline_from_invite=True,
            # A return microphone requires explicit acceptance (RFC 5373 section 7.4).
            answer_mode="Manual" if two_way else "Auto",
            audio_direction="sendrecv" if two_way else "sendonly", on_state=state_changed)
        if not outcome.answered:
            return outcome
        self.owner.require_current()
        accepted = confirmed_outgoing_dialog(self.registry, session, client, participant=participant)
        if accepted is None:
            return DialOutcome(DialDisposition.UNAVAILABLE, reason="media_ended")
        with self.registry.state_operation():
            self.registry.observe_leg(session.call_id, participant, role="callee",
                state=CallState.IN_CALL, generation=session.generation)
            self.registry.transition(session.call_id, state=CallState.IN_CALL, expected_generation=session.generation)


        async def complete(_reason):
            await media.stop()

        media = create_outbound_application_media(self.hass, client, accepted, self.attempt.ports,
            call_id=session.call_id, on_complete=complete)
        self.media = media
        self.registry.own_resource(session.call_id, f"relay:{self.wire_id}", media,
            lambda _reason: media.stop(), stage=CleanupStage.MEDIA, generation=session.generation)
        if not media.can_send:
            return DialOutcome(DialDisposition.MEDIA_INCOMPATIBLE, reason="cannot_receive_audio")
        await session.create_task(media.start(), name=f"paging-output-media-start:{self.wire_id}")
        if (media.closed.is_set()
                or confirmed_outgoing_dialog(self.registry, session, client, participant=participant) is None):
            return DialOutcome(DialDisposition.UNAVAILABLE, reason="media_ended")
        return outcome

    def commit(self) -> None:
        """Validate that the accepted SIP output still owns its negotiated stream."""
        self.owner.require_current()
        if (self.media is None or self.media.closed.is_set()
                or confirmed_outgoing_dialog(self.registry, self.owner.session, self.attempt.client) is None):
            raise RuntimeError("The accepted SIP paging stream ended before adoption")

    async def close(self) -> None:
        session = self.owner.session
        if self.media is not None:
            await self.media.stop()
            self.registry.release_resource(session.call_id, f"relay:{self.wire_id}", value=self.media)
        if self.owner.current:
            participant = self.participant
            if participant is not None:
                await self.registry.close_leg(session.call_id, participant, reason="paging_output_ended")
            await async_close_outbound_leg(self.attempt, bye_or_cancel=True)
