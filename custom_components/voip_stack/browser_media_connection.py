"""Prepare browser consumers from permanent participant capabilities.

Routing chooses the participant and the browser. This boundary resolves the
accepted contract, stages its audio/video consumers and publishes their media
inventory in the same transaction. A reconnect or handoff does not change the
selected SIP leg's sockets, codecs or lease.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .core import sdp
from .endpoint_session import CleanupStage, SessionHandoff
from .media_connections import DirectBrowserConnection, retained_media_endpoint
from .media_leg import StaleMediaConnection
from .media_reservation import release_media_reservation
from .runtime_data import require_runtime_data
from .video_browser_connection import VideoBrowserConnection
from .video_media_leg import video_leg


@dataclass(slots=True)
class BrowserConnectionPlan:
    hass: object
    session: object
    source_session: object
    source: object
    owner: object
    descriptor: dict
    token: object
    source_token: object
    audio_contract: object
    previous_connection: object
    previous_descriptor: object
    previous_preanswered: object
    source_client: object = None
    source_dialog: object = None
    source_capability: object = None
    gateway: object = None
    reuse_browser: bool = False
    connection: object = None
    committed: bool = False
    discarded: bool = False
    retired_descriptors: list = field(default_factory=list)
    control: object = field(init=False)
    source_control: object = field(init=False)

    def __post_init__(self):
        self.control = self.session.control
        self.source_control = self.source_session.control

    @property
    def registry(self):
        return require_runtime_data(self.hass).sip

    @property
    def staging_key(self):
        return f"softphone_media_endpoint:{self.descriptor['endpoint_id']}:{self.session.call_id}"

    def validate_source(self):
        registry = self.registry
        if (self.committed or self.discarded
                or registry.get_session(self.session.call_id) is not self.session
                or not self.session.owns(self.token)
                or self.session.control is not self.control
                or registry.get_session(self.source_session.call_id) is not self.source_session
                or not self.source_session.owns(self.source_token)
                or self.source_session.control is not self.source_control
                or registry.get_leg_media(self.source_session.call_id, self.source.owner_leg_id) is not self.owner
                or self.owner.closed or self.owner.audio is not self.source.audio_leg
                or self.source.audio_leg.contract is not self.audio_contract
                or self.source_client is not None and self.source_client.dialog is not self.source_dialog
                or registry.resource_for(self.session.call_id, "relay") is not self.previous_connection
                or registry.resource_for(self.session.call_id, "softphone_media") is not self.previous_descriptor
                or registry.resource_for(self.session.call_id, "preanswered") is not self.previous_preanswered):
            raise StaleMediaConnection("The selected browser media participant changed")
        self.source.audio_leg.stream.validate_binding(require_bound=True)
        if self.owner.video is not None:
            self.owner.video.validate_binding(require_bound=True)
        if self.source_capability is not None:
            self.source_capability.validate(media_idle=False)

    def stage_descriptor(self):
        self.validate_source()
        self.registry.own_resource(self.session.call_id, self.staging_key, self.descriptor,
            lambda _reason: release_media_reservation(self.descriptor),
            stage=CleanupStage.RESERVATION, generation=self.token.generation)

    async def prepare(self, *, allow_detached=False):
        self.validate_source()
        runtime = require_runtime_data(self.hass)
        endpoint_id = self.descriptor["endpoint_id"]
        active = runtime.media.sessions_for("audio").get((self.session.call_id, endpoint_id))
        video = None
        if self.reuse_browser:
            worker = runtime.media.sessions_for("video").get((self.session.call_id, endpoint_id))
            if worker is not None:
                video = VideoBrowserConnection(worker, self.descriptor.get("video_stream"),
                    self.source.invite, direction=self.descriptor["video_direction"],
                    camera_send=self.descriptor["camera_send_authorized"])
        self.connection = DirectBrowserConnection(self.hass, self.source.audio_leg,
            session_call_id=self.session.call_id, endpoint_id=endpoint_id, active_session=active,
            video_relay=self.gateway.video if self.gateway is not None else None,
            video_attachment=self.gateway.hold if self.gateway is not None else video)
        await self.connection.prepare(allow_detached=allow_detached)
        self.validate()
        return self

    def validate(self):
        self.validate_source()
        if self.connection is None:
            raise StaleMediaConnection("The browser connection has not been prepared")
        self.connection.validate()

    def commit(self, *, publish=None, ownership_sessions=(), preserve_handoff=None):
        """Publish policy and the complete media inventory before packet flush."""
        self.validate()
        registry, session = self.registry, self.session
        try:
            with SessionHandoff(registry, session, *ownership_sessions) as handoff:
                if preserve_handoff is not None:
                    preserve_handoff(handoff)
                handoff.preserve(self, "retired_descriptors")
                self.retired_descriptors = list(self.retired_descriptors)
                capability = self.source_capability
                if capability is not None:
                    handoff.preserve(capability, "previous_watcher", "previous_connection",
                        "retired_descriptor", "retired_preanswered", "retired_media_owners", "adopted", "successor")
                if self.source_client is not None:
                    handoff.preserve(self.source_client, "video_receive_allowed")

                def publish_connection(connection):
                    if capability is not None:
                        capability._commit_resources()
                    if publish is not None and publish(connection) is False:
                        raise StaleMediaConnection("The selected browser route changed before publication")
                    # The policy callback may take its exact former descriptor as
                    # part of a participant move. It may not replace it silently.
                    current = registry.resource_for(session.call_id, "softphone_media")
                    if current is not None and current is not self.previous_descriptor:
                        raise StaleMediaConnection("The browser descriptor changed during publication")
                    if current is not None:
                        registry.take_media(session.call_id)
                    preanswered = registry.resource_for(session.call_id, "preanswered")
                    if capability is None and preanswered is not self.previous_preanswered:
                        raise StaleMediaConnection("The source application descriptor changed during publication")
                    if preanswered is not None:
                        registry.take_media(session.call_id, provisional=True)
                        self.retired_descriptors.append(preanswered)
                    registry.release_resource(session.call_id, self.staging_key, value=self.descriptor)
                    registry.attach_media(session.call_id, self.descriptor)
                    if self.previous_connection is not None:
                        registry.release_resource(session.call_id, f"relay:{session.call_id}",
                            value=self.previous_connection)
                    registry.attach_relay(session.call_id, connection)
                    self.descriptor["defer_audio_commit"] = False
                    if self.gateway is not None:
                        self.gateway.relay = connection
                    if self.source_client is not None:
                        self.source_client.video_receive_allowed = bool(self.descriptor["video_receive_allowed"])
                    if capability is not None:
                        capability.adopted, capability.successor = True, connection

                self.connection.commit(commit_owner=publish_connection)
        except BaseException:
            self.connection.rollback_activation()
            raise
        self.committed = True
        return self.connection

    async def finalize(self):
        if not self.committed:
            raise RuntimeError("The browser connection has not been committed")
        if self.source_capability is not None:
            self.source_capability.release_to_session(self.connection)
            await self.source_capability._retire_browser_connection()
        if self.previous_connection is not None and self.previous_connection is not self.connection:
            await self.previous_connection.stop()
        for descriptor in (self.previous_descriptor, self.previous_preanswered, *self.retired_descriptors):
            if descriptor is not None and descriptor is not self.descriptor:
                release_media_reservation(descriptor)
        self.retired_descriptors.clear()
        for component in self.connection.video_components:
            finalize = getattr(component, "finalize", None)
            if finalize is not None:
                await finalize()
        if self.gateway is not None:
            self.gateway.source_capability = None
            self.gateway.prepared_owners.clear()
            self.gateway.publish()

    def _descriptor_retained_by_successor(self):
        return (self.registry.get_session(self.session.call_id) is self.session
            and self.session.live and self.session.control is not self.control
            and any(resource.value is self.descriptor for resource in self.session.resources))

    async def rollback(self):
        if self.discarded:
            return
        self.discarded = True
        if self._descriptor_retained_by_successor():
            return
        try:
            if self.connection is not None:
                await self.connection.rollback()
        finally:
            try:
                if self.gateway is not None and not self._descriptor_retained_by_successor():
                    await self.gateway.discard_prepared_owners()
            finally:
                if not self._descriptor_retained_by_successor():
                    release_media_reservation(self.descriptor)


async def reserve_browser_connection(hass, session, source, *, endpoint_id, media_client_id="",
        camera_send=False, receive_video=True, source_session=None, source_client=None,
        source_capability=None, reuse_browser=False, playback=None):
    """Resolve one browser's media without exposing transport fields to policy."""
    runtime = require_runtime_data(hass)
    registry = runtime.sip
    source_session = source_session or session
    owner = registry.get_leg_media(source_session.call_id, source.owner_leg_id)
    if owner is None or owner.closed or owner.audio is not source.audio_leg:
        raise StaleMediaConnection("The browser source has no permanent media owner")
    stream = owner.video if source.invite.video_format is not None else None
    if source.invite.video_format is not None and stream is None:
        raise StaleMediaConnection("The accepted source video has no permanent media owner")
    direction = (sdp.constrained_video_direction(source.invite.video_format.direction,
        allow_send=bool(camera_send and not source.invite.remote_video_connection_held),
        allow_receive=bool(receive_video)) if stream is not None else "inactive")
    descriptor = dict(audio_leg=source.audio_leg, local_rtp_port=source.audio_leg.local_port,
        media_leg_id=source.owner_leg_id, endpoint_id=endpoint_id, media_client_id=media_client_id,
        invite=source.invite, video_direction=direction, camera_send_authorized=bool(camera_send),
        video_receive_allowed=bool(receive_video), defer_audio_commit=True,
        local_video_rtp_port=stream.local_port if stream is not None else 0)
    if playback is not None:
        descriptor["browser_playback"] = playback
    if reuse_browser and stream is not None:
        descriptor.update(video_stream=stream, video_leg_id=source.owner_leg_id,
            video_rtp_socket=stream.rtp_socket, video_rtcp_socket=stream.rtcp_socket)
    plan = BrowserConnectionPlan(hass, session, source_session, source, owner, descriptor,
        session.token, source_session.token, source.audio_leg.contract,
        registry.resource_for(session.call_id, "relay"),
        registry.resource_for(session.call_id, "softphone_media"),
        registry.resource_for(session.call_id, "preanswered"),
        source_client=source_client, source_dialog=source_client.dialog if source_client is not None else None,
        source_capability=source_capability, reuse_browser=reuse_browser)
    try:
        if not reuse_browser and stream is not None and video_leg(stream).peer is not None:
            from .browser_gateway_video import BrowserGatewayVideo
            from .config import transport_config
            from .const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
            config = transport_config(hass)
            endpoint = runtime.endpoints.get(endpoint_id)
            allowed = bool(config.get(CONF_SIP_VIDEO, False) and endpoint is not None and endpoint.supports("video"))
            descriptor["video_policy_enabled"] = allowed
            plan.gateway = await BrowserGatewayVideo.reserve(hass, session, descriptor,
                stream, video_leg(stream).peer,
                camera_send=bool(allowed and receive_video and config.get(CONF_VIDEO_CAMERA_SEND, False) and camera_send),
                receive_video=bool(allowed and receive_video), source_client=source_client,
                source_capability=source_capability)
        plan.validate_source()
        return plan
    except BaseException:
        await plan.rollback()
        raise


async def reserve_retained_browser_connection(hass, session, source_session, source_leg_id, **kwargs):
    """Select an existing signaling participant for an already active browser."""
    source = retained_media_endpoint(hass, source_session, source_leg_id, target_session=session)
    client = source_session.legs[source_leg_id].dialog
    return await reserve_browser_connection(hass, session, source,
        source_session=source_session, source_client=client, reuse_browser=True, **kwargs)
