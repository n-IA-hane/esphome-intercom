"""Video controls for the existing browser RTP gateway's composite contract."""

from dataclasses import dataclass, field, replace

from .core import rtp, sdp
from .local_call_media import ApplicationCallSource, LocalAudioContract
from .media_reservation import release_video_media_reservation
from .media_session_updates import commit_audio_session_update
from .runtime_data import require_runtime_data


@dataclass(slots=True)
class BrowserGatewayVideo:
    hass: object
    session: object
    descriptor: dict
    video: object
    source_peer: object
    source_client: object = None
    source_capability: object = None
    relay: object = None
    generation: int = 0
    source_stream: object = None
    hold: object = None
    prepared_owners: list = field(default_factory=list)

    @classmethod
    async def reserve(cls, hass, session, descriptor, source_stream, source_peer, *, camera_send,
                receive_video=True, source_client=None, source_capability=None):
        """Prepare only the video media explicitly admitted by this browser."""
        from .video_media_leg import VideoHoldConnection

        descriptor.update(camera_send_authorized=bool(camera_send), video_receive_allowed=bool(receive_video))
        result = cls(hass, session, descriptor, None, source_peer,
            source_client=source_client, source_capability=source_capability,
            generation=session.generation, source_stream=source_stream)
        descriptor["gateway_video"] = result
        try:
            if receive_video or camera_send:
                result.reserve_budget()
                result.video = result.create_connection(source_peer, camera_send)
                result.install(result.video.right)
            else:
                result.hold = VideoHoldConnection(source_stream, source_peer)
                result.clear_video()
                descriptor["local_video_rtp_port"] = 0
            return result
        except BaseException:
            release_video_media_reservation(descriptor)
            descriptor["local_video_rtp_port"] = 0
            descriptor.pop("gateway_video", None)
            await result.discard_prepared_owners()
            raise

    def acquire_adapter(self, leg_id):
        """Record newly created browser legs until their route is committed."""
        from .sip_bridge import acquire_leg_video
        registry = require_runtime_data(self.hass).sip
        previous = registry.get_leg_media(self.session.call_id, leg_id)
        stream = acquire_leg_video(self.hass, self.session.call_id, leg_id)
        if previous is None or previous.closed:
            owner = registry.get_leg_media(self.session.call_id, leg_id)
            self.prepared_owners.append((leg_id, owner))
        return stream

    async def discard_prepared_owners(self):
        """End only new, unpublished browser legs after preparation fails."""
        import asyncio
        from .session_cleanup import async_wait_for_cleanup

        registry = require_runtime_data(self.hass).sip
        owners, self.prepared_owners = self.prepared_owners, []
        async def discard():
            for leg_id, owner in reversed(owners):
                if registry.get_leg_media(self.session.call_id, leg_id) is not owner:
                    continue
                attachment = owner.video.attachment if owner.video is not None else None
                if owner.audio is not None or (attachment is not None
                        and attachment.owner not in (self.video, self.hold)):
                    continue
                leg = self.session.legs.get(leg_id)
                if leg is not None and leg.media is owner:
                    registry.remove_leg(self.session.call_id, leg_id)
                    await leg.close("transfer_failed")
                else:
                    self.session.release_resource(f"media_leg:{owner.identity}", value=owner)
                    await owner.close()
        await async_wait_for_cleanup(asyncio.create_task(discard(), name="voip-discard-browser-video-legs"))

    def create_connection(self, source_peer, camera_send):
        from .sip_video_relay import SipVideoRtpRelay
        from .config import transport_config
        from .const import CONF_VIDEO_TRANSCODING

        adapter = self.acquire_adapter(f"local:{self.descriptor['endpoint_id']}")
        video = SipVideoRtpRelay(left=source_peer, right=self.browser_peer(camera_send, source_peer=source_peer),
            left_stream=self.source_stream, right_stream=adapter)
        if transport_config(self.hass).get(CONF_VIDEO_TRANSCODING, False):
            video.configure_transcoding(self.hass, self.session.call_id)
        return video

    def reserve_budget(self):
        stream = self.acquire_adapter(f"browser:{self.descriptor['endpoint_id']}")
        self.descriptor.update(video_stream=stream, video_rtp_socket=stream.rtp_socket,
            video_rtcp_socket=stream.rtcp_socket, local_video_rtp_port=stream.local_port)

    def browser_peer(self, camera_send, *, source_peer=None):
        """Describe the browser socket as the existing relay's right peer."""
        source = source_peer or self.source_peer
        receive = self.descriptor["video_receive_allowed"] and sdp.remote_can_send(source.video_format)
        send = bool(camera_send and sdp.browser_video_send_supported(source.send_format)
            and sdp.remote_can_receive(source.video_format, connection_held=source.connection_held))
        direction = "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"
        port = self.descriptor["local_video_rtp_port"]
        previous = self.video.right if self.relay is not None and self.video is not None else None
        return replace(source, host="127.0.0.1", advertised_host="127.0.0.1", signaling_host="127.0.0.1",
            port=port, advertised_port=port, rtcp_host="127.0.0.1", rtcp_port=port + 1,
            advertised_rtcp_host="127.0.0.1", advertised_rtcp_port=port + 1,
            rx_ssrc=previous.rx_ssrc if previous is not None else None,
            rtcp_source_port=previous.rtcp_source_port if previous is not None else None,
            receive_state=previous.receive_state if previous is not None else rtp.RtpReceiveState(),
            connection_held=False, video_format=replace(source.recv_format, direction=direction),
            local_video_format=replace(source.send_format, direction=direction))

    def install(self, browser_peer):
        """Change video fields only; the audio gateway contract stays identical."""
        item = self.descriptor
        source_peer = self.source_peer if self.relay is None else self.video.left
        item["invite"], item["video_direction"] = self.browser_contract(
            browser_peer, source_peer=source_peer, source=item["invite"], connection=self.video)

    def browser_contract(self, browser_peer, *, source_peer, source, connection):
        """Project a candidate without mutating the active browser contract."""
        send_allowed = (sdp.remote_can_send(browser_peer.video_format)
            and sdp.remote_can_receive(source_peer.video_format, connection_held=source_peer.connection_held))
        receive_allowed = (sdp.remote_can_receive(browser_peer.video_format)
            and sdp.remote_can_send(source_peer.video_format))
        direction = ("sendrecv" if send_allowed and receive_allowed else "sendonly" if send_allowed
                     else "recvonly" if receive_allowed else "inactive")
        remote_direction = sdp.local_direction_for_remote(direction)
        send = replace(browser_peer.recv_format, direction=remote_direction)
        receive = replace(browser_peer.send_format, direction=remote_direction)
        fields = dict(video_format=send, remote_video_rtp_host="127.0.0.1",
            remote_video_rtp_port=connection.right_port, remote_video_rtcp_host="127.0.0.1",
            remote_video_rtcp_port=connection.right_port + 1, remote_video_rtcp_mux=False,
            remote_video_connection_held=False, remote_video_payload_types=(receive.payload_type,))
        if isinstance(source, ApplicationCallSource):
            fields.update(send_video_format=send, recv_video_format=receive, answer_video_format=receive)
        else:
            fields.update(local_video_format=receive, video_answer_format=receive)
        return replace(source, **fields), direction

    def source_contract(self, accepted):
        source = self.descriptor["invite"]
        if isinstance(source, ApplicationCallSource):
            return ApplicationCallSource.from_peer_dialog(accepted,
                call_id=self.session.call_id, caller=source.caller, target=source.target,
                trunk_id=source.trunk_id, allow_video=True, max_forwards=source.max_forwards,
                outbound_trunk_id=source.outbound_trunk_id)
        return accepted

    async def prepare_browser_update(self, source_peer, browser_peer, *, accepted=None, connection=None):
        """Stage the current WS decoder/route before any signaling publication."""
        base = self.source_contract(accepted) if accepted is not None else self.descriptor["invite"]
        if browser_peer is not None:
            contract, direction = self.browser_contract(browser_peer, source_peer=source_peer,
                source=base, connection=connection or self.video)
        else:
            contract, direction = self.without_video(base), "inactive"
        active = require_runtime_data(self.hass).media.sessions_for("video").get(
            (self.session.call_id, self.descriptor["endpoint_id"]))
        worker = None
        if active is not None:
            from .video_receive_generation import prepare_video_session_update
            worker_contract = contract
            if browser_peer is None and self.video is not None:
                # The remote SIP leg withdrew its stream. The independent
                # browser leg still owns its accepted decoder and bound pair;
                # suspend that consumer until a real SIP stream is admitted.
                inactive = self.browser_peer(False, source_peer=source_peer)
                worker_contract, _ = self.browser_contract(inactive,
                    source_peer=source_peer, source=base, connection=self.video)
            worker = await prepare_video_session_update(active, worker_contract, local_direction=direction)
        return contract, direction, worker

    def commit_browser_update(self, update):
        contract, direction, worker = update
        self.descriptor.update(invite=contract, video_direction=direction)
        if worker is not None:
            worker.worker.session.camera_send_enabled = bool(self.descriptor["camera_send_authorized"])
            worker.commit()

    def owns(self):
        registry = require_runtime_data(self.hass).sip
        return (self.session.live and registry.is_generation_current(self.session.call_id, self.generation)
            and registry.get_session(self.session.call_id) is self.session
            and registry.resource_for(self.session.call_id, "softphone_media") is self.descriptor
            and registry.resource_for(self.session.call_id, "relay") is self.relay
            and (self.source_client is None or registry.sip_client_for(self.session.call_id) is self.source_client
                or registry.source_sip_client_for(self.session.call_id) is self.source_client)
            and self.descriptor["endpoint_id"] in self.session.endpoint_claims
            and getattr(self.relay, "video_relay", None) is self.video
            and (self.video is not None or getattr(self.relay, "video_attachment", None) is self.hold))

    def media_strategy(self):
        """Prepare the signaling strategy published by the audio attachment."""
        from .media_signaling import MediaStrategy

        async def prepare(previous, updated, _method):
            return await self.prepare_remote_update(lambda: self.prepare_remote_source_update(previous, updated))

        return MediaStrategy(prepare=prepare, endpoint_id=self.descriptor["endpoint_id"],
            kind="browser_gateway")

    async def prepare_remote_update(self, operation):
        """Share the nonblocking intent barrier for both SIP dialog writers."""
        from .sip_client import SipMediaUpdatePending
        from .sip_local_media import local_offer_is_admitted

        if not self.owns():
            return None
        if local_offer_is_admitted(self.session):
            return await operation()
        lock = self.session.video_intent_lock
        if lock.locked():
            raise SipMediaUpdatePending
        await lock.acquire()
        released = False

        def release():
            nonlocal released
            if not released:
                released = True
                lock.release()

        try:
            result = await operation()
            if result is None or not 200 <= getattr(result, "status", 200) < 300:
                release()
                return result

            async def commit():
                try:
                    if not self.owns():
                        raise RuntimeError("The browser gateway changed before remote media commit")
                    if result.commit is not None:
                        await result.commit()
                finally:
                    release()

            async def rollback():
                try:
                    if result.rollback is not None:
                        await result.rollback()
                finally:
                    release()

            return replace(result, commit=commit, rollback=rollback)
        except BaseException:
            release()
            raise

    def source_dialog(self):
        if self.source_client is not None:
            source = self.source_client.dialog
        else:
            from .runtime_data import require_runtime_data
            from .sip_leg_control import inbound_sip_dialog
            manager, wire_id, _uri = inbound_sip_dialog(require_runtime_data(self.hass), self.session.call_id)
            source = manager.invite_for_call(wire_id) if manager is not None else None
        return source

    def source_video_negotiated(self):
        source = self.source_dialog()
        return source is not None and source.video_format is not None

    async def prepare_remote_source_update(self, previous, updated):
        """Admit an incoming offer using this endpoint's current consent.

        Local offer answers and compensation bypass admission and use
        ``prepare_source_update`` with their complete accepted contract.
        """
        from .sip_client import SipDialog
        from .media_leg_updates import decline_video_contract
        from .video_transcoder import VideoTranscoderError

        if updated.video_format is not None:
            send = bool(self.descriptor["camera_send_authorized"])
            receive = bool(self.descriptor["video_receive_allowed"])
            if not send and not receive:
                updated = decline_video_contract(updated)
            else:
                direction = sdp.constrained_video_direction(updated.video_format.direction,
                    allow_send=send, allow_receive=receive)
                peer_direction = sdp.local_direction_for_remote(direction)
                values = {name: replace(getattr(updated, name), direction=peer_direction)
                    for name in ("video_format", "local_video_format", "video_answer_format")
                    if getattr(updated, name, None) is not None}
                if isinstance(updated, SipDialog):
                    values.update(local_video_direction=direction,
                        local_video_rtp_port=self.source_stream.local_port)
                updated = replace(updated, **values)
        try:
            return await self.prepare_source_update(previous, updated)
        except (ValueError, OSError, VideoTranscoderError):
            return None

    async def prepare_source_update(self, previous, updated, *, before_commit=None, validate_owner=None):
        """Prepare this gateway's SIP side through the canonical relay only."""
        from .bridge_media_updates import prepare_owned_video_generation
        from .media_offer_answer import validate_direct_video_reoffer
        from .sip_bridge import dialog_video_rtp_peer, invite_video_rtp_peer
        from .sip_client import PreparedDialogMediaUpdate

        if not self.owns() or self.source_dialog() is not previous:
            return None
        decision = validate_direct_video_reoffer(previous.video_format, previous.recv_video_format,
            updated.video_format, updated.recv_video_format)
        if not decision.accepted:
            return None
        if self.video is None:
            return self.prepare_held_source_update(previous, updated,
                before_commit=before_commit, validate_owner=validate_owner)
        descriptor_invite = self.descriptor["invite"]
        audio_leg = self.relay.audio_leg
        previous_audio = audio_leg.contract
        before_left, before_right = self.video.left, self.video.right
        admitted = bool(updated.video_format is not None and self.descriptor.get("local_video_rtp_port")
            and (self.descriptor["video_receive_allowed"] or self.descriptor["camera_send_authorized"]))
        video_builder = dialog_video_rtp_peer if self.source_client is not None else invite_video_rtp_peer
        left = (video_builder(updated) if admitted else replace(before_left, port=0, rtcp_port=0,
            video_format=replace(before_left.video_format, direction="inactive"),
            local_video_format=replace(before_left.recv_format, direction="inactive")))
        right = self.browser_peer(self.descriptor["camera_send_authorized"], source_peer=left)

        def owns_update():
            return ((validate_owner is None or validate_owner() is not False)
                and self.owns() and (self.source_dialog() is previous or self.source_dialog() is updated)
                and self.descriptor["invite"] is descriptor_invite)

        commit_audio = rollback_video = browser_update = None
        undos = []

        def publish_audio():
            require_current()
            commit_audio.validate()
            if browser_update[2] is not None:
                browser_update[2].validate()
            if before_commit is not None and before_commit() is False:
                raise RuntimeError("The accepted browser source signaling changed")
            commit_audio.commit(notify=False)

        def publish_video():
            self.commit_browser_update(browser_update)
            if updated.video_format is None:
                from .video_media_leg import video_leg
                video_leg(self.source_stream).accept(None)
            commit_audio.finish()

        try:
            commit_audio = audio_leg.prepare_media_update(
                LocalAudioContract.from_dialog(updated) if self.source_client is not None else updated)
            browser_update = await self.prepare_browser_update(left, right if admitted else None, accepted=updated)
            for side, peer in (("left", left), ("right", right)):
                _, undo = self.video.stage_peer_reconfiguration(side, peer)
                undos.append(undo)
            commit_video, rollback_video = await prepare_owned_video_generation(
                require_runtime_data(self.hass).sip, self.session, self.video,
                left=left, right=right, compensate_committed=True, owner_guard=owns_update,
                before_commit=publish_audio, after_commit=publish_video)
        except BaseException:
            if commit_audio is not None:
                commit_audio.discard()
            if browser_update is not None and browser_update[2] is not None:
                await browser_update[2].rollback()
            for undo in reversed(undos):
                undo()
            raise

        def require_current(video_committed=False):
            if (not owns_update() or audio_leg.contract is not previous_audio
                    or self.video.left is not (left if video_committed else before_left)
                    or self.video.right is not (right if video_committed else before_right)):
                raise RuntimeError("The browser gateway source changed before media commit")

        async def commit():
            require_current()
            commit_audio.validate()
            await commit_audio.guarded(commit_video)()
            if browser_update[2] is not None:
                await browser_update[2].finalize()

        def validate():
            require_current()
            commit_audio.validate()
            commit_video.validate()
            if browser_update[2] is not None:
                browser_update[2].validate()

        async def rollback():
            commit_audio.discard()
            if browser_update[2] is not None:
                await browser_update[2].rollback()
            await rollback_video()

        def published(actual):
            if self.owns() and self.source_dialog() is actual:
                self.session.state_changed()
                self.publish(source_updated=True)

        return PreparedDialogMediaUpdate(commit, rollback,
            answer_video_format=left.recv_format if admitted else None,
            answer_video_rtp_port=self.video.left_port if admitted else 0,
            on_committed=published, validate=validate, media_contract=updated)

    def prepare_held_source_update(self, previous, updated, *, before_commit=None, validate_owner=None):
        from .sip_bridge import dialog_video_rtp_peer, invite_video_rtp_peer
        from .sip_client import PreparedDialogMediaUpdate

        hold = self.hold
        if hold is None or not hold.current:
            return None
        peer = ((dialog_video_rtp_peer(updated) if self.source_client is not None
                 else invite_video_rtp_peer(updated)) if updated.video_format is not None else
            replace(hold.peer, port=0, rtcp_port=0, connection_held=True,
                video_format=replace(hold.peer.send_format, direction="inactive"),
                local_video_format=replace(hold.peer.recv_format, direction="inactive")))
        video_update = hold.prepare_media_update(peer)
        audio_update = self.relay.audio_leg.prepare_media_update(
            LocalAudioContract.from_dialog(updated) if self.source_client is not None else updated)

        def validate():
            if ((validate_owner is not None and validate_owner() is False)
                    or not self.owns() or self.hold is not hold
                    or self.source_dialog() is not previous and self.source_dialog() is not updated):
                raise RuntimeError("The held browser media owner changed")
            audio_update.validate()
            video_update.validate()

        async def commit():
            validate()
            if before_commit is not None and before_commit() is False:
                raise RuntimeError("The accepted held browser source signaling changed")
            audio_update.commit(notify=False)
            video_update.commit()
            audio_update.finish()

        async def rollback():
            audio_update.discard()
            video_update.rollback()

        def published(actual):
            if self.owns() and self.source_dialog() is actual:
                self.publish(source_updated=True)

        return PreparedDialogMediaUpdate(audio_update.guarded(commit), rollback,
            answer_video_format=peer.recv_format if updated.video_format is not None else None,
            answer_video_rtp_port=hold.local_port if updated.video_format is not None else 0,
            on_committed=published, validate=validate, media_contract=updated)

    def clear_video(self):
        self.descriptor["invite"] = self.without_video(self.descriptor["invite"])
        self.descriptor["video_direction"] = "inactive"

    @staticmethod
    def without_video(source):
        fields = dict(video_format=None)
        if isinstance(source, ApplicationCallSource):
            fields.update(send_video_format=None, recv_video_format=None, answer_video_format=None)
        else:
            fields.update(local_video_format=None, video_answer_format=None)
        return replace(source, **fields)

    async def prepare(self, camera_send, *, owner_guard=None, authorization=None):
        from .bridge_media_updates import prepare_retained_video_handoff

        # Consent belongs to the browser consumer. Disabling its camera does
        # not withdraw the SIP leg's accepted ability to receive video; that
        # capability remains available for a later camera activation.
        source = self.video.left if self.video is not None else self.hold.peer if self.hold is not None else self.source_peer
        if camera_send and not sdp.remote_can_receive(
                source.video_format, connection_held=source.connection_held):
            receive = (bool(self.descriptor["video_receive_allowed"])
                or sdp.remote_can_send(source.video_format))
            remote_direction = "sendrecv" if receive else "recvonly"
            source = replace(source,
                video_format=replace(source.send_format, direction=remote_direction),
                local_video_format=replace(source.recv_format, direction=remote_direction))
        if self.video is None:
            return await self.prepare_initial_connection(source, camera_send,
                owner_guard=owner_guard, authorization=authorization)
        browser_update = None

        def validate_browser():
            if browser_update[2] is not None:
                browser_update[2].validate()

        def publish_browser():
            if authorization is not None:
                authorization.apply(notify_worker=False)
            self.commit_browser_update(browser_update)
            self.publish_audio()
            self.install(self.video.right)

        update = await prepare_retained_video_handoff(self.hass, self.session, self.video,
            source, self.browser_peer(camera_send, source_peer=source), source_client=self.source_client,
            source_capability=self.source_capability,
            owner_guard=owner_guard or (self.owns if self.relay is not None else None),
            before_commit=validate_browser, after_commit=publish_browser)
        try:
            browser_update = await self.prepare_browser_update(
                self.video._staged_peers["left"].peer, self.video._staged_peers["right"].peer)
        except BaseException:
            await update.rollback()
            raise

        async def commit():
            await update.commit()
            if browser_update[2] is not None:
                await browser_update[2].finalize()

        async def rollback():
            if browser_update[2] is not None:
                await browser_update[2].rollback()
            await update.rollback()

        def validate():
            update.validate()
            validate_browser()

        return replace(update, commit=commit, rollback=rollback, validate=validate)

    async def prepare_initial_connection(self, source, camera_send, *, owner_guard=None, authorization=None):
        """Connect a newly authorized browser to the retained source stream."""
        from .bridge_media_updates import compensate_source_media, prepare_source_video_update
        from .sip_bridge import dialog_video_rtp_peer, invite_video_rtp_peer
        from .sip_client import PreparedDialogMediaUpdate
        from .video_media_leg import video_leg

        previous_hold = self.hold
        previous_dialog = self.source_dialog()
        connection = prepared = audio_update = browser_update = None
        committed = False

        def owns():
            return self.owns() and (owner_guard is None or owner_guard())

        async def rollback():
            nonlocal committed
            if audio_update is not None:
                audio_update.discard()
            if browser_update is not None and browser_update[2] is not None:
                await browser_update[2].rollback()
            if committed:
                if not connection._connection.rollback():
                    raise RuntimeError("A newer video connection prevents restoration")
                self.relay.publish_video_connection(video_attachment=previous_hold)
                self.video, self.hold = None, previous_hold
                video_leg(self.source_stream).accept(previous_hold.peer)
                committed = False
            if connection is not None:
                await connection.stop()
            if (prepared is not None and owns()
                    and (self.source_dialog() is prepared.previous or self.source_dialog() is prepared.candidate)):
                if await compensate_source_media(self.hass, self.session.call_id,
                        prepared, owner_guard=owns) is None:
                    raise RuntimeError("The camera negotiation could not restore its previous dialog")

        try:
            if not owns() or previous_hold is None or not previous_hold.current:
                raise RuntimeError("The retained video source is unavailable")
            if (source.send_format != self.source_peer.send_format
                    or source.recv_format != self.source_peer.recv_format):
                prepared = await prepare_source_video_update(self.hass, self.session.call_id,
                    source_client=self.source_client, local_video_rtp_port=self.source_stream.local_port,
                    video_formats=tuple(dict.fromkeys((source.recv_format, source.send_format))),
                    video_direction=sdp.local_direction_for_remote(source.video_format.direction))
                if prepared is None:
                    raise RuntimeError("The source rejected the camera direction")
                if prepared.candidate.video_format is None:
                    raise RuntimeError("The source rejected the camera video stream")
                source = (dialog_video_rtp_peer(prepared.candidate) if self.source_client is not None
                          else invite_video_rtp_peer(prepared.candidate))
                audio_update = self.relay.audio_leg.prepare_media_update(
                    LocalAudioContract.from_dialog(prepared.candidate)
                    if self.source_client is not None else prepared.candidate)
            connection = self.create_connection(source, camera_send)
            await connection.prepare()
            browser_update = await self.prepare_browser_update(source, connection.right,
                accepted=prepared.candidate if prepared is not None else previous_dialog,
                connection=connection)
            if not owns() or self.source_dialog() is not previous_dialog:
                raise RuntimeError("The browser source changed during video preparation")
        except BaseException:
            await rollback()
            raise

        def validate():
            if not owns() or self.source_dialog() is not previous_dialog:
                raise RuntimeError("The browser source changed before camera commit")
            connection.validate()
            if audio_update is not None:
                audio_update.validate()
            if browser_update[2] is not None:
                browser_update[2].validate()

        async def commit():
            nonlocal committed
            validate()
            if prepared is not None and not prepared.commit():
                raise RuntimeError("The source camera dialog became stale")
            if audio_update is not None:
                audio_update.commit(notify=False)
            connection.commit()
            self.relay.publish_video_connection(video_relay=connection)
            self.video, self.hold = connection, None
            if authorization is not None:
                authorization.apply(notify_worker=False)
            self.commit_browser_update(browser_update)
            if audio_update is not None:
                audio_update.finish()
            committed = True
            if browser_update[2] is not None:
                await browser_update[2].finalize()

        def published(_actual):
            self.hass.async_create_task(previous_hold.stop(), "voip-retire-video-hold")

        return PreparedDialogMediaUpdate(audio_update.guarded(commit) if audio_update is not None else commit, rollback,
            answer_video_format=connection.right.recv_format, answer_video_rtp_port=connection.right_port,
            on_committed=published, validate=validate)

    def publish_audio(self):
        accepted = self.source_dialog()
        if accepted is None:
            return
        self.descriptor["invite"] = self.source_contract(accepted)
        audio = require_runtime_data(self.hass).media.sessions_for("audio").get(
            (self.session.call_id, self.descriptor["endpoint_id"]))
        if audio is not None:
            contract = self.relay.audio_leg.contract
            commit_audio_session_update(audio, contract,
                dtmf_payload_type=contract.dtmf_payload_type, dtmf_events=contract.dtmf_events)

    def publish(self, *, source_updated=False, method="MEDIA_ATTACHMENT"):
        """Commit transport facts on the owned browser participant."""
        from .browser_media_descriptor import record_browser_media_observation

        item = self.descriptor
        endpoint_id = item["endpoint_id"]
        if not self.owns():
            return
        self.publish_audio()
        negotiated = self.source_video_negotiated()
        if source_updated and negotiated:
            self.source_peer = self.video.left if self.video is not None else self.hold.peer
        accepted = bool(item.get("local_video_rtp_port") and negotiated and self.video is not None)
        if accepted:
            self.install(self.video.right)
        else:
            self.clear_video()
        record_browser_media_observation(require_runtime_data(self.hass).sip,
            self.session, endpoint_id, method=method,
            video_requested=bool(item["camera_send_authorized"]),
            accepted=source_updated)

    async def apply_camera(self, enabled, *, authorization=None):
        """Use the shared relay generation while retaining the browser lease."""
        from .session_cleanup import async_wait_for_cleanup
        import asyncio

        if not self.owns():
            return False
        if enabled and not self.descriptor.get("video_policy_enabled", True):
            return False
        control = self.session.control
        participant = self.session.browser_participant(self.descriptor["endpoint_id"])

        def owns_operation():
            return (self.session.control is control and self.owns()
                and participant is not None
                and self.session.browser_participant(self.descriptor["endpoint_id"]) is participant
                and participant.state == "in_call")

        if not owns_operation():
            return False
        if authorization is None:
            from .media_camera_authorization import request_camera_send
            authorization = request_camera_send(self.hass, self.session,
                self.descriptor["endpoint_id"], enabled).admitted()
        update = None
        previous_media_owner = self.descriptor.get("media_client_id")
        allocated_here = enabled and not self.descriptor.get("local_video_rtp_port")
        committed = False
        try:
            if not enabled and (not self.descriptor.get("local_video_rtp_port") or not self.source_video_negotiated()):
                authorization.apply()
                self.publish(method="LOCAL_VIDEO_INTENT")
                return True
            if allocated_here:
                self.reserve_budget()
            lease = self.descriptor["video_stream"]
            def owns_update():
                return (owns_operation() and self.descriptor.get("media_client_id") == previous_media_owner
                    and self.descriptor.get("video_stream") is lease)
            update = await self.prepare(enabled, owner_guard=owns_update, authorization=authorization)
            if not owns_update():
                raise RuntimeError("The camera operation owner changed before publication")
            await update.commit()
            committed = True
            if not owns_update():
                # The complete accepted AV revision belongs to its current
                # owner now. Do not roll it back or publish an old operation
                # after a cutover during asynchronous worker finalization.
                update = None
                return False
            self.publish(source_updated=True, method="LOCAL_VIDEO_INTENT")
            self.prepared_owners.clear()
            if update.on_committed is not None:
                update.on_committed(self.source_dialog())
            update = None
            return True
        finally:
            if not committed and owns_operation():
                authorization.apply(compensating=True)
            if update is not None:
                await async_wait_for_cleanup(asyncio.create_task(update.rollback(), name="voip-gateway-video-rollback"))
            if allocated_here and not committed and self.session.control is control:
                release_video_media_reservation(self.descriptor)
                self.descriptor["local_video_rtp_port"] = 0
                await self.discard_prepared_owners()
