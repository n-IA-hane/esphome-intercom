# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Settle retained SIP offers on their exact dialog and permanent media owner."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from ...core import sdp
from ...core.trace import call_progress
from ...core.media.local_offer import LocalOfferStatus
from ...core.task_cleanup import async_wait_for_cleanup
from ...pbx.call.phases import LegPhase
from .video_media_leg import video_leg
from . import calls as sip_calls
from .application_source import application_source_from_dialog
from .audio_contract import audio_contract_from_negotiated
from .bridge_contract import _source_video_offer_kwargs, dialog_video_rtp_peer, invite_video_rtp_peer
from .hold import PreparedSipHold
from .sip_endpoint import PreparedEndpointVideoReinvite

if TYPE_CHECKING:
    from ...pbx.call.session import CallSession
    from ...pbx.runtime.registry import CallRegistry
    from .sip_client_types import SipDialog
    from .sip_server_state import SipInvite


_LOGGER = logging.getLogger(__name__)


def _destination_invite(dialog, session_call_id):
    return application_source_from_dialog(dialog, call_id=dialog.call_id,
        caller=dialog.remote_uri, target=session_call_id, allow_video=True)


def _project_source(accepted, template, *, uac):
    if not uac:
        return accepted
    return application_source_from_dialog(accepted, call_id=template.call_id,
        caller=template.caller, target=template.target, allow_video=True,
        trunk_id=getattr(template, "trunk_id", ""),
        max_forwards=getattr(template, "max_forwards", None),
        outbound_trunk_id=getattr(template, "outbound_trunk_id", ""))


class RestoreRetainedOffer(Protocol):
    async def __call__(
        self, call_id: str, prepared: PreparedEndpointVideoReinvite, /, *, owner_guard: Callable[[], bool],
    ) -> SipDialog | SipInvite | None: ...


