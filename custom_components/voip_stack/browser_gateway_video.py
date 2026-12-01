"""Video controls for the existing browser RTP gateway's composite contract."""

from dataclasses import dataclass, replace

from .core import rtp, sdp
from .local_call_media import ApplicationCallSource
from .media_ports import reserve_sip_video_media
from .media_reservation import release_video_media_reservation
from .media_session_updates import commit_video_session_update, committed_video_format_state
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

    @classmethod
    def reserve(cls, hass, session, descriptor, video, source_peer, *, camera_send,
                receive_video=True, source_client=None, source_capability=None):
        """Bind the one browser video budget before offering active SIP media."""
        descriptor.update(camera_send_authorized=bool(camera_send), video_receive_allowed=bool(receive_video))
        result = cls(hass, session, descriptor, video, source_peer,
            source_client=source_client, source_capability=source_capability, generation=session.generation)
        descriptor["gateway_video"] = result
        try:
            if receive_video or camera_send:
                result.reserve_budget()
                result.install(result.browser_peer(camera_send))
            return result
        except BaseException:
            release_video_media_reservation(descriptor)
            descriptor["local_video_rtp_port"] = 0
            descriptor.pop("gateway_video", None)
            raise

    def reserve_budget(self):
        reservation, rtp_socket, rtcp_socket = reserve_sip_video_media(self.hass, video_only=True)
        self.descriptor.update(video_rtp_reservation=reservation, video_rtp_socket=rtp_socket,
            video_rtcp_socket=rtcp_socket, local_video_rtp_port=reservation.ports[-1])

    def browser_peer(self, camera_send, *, source_peer=None):
        """Describe the browser socket as the existing relay's right peer."""
        source = source_peer or self.source_peer
        receive = self.descriptor["video_receive_allowed"] and sdp.remote_can_send(source.video_format)
        send = bool(camera_send and sdp.browser_video_send_supported(source.send_format)
            and sdp.remote_can_receive(source.video_format, connection_held=source.connection_held))
        direction = "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"
        port = self.descriptor["local_video_rtp_port"]
        previous = self.video.right if self.relay is not None else None
        return replace(source, host="127.0.0.1", advertised_host="127.0.0.1", signaling_host="127.0.0.1",
            port=port, rtcp_host="127.0.0.1", rtcp_port=port + 1,
            rx_ssrc=previous.rx_ssrc if previous is not None else None,
            rtcp_source_port=previous.rtcp_source_port if previous is not None else None,
            receive_state=previous.receive_state if previous is not None else rtp.RtpReceiveState(),
            connection_held=False, video_format=replace(source.recv_format, direction=direction),
            local_video_format=replace(source.send_format, direction=direction))

    def install(self, browser_peer):
        """Change video fields only; the audio gateway contract stays identical."""
        item = self.descriptor
        source = item["invite"]
        source_peer = self.source_peer if self.relay is None else self.video.left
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
            remote_video_rtp_port=self.video.right_port, remote_video_rtcp_host="127.0.0.1",
            remote_video_rtcp_port=self.video.right_port + 1, remote_video_rtcp_mux=False,
            remote_video_connection_held=False, remote_video_payload_types=(receive.payload_type,))
        if isinstance(source, ApplicationCallSource):
            fields.update(send_video_format=send, recv_video_format=receive, answer_video_format=receive)
        else:
            fields.update(local_video_format=receive, video_answer_format=receive)
        item["invite"] = replace(source, **fields)
        item["video_direction"] = direction

    def owns(self):
        registry = require_runtime_data(self.hass).sip
        return (self.session.live and registry.is_generation_current(self.session.call_id, self.generation)
            and self.session.owner == "ha_softphone"
            and registry.get_session(self.session.call_id) is self.session
            and registry.resource_for(self.session.call_id, "softphone_media") is self.descriptor
            and registry.resource_for(self.session.call_id, "relay") is self.relay
            and (self.source_client is None or registry.sip_client_for(self.session.call_id) is self.source_client
                or registry.source_sip_client_for(self.session.call_id) is self.source_client)
            and self.descriptor["endpoint_id"] in self.session.endpoint_claims
            and getattr(self.relay, "video_relay", None) is self.video)

    async def prepare_remote_update(self, operation):
        """Share the nonblocking intent barrier for both SIP dialog writers."""
        from .sip_client import SipMediaUpdatePending

        if not self.owns():
            return None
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
            from .runtime_data import sip_endpoint_manager
            manager = sip_endpoint_manager(self.hass)
            source = manager.invite_for_call(self.session.call_id) if manager is not None else None
        return source

    def source_video_negotiated(self):
        source = self.source_dialog()
        return source is not None and source.video_format is not None

    async def prepare_source_update(self, previous, updated):
        """Prepare this gateway's SIP side through the canonical relay only."""
        from .bridge_media_updates import prepare_owned_video_generation
        from .media_offer_answer import validate_direct_video_reoffer
        from .sip_bridge import dialog_rtp_peer, dialog_video_rtp_peer, invite_rtp_peer, invite_video_rtp_peer
        from .sip_client import PreparedDialogMediaUpdate
        from .sip_rtp_bridge import discard_peer_reconfiguration

        if not self.owns() or self.source_dialog() is not previous:
            return None
        decision = validate_direct_video_reoffer(previous.video_format, previous.recv_video_format,
            updated.video_format, updated.recv_video_format)
        if not decision.accepted:
            return None
        descriptor_invite = self.descriptor["invite"]
        previous_audio = self.relay.left
        before_left, before_right = self.video.left, self.video.right
        admitted = bool(updated.video_format is not None and self.descriptor.get("local_video_rtp_port")
            and (self.descriptor["video_receive_allowed"] or self.descriptor["camera_send_authorized"]))
        peer_builder = dialog_rtp_peer if self.source_client is not None else invite_rtp_peer
        video_builder = dialog_video_rtp_peer if self.source_client is not None else invite_video_rtp_peer
        left = (video_builder(updated) if admitted else replace(before_left, port=0, rtcp_port=0,
            video_format=replace(before_left.video_format, direction="inactive"),
            local_video_format=replace(before_left.recv_format, direction="inactive")))
        right = self.browser_peer(self.descriptor["camera_send_authorized"], source_peer=left)

        def owns_update():
            return (self.owns() and self.source_dialog() is previous
                and self.descriptor["invite"] is descriptor_invite)

        commit_audio = rollback_video = None
        undos = []
        try:
            commit_audio = self.relay.prepare_peer_reconfiguration("left", peer_builder(updated))
            for side, peer in (("left", left), ("right", right)):
                _, undo = self.video.stage_peer_reconfiguration(side, peer)
                undos.append(undo)
            commit_video, rollback_video = await prepare_owned_video_generation(
                require_runtime_data(self.hass).sip, self.session, self.video,
                left=left, right=right, compensate_committed=True, owner_guard=owns_update)
        except BaseException:
            discard_peer_reconfiguration(commit_audio)
            for undo in reversed(undos):
                undo()
            raise

        def require_current(video_committed=False):
            if (not owns_update() or self.relay.left is not previous_audio
                    or self.video.left is not (left if video_committed else before_left)
                    or self.video.right is not (right if video_committed else before_right)):
                raise RuntimeError("The browser gateway source changed before media commit")

        async def commit():
            async with self.relay.media_reconfiguration_guard():
                require_current()
                await commit_video()
                require_current(True)
                commit_audio()

        async def rollback():
            discard_peer_reconfiguration(commit_audio)
            await rollback_video()

        def published(actual):
            if self.owns() and self.source_dialog() is actual:
                self.session.state_changed()
                self.publish(source_updated=True)

        return PreparedDialogMediaUpdate(commit, rollback,
            answer_video_format=left.recv_format if admitted else None,
            answer_video_rtp_port=self.video.left_port if admitted else 0,
            on_committed=published)

    def clear_video(self):
        source = self.descriptor["invite"]
        fields = dict(video_format=None)
        if isinstance(source, ApplicationCallSource):
            fields.update(send_video_format=None, recv_video_format=None, answer_video_format=None)
        else:
            fields.update(local_video_format=None, video_answer_format=None)
        self.descriptor["invite"] = replace(source, **fields)
        self.descriptor["video_direction"] = "inactive"

    async def prepare(self, camera_send, *, owner_guard=None):
        from .bridge_media_updates import prepare_retained_video_handoff

        return await prepare_retained_video_handoff(self.hass, self.session, self.video,
            self.source_peer,
            self.browser_peer(camera_send), source_client=self.source_client,
            source_capability=self.source_capability, owner_guard=owner_guard or (self.owns if self.relay is not None else None))

    def publish(self, *, source_updated=False):
        """Project the canonical browser leg, never the source's wire endpoint."""
        from .browser_phone_data import _ha_softphone_store
        from .call_events import fire_call_event

        item = self.descriptor
        endpoint_id = item["endpoint_id"]
        store = _ha_softphone_store(self.hass, endpoint_id)
        if not self.owns() or str(store.get("call_id") or "") != self.session.call_id:
            return
        negotiated = self.source_video_negotiated()
        if source_updated and negotiated:
            self.source_peer = self.video.left
        accepted = bool(item.get("local_video_rtp_port") and negotiated)
        if accepted:
            self.install(self.video.right)
        else:
            self.clear_video()
        runtime = require_runtime_data(self.hass)
        active = runtime.media.sessions_for("video").get((self.session.call_id, endpoint_id))
        if active is not None:
            active.camera_send_enabled = bool(item["camera_send_authorized"])
            if accepted:
                commit_video_session_update(active, item["invite"], local_direction=item["video_direction"])
            else:
                # Keep the existing socket/decoder budget reusable without
                # projecting a withdrawn SIP stream as negotiated media.
                active.local_direction = "inactive"
                active.media_generation += 1
                active.update_event.set()
        store.update(committed_video_format_state(item["invite"]))
        store.update(video_negotiated=accepted, video_active=accepted and item["video_direction"] != "inactive",
            video_direction=item["video_direction"], video_status="active" if item["video_direction"] != "inactive" else "inactive",
            video_requested=bool(item["camera_send_authorized"]), video_failure_reason="")
        fire_call_event(self.hass, dict(store, endpoint_id=endpoint_id), "session")

    async def apply_camera(self, enabled):
        """Use the shared relay generation while retaining the browser lease."""
        from .session_cleanup import async_wait_for_cleanup
        import asyncio

        if not self.owns():
            return False
        if enabled and not self.descriptor.get("video_policy_enabled", True):
            return False
        update = None
        previous_invite = self.descriptor["invite"]
        allocated_here = enabled and not self.descriptor.get("local_video_rtp_port")
        committed = False
        try:
            if not enabled and (not self.descriptor.get("local_video_rtp_port") or not self.source_video_negotiated()):
                self.descriptor["camera_send_authorized"] = False
                self.publish()
                return True
            if allocated_here:
                self.reserve_budget()
            lease = self.descriptor["video_rtp_reservation"]
            def owns_update():
                return (self.owns() and self.descriptor["invite"] is previous_invite
                    and self.descriptor.get("video_rtp_reservation") is lease)
            update = await self.prepare(enabled, owner_guard=owns_update)
            if not self.owns():
                return False
            await update.commit()
            self.descriptor["camera_send_authorized"] = bool(enabled)
            self.publish()
            committed = True
            update = None
            return True
        finally:
            if update is not None:
                await async_wait_for_cleanup(asyncio.create_task(update.rollback(), name="voip-gateway-video-rollback"))
            if allocated_here and not committed:
                release_video_media_reservation(self.descriptor)
                self.descriptor["local_video_rtp_port"] = 0
