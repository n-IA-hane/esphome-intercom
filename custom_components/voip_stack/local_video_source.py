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

    def _current(self, invite, descriptor):
        source = self.source
        registry, token = source.registry, source.token
        session = registry.get_session(token.call_id, generation=token.generation)
        return (session is not None and session.live
            and registry.resource_for(token.call_id, "browser_source") is source
            and registry.resource_for(token.call_id, "softphone_media") is source.media
            and registry.resource_for(token.call_id, "relay") is self.media_owner
            and getattr(self.media_owner, "video_relay", None) is source.video_media_owner
            and source.call.caller_endpoint_id in session.endpoint_claims
            and source.media.get("media_client_id") == source.call.caller_media_owner_id
            and source.invite is invite and source.media.get("invite") is descriptor)

    def _install(self, invite, descriptor, direction):
        from .runtime_data import require_runtime_data
        from .media_session_updates import commit_video_session_update

        source = self.source
        source.invite = invite
        source.media.update(invite=descriptor, video_direction=direction)
        registry, call_id = source.registry, source.token.call_id
        pending = registry.artifact_for(call_id, "pending_invite")
        if pending is not None and pending.call_id == call_id:
            registry.set_pending_invite(call_id, invite)
        owner = registry.resource_for(call_id, "relay")
        if getattr(owner, "invite", None) is not None:
            owner.invite = invite
        runtime = require_runtime_data(source.hass)
        active = runtime.media.sessions_for("video").get((call_id, source.call.caller_endpoint_id))
        if active is not None:
            active.camera_send_enabled = bool(source.media.get("camera_send_authorized"))
            commit_video_session_update(active, descriptor, local_direction=direction)
        session = registry.get_session(call_id, generation=source.token.generation)
        session.state_changed()
        source.connected(session.callee, session.route_kind)

    def commit(self):
        if self.committed or self.restored or not self._current(self.previous, self.previous_descriptor):
            return False
        self.descriptor = replace(self.candidate, remote_rtp_port=self.previous_descriptor.remote_rtp_port,
            remote_video_rtp_port=self.target_port, remote_video_rtcp_port=self.target_port + 1)
        self._install(self.candidate, self.descriptor, self.direction)
        self.committed = True
        return True

    async def restore(self, **_kwargs):
        if self.restored or not self.committed:
            return self._current(self.previous, self.previous_descriptor)
        if not self._current(self.candidate, self.descriptor):
            return False
        self._install(self.previous, self.previous_descriptor, self.previous.video_format.direction)
        self.restored = True
        return True


async def apply_local_video_intent(source, enabled):
    """Use the caller's existing video-intent lock and exact media generation."""
    from .bridge_media_updates import prepare_retained_video_handoff
    from .core import sdp

    registry, token = source.registry, source.token
    session = registry.get_session(token.call_id, generation=token.generation)
    owner = registry.resource_for(token.call_id, "relay")
    video = getattr(owner, "video_relay", None)
    if (session is None or video is None or video is not source.video_media_owner
            or registry.resource_for(token.call_id, "browser_source") is not source):
        return False
    previous_send = source.caller_video_send
    previous_authorized = source.media.get("camera_send_authorized", False)
    source.caller_video_send = bool(enabled)
    source.media["camera_send_authorized"] = bool(enabled)
    update = None
    try:
        send = enabled and sdp.remote_can_receive(video.right.video_format, connection_held=video.right.connection_held)
        receive = source.caller_video_receive and sdp.remote_can_send(video.right.video_format)
        direction = "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"
        peer = replace(video.left, video_format=replace(video.left.video_format, direction=direction),
                       local_video_format=replace(video.left.recv_format, direction=direction))
        update = await prepare_retained_video_handoff(source.hass, session, video, peer, video.right,
                                                     local_source=source)
        await update.commit()
        offer = registry.resource_for(token.call_id, "parking_video_offer")
        if offer is not None and offer.dialog_owner is source:
            offer.source, offer.held_peer = source.video_offer_peer(), video.left
        return True
    except BaseException:
        source.caller_video_send = previous_send
        source.media["camera_send_authorized"] = previous_authorized
        if update is not None:
            await async_wait_for_cleanup(asyncio.create_task(update.rollback(),
                name="voip-local-video-intent-rollback"))
        raise
