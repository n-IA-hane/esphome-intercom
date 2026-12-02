"""Prepare and replace media connections without moving signaling legs.

Every route uses the same transaction: prepare consumers, validate their exact
predecessors, publish all audio/video attachments in one event-loop turn, then
retire the previous consumers. RTP/RTCP, codec state and leases stay on CallLeg.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging

from .audio_media_leg import acquire_audio_leg
from .endpoint_session import LegPhase, SessionHandoff
from .local_call_media import ApplicationCallSource, LocalCallMedia
from .media_leg import MediaConnection
from .media_ports import RtpPortReservation, attach_leg_media
from .runtime_data import require_runtime_data
from .session_cleanup import async_wait_for_cleanup
from .sip_bridge import invite_rtp_peer
from .sip_rtp_bridge import RtpPeer, SipRtpRelay


_LOGGER = logging.getLogger(__name__)


def publish_browser_participant(source, session):
    """Retain the selected browser document independently of its SIP peer.

    Callers publish this inside their existing SessionHandoff. A local call
    already has its permanent participant; a direct SIP/browser conversation
    materializes that same browser identity without an RTP endpoint or codec.
    """
    from .endpoint_session import LegKind, LegPhase

    registry = require_runtime_data(source.hass).sip
    endpoint_id, document = source.call.caller_endpoint_id, source.call.caller_media_owner_id
    if (registry.get_session(session.call_id) is not session or not session.live
            or endpoint_id not in session.endpoint_claims):
        raise RuntimeError("The retained browser no longer owns its call")
    identities = (f"local:{endpoint_id}", f"browser:{endpoint_id}") if source.snapshot is not None else (
        f"browser:{endpoint_id}", f"local:{endpoint_id}")
    leg = next((session.legs[key] for key in identities if key in session.legs
        and session.legs[key].kind is LegKind.BROWSER and session.legs[key].dialog is None
        and session.legs[key].endpoint_id == endpoint_id
        and session.legs[key].phase not in {LegPhase.CLOSING, LegPhase.CLOSED}), None)
    if leg is None:
        participants = [candidate for candidate in session.legs.values()
            if candidate.kind is LegKind.BROWSER and candidate.dialog is None
            and candidate.endpoint_id == endpoint_id
            and candidate.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]
        if len(participants) > 1:
            raise RuntimeError("The retained browser has multiple active participants")
        leg = participants[0] if participants else None
    if leg is None:
        identity = f"browser:{endpoint_id}"
        if identity in session.legs:
            raise RuntimeError("The retained browser identity belongs to another participant")
        leg = registry.add_leg(session.call_id, identity, role="ha_softphone", state="in_call",
            endpoint_id=endpoint_id)
    if leg.media_client_id and document and leg.media_client_id != document:
        raise RuntimeError("The retained browser document changed")
    if document:
        leg.media_client_id = document
    return leg


class DirectBrowserConnection:
    """One browser PCM consumer connected directly to a permanent SIP leg."""

    def __init__(self, hass, audio_leg, *, session_call_id, endpoint_id,
                 active_session=None, video_relay=None, video_attachment=None):
        self.hass = hass
        self.audio_leg = audio_leg
        self.session_call_id = session_call_id
        self.endpoint_id = endpoint_id
        self.active_session = active_session
        self.video_relay = video_relay
        self.video_attachment = video_attachment
        self._connection = None
        self._stopped = False
        self._committed = False
        self._previous_browser_attachment = None
        self._prepared_browser_attachment = None
        self._audio_update = None
        self._video_upgrade_task = None
        self._stop_task = None
        self.on_media_route_changed = self.on_media_processing_changed = None

    @property
    def video_components(self):
        return tuple(item for item in (self.video_relay, self.video_attachment) if item is not None)

    def publish_video_connection(self, *, video_relay=None, video_attachment=None):
        """Publish committed video tokens while preserving the exact PCM token."""
        previous = self.video_components
        previous_items = {id(item) for component in previous for item in component.prepared_attachments}
        retained = [(prepared, attachment) for prepared, attachment in
            zip(self._connection.prepared, self._connection.attachments, strict=True)
            if id(prepared) not in previous_items]
        components = tuple(item for item in (video_relay, video_attachment) if item is not None)
        additions = tuple(prepared for component in components for prepared in component.prepared_attachments)
        attachments = tuple(prepared.committed for prepared in additions)
        if (self._stopped or not self._committed
                or any(not attachment.current for _, attachment in retained)
                or any(attachment is None or not attachment.current for attachment in attachments)):
            raise RuntimeError("The browser media connection changed before video publication")
        combined = MediaConnection(*(prepared for prepared, _ in retained), *additions)
        combined.attachments = tuple(attachment for _, attachment in retained) + attachments
        self._connection = combined
        self.video_relay, self.video_attachment = video_relay, video_attachment
        return previous

    @property
    def local_port(self):
        return self.audio_leg.local_port

    @property
    def media_route(self):
        contract = self.audio_leg.contract
        pcm = all(fmt.encoding in {"L8", "L16", "L24", "L32"}
                  for fmt in (contract.send_format, contract.recv_format))
        return "direct" if pcm and not getattr(self.video_relay, "transcoding", False) else "ha_transcoding"

    @property
    def connected(self):
        return bool(self._committed and not self._stopped
                    and self._connection is not None
                    and all(item.current for item in self._connection.attachments))

    async def prepare(self, *, allow_detached=False, audio_update=None):
        if self._stopped:
            raise RuntimeError("The browser connection ended")
        active = self.active_session
        if active is None:
            active = require_runtime_data(self.hass).media.sessions_for("audio").get(
                (self.session_call_id, self.endpoint_id))
        if active is None and not allow_detached:
            raise RuntimeError("The selected browser has not prepared its media")
        self.active_session = active
        if audio_update is not None and audio_update.leg is not self.audio_leg:
            raise RuntimeError("The accepted browser audio belongs to another SIP leg")
        self._audio_update = audio_update
        components = []
        previous_leg = self.audio_leg
        if active is not None:
            self._previous_browser_attachment = active.prepared_attachment
            previous_leg = active.audio_leg
            self._prepared_browser_attachment = active.prepare_attachment(audio_leg=self.audio_leg,
                **({"media_update": audio_update} if audio_update is not None else {}))
            components.append(self._prepared_browser_attachment)
        else:
            self._prepared_browser_attachment = self.audio_leg.prepare_consumer(self,
                media_update=audio_update)
            self._prepared_browser_attachment.attachment.awaiting_consumer = True
            components.append(self._prepared_browser_attachment)
        from .media_signaling import prepare_browser_audio_strategy
        prepare_browser_audio_strategy(self.hass, self.session_call_id, self.endpoint_id,
            self._prepared_browser_attachment)
        if active is not None and previous_leg is not self.audio_leg:
            # Retargeting the existing browser detaches its former leg in the
            # same transaction. Rollback retains both predecessor tokens.
            components.append(previous_leg.prepare_consumer(self,
                on_packet=lambda *_packet: True))
        for component in self.video_components:
            await component.prepare()
            components.extend(component.prepared_attachments)
        self._connection = MediaConnection(*components)
        self.validate()
        return self

    def validate(self):
        if self._stopped or self._committed or self._connection is None:
            raise RuntimeError("The browser connection is not prepared")
        self._connection.validate()
        for component in self.video_components:
            component.validate()

    @property
    def prepared_attachments(self):
        return self._connection.prepared if self._connection is not None else ()

    def activate(self):
        """Publish the browser binding after the common connection cutover."""
        if self._connection is None or self._stopped:
            raise RuntimeError("The browser connection is not prepared")
        attachments = tuple(item.attachment for item in self._connection.prepared)
        if not attachments or any(not item.current for item in attachments):
            raise RuntimeError("The browser connection was not committed")
        self._connection.attachments = attachments
        if self.active_session is not None:
            self.active_session.activate_attachment()
        for component in self.video_components:
            component.activate()
        self._committed = True

    def commit(self, *, commit_owner=None):
        self.validate()
        try:
            self._connection.commit(flush=False)
            self.activate()
            if commit_owner is not None:
                commit_owner(self)
            self._connection.flush()
        except BaseException:
            self.rollback_activation()
            raise
        self._committed = True
        return self

    def rollback_activation(self):
        """Restore only this transaction's tokens and browser projections."""
        if self._connection is None:
            return False
        restored = self._connection.rollback()
        # A containing MediaConnection can already have restored these exact
        # predecessor tokens. Restore the browser's view of that binding too;
        # never overwrite a later attachment chosen by another operation.
        restored = restored or (bool(self._connection.attachments) and all(
            item.stream.attachment is item.previous for item in self._connection.prepared))
        previous = self._previous_browser_attachment
        if restored:
            self._committed = False
            try:
                if (self.active_session is not None and previous is not None
                        and previous.attachment.current):
                    if self.active_session.prepared_attachment is self._prepared_browser_attachment:
                        self.active_session.prepared_attachment = previous
                    self.active_session.activate_attachment(prepared=previous)
            finally:
                for component in self.video_components:
                    restore = getattr(component, "rollback_activation", None)
                    if restore is not None:
                        restore()
        elif (not self._connection.attachments and self.active_session is not None
                and self.active_session.prepared_attachment is self._prepared_browser_attachment):
            self.active_session.prepared_attachment = previous
        return restored

    async def start(self):
        if self._stopped:
            raise RuntimeError("The browser connection ended")
        if self._committed:
            return
        # Initial routes may commit while the browser is disconnected. Its
        # descriptor later connects the WS through attach_browser; established
        # handoffs use prepare() with the normal playback readiness barrier.
        await self.audio_leg.start()
        await self.prepare(allow_detached=True)
        self.commit()

    def attach_browser(self, active):
        """Record an initial WS attachment already accepted by call policy."""
        prepared = active.prepared_attachment
        if (self._stopped or active.audio_leg is not self.audio_leg
                or prepared is None or not prepared.attachment.current):
            raise RuntimeError("The browser attachment no longer belongs to this connection")
        retained = tuple((candidate, attachment) for candidate, attachment in
            zip(self._connection.prepared, self._connection.attachments, strict=True)
            if attachment.current and attachment is not prepared.attachment
        ) if self._connection is not None else ()
        self.active_session = active
        self._connection = MediaConnection(*(candidate for candidate, _ in retained), prepared)
        self._connection.attachments = (*(attachment for _, attachment in retained), prepared.attachment)
        self._committed = True

    def own_video_upgrade(self, session, coroutine):
        """Keep optional adapter preparation under this committed connection."""
        if self._stopped or self._video_upgrade_task is not None:
            coroutine.close()
            raise RuntimeError("The connection cannot acquire another video improvement")
        self._video_upgrade_task = session.create_task(coroutine,
            name=f"connection-video:{id(self):x}")

    async def wait_for_video_upgrade(self):
        task = self._video_upgrade_task
        if task is not None and task is not asyncio.current_task():
            await async_wait_for_cleanup(task)

    async def stop(self):
        if self._stop_task is None:
            self._stopped = True
            if (not self._committed and self.active_session is not None
                    and self.active_session.prepared_attachment is self._prepared_browser_attachment):
                self.active_session.prepared_attachment = self._previous_browser_attachment
            if self._connection is not None:
                self._connection.detach()
            if self._audio_update is not None:
                self._audio_update.discard()
            self._stop_task = asyncio.create_task(self._finish_stop(), name="voip-browser-connection-stop")
        await async_wait_for_cleanup(self._stop_task)

    async def _finish_stop(self):
        task = self._video_upgrade_task
        if task is not None and task is not asyncio.current_task():
            # This task prepares only local consumers of an already accepted
            # contract. Unlike a sent SIP offer, it has no signaling result to
            # settle before retirement and must not hold up the successor.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for component in self.video_components:
            await component.stop()

    async def rollback(self):
        self.rollback_activation()
        await self.stop()

    def snapshot(self):
        return {"direct_browser": True, "audio": dict(self.audio_leg.counters),
                "local_rtp_port": self.audio_leg.local_port}


