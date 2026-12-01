"""Internal descriptor adapter for an exactly owned local browser source."""

import asyncio
from dataclasses import dataclass, replace

from .session_cleanup import async_wait_for_cleanup


@dataclass(slots=True)
class PreparedLocalVideoUpdate:
    source: object
    previous: object
    candidate: object
    previous_descriptor: object
    target_port: int
    direction: str
    media_owner: object
    committed: bool = False
    descriptor: object | None = None
    restored: bool = False
    camera_authorization: object = None
    worker_update: object = None

    async def prepare(self):
        from .runtime_data import require_runtime_data
        from .video_receive_generation import prepare_video_session_update

        from .core import sdp
        peer_direction = sdp.local_direction_for_remote(self.direction)
        self.descriptor = replace(self.candidate, remote_rtp_port=self.previous_descriptor.remote_rtp_port,
            remote_video_rtp_port=self.target_port, remote_video_rtcp_port=self.target_port + 1,
            video_format=replace(self.candidate.video_format, direction=peer_direction),
            local_video_format=replace(self.candidate.recv_video_format, direction=peer_direction))
        active = require_runtime_data(self.source.hass).media.sessions_for("video").get(
            (self.source.token.call_id, self.source.call.caller_endpoint_id))
        if active is not None:
            self.worker_update = await prepare_video_session_update(active, self.descriptor,
                local_direction=self.direction)
        return self

    def validate(self):
        if self.committed or self.restored or not self._current(self.previous, self.previous_descriptor):
            raise RuntimeError("The prepared local browser video owner changed")
        if self.worker_update is not None:
            self.worker_update.validate()

    def _current(self, invite, descriptor):
        source = self.source
        from .browser_media_descriptor import browser_media_descriptor
        registry, token = source.registry, source.token
        session = registry.get_session(token.call_id, generation=token.generation)
        return (session is not None and session.live
            and registry.resource_for(token.call_id, "browser_source") is source
            and browser_media_descriptor(registry, token.call_id, source.call.caller_endpoint_id) is source.media
            and registry.resource_for(token.call_id, "relay") is self.media_owner
            and (getattr(self.media_owner, "video_relay", None) or getattr(self.media_owner, "video_hold", None)) is source.video_media_owner
            and source.call.caller_endpoint_id in session.endpoint_claims
            and source.media.get("media_client_id") == source.call.caller_media_owner_id
            and source.invite is invite and source.media.get("invite") is descriptor)

    def _install(self, invite, descriptor, direction, worker_update):
        source = self.source
        source.invite = invite
        source.media.update(invite=descriptor, video_direction=direction)
        registry, call_id = source.registry, source.token.call_id
        pending = registry.artifact_for(call_id, "pending_invite")
        if pending is not None and pending.call_id == call_id:
            registry.set_pending_invite(call_id, invite)
        owner = registry.resource_for(call_id, "relay")
        if getattr(owner, "update_source", None) is not None:
            owner.update_source(invite)
        if worker_update is not None:
            worker_update.worker.session.camera_send_enabled = bool(source.media.get("camera_send_authorized"))
            worker_update.commit()

    def finish(self):
        source, registry, call_id = self.source, self.source.registry, self.source.token.call_id
        session = registry.get_session(call_id, generation=source.token.generation)
        if session is not None:
            session.state_changed()
            source.connected(session.callee, session.route_kind)

    async def finalize(self):
        if self.worker_update is not None:
            await self.worker_update.finalize()

    def commit(self):
        if self.committed or self.restored or not self._current(self.previous, self.previous_descriptor):
            return False
        self.validate()
        if self.camera_authorization is not None:
            self.camera_authorization.apply(notify_worker=False)
        self._install(self.candidate, self.descriptor, self.direction, self.worker_update)
        self.committed = True
        return True

    async def restore(self, **_kwargs):
        if self.worker_update is not None:
            await self.worker_update.rollback()
        if self.restored or not self.committed:
            return self._current(self.previous, self.previous_descriptor)
        if not self._current(self.candidate, self.descriptor):
            return False
        from .runtime_data import require_runtime_data
        from .video_receive_generation import prepare_video_session_update
        active = require_runtime_data(self.source.hass).media.sessions_for("video").get(
            (self.source.token.call_id, self.source.call.caller_endpoint_id))
        direction = self.previous.video_format.direction
        worker_update = (await prepare_video_session_update(active, self.previous_descriptor,
            local_direction=direction)) if active is not None else None
        if self.camera_authorization is not None:
            self.camera_authorization.apply(compensating=True, notify_worker=False)
        self._install(self.previous, self.previous_descriptor, direction, worker_update)
        self.finish()
        if worker_update is not None:
            await worker_update.finalize()
        self.restored = True
        return True


async def apply_local_video_intent(source, enabled, *, authorization=None):
    """Use the caller's existing video-intent lock and exact media generation."""
    from .bridge_media_updates import prepare_retained_video_handoff
    from .core import sdp

    registry, token = source.registry, source.token
    session = registry.get_session(token.call_id, generation=token.generation)
    owner = registry.resource_for(token.call_id, "relay")
    video = getattr(owner, "video_relay", None)
    hold = getattr(owner, "video_hold", None)
    if (session is None or (video or hold) is not source.video_media_owner
            or registry.resource_for(token.call_id, "browser_source") is not source):
        return False
    if authorization is None:
        from .media_camera_authorization import request_camera_send
        authorization = request_camera_send(source.hass, session, source.call.caller_endpoint_id, enabled).admitted()
    update = None
    try:
        if video is None:
            if hold is None or not hold.current:
                return False
            direction = ("sendrecv" if enabled and source.caller_video_receive else "sendonly" if enabled
                else "recvonly" if source.caller_video_receive else "inactive")
            prepared = await source.prepare_video_update(local_video_rtp_port=hold.local_port,
                video_formats=(hold.peer.send_format, hold.peer.recv_format),
                video_direction=sdp.local_direction_for_remote(direction), camera_authorization=authorization)
            if prepared is None:
                return False
            peer = replace(hold.peer, video_format=replace(hold.peer.send_format, direction=direction),
                local_video_format=replace(hold.peer.recv_format, direction=direction))
            revision = hold.prepare_media_update(peer)
            revision.validate()
            if not prepared.commit():
                raise RuntimeError("The local video source changed before camera commit")
            revision.commit()
            prepared.finish()
            await prepared.finalize()
            return True
        send = enabled and sdp.remote_can_receive(video.right.video_format, connection_held=video.right.connection_held)
        receive = source.caller_video_receive and sdp.remote_can_send(video.right.video_format)
        direction = "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"
        peer = replace(video.left, video_format=replace(video.left.video_format, direction=direction),
                       local_video_format=replace(video.left.recv_format, direction=direction))
        update = await prepare_retained_video_handoff(source.hass, session, video, peer, video.right,
            local_source=source, camera_authorization=authorization)
        await update.commit()
        offer = registry.resource_for(token.call_id, "parking_video_offer")
        if offer is not None and offer.dialog_owner is source:
            offer.source, offer.held_peer = source.video_offer_peer(), video.left
        return True
    except BaseException:
        authorization.apply(compensating=True)
        if update is not None:
            await async_wait_for_cleanup(asyncio.create_task(update.rollback(),
                name="voip-local-video-intent-rollback"))
        raise
