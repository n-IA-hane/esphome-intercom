# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare and replace media connections without moving signaling legs.

Every route uses the same transaction: prepare consumers, validate their exact
predecessors, publish all audio/video attachments in one event-loop turn, then
retire the previous consumers. RTP/RTCP, codec state and leases stay on CallLeg.
"""

from __future__ import annotations

from ...drivers.sip import calls as sip_calls
from ...drivers.sip.bridge_signaling import ConfirmedBridgePeer
from ...drivers.sip.bridge_contract import dialog_video_rtp_peer


import asyncio
from dataclasses import dataclass, replace
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...core.media.ports import RtpPortReservation
    from ...pbx.bridge.application_pcm import ApplicationAudioPort
    from ...drivers.sip.sip_client import SipCallClient
    from ...drivers.sip.sip_client_types import SipDialog
    from homeassistant.core import HomeAssistant
    from ...drivers.sip.audio_media_leg import AudioMediaLeg
    from ...drivers.ws.browser_application_source import BrowserApplicationSource
    from ...core.media.application_source import ApplicationCallSource
    from ...pbx.call.termination import TerminationIntent
    from ...drivers.sip.sip_server_state import SipInvite

from ...core.media.video_conversion import VideoTranscoderError
from .media_ports import acquire_audio_leg
from ...pbx.call.phases import LegPhase
from ...pbx.call.session import CallSession, SessionHandoff
from .local_call_media import LocalCallMedia
from ...pbx.bridge.media_leg import MediaConnection
from ...pbx.bridge.application_connection import PreparedApplicationConnection
from .media_ports import attach_leg_media, reserve_rtp_ports
from ..runtime.entry import require_runtime_data
from ...core.task_cleanup import async_wait_for_cleanup
from ...drivers.sip.sip_rtp_bridge import SipRtpRelay


_LOGGER = logging.getLogger(__name__)


def bind_local_call_media(
    hass: HomeAssistant, *, invite, port: ApplicationAudioPort, reservation: RtpPortReservation | None,
    on_complete: Callable[[TerminationIntent], Awaitable[None] | None], leg_id: str, session_id: str,
) -> LocalCallMedia:
    """Attach the admitted port directly; it already owns its negotiated sockets."""
    from .media_signaling import prepare_application_strategy

    if reservation is not None:
        reservation.release()
    return LocalCallMedia(hass, invite=invite, port=port, session_call_id=session_id,
        owner_leg_id=leg_id, reservation=reservation, on_complete=on_complete,
        prepare_signaling=lambda media: prepare_application_strategy(
            hass, media.session_call_id, media.audio_leg, application=media))


def create_outbound_application_media(
    hass: HomeAssistant, client: SipCallClient, accepted: SipDialog, reservation: RtpPortReservation, *,
    call_id: str, on_complete: Callable[[TerminationIntent], Awaitable[None] | None],
) -> LocalCallMedia:
    """Bind the negotiated client audio to the same reserved leg for a local application."""
    from ...drivers.sip.audio_contract import audio_contract_from_negotiated
    from .media_ports import acquire_client_audio

    audio = acquire_client_audio(hass, client, call_id=call_id, reservation=reservation)
    return bind_local_call_media(hass, invite=audio_contract_from_negotiated(accepted),
        port=audio, reservation=reservation, on_complete=on_complete,
        leg_id=client.dialog_ids.call_id, session_id=call_id)


def publish_application_connection(hass, session, media, *, previous_connection=None):
    """Publish an application inside the caller's synchronous SessionHandoff.

    A replaced descriptor/consumer stays owned until the successful transaction
    yields. SessionHandoff cancels that deferred retirement on a failed flush.
    """
    registry = require_runtime_data(hass).sip
    owner = registry.get_leg_media(session.call_id, media.owner_leg_id)
    if (registry.get_session(session.call_id) is not session or not session.live
            or owner is None or owner.audio is not media.audio_leg or owner.closed):
        raise RuntimeError("The application participant changed before publication")
    current = registry.resource_for(session.call_id, "relay")
    if current is not None and current is not media and current is not previous_connection:
        raise RuntimeError("The preceding application connection changed before publication")
    previous_descriptor = registry.resource_for(session.call_id, "preanswered")
    if current is not None and current is not media:
        registry.release_resource(session.call_id, f"relay:{session.call_id}", value=current)
    if previous_descriptor is not None:
        registry.release_resource(session.call_id, f"preanswered:{session.call_id}",
            value=previous_descriptor)
    registry.attach_relay(session.call_id, media)
    registry.attach_media(session.call_id, {"application_connection": media, "audio_leg": media.audio_leg,
        "local_rtp_port": media.local_rtp_port, "final_response_sent": session.answer_committed,
        "audio_rtp_source": media.rtp_source}, provisional=True)
    registry.set_pending_invite(session.call_id, media.invite)
    if current is not None and current is not media or previous_descriptor is not None:
        from ...pbx.call.session import CleanupStage
        from ...core.utilities.media_reservation import release_media_reservation
        name = f"retired_application:{id(media):x}"

        async def retire():
            try:
                if current is not None and current is not media:
                    await current.stop()
            finally:
                if previous_descriptor is not None:
                    release_media_reservation(previous_descriptor)
                if session.live:
                    session.release_resource(name, value=retire)

        task = session.create_cleanup_task(retire(), name=name)
        # Captured cleanup survives terminal cancellation, but this ownership
        # does not exist until the surrounding publication succeeds.
        from ...core.transactions import on_rollback
        on_rollback(task.cancel)

        async def drain(_reason=""):
            await async_wait_for_cleanup(task)

        session.add_resource(name, retire, drain, stage=CleanupStage.MEDIA)
        return task
    return None


async def prepare_application_media(
    hass: HomeAssistant, source: LocalMediaEndpoint | BrowserApplicationSource,
    on_complete: Callable[[TerminationIntent], Awaitable[None] | None], *,
    validate_source: Callable[[], object] | None = None, caller: str | None = None,
) -> PreparedApplicationConnection[LocalCallMedia]:
    """Stage consumers while the preceding route continues to own its tokens."""
    from ...drivers.sip.video_media_leg import VideoHoldConnection, video_leg

    registry = require_runtime_data(hass).sip
    session = registry.get_session(registry.resolve_session_id(source.session_call_id))
    owner = registry.get_leg_media(source.session_call_id, source.owner_leg_id)
    if session is None or not session.live or owner is None or owner.audio is not source.audio_leg:
        raise RuntimeError("The source signaling leg no longer owns its media")
    await session.video_intent_lock.acquire()
    media = None
    try:
        if validate_source is not None:
            validate_source()
        if not session.live or registry.get_leg_media(source.session_call_id, source.owner_leg_id) is not owner:
            raise RuntimeError("The source signaling leg changed during media negotiation")
        invite = source.invite if caller is None else replace(source.invite, caller=caller)
        media = bind_local_call_media(hass, invite=invite, port=source.audio_leg, reservation=None,
            on_complete=on_complete, leg_id=source.owner_leg_id, session_id=source.session_call_id)
        components = [media]
        await media.prepare()
        if owner.video is not None and video_leg(owner.video).peer is not None:
            hold = media.video_hold = VideoHoldConnection(owner.video)
            await hold.prepare()
            components.append(hold)
        connection = MediaConnection(*(attachment for item in components
            for attachment in item.prepared_attachments))
        prepared = PreparedApplicationConnection(registry, source, media, owner, session,
            tuple(components), connection, validate_source, session.video_intent_lock)
        prepared.validate()
        return prepared
    except BaseException:
        try:
            if media is not None:
                await async_wait_for_cleanup(session.create_cleanup_task(media.stop(),
                    name="voip-discard-application-connection"))
        finally:
            session.video_intent_lock.release()
        raise


def _acquire_destination_audio(hass, session_id, target_id, contract, *,
                               local_port=None, reservation=None):
    """Resolve one destination owner for every connection kind."""
    registry = require_runtime_data(hass).sip
    owner = registry.get_leg_media(session_id, target_id)
    created = owner is None
    if owner is not None and owner.audio is not None:
        if local_port is not None and int(local_port) != owner.audio.local_port:
            raise RuntimeError("The destination already owns another RTP port")
        return owner, created
    allocated = None
    try:
        if local_port is None:
            if reservation is None:
                allocated = reservation = reserve_rtp_ports(hass)
                local_port = reservation.ports[0]
            else:
                local_port = reservation.ports[-1]
        audio = acquire_audio_leg(hass, contract, local_port, reservation=reservation)
        owner = attach_leg_media(hass, session_id, target_id, "audio", audio)
        return owner, created
    finally:
        if allocated is not None:
            allocated.release()


async def _discard_destination_owner(hass, session_id, target_id, owner, created, *,
                                     unpublished_only=False):
    if not created or owner is None:
        return
    registry = require_runtime_data(hass).sip
    session = registry.get_session(registry.resolve_session_id(session_id))
    if unpublished_only and session is not None and target_id in session.legs:
        return
    registry.release_resource(session_id, f"media_leg:{target_id}", value=owner)
    await owner.close()


def _connection_answer_sdp(contract, local_ip, audio_port, *, video_answer=None, video_port=0):
    from ...core.sdp import build_answer_directional

    return build_answer_directional(local_ip, local_ip, audio_port,
        contract.send_format, contract.recv_format,
        recv_formats=contract.recv_formats, send_formats=contract.send_formats,
        audio_rtcp=contract.audio_rtcp_min_interval > 0,
        remote_sdp=contract.remote_sdp, dtmf_direction=getattr(contract, "dtmf_direction", None),
        **({"video_port": video_port,
            "video_format": video_answer.video_format,
            "video_alternatives": video_answer.video_alternatives,
            "video_direction": video_answer.direction}
           if video_answer is not None else {}))


@dataclass(slots=True)
class PreparedMediaConnection:
    """A complete prospective peer connection, independent of PBX policy."""

    media: object
    invite: object
    destination: object
    relay: SipRtpRelay
    connection: MediaConnection
    destination_owner: object
    destination_new: bool
    destination_leg_id: str
    session_call_id: str
    session: CallSession
    video_relay: object | None = None
    video_holds: tuple = ()
    destination_update: object | None = None
    source_update: object | None = None
    source_proposal: object | None = None
    video_answer: object | None = None
    source_video_answer: object | None = None
    reservation: object | None = None
    video_destination: ConfirmedBridgePeer | None = None
    signaling_guards: tuple = ()
    committed: bool = False
    retired: bool = False

    @property
    def deferred_video(self) -> bool:
        return self.video_destination is not None

    @staticmethod
    async def _prepare_optional_video(video, media, source) -> bool:
        """Return False only when an unanswered initial offer can decline video."""
        try:
            await video.prepare()
        except VideoTranscoderError:
            if not getattr(media, "initial_offer", False) or source.initial_response_sent:
                raise
            from ..runtime.entry import sip_endpoint_manager
            manager = sip_endpoint_manager(media.hass)
            if manager is not None and manager.local_sdp_for_call(media.owner_leg_id):
                # An early answer (183 with SDP) already bound this leg.
                raise
            await video.stop()
            _LOGGER.debug("Video transcoder unavailable, answering with audio only")
            return False
        return True

    @classmethod
    async def prepare(cls, media, remote_invite, *, reservation=None,
                      right_port=None, destination_leg_id=None,
                      destination_client=None, provisional_destination=None, initial_dial_pair=False):
        from ..configuration.config import transport_config
        from ..configuration.const import CONF_VIDEO_TRANSCODING
        from .sip_bridge import async_prepare_invite_pair_video
        from ...drivers.sip.video_media_leg import VideoHoldConnection, video_leg

        hass = media.hass
        registry = require_runtime_data(hass).sip
        source_id = media.owner_leg_id
        session_id = media.session_call_id
        session = registry.get_session(registry.resolve_session_id(session_id))
        if session is None or not session.live:
            raise RuntimeError("The source connection no longer has a live call")
        target_id = destination_leg_id or remote_invite.call_id
        if target_id == source_id:
            raise ValueError("A peer connection requires two distinct signaling legs")
        source_owner = registry.get_leg_media(session_id, source_id)
        if source_owner is None or source_owner.audio is not media.audio_leg:
            raise RuntimeError("The source signaling leg no longer owns its media")
        source = media.invite
        transcoding = bool(transport_config(hass).get(CONF_VIDEO_TRANSCODING, False))
        if (getattr(source, "video_format", None) is not None and source_owner.video is None
                and not getattr(media, "initial_offer", False)):
            raise RuntimeError("The accepted source video has no permanent owner")
        destination_owner = registry.get_leg_media(session_id, target_id)
        destination_new = destination_owner is None
        accepted_destination = destination_client or sip_calls.sip_client_for(registry, target_id)
        if provisional_destination is not None and provisional_destination is not remote_invite:
            raise ValueError("The provisional destination must be the selected early contract")
        provisional = provisional_destination is not None
        from .connection_negotiation import retained_signaling_guard, retained_source_video_formats
        signaling_guards = tuple(guard for guard in (
            retained_signaling_guard(hass, source_id),
            retained_signaling_guard(hass, target_id, client=accepted_destination,
                provisional_candidate=provisional_destination),
        ) if guard is not None)
        # Two already admitted audio legs can connect before optional video
        # recovery. An incoming offer still needs the ordinary staged answer
        # below: it has not accepted an audio contract yet.
        confirmed = ConfirmedBridgePeer.capture(registry, accepted_destination)
        deferred_video = (not getattr(media, "initial_offer", False) and confirmed is not None
            and confirmed.recovery_available(
                proposed_video=getattr(source, "video_format", None) is not None
                    or getattr(remote_invite, "video_format", None) is not None,
                source_formats=lambda: retained_source_video_formats(hass, media)))
        relay = video = destination_update = source_update = source_proposal = None
        holds = []
        try:
            from .connection_negotiation import prepare_retained_audio, prepare_retained_source
            if not provisional:
                # Application pickup keeps a PCM attachment. Only a retained
                # peer can have inherited a departing browser's negotiated hold.
                if isinstance(media, LocalMediaEndpoint):
                    source_update = await prepare_retained_audio(hass, media)
                if source_update is None and not deferred_video:
                    source_update = await prepare_retained_source(hass, media, remote_invite)
            if source_update is not None:
                source = source_update.candidate_invite
            source_unanswered = False
            if getattr(media, "initial_offer", False) and not source.initial_response_sent:
                from ..runtime.entry import sip_endpoint_manager
                from ...drivers.sip.bridge_contract import bridge_source_audio
                manager = sip_endpoint_manager(hass)
                described = manager.local_sdp_for_call(source_id) if manager is not None else ""
                if not described:
                    source_unanswered = True
                    ranked = bridge_source_audio(source, remote_invite)
                    if ranked is not source:
                        source = ranked
                        source_proposal = media.audio_leg.prepare_media_update(source, reversible=True)
                        if manager is not None:
                            def initial_description_current():
                                if manager.local_sdp_for_call(source_id) != described:
                                    raise RuntimeError("The caller description was transmitted during preparation")
                            signaling_guards += (initial_description_current,)
            if destination_client is None and destination_owner is not None and (
                    registry.resolve_session_id(target_id) != registry.resolve_session_id(session_id)):
                destination_client = sip_calls.sip_client_for(registry, target_id)
            # A Dial branch already answered the offer for this exact source.
            # Its chosen direction and receive budget govern the initial caller answer.
            if (destination_client is not None and not deferred_video and not initial_dial_pair
                    and destination_owner is not None and destination_owner.audio is not None):
                from .connection_negotiation import prepare_retained_destination
                destination_update = await prepare_retained_destination(hass, source,
                    destination_client, session_call_id=session_id)
                remote_invite = destination_update.candidate_invite
            destination_owner, destination_new = _acquire_destination_audio(
                hass, session_id, target_id, remote_invite,
                local_port=right_port, reservation=reservation)
            if deferred_video and getattr(remote_invite, "video_format", None) is not None:
                from .sip_bridge import acquire_leg_video
                acquire_leg_video(hass, session_id, target_id)
            audio = destination_owner.audio
            relay = SipRtpRelay(left_media=media.audio_leg, right_media=audio)
            from .media_signaling import prepare_bridge_audio_strategies
            relay.prepare_signaling(lambda prepared: prepare_bridge_audio_strategies(
                hass, session_id, prepared, source_id, target_id))
            await relay.prepare(left_update=(source_update.audio_update if source_update is not None else source_proposal),
                right_update=(destination_update.audio_update
                if destination_update is not None else None))
            video_answer = source_video_answer = None
            video_refused = any(update is not None and update.video_refused
                for update in (source_update, destination_update))
            if (not provisional and not deferred_video and not video_refused and getattr(source, "video_format", None) is not None
                    and getattr(remote_invite, "video_format", None) is not None):
                source_peer = (source_update.video_peer() if source_update is not None else
                    video_leg(source_owner.video).peer if source_owner.video is not None else None)
                video, source_video_answer, video_answer = await async_prepare_invite_pair_video(
                    hass, source, remote_invite, call_id=session_id,
                    left_leg_id=source_id, right_leg_id=target_id, left_peer=source_peer,
                    source_unanswered=source_unanswered,
                    right_peer=(dialog_video_rtp_peer(destination_update.candidate_dialog)
                        if destination_update is not None else None),
                    enable_transcoding=transcoding)
                if video is not None:
                    if await cls._prepare_optional_video(video, media, source):
                        relay.attach_video_relay(video)
                    else:
                        video = source_video_answer = video_answer = None
            if video is None and not provisional:
                # Optional video never invalidates the accepted audio pair.
                # Keep each actual video contract on its own held stream when
                # either answer declines it or conversion is unavailable.
                for owner in (source_owner, destination_owner):
                    if owner.video is None:
                        continue
                    peer = video_leg(owner.video).peer
                    if owner is source_owner and source_update is not None:
                        peer = (source_update.video_peer()
                            if source_update.candidate_invite.video_format is not None
                            else source_update.inactive_video_peer())
                    if owner is destination_owner and destination_update is not None:
                        peer = (destination_update.video_peer()
                            if destination_update.candidate_invite.video_format is not None
                            else destination_update.inactive_video_peer())
                    elif owner is destination_owner and peer is None:
                        # An answered outbound leg may have no video consumer
                        # yet. Its own accepted contract still needs publishing
                        # when the opposite participant declines optional video.
                        if confirmed is not None:
                            peer = confirmed.active_video_peer()
                    if peer is not None:
                        hold = VideoHoldConnection(owner.video, peer)
                        await hold.prepare()
                        holds.append(hold)
                relay.video_holds = tuple(holds)
            components = [relay, *(item for item in (video, *holds) if item is not None)]
            connection = MediaConnection(*(attachment for item in components
                for attachment in item.prepared_attachments))
            result = cls(media, source, remote_invite, relay, connection,
                destination_owner, destination_new, target_id, session_id, session,
                video_relay=video, video_holds=tuple(holds),
                destination_update=destination_update,
                source_update=source_update,
                source_proposal=source_proposal,
                video_answer=video_answer, source_video_answer=source_video_answer,
                reservation=reservation, video_destination=confirmed if deferred_video else None, signaling_guards=signaling_guards)
            result.validate()
            return result
        except BaseException:
            async def discard_prepared():
                # Cancellation may arrive again while a worker is stopping.
                # Keep the whole cleanup owned by one shielded task, including
                # the unpublished destination's permanent RTP/RTCP lease.
                try:
                    await asyncio.gather(*(item.stop() for item in (relay, video, *holds)
                        if item is not None), return_exceptions=True)
                finally:
                    try:
                        if destination_update is not None:
                            await destination_update.rollback()
                    finally:
                        try:
                            if source_update is not None:
                                await source_update.rollback()
                        finally:
                            if source_proposal is not None:
                                source_proposal.discard()
                            await _discard_destination_owner(hass, session_id, target_id,
                                destination_owner, destination_new)

            await async_wait_for_cleanup(session.create_cleanup_task(discard_prepared(),
                name="voip-discard-prepared-connection"))
            raise

    def validate(self):
        if self.committed or self.retired:
            raise RuntimeError("The media connection has already settled")
        registry = require_runtime_data(self.media.hass).sip
        session = registry.get_session(registry.resolve_session_id(self.session_call_id))
        if session is None or not session.live:
            raise RuntimeError("The call ended during connection preparation")
        for guard in self.signaling_guards:
            guard()
        if self.destination_update is not None:
            self.destination_update.validate()
        if self.source_update is not None:
            self.source_update.validate()
        self.connection.validate()

    async def acquire_source(self):
        # The source already has a permanent owner. This existing call boundary
        # now validates only; publication is the synchronous common commit.
        self.validate()

    def commit(self, *, commit_owner=None, ownership_sessions=(), preserve_handoff=None):
        """Publish membership and media under one state-flush boundary."""
        from ...core.transactions import preserve
        self.validate()
        registry = require_runtime_data(self.media.hass).sip
        session = registry.get_session(registry.resolve_session_id(self.session_call_id))
        try:
            with SessionHandoff(registry, session, *ownership_sessions) as handoff:
                preserve(self, "committed")
                if preserve_handoff is not None:
                    preserve_handoff(handoff)
                self.connection.commit(flush=False)
                if self.source_proposal is not None:
                    preserve(self.media, "invite")
                    self.media.invite = self.invite
                    driver = session.legs[self.media.owner_leg_id].driver
                    driver.bind_incoming_contract(self.invite)
                    from ..runtime.entry import sip_endpoint_manager
                    manager = sip_endpoint_manager(self.media.hass)
                    if manager is not None:
                        manager.revise_pending_answer(self.invite.call_id,
                            self.source_answer_sdp(driver.local_ip()), self.invite)
                    registry.set_pending_invite(session.call_id, self.invite)
                if self.source_update is not None:
                    self.source_update.commit_contract()
                if self.destination_update is not None:
                    self.destination_update.commit_contract()
                self.relay.activate()
                if self.video_relay is not None:
                    self.video_relay.activate()
                for hold in self.video_holds:
                    hold.activate()
                if self.source_update is not None:
                    self.source_update.publish_source()
                if commit_owner is not None:
                    commit_owner(self.relay)
                # The permanent leg already owns the stream. Retire only the
                # descriptor's borrowed handles at this same publication
                # boundary, and keep the allocation if an outer flush fails.
                from ...core.utilities.media_reservation import promote_video_media_reservation
                source_owner = registry.get_leg_media(self.session_call_id, self.media.owner_leg_id)
                if source_owner is not None:
                    promote_video_media_reservation(
                        registry.resource_for(self.session_call_id, "preanswered"), source_owner.video)
                self.connection.flush()
                self.committed = True
        except BaseException:
            self.connection.rollback()
            if self.video_relay is not None:
                self.video_relay.rollback_activation()
            for hold in self.video_holds:
                hold.rollback_activation()
            raise
        from ...drivers.sip.dialog_signaling import publish_connection_identity
        publish_connection_identity(self.relay.prepared_attachments)
        if self.destination_update is not None:
            self.destination_update.finalize()
        if self.source_update is not None:
            self.source_update.finalize()
        if self.deferred_video and commit_owner is not None:
            self.relay.video_upgrade.start(session, self._complete_video())
        return self.relay

    async def _complete_video(self):
        """Improve the committed connection without withholding its audio.

        Each accepted SIP revision is applied to its permanent media owner
        before the next offer or video-worker preparation. Failures after this
        point keep that actual contract; no rollback to a pre-handoff route is
        valid. The final video swap is fenced by the committed audio tokens.
        """
        from ..configuration.config import transport_config
        from ..configuration.const import CONF_VIDEO_TRANSCODING
        from .connection_negotiation import prepare_retained_source, prepare_retained_destination
        from .sip_bridge import async_prepare_invite_pair_video
        from ...drivers.sip.video_media_leg import VideoStartup, video_leg

        hass, relay = self.media.hass, self.relay
        registry = require_runtime_data(hass).sip
        session = registry.get_session(registry.resolve_session_id(self.session_call_id))
        if session is None:
            return
        token = session.token
        audio_tokens = tuple(relay._connection.attachments)
        source_id = self.media.owner_leg_id
        source_owner = registry.get_leg_media(session.call_id, source_id)
        target_owner = self.destination_owner
        source = LocalMediaEndpoint(hass, session.call_id, source_id,
            self.media.audio_leg, self.invite)
        destination = self.destination
        video = connection = None
        published = False
        startup = VideoStartup()

        def current():
            return (registry.get_session(session.call_id) is session and session.owns(token)
                and registry.resource_for(session.call_id, "relay") is relay
                and not relay._stop_requested and relay.connected
                and tuple(relay._connection.attachments) == audio_tokens
                and all(item.current for item in audio_tokens)
                and registry.get_leg_media(session.call_id, source_id) is source_owner
                and registry.get_leg_media(session.call_id, self.destination_leg_id) is target_owner)

        try:
            async with session.video_intent_lock:
                if not current():
                    return
                destination_peer = self.video_destination
                if destination_peer is None or destination_peer.current_contract() is None:
                    return
                update = await prepare_retained_source(hass, source, destination, apply_to_current=True,
                    destination_formats=destination_peer.client.admitted_video_formats, startup=startup)
                if update is not None:
                    source.invite = update.candidate_invite
                    self.invite = source.invite
                    if not current() or update.video_refused:
                        return
                if not current() or destination_peer.current_contract() is None:
                    return
                update = await prepare_retained_destination(hass, source.invite,
                    destination_peer.client, session_call_id=session.call_id, apply_to_current=True)
                destination = update.candidate_invite
                self.destination = destination
                if not current() or update.video_refused:
                    return
                video, _source_answer, _target_answer = await async_prepare_invite_pair_video(
                    hass, source.invite, destination, call_id=session.call_id,
                    left_leg_id=source_id, right_leg_id=self.destination_leg_id,
                    left_peer=video_leg(source_owner.video).peer if source_owner.video is not None else None,
                    right_peer=video_leg(target_owner.video).peer if target_owner.video is not None else None,
                    enable_transcoding=bool(transport_config(hass).get(CONF_VIDEO_TRANSCODING, False)))
                if video is None:
                    return
                await video.prepare()
                connection = MediaConnection(*video.prepared_attachments)
                if not current() or relay.video_relay is not None:
                    return
                connection.validate()
                previous = relay.video_holds
                try:
                    connection.commit(flush=False)
                    video.activate()
                    relay.attach_video_relay(video)
                    relay.video_holds = ()
                    connection.flush()
                except BaseException:
                    connection.rollback()
                    video.rollback_activation()
                    if relay.video_relay is video:
                        relay.video_relay = None
                        relay.video_holds = previous
                    raise
                published = True
                startup.finish(video)
                await asyncio.gather(*(hold.stop() for hold in previous))
                if current():
                    from ..diagnostics.media_route import publish_media_route
                    publish_media_route(hass, session.call_id, relay.media_route)
        except asyncio.CancelledError:
            raise
        except (ValueError, RuntimeError, OSError):
            # Signaling owners handle terminal failures. Refusal, stale
            # operations and unavailable video never undo admitted audio.
            _LOGGER.debug("Optional connection video did not complete call_id=%s",
                session.call_id, exc_info=True)
        finally:
            startup.finish()
            if video is not None and not published:
                if connection is not None:
                    connection.rollback()
                await async_wait_for_cleanup(session.create_cleanup_task(video.stop(),
                    name="voip-discard-optional-video"))

    def answer_sdp(self, local_ip):
        """Build the destination answer from this prepared complete contract."""
        return _connection_answer_sdp(self.destination, local_ip, self.destination_owner.audio.local_port,
            video_answer=self.video_answer,
            video_port=self.video_relay.right_port if self.video_answer is not None else 0)

    def source_answer_sdp(self, local_ip):
        """Answer the source using the same prepared permanent media owners."""
        return _connection_answer_sdp(self.invite, local_ip, self.media.audio_leg.local_port,
            video_answer=self.source_video_answer,
            video_port=self.video_relay.left_port if self.source_video_answer is not None else 0)

    async def retire_previous(self):
        if not self.committed:
            raise RuntimeError("The connection has not committed")
        if self.deferred_video and self.relay.video_upgrade.task is None:
            registry = require_runtime_data(self.media.hass).sip
            session = registry.get_session(registry.resolve_session_id(self.session_call_id))
            if (session is not None and session.live
                    and registry.resource_for(session.call_id, "relay") is self.relay):
                self.relay.video_upgrade.start(session, self._complete_video())
        await self.media.stop()
        await self.relay.video_upgrade.wait()

    async def rollback(self):
        if self.retired or self.committed:
            return
        self.retired = True

        async def discard_prepared():
            try:
                self.connection.rollback()
                await self.relay.stop()
            finally:
                try:
                    if self.destination_update is not None:
                        await self.destination_update.rollback()
                finally:
                    try:
                        if self.source_update is not None:
                            await self.source_update.rollback()
                    finally:
                        if self.source_proposal is not None:
                            self.source_proposal.discard()
                        await _discard_destination_owner(self.media.hass, self.session_call_id,
                            self.destination_leg_id, self.destination_owner, self.destination_new,
                            unpublished_only=True)

        await async_wait_for_cleanup(self.session.create_cleanup_task(discard_prepared(),
            name="voip-rollback-prepared-connection"))


@dataclass(slots=True)
class LocalMediaEndpoint[Contract: SipInvite | ApplicationCallSource | SipDialog = SipInvite | ApplicationCallSource]:
    """A routing reference to media owned by a permanent signaling leg."""

    hass: HomeAssistant
    session_call_id: str
    owner_leg_id: str
    audio_leg: AudioMediaLeg
    invite: Contract
    initial_offer: bool = False

    async def prepare_application(
        self, on_complete: Callable[[TerminationIntent], Awaitable[None] | None], *,
        validate_source: Callable[[], object] | None = None, caller: str | None = None,
    ) -> PreparedApplicationConnection[LocalCallMedia]:
        return await prepare_application_media(
            self.hass, self, on_complete, validate_source=validate_source, caller=caller,
        )

    async def stop(self):
        # This reference installs no consumer and owns no media resource.
        return


async def acquire_incoming_endpoint(hass: HomeAssistant, session_call_id: str, invite: SipInvite, *,
                                    already_answered: bool = False,
                                    source_leg_id: str | None = None) -> LocalMediaEndpoint:
    """Resolve an incoming SIP leg at its one media allocation boundary.

    A previously advertised address is taken from the accepted source staging
    resource. Once the leg exists, its actual port is authoritative for every
    later consumer, regardless of which destination or route is being prepared.
    """
    registry = require_runtime_data(hass).sip
    session = registry.get_session(session_call_id)
    if session is None or not session.live:
        raise RuntimeError("The incoming call no longer exists")
    if source_leg_id is not None:
        source_leg = session.legs.get(source_leg_id)
        if (source_leg is None or source_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or (source_leg.sip_call_id or source_leg.leg_id) != invite.call_id):
            raise RuntimeError("The selected incoming signaling leg has ended or changed")
    else:
        source_client = sip_calls.source_sip_client_for(registry, session_call_id)
        source_leg = sip_calls.client_leg_for(registry, source_client, call_id=session_call_id)
        if source_client is not None and source_leg is None:
            raise RuntimeError("The incoming source signaling leg has ended")
    source_id = source_leg.leg_id if source_leg is not None else invite.call_id
    owner = registry.get_leg_media(session_call_id, source_id)
    audio = owner.audio if owner is not None else None
    if audio is not None:
        if audio.closed:
            raise RuntimeError("The incoming media leg has ended")
        return LocalMediaEndpoint(hass, session_call_id, source_id, audio, invite,
            initial_offer=not already_answered)

    # A Replaces offer can belong to a fresh wire leg in an established public
    # session. Its allocation must never borrow the preceding caller's staging
    # resource merely because both participants share that session identity.
    initial_source = source_leg_id is None or source_id == session.call_id
    preanswered = (registry.resource_for(session_call_id, "preanswered") or {}) if initial_source else {}
    staged = preanswered.get("rtp_reservation") or next(
        (resource.value for resource in session.resources
         if initial_source and resource.name.startswith("pending_bridge_media:")), None)
    accepted_port = preanswered.get("local_rtp_port") or (staged.ports[0] if staged is not None else 0)
    if already_answered and not accepted_port:
        raise RuntimeError("The answered caller has no live media leg")
    allocated = None
    try:
        if not accepted_port:
            # Keep the caller's pair exclusive while the destination rings.
            # The permanent stream adopts both sockets before we release the reservation.
            allocated = staged = reserve_rtp_ports(hass, count=1)
            accepted_port = staged.ports[0]
            staged.bind_audio_sockets()
        audio = acquire_audio_leg(hass, invite, int(accepted_port), reservation=staged)
        try:
            attach_leg_media(hass, session_call_id, source_id, "audio", audio)
        except BaseException:
            # Until attachment succeeds we own the newly promoted pair.
            # A staged source may instead belong to a previous transaction.
            if allocated is not None:
                await audio.close()
            raise
        return LocalMediaEndpoint(hass, session_call_id, source_id, audio, invite,
            initial_offer=not already_answered)
    finally:
        if allocated is not None:
            allocated.release()