def application_rtp_peer(source):
    if not isinstance(source, ApplicationCallSource):
        return invite_rtp_peer(source)
    return RtpPeer(source.remote_rtp_host, source.remote_rtp_port, source.recv_format.payload_type,
        rtcp_host=source.remote_audio_rtcp_host, rtcp_port=source.remote_audio_rtcp_port,
        rtcp_minimum_interval=source.audio_rtcp_min_interval,
        audio_rtcp_allowed=source.audio_rtcp_allowed,
        audio_format=source.recv_format.audio_format, rtp_format=source.recv_format,
        inbound_rtp_formats=source.recv_formats, outbound_rtp_formats=source.send_formats,
        match_received_codec=source.match_received_codec,
        send_payload_type=source.send_format.payload_type, send_audio_format=source.send_format.audio_format,
        send_rtp_format=source.send_format, dtmf_payload_type=source.dtmf_payload_type,
        dtmf_clock_rate=source.dtmf_clock_rate, dtmf_events=source.dtmf_events,
        inbound_dtmf_formats=source.recv_dtmf_formats, outbound_dtmf_formats=source.send_dtmf_formats,
        send_dtmf_payload_type=source.send_dtmf_payload_type, send_dtmf_clock_rate=source.send_dtmf_clock_rate,
        send_dtmf_events=source.send_dtmf_events, can_send=source.local_audio_direction in {"recvonly", "sendrecv"},
        can_receive=source.local_audio_direction in {"sendonly", "sendrecv"} and not source.remote_audio_connection_held,
        connection_held=source.remote_audio_connection_held, signaling_host=source.source_host)


def application_answer_sdp(media, local_ip):
    """Answer an initial application leg with its actual owned audio contract."""
    from .core.sdp import build_answer_directional

    source = media.invite
    return build_answer_directional(local_ip, local_ip, media.local_rtp_port,
        source.send_format, source.recv_format,
        recv_formats=source.recv_formats, send_formats=source.send_formats,
        audio_rtcp=source.audio_rtcp_min_interval > 0,
        remote_sdp=source.remote_sdp, dtmf_direction=getattr(source, "dtmf_direction", None))


async def connect_application(hass, relay, side, contract, on_complete, *,
                              reservation=None, owner_leg_id=None):
    """Attach an application to an established leg through the common swap."""
    if side not in {"left", "right"} or relay._stop_requested:
        raise ValueError("An application connection requires a live source leg")
    audio = getattr(relay, f"{side}_media")
    endpoint = LocalMediaEndpoint(hass, contract.call_id,
        owner_leg_id or contract.call_id, audio, contract)
    return await connect_source_application(endpoint, on_complete)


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
    registry.attach_media(session.call_id, {"audio_leg": media.audio_leg,
        "local_rtp_port": media.local_rtp_port, "final_response_sent": True,
        "audio_rtp_source": media.rtp_source}, provisional=True)
    registry.set_pending_invite(session.call_id, media.invite)
    if current is not None and current is not media or previous_descriptor is not None:
        from .endpoint_session import CleanupStage
        from .media_reservation import release_media_reservation
        name = f"retired_application:{id(media):x}"

        async def retire(_reason=""):
            try:
                if current is not None and current is not media:
                    await current.stop()
            finally:
                if previous_descriptor is not None:
                    release_media_reservation(previous_descriptor)
                if session.live:
                    session.release_resource(name, value=retire)

        session.add_resource(name, retire, retire, stage=CleanupStage.MEDIA)
        session.create_task(retire(), name=name)