@dataclass(slots=True)
class PreparedLegNegotiation:
    registry: CallRegistry
    restore_offer: RestoreRetainedOffer
    client: object
    owner: object
    session_call_id: str
    previous_dialog: object
    candidate_dialog: object
    candidate_invite: object
    session: CallSession
    endpoint: object = None
    wire_id: str = ""
    source: object = None
    prepared_sip: object = None
    audio_update: object = None
    refused_audio: tuple | None = None
    committed: bool = False
    finalized: bool = False
    rolled_back: bool = False
    driver: object = None

    @property
    def changed(self):
        return self.prepared_sip is not None

    @property
    def video_refused(self):
        return self.refused_audio is not None

    def current_dialog(self):
        if self.client is not None:
            return self.client.dialog
        active = self.endpoint.active_dialogs.get(self.wire_id)
        return active.invite if active is not None else None

    def owns(self):
        calls = self.registry
        if self.client is not None:
            leg = sip_calls.client_leg_for(calls, self.client)
            if leg is None or leg.closed or leg.media is not self.owner or self.client.dialog is None:
                return False
            leg_id = leg.leg_id
            signaling_current = not (getattr(self.client, "_closing", False)
                or getattr(self.client, "_closed", False)
                or getattr(self.client, "_dialog_termination_task", None) is not None)
        else:
            leg_id = self.wire_id
            active = self.endpoint.active_dialogs.get(self.wire_id)
            signaling_current = active is not None and active.termination_task is None
            parent = calls.get_session(calls.resolve_session_id(self.wire_id))
            leg = parent.legs.get(self.wire_id) if parent is not None else None
        return (not self.owner.closed and self.owner.audio is not None and not self.owner.audio.closed
            and calls.get_leg_media(self.session_call_id, leg_id) is self.owner
            and signaling_current and leg is not None
            and (self.driver is None or leg.driver is self.driver and self.driver.current())
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED})

    def validate(self):
        expected = self.candidate_dialog if self.committed else self.previous_dialog
        if self.rolled_back or self.finalized or self.current_dialog() is not expected or not self.owns():
            raise RuntimeError("The retained SIP leg changed during negotiation")
        if self.refused_audio is not None:
            audio, contract = self.refused_audio
            if self.owner.audio is not audio or audio.contract is not contract:
                raise RuntimeError("The retained audio changed after video refusal")
        if self.audio_update is not None and not self.audio_update.applied:
            self.audio_update.validate()

    async def prepare_video_offer(self, **kwargs):
        """Keep a refused optional offer distinct from a lost SIP dialog.

        A 488/491 leaves the complete previous contract authoritative. The
        connection may attach its audio and hold its video in the same commit;
        it must not publish the rejected video proposal or retry it in a loop.
        Other outcomes still fail the handoff, including a terminal timeout.
        """
        def local_description():
            if self.client is not None:
                return self.client.dialog.local_sdp_body if self.client.dialog is not None else ""
            active = self.endpoint.active_dialogs.get(self.wire_id)
            return (active.local_sdp_body or active.answer_sdp) if active is not None else ""

        self.validate()
        previous_audio = self.owner.audio
        previous_contract = previous_audio.contract
        previous_sdp = local_description()
        if self.source is not None:
            video = sdp.parse_video_sdp(previous_sdp) if previous_sdp else None
            port = int(kwargs.get("local_video_rtp_port") or 0)
            if video is not None and int(video["media_port"]) > 0 and port > 0 and int(video["media_port"]) != port:
                raise ValueError("An existing video leg cannot change its local RTP port")
            kwargs = _source_video_offer_kwargs(kwargs, previous_sdp)
        if self.client is not None:
            outcome = await self.client.async_prepare_local_offer(
                expected_dialog=self.previous_dialog, **kwargs)
        else:
            outcome = await self.endpoint.async_prepare_local_offer(self.wire_id,
                expected_invite=self.previous_dialog, **kwargs)
        if outcome.previous is not self.previous_dialog:
            raise RuntimeError("The retained SIP offer used another dialog generation")
        if outcome.status in {LocalOfferStatus.REFUSED, LocalOfferStatus.RETRYABLE}:
            if previous_contract != audio_contract_from_negotiated(self.previous_dialog):
                raise RuntimeError("The retained audio does not match the unchanged SIP contract")
            self.refused_audio = (previous_audio, previous_contract)
            self.validate()
            call_progress(_LOGGER, self.session.generation,
                "Video re-INVITE refused by %s (SIP %s) | %s %s | Previous audio unchanged",
                "source" if self.source is not None else "destination", outcome.sip_status,
                kwargs.get("video_direction", "sendrecv"),
                ", ".join(dict.fromkeys(fmt.encoding for fmt in kwargs.get("video_formats", ()))) or "video off")
            return
        if outcome.status is not LocalOfferStatus.ACCEPTED or outcome.candidate is None:
            detail = outcome.blocked_by or outcome.status
            raise RuntimeError(f"The retained SIP leg could not negotiate its video contract: {detail}")
        previous_video = sdp.parse_video_sdp(previous_sdp) if previous_sdp else None
        self.prepared_sip = PreparedEndpointVideoReinvite(
            self.client if self.client is not None else self.endpoint,
            None if self.client is not None else self.wire_id,
            self.previous_dialog, outcome.candidate,
            previous_local_sdp=previous_sdp,
            previous_video_direction=str(previous_video["direction"]) if previous_video else None,
            video_offer_formats_for_restore=(lambda formats: _source_video_offer_kwargs(
                {"video_formats": formats}, local_description())["video_formats"])
                if self.source is not None else None)
        self._stage_accepted_audio()

    async def prepare_audio_resume(self, direction):
        """Leave the departing document muted until the replacement commits."""
        from .sip_endpoint import prepare_hold_offer

        self.validate()
        self.prepared_sip, _ = await prepare_hold_offer(self.driver.leg, self.endpoint, (direction, "inactive"))
        self._stage_accepted_audio()

    def _stage_accepted_audio(self):
        candidate = self.prepared_sip.candidate
        self.candidate_dialog = candidate
        self.candidate_invite = (_project_source(candidate, self.source.invite,
            uac=self.client is not None) if self.source is not None
            else _destination_invite(candidate, self.session_call_id))
        if self.driver is None:
            raise RuntimeError("The accepted retained offer has no permanent driver")
        self.audio_update = PreparedSipHold(
            self.driver, self.owner.audio, candidate
        )

    def commit_contract(self):
        """Publish signaling after the common transaction consumed audio_update."""
        self.validate()
        if self.prepared_sip is not None and not self.prepared_sip.commit():
            raise RuntimeError("The accepted SIP leg offer became stale")
        if self.audio_update is not None:
            self.audio_update.finish()
            self.audio_update.commit_accepted(self.candidate_dialog)
        self.committed = True

    def publish_source(self):
        if self.source is None:
            return
        accepted = self.current_dialog()
        if accepted is None:
            raise RuntimeError("The retained source dialog has ended")
        source = self.source
        invite = _project_source(accepted, source.invite, uac=self.client is not None)
        if hasattr(source, "update_source"):
            source.update_source(invite)
        elif hasattr(source, "_refresh_dialog"):
            source._refresh_dialog()
        else:
            source.invite = invite
        calls = self.registry
        pending = calls.artifact_for(self.session_call_id, "pending_invite")
        if pending is not None and pending.call_id == invite.call_id:
            calls.set_pending_invite(self.session_call_id, invite)

    def video_peer(self):
        return (dialog_video_rtp_peer(self.candidate_dialog) if self.client is not None
                else invite_video_rtp_peer(self.candidate_dialog))

    def finalize(self):
        if not self.committed:
            raise RuntimeError("The destination contract has not committed")
        self.finalized = True
        if self.audio_update is not None:
            self.audio_update.discard()

    def inactive_video_peer(self):
        stream = self.owner.video
        peer = video_leg(stream).peer if stream is not None else None
        if peer is None:
            return None
        return replace(peer, port=0, rtcp_port=0, advertised_port=0,
            advertised_rtcp_port=0, connection_held=True,
            video_format=replace(peer.send_format, direction="inactive"),
            local_video_format=replace(peer.recv_format, direction="inactive"), recv_formats=(), send_formats=())

    async def rollback(self):
        if self.rolled_back or self.finalized:
            return
        self.rolled_back = True
        if self.audio_update is not None:
            self.audio_update.discard()
        if self.prepared_sip is None:
            return

        async def restore():
            # A failed ownership handoff returns the retained leg to its
            # original session before the accepted offer is compensated.
            # Resolve that leg's current parent instead of the abandoned
            # destination session, which no longer owns its video relay.
            if self.client is not None:
                calls = self.registry
                leg = sip_calls.client_leg_for(calls, self.client)
                if leg is None:
                    return
                leg_id = leg.leg_id
            else:
                leg_id = self.wire_id
            restored = await self.restore_offer(leg_id,
                self.prepared_sip, owner_guard=self.owns)
            if restored is not None:
                self.publish_source()
            if (restored is None and self.owns()
                    and (self.prepared_sip.is_current(self.previous_dialog)
                         or self.prepared_sip.is_current(self.candidate_dialog))):
                raise RuntimeError("The retained destination could not restore its previous offer")

        await async_wait_for_cleanup(self.session.create_cleanup_task(restore(),
            name="voip-restore-retained-destination"))

    async def accept_on_current_owner(self):
        """Apply a complete answer after the audio connection already committed.

        The peer has accepted this revision. A later optional video failure is
        not a reason to compensate it or restore a preceding route. Resolve the
        permanent leg's current consumer: a route that changed while the offer
        was on the wire must receive the accepted audio too, without regaining
        any of this operation's old attachment tokens.
        """
        if self.prepared_sip is None:
            self.validate()
            return
        from .media_leg_updates import prepare_accepted_leg_update

        calls = self.registry
        leg = sip_calls.client_leg_for(calls, self.client) if self.client is not None else None
        leg_id = leg.leg_id if leg is not None else self.wire_id
        session_id = calls.resolve_session_id(leg_id)
        accepted = self.prepared_sip
        applied = None
        if self.audio_update is not None:
            self.audio_update.discard()
            self.audio_update = None

        def validate():
            accepted.validate()
            if (calls.get_leg_media(session_id, leg_id) is not self.owner
                    or self.owner.closed or self.owner.audio is None):
                raise RuntimeError("The accepted retained media leg changed")
            if self.driver is not None:
                self.driver.require_current()
                if (self.driver.leg.driver is not self.driver
                        or self.driver.session.call_id != session_id
                        or self.driver.leg.media is not self.owner):
                    raise RuntimeError("The accepted SIP driver changed ownership")

        try:
            validate()
            applied = await prepare_accepted_leg_update(calls, session_id,
                self.previous_dialog, self.candidate_dialog,
                validate_owner=validate, before_commit=accepted.commit)
            await applied.commit()
            self.committed = self.finalized = True
            self.session_call_id = session_id
            self.publish_source()
            applied.commit_accepted(self.candidate_dialog)
            if applied.on_committed is not None:
                applied.on_committed(self.candidate_dialog)
        except BaseException:
            if applied is not None:
                await applied.rollback()
            # abort() is fenced by this exact staged SIP answer. It cannot
            # terminate a newer dialog or undo a successor's attachment.
            accepted.abort()
            raise