@dataclass(slots=True)
class PreparedApplicationConnection:
    """One staged PCM application and its optional video-hold connection."""

    source: object
    media: LocalCallMedia
    owner: object
    token: object
    components: tuple
    connection: MediaConnection
    validate_source: object = None
    video_lock: object = None
    committed: bool = False
    retired: bool = False

    def validate(self):
        registry = require_runtime_data(self.source.hass).sip
        session = registry.get_session(self.token.call_id, generation=self.token.generation)
        if (self.committed or self.retired or session is None or not session.live
                or registry.get_leg_media(self.source.session_call_id, self.source.owner_leg_id) is not self.owner
                or self.owner.audio is not self.source.audio_leg):
            raise RuntimeError("The source signaling leg changed during application preparation")
        if self.video_lock is not session.video_intent_lock or not self.video_lock.locked():
            raise RuntimeError("The source media negotiation guard has been released")
        if self.validate_source is not None:
            self.validate_source()
        self.connection.validate()

    def commit(self, *, publish=None):
        self.validate()
        try:
            self.connection.commit(flush=False)
            for component in self.components:
                component.activate()
            # Policy may detach the preceding local bridge only after its
            # replacement consumers (including video hold) own their tokens.
            # Publish the application before releasing buffered first media.
            if publish is not None:
                publish(self.media)
            self.connection.flush()
        except BaseException:
            self.rollback_activation()
            raise
        finally:
            self.release_guard()
        self.committed = True
        return self.media

    def rollback_activation(self):
        restored = self.connection.rollback()
        if restored:
            for component in reversed(self.components):
                restore = getattr(component, "rollback_activation", None)
                if restore is not None:
                    restore()
        return restored

    def release_guard(self):
        lock, self.video_lock = self.video_lock, None
        if lock is not None:
            lock.release()

    async def rollback(self):
        if self.retired:
            return
        self.retired = True
        try:
            self.rollback_activation()
            await async_wait_for_cleanup(asyncio.create_task(self.media.stop(),
                name="voip-discard-application-connection"))
            for component in self.components:
                if component is not self.media:
                    await component.stop()
        finally:
            self.release_guard()


async def prepare_source_application(source, on_complete, *, validate_source=None):
    """Stage consumers while the preceding route continues to own its tokens."""
    from .video_media_leg import VideoHoldConnection, video_leg

    registry = require_runtime_data(source.hass).sip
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
        media = LocalCallMedia(source.hass, invite=source.invite,
            local_rtp_port=source.audio_leg.local_port, reservation=None,
            on_complete=on_complete, audio_leg=source.audio_leg,
            owner_leg_id=source.owner_leg_id, session_call_id=source.session_call_id)
        components = [media]
        await media.prepare()
        if owner.video is not None and video_leg(owner.video).peer is not None:
            hold = media.video_hold = VideoHoldConnection(owner.video)
            await hold.prepare()
            components.append(hold)
        connection = MediaConnection(*(attachment for item in components
            for attachment in item.prepared_attachments))
        prepared = PreparedApplicationConnection(source, media, owner, session.token,
            tuple(components), connection, validate_source, session.video_intent_lock)
        prepared.validate()
        return prepared
    except BaseException:
        try:
            if media is not None:
                await async_wait_for_cleanup(asyncio.create_task(media.stop(),
                    name="voip-discard-application-connection"))
        finally:
            session.video_intent_lock.release()
        raise


async def connect_source_application(source, on_complete, *, validate_source=None):
    """Connect any retained signaling leg through the common staged primitive."""
    prepared = await prepare_source_application(source, on_complete,
        validate_source=validate_source)
    try:
        return prepared.commit()
    except BaseException:
        await prepared.rollback()
        raise


async def connect_existing_application(hass, session, on_complete, *, local_source=None):
    """Resolve the current participant and prepare its next PCM application."""
    registry = require_runtime_data(hass).sip
    if registry.get_session(session.call_id) is not session or not session.live:
        raise RuntimeError("The selected application call ended")
    owned = registry.resource_for(session.call_id, "owned_sip_source")
    if owned is not None:
        return await owned.adopt_application(on_complete, connected_party=session.callee)
    previous = registry.resource_for(session.call_id, "relay")
    if isinstance(previous, LocalCallMedia):
        return await connect_source_application(previous, on_complete)
    retained = (registry.resource_for(session.call_id, "preanswered") or {}).get("retained_source_media")
    if retained is not None:
        return await retained.adopt_for_application(hass, registry, on_complete)
    if local_source is not None:
        return await connect_local_application(local_source, on_complete)
    return None