async def _finish_retained_offer(result, *, apply_to_current, resume_audio=None, **offer):
    """Settle a sent offer under its owner, including waiter cancellation.

    Before the audio handoff, the staged answer belongs to that transaction.
    Once audio is committed, the complete accepted revision belongs to the
    permanent leg's current consumer, even if the initiating route changed.
    """
    async def negotiate():
        try:
            if resume_audio is not None:
                await result.prepare_audio_resume(resume_audio)
            else:
                await result.prepare_video_offer(**offer)
            if apply_to_current:
                await result.accept_on_current_owner()
        except BaseException:
            if apply_to_current and result.prepared_sip is not None and not result.finalized:
                if result.audio_update is not None:
                    result.audio_update.discard()
                result.prepared_sip.abort()
            raise

    try:
        # A terminal dialog can cancel the caller while this owned exchange
        # is settling. Drain an outcome, rather than an exceptional shielded
        # future: Python's shield reports the latter as an abandoned exception
        # even when a subsequent cleanup wait retrieves it.
        settled = await async_wait_for_cleanup(asyncio.gather(
            result.session.create_task(negotiate(), name="voip-negotiate-retained-leg"),
            return_exceptions=True))
        if isinstance(settled[0], BaseException):
            raise settled[0]
        if not apply_to_current:
            result.validate()
        return result
    except BaseException:
        if not apply_to_current:
            await result.rollback()
        raise