@dataclass(slots=True)
class CallMediaSource:
    """The core's captured source for an admitted routing decision."""

    hass: object
    session: object
    invite: object
    preanswered: object
    application: object = None
    retained: object = None
    owned: object = None

    @classmethod
    def capture(cls, hass, session, invite, *, application=None, owned=None):
        registry = require_runtime_data(hass).sip
        if registry.get_session(session.call_id) is not session or not session.live:
            raise RuntimeError("The selected source call ended")
        current_application = (application.media if application is not None
            and isinstance(application.media, LocalCallMedia)
            and registry.resource_for(session.call_id, "relay") is application.media else None)
        pending = registry.resource_for(session.call_id, "preanswered")
        if owned is not None:
            owned.validate()
            pending = {"final_response_sent": True, "rtp_reservation": owned.reservation}
        retained = (pending or {}).get("retained_source_media")
        if retained is not None:
            retained.validate(registry)
            invite = retained.caller_invite
        return cls(hass, session, invite, pending, current_application, retained, owned)

    def reserve_destination(self, *, application=False, local_source=None):
        """Own only initial inventory; existing participants keep their leases."""
        retained = bool(self.owned or self.application or self.retained)
        allocation = None if retained else (self.preanswered or {}).get("rtp_reservation")
        borrowed = allocation is not None
        if allocation is None and not (application and (retained or local_source is not None)):
            allocation = RtpPortReservation.allocate(self.hass)
        return allocation, borrowed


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
                allocated = reservation = RtpPortReservation.allocate(hass)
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
    from .core.sdp import build_answer_directional

    return build_answer_directional(local_ip, local_ip, audio_port,
        contract.send_format, contract.recv_format,
        recv_formats=contract.recv_formats, send_formats=contract.send_formats,
        audio_rtcp=contract.audio_rtcp_min_interval > 0,
        remote_sdp=contract.remote_sdp, dtmf_direction=getattr(contract, "dtmf_direction", None),
        **({"video_port": video_port,
            "video_format": video_answer.video_format,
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
    owned_source: object | None = None
    video_relay: object | None = None
    video_holds: tuple = ()
    destination_update: object | None = None
    source_update: object | None = None
    video_answer: object | None = None
    source_video_answer: object | None = None
    reservation: object | None = None
    deferred_video: bool = False
    video_destination_client: object | None = None
    signaling_guards: tuple = ()
    committed: bool = False
    retired: bool = False

    @classmethod
    async def prepare_outbound(cls, source, winner):
        """Connect a selected source to one answered outbound participant."""
        from .owned_sip_source import OwnedSipSource

        client = winner.client
        if client.dialog is None:
            raise RuntimeError("The selected outbound participant has not answered")
        destination = ApplicationCallSource.from_client(client,
            call_id=client.dialog_ids.call_id, caller=winner.member, allow_video=True)
        owned_source = source if isinstance(source, OwnedSipSource) else None
        if owned_source is not None:
            owned_source.validate()
        return await cls.prepare(source, destination, reservation=winner.ports,
            right_port=client.dialog.local_rtp_port, owned_source=owned_source,
            destination_client=client)

    @classmethod
    async def prepare_owned_source(cls, source, remote_invite, reservation=None, **kwargs):
        source.validate()
        return await cls.prepare(source, remote_invite,
            reservation=reservation, owned_source=source, **kwargs)

    @classmethod
    async def prepare(cls, media, remote_invite, *, reservation=None,
                      right_port=None, destination_leg_id=None, owned_source=None,
                      destination_client=None, provisional_destination=None):
        from .config import transport_config
        from .const import CONF_VIDEO_TRANSCODING
        from .sip_bridge import async_prepare_invite_pair_video, dialog_video_rtp_peer
        from .video_media_leg import VideoHoldConnection, video_leg

        hass = media.hass
        registry = require_runtime_data(hass).sip
        source_id = media.owner_leg_id
        session_id = media.session_call_id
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
        accepted_destination = destination_client or registry.sip_client_for(target_id)
        if provisional_destination is not None and provisional_destination is not remote_invite:
            raise ValueError("The provisional destination must be the selected early contract")
        from .connection_negotiation import retained_signaling_guard
        signaling_guards = tuple(guard for guard in (
            retained_signaling_guard(hass, source_id),
            retained_signaling_guard(hass, target_id, client=accepted_destination,
                provisional_candidate=provisional_destination),
        ) if guard is not None)
        # Two already admitted audio legs can connect before optional video
        # recovery. An incoming offer still needs the ordinary staged answer
        # below: it has not accepted an audio contract yet.
        deferred_video = bool(not getattr(media, "initial_offer", False)
            and accepted_destination is not None and accepted_destination.dialog is not None
            and (getattr(source, "video_format", None) is not None
                or getattr(remote_invite, "video_format", None) is not None))
        relay = video = destination_update = source_update = None
        holds = []
        try:
            from .connection_negotiation import prepare_retained_source
            source_update = (None if deferred_video else
                await prepare_retained_source(hass, media, remote_invite))
            if source_update is not None:
                source = source_update.candidate_invite
            if destination_client is None and destination_owner is not None and (
                    registry.resolve_session_id(target_id) != registry.resolve_session_id(session_id)):
                destination_client = registry.sip_client_for(target_id)
            if (destination_client is not None and not deferred_video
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
            relay.prepare_signaling(hass, session_id, source_id, target_id)
            await relay.prepare(left_update=(source_update.audio_update if source_update is not None else None),
                right_update=(destination_update.audio_update
                if destination_update is not None else None))
            video_answer = source_video_answer = None
            video_refused = any(update is not None and update.video_refused
                for update in (source_update, destination_update))
            if (not deferred_video and not video_refused and getattr(source, "video_format", None) is not None
                    and getattr(remote_invite, "video_format", None) is not None):
                source_peer = (source_update.video_peer() if source_update is not None else
                    video_leg(source_owner.video).peer if source_owner.video is not None else None)
                video, source_video_answer, video_answer = await async_prepare_invite_pair_video(
                    hass, source, remote_invite, call_id=session_id,
                    left_leg_id=source_id, right_leg_id=target_id, left_peer=source_peer,
                    right_peer=(dialog_video_rtp_peer(destination_update.candidate_dialog)
                        if destination_update is not None else None),
                    enable_transcoding=transcoding)
                if video is not None:
                    await video.prepare()
                    relay.attach_video_relay(video)
            if video is None:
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
                        accepted_client = registry.sip_client_for(target_id)
                        accepted = accepted_client.dialog if accepted_client is not None else None
                        if accepted is not None and accepted.video_format is not None:
                            peer = dialog_video_rtp_peer(accepted)
                    if peer is not None:
                        hold = VideoHoldConnection(owner.video, peer)
                        await hold.prepare()
                        holds.append(hold)
                relay.video_holds = tuple(holds)
            components = [relay, *(item for item in (video, *holds) if item is not None)]
            connection = MediaConnection(*(attachment for item in components
                for attachment in item.prepared_attachments))
            result = cls(media, source, remote_invite, relay, connection,
                destination_owner, destination_new, target_id, session_id,
                owned_source=owned_source, video_relay=video, video_holds=tuple(holds),
                destination_update=destination_update,
                source_update=source_update,
                video_answer=video_answer, source_video_answer=source_video_answer,
                reservation=reservation, deferred_video=deferred_video,
                video_destination_client=accepted_destination, signaling_guards=signaling_guards)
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
                            await _discard_destination_owner(hass, session_id, target_id,
                                destination_owner, destination_new)

            await async_wait_for_cleanup(asyncio.create_task(discard_prepared(),
                name="voip-discard-prepared-connection"))
            raise

    def validate(self):
        if self.committed or self.retired:
            raise RuntimeError("The media connection has already settled")
        registry = require_runtime_data(self.media.hass).sip
        session = registry.get_session(registry.resolve_session_id(self.session_call_id))
        if session is None or not session.live:
            raise RuntimeError("The call ended during connection preparation")
        if self.owned_source is not None:
            self.owned_source.validate()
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
        self.validate()
        registry = require_runtime_data(self.media.hass).sip
        session = registry.get_session(registry.resolve_session_id(self.session_call_id))
        try:
            with SessionHandoff(registry, session, *ownership_sessions) as handoff:
                if preserve_handoff is not None:
                    preserve_handoff(handoff)
                if self.owned_source is not None:
                    handoff.preserve(self.owned_source, "adopted", "successor", "previous_watcher",
                        "previous_connection", "retired_descriptor", "retired_preanswered", "retired_media_owners")
                self.connection.commit(flush=False)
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
                if self.owned_source is not None:
                    self.owned_source.adopted = True
                    self.owned_source.successor = self.relay
                    self.owned_source._commit_resources()
                self.connection.flush()
        except BaseException:
            self.connection.rollback()
            if self.video_relay is not None:
                self.video_relay.rollback_activation()
            for hold in self.video_holds:
                hold.rollback_activation()
            raise
        self.committed = True
        from .media_signaling import publish_connection_identity
        publish_connection_identity(self.relay.prepared_attachments)
        if self.destination_update is not None:
            self.destination_update.finalize()
        if self.source_update is not None:
            self.source_update.finalize()
        if self.deferred_video and commit_owner is not None:
            self.relay.own_video_upgrade(session, self._complete_video())
        return self.relay

    async def _complete_video(self):
        """Improve the committed connection without withholding its audio.

        Each accepted SIP revision is applied to its permanent media owner
        before the next offer or video-worker preparation. Failures after this
        point keep that actual contract; no rollback to a pre-handoff route is
        valid. The final video swap is fenced by the committed audio tokens.
        """
        from .config import transport_config
        from .const import CONF_VIDEO_TRANSCODING
        from .connection_negotiation import prepare_retained_source, prepare_retained_destination
        from .sip_bridge import async_prepare_invite_pair_video
        from .video_media_leg import video_leg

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
                update = await prepare_retained_source(hass, source, destination, apply_to_current=True)
                if update is not None:
                    source.invite = update.candidate_invite
                    self.invite = source.invite
                    if not current() or update.video_refused:
                        return
                client = self.video_destination_client
                if not current() or client is None or client.dialog is None:
                    return
                update = await prepare_retained_destination(hass, source.invite,
                    client, session_call_id=session.call_id, apply_to_current=True)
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
                await asyncio.gather(*(hold.stop() for hold in previous))
                if current():
                    from .call_projection import publish_media_route
                    publish_media_route(hass, session.call_id, relay.media_route)
        except asyncio.CancelledError:
            raise
        except (ValueError, RuntimeError, OSError):
            # Signaling owners handle terminal failures. Refusal, stale
            # operations and unavailable video never undo admitted audio.
            _LOGGER.debug("Optional connection video did not complete call_id=%s",
                session.call_id, exc_info=True)
        finally:
            if video is not None and not published:
                if connection is not None:
                    connection.rollback()
                await async_wait_for_cleanup(asyncio.create_task(video.stop(),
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
        if self.deferred_video and self.relay._video_upgrade_task is None:
            registry = require_runtime_data(self.media.hass).sip
            session = registry.get_session(registry.resolve_session_id(self.session_call_id))
            if (session is not None and session.live
                    and registry.resource_for(session.call_id, "relay") is self.relay):
                self.relay.own_video_upgrade(session, self._complete_video())
        if self.owned_source is not None:
            await self.owned_source._retire_browser_connection()
        else:
            await self.media.stop()
        await self.relay.wait_for_video_upgrade()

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
                        await _discard_destination_owner(self.media.hass, self.session_call_id,
                            self.destination_leg_id, self.destination_owner, self.destination_new,
                            unpublished_only=True)

        await async_wait_for_cleanup(asyncio.create_task(discard_prepared(),
            name="voip-rollback-prepared-connection"))


@dataclass(slots=True)
class PreparedBrowserConnection:
    """Prepare a retained browser against a permanent destination SIP leg."""

    media: object
    destination: object
    relay: DirectBrowserConnection
    destination_owner: object
    destination_new: bool
    destination_leg_id: str
    session_call_id: str
    source_media_descriptor: dict
    previous_connection: object | None = None
    video_relay: object | None = None
    video_answer: object | None = None
    source_video_answer: object | None = None
    offered_video: object | None = None
    deferred_video: bool = False
    signaling_guard: object | None = None
    video_control: object | None = None
    committed: bool = False
    retired: bool = False

    @classmethod
    async def prepare_outbound(cls, source, winner):
        """Use the already accepted UAC leg for the retained browser source."""
        from .audio_media_leg import acquire_client_audio

        client = winner.client
        if client.dialog is None:
            raise RuntimeError("The selected outbound participant has not answered")
        acquire_client_audio(source.hass, client, call_id=source.token.call_id,
            reservation=winner.ports)
        destination = ApplicationCallSource.from_client(client,
            call_id=client.dialog_ids.call_id, caller=winner.member, allow_video=True)
        client_leg = source.registry.client_leg_for(client, call_id=source.token.call_id)
        if client_leg is None:
            raise RuntimeError("The selected outbound signaling leg has ended")
        from .connection_negotiation import retained_signaling_guard
        guard = retained_signaling_guard(source.hass, client_leg.leg_id, client=client)
        prepared = await cls.prepare(source, destination,
            destination_leg_id=client_leg.leg_id,
            deferred_video=bool(source.invite.video_format is not None and destination.video_format is not None),
            signaling_guard=guard)
        prepared.offered_video = winner.video_relay
        return prepared

    @classmethod
    async def prepare(cls, source, remote_invite, *, destination_leg_id=None,
                      deferred_video=False, signaling_guard=None):
        from .config import transport_config
        from .const import CONF_VIDEO_TRANSCODING
        from .sip_bridge import async_prepare_invite_pair_video
        from .video_browser_connection import VideoBrowserConnection

        if source.committed:
            source.validate_application_source()
        else:
            source.validate()
        hass, session_id = source.hass, source.token.call_id
        runtime = require_runtime_data(hass)
        registry = runtime.sip
        target_id = destination_leg_id or remote_invite.call_id
        endpoint_id = source.call.caller_endpoint_id
        owner = registry.get_leg_media(session_id, target_id)
        created = owner is None
        relay = video = None
        previous = registry.resource_for(session_id, "relay")
        try:
            owner, created = _acquire_destination_audio(hass, session_id, target_id, remote_invite)
            relay = DirectBrowserConnection(hass, owner.audio,
                session_call_id=session_id, endpoint_id=endpoint_id,
                active_session=runtime.media.sessions_for("audio").get((session_id, endpoint_id)))
            source_video_answer = video_answer = None
            if not deferred_video and source.invite.video_format is not None and remote_invite.video_format is not None:
                video, source_video_answer, video_answer = await async_prepare_invite_pair_video(
                    hass, source.invite, remote_invite, call_id=session_id,
                    left_leg_id=f"local:{endpoint_id}", right_leg_id=target_id,
                    left_peer=source.video_offer_peer(),
                    enable_transcoding=bool(transport_config(hass).get(CONF_VIDEO_TRANSCODING, False)))
                relay.video_relay = video
            descriptor = source.prepare_bridge_media(relay, source_video_answer)
            active_video = runtime.media.sessions_for("video").get((session_id, endpoint_id))
            if active_video is not None and not deferred_video:
                relay.video_attachment = VideoBrowserConnection(active_video,
                    descriptor.get("video_stream"), descriptor.get("invite"),
                    direction=descriptor.get("video_direction", "inactive"),
                    camera_send=descriptor.get("camera_send_authorized", False))
            await owner.audio.start()
            await relay.prepare(allow_detached=True)
            source.prepare_handoff(video_prepared=True)
            result = cls(source, remote_invite, relay, owner, created, target_id,
                session_id, descriptor, previous_connection=previous, video_relay=video,
                video_answer=video_answer, source_video_answer=source_video_answer,
                deferred_video=deferred_video, signaling_guard=signaling_guard)
            result.validate()
            return result
        except BaseException:
            source.rollback_handoff()
            async def discard_prepared():
                try:
                    if relay is not None:
                        await relay.rollback()
                    elif video is not None:
                        await video.stop()
                finally:
                    await _discard_destination_owner(hass, session_id, target_id, owner, created)

            await async_wait_for_cleanup(asyncio.create_task(discard_prepared(),
                name="voip-discard-browser-connection"))
            raise

    def validate(self):
        if self.committed or self.retired:
            raise RuntimeError("The browser connection has already settled")
        if self.signaling_guard is not None:
            self.signaling_guard()
        source = self.media
        if source.committed:
            source.validate_application_source()
        else:
            source.validate()
        runtime = require_runtime_data(source.hass)
        active = runtime.media.sessions_for("audio").get(
            (self.session_call_id, source.call.caller_endpoint_id))
        if active is not self.relay.active_session:
            raise RuntimeError("The browser media owner changed during preparation")
        owner = runtime.sip.get_leg_media(self.session_call_id, self.destination_leg_id)
        if owner is not self.destination_owner or owner.audio is not self.relay.audio_leg:
            raise RuntimeError("The destination signaling leg no longer owns its media")
        self.relay.validate()

    async def acquire_source(self):
        self.validate()

    def commit(self, *, commit_owner=None):
        self.validate()
        source = self.media
        registry = require_runtime_data(source.hass).sip
        session = registry.get_session(self.session_call_id)
        def publish(relay):
            if not source.committed:
                source.pause()
                source.commit(keep_media=True)
            publish_browser_participant(source, session)
            if commit_owner is not None:
                commit_owner(relay)
        try:
            with SessionHandoff(registry, session) as handoff:
                source.preserve_handoff(handoff)
                result = self.relay.commit(commit_owner=publish)
        except BaseException:
            self.relay.rollback_activation()
            source.rollback_handoff()
            raise
        self.committed = True
        source.finalize_handoff()
        if self.deferred_video:
            self.video_control = session.control
            self.relay.own_video_upgrade(session, self._complete_video())
        return result

    async def _complete_video(self):
        """Attach optional accepted video after the browser's audio cutover.

        The UAC already accepted the full SDP. This operation only prepares
        its local video consumers; it neither renegotiates nor rolls back that
        contract when a decoder, document or connection has meanwhile changed.
        """
        from .config import transport_config
        from .const import CONF_VIDEO_TRANSCODING
        from .sip_bridge import async_prepare_invite_pair_video
        from .video_browser_connection import VideoBrowserConnection

        source, relay = self.media, self.relay
        runtime = require_runtime_data(source.hass)
        registry = runtime.sip
        session = registry.get_session(self.session_call_id, generation=source.token.generation)
        if session is None:
            return
        participant = session.browser_participant(source.call.caller_endpoint_id)
        descriptor = self.source_media_descriptor
        video = attachment = connection = None
        published = False

        def current():
            if (registry.get_session(session.call_id, generation=session.generation) is not session
                    or not session.live or session.control is not self.video_control
                    or registry.resource_for(session.call_id, "relay") is not relay
                    or registry.resource_for(session.call_id, "softphone_media") is not descriptor
                    or session.browser_participant(source.call.caller_endpoint_id) is not participant
                    or source.call.caller_endpoint_id not in session.endpoint_claims
                    or not relay.connected
                    or registry.get_leg_media(session.call_id, self.destination_leg_id) is not self.destination_owner):
                return False
            if self.signaling_guard is not None:
                self.signaling_guard()
            return True

        try:
            async with session.video_intent_lock:
                if not current():
                    return
                video, source_answer, _target_answer = await async_prepare_invite_pair_video(
                    source.hass, source.invite, self.destination, call_id=session.call_id,
                    left_leg_id=f"local:{source.call.caller_endpoint_id}", right_leg_id=self.destination_leg_id,
                    left_peer=source.video_offer_peer(),
                    enable_transcoding=bool(transport_config(source.hass).get(CONF_VIDEO_TRANSCODING, False)))
                if video is None or not current():
                    return
                candidate = source.prepare_bridge_media(relay, source_answer, video_relay=video)
                active = runtime.media.sessions_for("video").get((session.call_id, source.call.caller_endpoint_id))
                if active is not None:
                    attachment = VideoBrowserConnection(active, candidate.get("video_stream"), candidate.get("invite"),
                        direction=candidate.get("video_direction", "inactive"),
                        camera_send=candidate.get("camera_send_authorized", False))
                components = tuple(item for item in (video, attachment) if item is not None)
                for component in components:
                    await component.prepare()
                    if not current():
                        return
                connection = MediaConnection(*(prepared for component in components
                    for prepared in component.prepared_attachments))
                connection.validate()
                previous = dict(descriptor)
                previous_connection = relay._connection
                with registry.state_operation():
                    try:
                        connection.commit(flush=False)
                        for component in components:
                            component.activate()
                        relay.publish_video_connection(video_relay=video, video_attachment=attachment)
                        descriptor.clear()
                        descriptor.update(candidate)
                        connection.flush()
                        session.state_changed()
                    except BaseException:
                        connection.rollback()
                        for component in reversed(components):
                            component.rollback_activation()
                        if relay.video_relay is video:
                            relay.video_relay = relay.video_attachment = None
                            relay._connection = previous_connection
                        if registry.resource_for(session.call_id, "softphone_media") is descriptor:
                            descriptor.clear()
                            descriptor.update(previous)
                        session.state_changed()
                        raise
                published = True
                if attachment is not None:
                    await attachment.finalize()
        except asyncio.CancelledError:
            raise
        except (ValueError, RuntimeError, OSError):
            _LOGGER.debug("Optional browser video did not complete call_id=%s", session.call_id, exc_info=True)
        finally:
            if not published:
                if connection is not None:
                    connection.rollback()
                async def discard():
                    try:
                        if attachment is not None:
                            await attachment.stop()
                    finally:
                        if video is not None:
                            await video.stop()
                await async_wait_for_cleanup(asyncio.create_task(discard(),
                    name="voip-discard-browser-video"))

    def answer_sdp(self, local_ip):
        return _connection_answer_sdp(self.destination, local_ip, self.destination_owner.audio.local_port,
            video_answer=self.video_answer,
            video_port=self.video_relay.right_port if self.video_answer is not None else 0)

    async def retire_previous(self):
        if not self.committed:
            raise RuntimeError("The browser connection has not committed")
        if self.previous_connection is not None and self.previous_connection is not self.relay:
            await self.previous_connection.stop()
        if self.offered_video is not None and self.offered_video is not self.video_relay:
            await self.offered_video.stop()

    async def rollback(self):
        if self.retired or self.committed:
            return
        self.retired = True
        self.media.rollback_handoff()

        async def discard_prepared():
            try:
                await self.relay.rollback()
            finally:
                await _discard_destination_owner(self.media.hass, self.session_call_id,
                    self.destination_leg_id, self.destination_owner, self.destination_new,
                    unpublished_only=True)

        await async_wait_for_cleanup(asyncio.create_task(discard_prepared(),
            name="voip-rollback-browser-connection"))


async def prepare_pickup_connection(hass, session, source, incoming, *,
                                    local_source=None, application=None):
    """Prepare selected pickup participants with one accepted source contract."""
    if local_source is not None:
        prepared = await PreparedBrowserConnection.prepare(local_source, incoming,
            destination_leg_id=incoming.call_id)
        return prepared, True
    selected = CallMediaSource.capture(hass, session, source, application=application)
    already_answered = bool(selected.application is not None
        or isinstance(selected.invite, ApplicationCallSource)
        or (selected.preanswered or {}).get("final_response_sent")
        or selected.invite.initial_response_sent)
    endpoint = selected.application
    if endpoint is None:
        endpoint = await acquire_incoming_endpoint(hass, session.call_id, selected.invite,
            already_answered=already_answered)
    prepared = await PreparedMediaConnection.prepare(endpoint, incoming,
        destination_leg_id=incoming.call_id)
    return prepared, already_answered


def local_pickup_source(hass, session, incoming, local_ip):
    """Resolve the browser adapter's offer at the media endpoint boundary."""
    from .local_softphone_runtime import PendingLocalSource, local_softphone_bridge

    runtime = require_runtime_data(hass)
    snapshot = (local_softphone_bridge(hass).get_call(session.call_id)
        if runtime.sip.resource_for(session.call_id, "browser_connection") is not None else None)
    return PendingLocalSource(hass, snapshot, local_ip,
        int(runtime.transport_config["sip_port"]), call_id=session.call_id,
        video_peer_format=incoming.send_video_format if incoming is not None else None)


@dataclass(slots=True)
class LocalMediaEndpoint:
    """A routing reference to media owned by a permanent signaling leg."""

    hass: object
    session_call_id: str
    owner_leg_id: str
    audio_leg: object
    invite: object
    initial_offer: bool = False
    created_streams: tuple = ()

    @classmethod
    def from_audio_owner(cls, hass, session_call_id, audio_leg, invite):
        """Resolve the actual retained leg, including a local browser adapter.

        The peer's wire Call-ID and the policy session ID need not be this
        endpoint's identity. Ownership is the permanent media object, which
        remains unique while a SIP leg changes session membership.
        """
        registry = require_runtime_data(hass).sip
        owners = [owner for owner in registry.media_legs.values()
            if not owner.closed and owner.audio is audio_leg]
        if len(owners) != 1:
            raise RuntimeError("The retained audio has no unique permanent leg")
        identity = owners[0].identity
        if isinstance(identity, tuple):
            if identity[0] != registry.resolve_session_id(session_call_id):
                raise RuntimeError("The local audio belongs to another call")
            identity = identity[1]
        return cls(hass, session_call_id, identity, audio_leg, invite)

    async def stop(self):
        # This reference installs no consumer and owns no media resource.
        return


def retained_media_endpoint(hass, session, leg_id, *, target_session=None):
    """Resolve one selected CallLeg without exposing RTP ownership to policy."""
    from .endpoint_session import LegPhase
    from .runtime_data import sip_endpoint_manager

    registry = require_runtime_data(hass).sip
    leg = session.legs.get(leg_id)
    if (registry.get_session(session.call_id) is not session or not session.live
            or leg is None or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}):
        raise RuntimeError("The retained signaling participant changed")
    owner = registry.get_leg_media(session.call_id, leg_id)
    if owner is None or owner.audio is None or owner.closed:
        raise RuntimeError("The retained participant has no permanent media owner")
    owner.audio.stream.validate_binding(require_bound=True)
    if owner.video is not None:
        owner.video.validate_binding(require_bound=True)
    target = target_session or session
    client = leg.dialog
    if client is not None and hasattr(client, "dialog_ids"):
        accepted = client.dialog
        if accepted is None:
            raise RuntimeError("The retained SIP dialog ended")
        contract = ApplicationCallSource.from_peer_dialog(accepted,
            call_id=leg_id, caller=session.caller, target=target.callee, allow_video=True,
            trunk_id=leg.trunk_id)
    else:
        manager = sip_endpoint_manager(hass)
        accepted = manager.invite_for_call(leg_id) if manager is not None else None
        accepted = accepted or session.artifacts.caller_invite
        if accepted is None or accepted.call_id != leg_id:
            raise RuntimeError("The retained SIP dialog has no accepted contract")
        contract = accepted
    return LocalMediaEndpoint(hass, target.call_id, leg_id, owner.audio, contract)


async def prepare_leg_application(hass, session, leg_id, on_complete, *,
                                  target_session=None, target_factory=None,
                                  local_source=None, validate_source=None):
    """Prepare an application for one selected participant through the core."""
    registry = require_runtime_data(hass).sip
    if target_session is not None and target_factory is not None:
        raise ValueError("An application target must be supplied or created, not both")
    previous_connection = registry.resource_for(session.call_id, "relay")
    token = session.token
    participants = tuple((key, leg, leg.dialog) for key, leg in session.legs.items())

    def validate():
        if validate_source is not None:
            validate_source()
        if (registry.get_session(session.call_id) is not session or not session.owns(token)
                or registry.resource_for(session.call_id, "relay") is not previous_connection
                or any(session.legs.get(key) is not leg or leg.dialog is not client
                    for key, leg, client in participants)):
            raise RuntimeError("The selected application participant changed")

    # SIP acceptance and media publication can straddle REFER processing. The
    # engine waits before capturing the source contract, then checks topology.
    for _key, _leg, client in participants:
        if client is not None and hasattr(client, "dialog_ids"):
            idle = await client.async_wait_for_media_idle()
            validate()
            if not idle:
                raise RuntimeError("The selected participant's media update is pending")
    validate()
    # A policy destination must not become visible while a previously accepted
    # SIP revision is still being published on its source. Materialize it only
    # after that common boundary has settled and topology has been rechecked.
    target = target_factory() if target_factory is not None else target_session or session
    if target is None or registry.get_session(target.call_id) is not target or not target.live:
        raise RuntimeError("The selected application target changed")
    if local_source is None:
        endpoint = retained_media_endpoint(hass, session, leg_id, target_session=target)
    else:
        if (target is not session or registry.resource_for(session.call_id, "browser_source") is not local_source
                or local_source.token.call_id != session.call_id):
            raise RuntimeError("The local application participant changed")
        local_source.validate_application_source()
        owner_id = f"local:{local_source.call.caller_endpoint_id}"
        owner = registry.get_leg_media(session.call_id, owner_id)
        if owner is None or owner.audio is None or owner.closed:
            raise RuntimeError("The local participant has no permanent media owner")
        owner.audio.stream.validate_binding(require_bound=True)
        if owner.video is not None:
            owner.video.validate_binding(require_bound=True)
        endpoint = LocalMediaEndpoint(hass, target.call_id, owner_id, owner.audio, local_source.invite)
    from dataclasses import replace
    endpoint.invite = replace(endpoint.invite, call_id=target.call_id, caller=target.caller)
    return await prepare_source_application(endpoint, on_complete, validate_source=validate)


async def prepare_retained_connection(hass, goal, *, source_session, source_leg_id,
                                      destination_session, destination_leg_id):
    """Prepare two selected retained participants and their complete connection.

    The feature selects live CallLegs. This boundary resolves the accepted
    contracts, validates the permanent bindings and prepares one common graph.
    Session membership is published separately by commit_owner.
    """
    registry = require_runtime_data(hass).sip
    source = retained_media_endpoint(hass, source_session, source_leg_id, target_session=goal)
    destination = retained_media_endpoint(hass, destination_session, destination_leg_id,
        target_session=goal)
    participants = tuple((session, session.legs[leg_id], registry.get_leg_media(session.call_id, leg_id))
        for session, leg_id in ((source_session, source_leg_id), (destination_session, destination_leg_id)))
    prepared = await PreparedMediaConnection.prepare(source, destination.invite,
        destination_leg_id=destination_leg_id,
        destination_client=registry.sip_client_for(destination_leg_id))
    try:
        for session, leg, owner in participants:
            if (not session.live or session.legs.get(leg.leg_id) is not leg
                    or registry.get_leg_media(session.call_id, leg.leg_id) is not owner):
                raise RuntimeError("The retained signaling participant changed during preparation")
        return prepared
    except BaseException:
        await prepared.rollback()
        raise


async def prepare_incoming_connection(hass, session, invite, *, destination_session,
                                      destination_leg_id, source_leg_id=None):
    """Connect a new incoming participant to a selected retained participant."""
    registry = require_runtime_data(hass).sip
    destination = retained_media_endpoint(hass, destination_session, destination_leg_id,
        target_session=session)
    leg = destination_session.legs[destination_leg_id]
    owner = registry.get_leg_media(destination_session.call_id, destination_leg_id)
    source = await acquire_incoming_endpoint(hass, session.call_id, invite,
        source_leg_id=source_leg_id)
    source_leg = session.legs.get(source.owner_leg_id)
    source_owner = registry.get_leg_media(session.call_id, source.owner_leg_id)
    token = session.token

    def validate_source():
        if (registry.get_session(session.call_id) is not session or not session.owns(token)
                or session.legs.get(source.owner_leg_id) is not source_leg
                or source_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or registry.get_leg_media(session.call_id, source.owner_leg_id) is not source_owner):
            raise RuntimeError("The incoming source participant changed during preparation")

    prepared = await PreparedMediaConnection.prepare(source, destination.invite,
        destination_leg_id=destination_leg_id,
        destination_client=registry.sip_client_for(destination_leg_id))
    try:
        if source_leg_id is not None:
            validate_source()
            prepared.signaling_guards = (*prepared.signaling_guards, validate_source)
        if (registry.get_session(destination_session.call_id) is not destination_session
                or not destination_session.live or destination_session.legs.get(destination_leg_id) is not leg
                or registry.get_leg_media(destination_session.call_id, destination_leg_id) is not owner):
            raise RuntimeError("The retained destination participant changed during preparation")
        return prepared
    except BaseException:
        await prepared.rollback()
        raise


async def acquire_incoming_endpoint(hass, session_call_id, invite, *, already_answered=False,
                                    source_leg_id=None):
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
        source_client = registry.source_sip_client_for(session_call_id)
        source_leg = registry.client_leg_for(source_client, call_id=session_call_id)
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
            allocated = staged = RtpPortReservation.allocate(hass)
            accepted_port = staged.ports[0]
        audio = acquire_audio_leg(hass, invite, int(accepted_port), reservation=staged)
        attach_leg_media(hass, session_call_id, source_id, "audio", audio)
        return LocalMediaEndpoint(hass, session_call_id, source_id, audio, invite,
            initial_offer=not already_answered)
    finally:
        if allocated is not None:
            allocated.release()


async def _discard_unused_local_streams(registry, session_id, created, *, protected_owners=()):
    """Retire only this preparation's unused additions to live browser legs."""
    for leg_id, owner, kind, value in reversed(created):
        if (registry.get_leg_media(session_id, leg_id) is not owner
                or getattr(owner, kind) is not value or value.attachment is not None):
            continue
        setattr(owner, kind, None)
        await value.close()
        if owner.audio is None and owner.video is None and all(owner is not old for old in protected_owners):
            session = registry.get_session(registry.resolve_session_id(session_id))
            leg = session.legs.get(leg_id) if session is not None else None
            if leg is not None and leg.media is owner:
                leg.media = None
            if session is not None:
                session.release_resource(f"media_leg:{owner.identity}", value=owner)
            await owner.close()


async def acquire_local_endpoint(source):
    """Resolve a browser's persistent RTP adapters without connecting them.

    Allocation belongs to this endpoint boundary. Repeated park, retrieve or
    transfer operations resolve the same two real adapter endpoints; they do
    not carry sockets, spare ports or codec preparations in their policy code.
    """
    from dataclasses import replace

    hass, registry = source.hass, source.registry
    session_id = source.token.call_id
    local_id = f"local:{source.call.caller_endpoint_id}"
    browser_id = f"browser:{source.call.caller_endpoint_id}"
    local_owner = registry.get_leg_media(session_id, local_id)
    browser_owner = registry.get_leg_media(session_id, browser_id)
    local_audio = local_owner.audio if local_owner is not None else None
    browser_audio = browser_owner.audio if browser_owner is not None else None
    staged = None
    created = []
    descriptor_before = source.media
    try:
        if local_audio is None or browser_audio is None:
            staged = RtpPortReservation.allocate(hass)
        local_port = local_audio.local_port if local_audio is not None else staged.ports[0]
        browser_port = browser_audio.local_port if browser_audio is not None else staged.ports[1]
        invite = source.stage_application_media(source.invite, local_port, browser_port)
        if local_audio is None:
            local_audio = acquire_audio_leg(hass, invite, local_port, reservation=staged,
                internal_peer=(invite.remote_rtp_host, browser_port))
            owner = attach_leg_media(hass, session_id, local_id, "audio", local_audio)
            created.append((local_id, owner, "audio", local_audio))
        if browser_audio is None:
            contract = replace(invite, remote_rtp_port=local_port)
            browser_audio = acquire_audio_leg(hass, contract, browser_port, reservation=staged,
                internal_peer=(contract.remote_rtp_host, local_port))
            owner = attach_leg_media(hass, session_id, browser_id, "audio", browser_audio)
            created.append((browser_id, owner, "audio", browser_audio))
        source.invite = invite
        source.media["audio_leg"] = browser_audio
        source.media["media_leg_id"] = browser_id
        await local_audio.start()
        await browser_audio.start()
        if source.committed:
            source.validate_application_source()
        else:
            source.validate()
        return LocalMediaEndpoint(hass, session_id, local_id, local_audio, invite,
            created_streams=tuple(created))
    except BaseException:
        source.media = descriptor_before
        await async_wait_for_cleanup(asyncio.create_task(
            _discard_unused_local_streams(registry, session_id, created,
                protected_owners=tuple(owner for owner in (local_owner, browser_owner) if owner is not None)),
            name="voip-discard-local-endpoint"))
        raise
    finally:
        if staged is not None:
            staged.release()


@dataclass(slots=True)
class PreparedLocalApplicationConnection:
    """The common application transaction plus its newly acquired adapters."""

    source: object
    prepared: PreparedApplicationConnection
    created: tuple
    protected_owners: tuple
    previous_descriptor: dict
    staged_descriptor: dict
    previous_invite: object
    staged_invite: object
    previous_capability: object
    previous_connection: object
    previous_registered_descriptor: object
    retired: bool = False

    @property
    def media(self):
        return self.prepared.media

    def validate(self):
        if self.source.registry.resource_for(self.source.token.call_id, "relay") is not self.previous_connection:
            raise RuntimeError("The preceding local application connection changed")
        if self.source.registry.resource_for(self.source.token.call_id, "softphone_media") is not self.previous_registered_descriptor:
            raise RuntimeError("The preceding local application descriptor changed")
        if self.source.media is not self.staged_descriptor:
            raise RuntimeError("The prepared local application descriptor changed")
        self.prepared.validate()

    def commit(self, *, publish=None):
        self.validate()
        source = self.source
        session = source.registry.get_session(source.token.call_id, generation=source.token.generation)
        def publish_source(media):
            if not source.committed:
                source.pause()
                source.commit(keep_media=True)
            if self.previous_registered_descriptor is not self.staged_descriptor:
                if self.previous_registered_descriptor is not None:
                    source.registry.release_resource(source.token.call_id,
                        f"softphone_media:{source.token.call_id}",
                        value=self.previous_registered_descriptor)
                source.registry.attach_media(source.token.call_id, self.staged_descriptor)
            if publish is not None:
                publish(media)
        try:
            with SessionHandoff(source.registry, session) as handoff:
                source.preserve_handoff(handoff)
                result = self.prepared.commit(publish=publish_source)
        except BaseException:
            self.prepared.rollback_activation()
            source.rollback_handoff()
            raise
        source.finalize_handoff()
        return result

    async def retire_previous(self):
        if not self.prepared.committed:
            raise RuntimeError("The local application connection has not committed")
        if self.previous_connection is not None and self.previous_connection is not self.media:
            await self.previous_connection.stop()

    async def rollback(self):
        if self.retired:
            return
        self.retired = True
        # Restore the old consumer synchronously, before any task can observe
        # the rejected policy publication. The common token fence protects a
        # successor that may already have connected these permanent legs.
        self.prepared.rollback_activation()
        source = self.source
        source.rollback_handoff()
        current = source.registry.resource_for(source.token.call_id, "browser_source")
        if current is self.previous_capability or current is source:
            if source.media is self.staged_descriptor:
                source.media = self.previous_descriptor
            if source.invite is self.staged_invite:
                source.invite = self.previous_invite

        async def discard():
            try:
                await self.prepared.rollback()
            finally:
                await _discard_unused_local_streams(source.registry, source.token.call_id,
                    self.created, protected_owners=self.protected_owners)
        await async_wait_for_cleanup(asyncio.create_task(discard(),
            name="voip-discard-prepared-local-application"))


async def prepare_local_application(source, on_complete):
    """Stage local adapters and consumers while the existing route stays live."""
    registry, session_id = source.registry, source.token.call_id
    session = registry.get_session(session_id, generation=source.token.generation)
    if session is None or not session.live:
        raise RuntimeError("The local application source has ended")
    await session.video_intent_lock.acquire()
    descriptor_before, invite_before = source.media, source.invite
    previous_capability = registry.resource_for(session_id, "browser_source")
    previous_connection = registry.resource_for(session_id, "relay")
    previous_registered_descriptor = registry.resource_for(session_id, "softphone_media")
    protected_owners = tuple(owner for leg_id in (
        f"local:{source.call.caller_endpoint_id}", f"browser:{source.call.caller_endpoint_id}")
        if (owner := registry.get_leg_media(session_id, leg_id)) is not None)
    media = None
    created = []
    connection = None
    browser_connection = None
    try:
        validate_source = (source.validate_application_source if source.committed else source.validate)
        validate_source()
        endpoint = await acquire_local_endpoint(source)
        created.extend(endpoint.created_streams)
        video_before = {}
        for leg_id in (endpoint.owner_leg_id, f"browser:{source.call.caller_endpoint_id}"):
            owner = registry.get_leg_media(session_id, leg_id)
            video_before[leg_id] = owner.video if owner is not None else None
        media = LocalCallMedia(endpoint.hass, invite=endpoint.invite,
            local_rtp_port=endpoint.audio_leg.local_port, reservation=None,
            on_complete=on_complete, audio_leg=endpoint.audio_leg,
            owner_leg_id=endpoint.owner_leg_id, session_call_id=endpoint.session_call_id)
        await media.prepare()
        try:
            await source.prepare_application_video(media)
        finally:
            for leg_id, previous in video_before.items():
                owner = registry.get_leg_media(session_id, leg_id)
                if previous is None and owner is not None and owner.video is not None:
                    created.append((leg_id, owner, "video", owner.video))
        components = [media]
        if media.video_hold is not None:
            components.append(media.video_hold)
        browser_audio = source.media["audio_leg"]
        active = require_runtime_data(source.hass).media.sessions_for("audio").get(
            (session_id, source.call.caller_endpoint_id))
        if (active is not None and callable(active.prepare_attachment)
                and active.audio_leg is not browser_audio):
            browser_connection = DirectBrowserConnection(source.hass, browser_audio,
                session_call_id=session_id, endpoint_id=source.call.caller_endpoint_id,
                active_session=active)
            await browser_connection.prepare()
            components.append(browser_connection)
        connection = MediaConnection(*(attachment for item in components
            for attachment in item.prepared_attachments))
        owner = registry.get_leg_media(session_id, endpoint.owner_leg_id)
        prepared = PreparedApplicationConnection(endpoint, media, owner, session.token,
            tuple(components), connection, validate_source, session.video_intent_lock)
        prepared.validate()
        source.prepare_handoff(video_prepared=True)
        return PreparedLocalApplicationConnection(source, prepared, tuple(created), protected_owners,
            descriptor_before, source.media, invite_before, source.invite, previous_capability,
            previous_connection, previous_registered_descriptor)
    except BaseException:
        if connection is not None:
            connection.rollback()
        source.rollback_handoff()
        async def discard():
            try:
                if media is not None:
                    await media.stop()
                if browser_connection is not None:
                    await browser_connection.rollback()
            finally:
                await _discard_unused_local_streams(registry, session_id, created,
                    protected_owners=protected_owners)
        try:
            await async_wait_for_cleanup(asyncio.create_task(discard(), name="voip-discard-local-application"))
            source.media = descriptor_before
            source.invite = invite_before
        finally:
            session.video_intent_lock.release()
        raise


async def connect_local_application(source, on_complete):
    """Connect a local application through the shared staged transaction."""
    prepared = await prepare_local_application(source, on_complete)
    try:
        media = prepared.commit()
        await prepared.retire_previous()
        return media
    except BaseException:
        await prepared.rollback()
        raise
