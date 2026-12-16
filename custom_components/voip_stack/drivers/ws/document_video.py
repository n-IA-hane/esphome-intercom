# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional encoded video on an already committed document audio relation."""

from __future__ import annotations

from .frame_ports import bind_document_video, document_audio_port, document_video_port


from collections.abc import Callable
from dataclasses import dataclass
import asyncio
import logging

from .browser_media_descriptor import browser_media_descriptor
from .web_participation_driver import WebLegDriver
from ...pbx.call.session import SessionHandoff
from ...core.transactions import on_rollback, preserve
from .frame_video_port import FrameVideoConnection, FrameVideoPort
from .camera import CameraIntentOutcome, CameraPermission

_LOGGER = logging.getLogger(__name__)


def _direction(send, receive):
    return "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"


@dataclass(slots=True)
class DocumentVideoRelation:
    """The audio commit's exact identity, not a second call/offer owner."""

    video_permissions: Callable[[str], tuple[bool, bool]]
    session: object
    token: object
    audio_connection: object
    left_leg: object
    right_leg: object
    left_audio: object
    right_audio: object
    left_descriptor: dict
    right_descriptor: dict
    left_grant: object
    right_grant: object
    left_send: bool
    left_receive: bool
    right_send: bool
    right_receive: bool
    receipt: object
    component: object = None

    def mark_pending(self) -> None:
        for descriptor in (self.left_descriptor, self.right_descriptor):
            descriptor["native_video_pending"] = True

    @classmethod
    def from_participants(cls, session, left_driver, right_driver, connection, receipt):
        receipt.require_current()
        left, right = left_driver.media_source(), right_driver.media_source()
        result = cls(left_driver.services.video_permissions, session, session.token, connection, left_driver.leg, right_driver.leg,
            left.audio_leg, right.audio_leg, left.media, right.media,
            session.controllers.document_grant_for(left_driver.leg.leg_id),
            session.controllers.document_grant_for(right_driver.leg.leg_id),
            bool(left.caller_video_send), bool(left.caller_video_receive),
            bool(right.caller_video_send), bool(right.caller_video_receive), receipt=receipt)
        if not result.current:
            raise RuntimeError("The document video participations changed")
        return result

    @property
    def current(self):
        session, registry = self.session, self.session.state_runtime
        return (self.receipt.current
            and registry.get_session(session.call_id) is session and session.owns(self.token)
            and registry.resource_for(session.call_id, "relay") is self.audio_connection
            and self.audio_connection.connected
            and session.legs.get(self.left_leg.leg_id) is self.left_leg
            and session.legs.get(self.right_leg.leg_id) is self.right_leg
            and document_audio_port(self.left_leg) is self.left_audio
            and document_audio_port(self.right_leg) is self.right_audio
            and session.controllers.document_grant_for(self.left_leg.leg_id) is self.left_grant
            and session.controllers.document_grant_for(self.right_leg.leg_id) is self.right_grant
            and browser_media_descriptor(registry, session.call_id, self.left_leg.endpoint_id,
                document_id=self.left_leg.media_client_id) is self.left_descriptor
            and browser_media_descriptor(registry, session.call_id, self.right_leg.endpoint_id,
                document_id=self.right_leg.media_client_id) is self.right_descriptor)

    def _allowed(self):
        left_video, left_camera = self.video_permissions(self.left_leg.endpoint_id)
        right_video, right_camera = self.video_permissions(self.right_leg.endpoint_id)
        video = left_video and right_video
        camera = video and left_camera and right_camera
        return video, camera

    def _directions(self):
        video, camera = self._allowed()
        left_to_right = bool(camera and self.left_send and self.right_receive)
        right_to_left = bool(camera and self.right_send and self.left_receive)
        return (_direction(left_to_right, right_to_left),
                _direction(right_to_left, left_to_right), video, camera)

    def _publish(self):
        if not self.current:
            raise RuntimeError("The document video relation lost its audio commit")
        left, right, video, camera = self._directions()
        requested = any((self.left_send, self.left_receive, self.right_send, self.right_receive))
        for leg, descriptor, direction, send in (
                (self.left_leg, self.left_descriptor, left, self.left_send),
                (self.right_leg, self.right_descriptor, right, self.right_send)):
            port = document_video_port(leg)
            previous = dict(descriptor)
            def restore(descriptor=descriptor, previous=previous):
                if self.current and descriptor.get("native_video") is self:
                    descriptor.clear()
                    descriptor.update(previous)
            on_rollback(restore)
            descriptor.update(frame_video=port, native_video=self,
                native_video_pending=False, video_direction=direction,
                video_requested=requested, video_negotiated=video,
                video_active=direction != "inactive", video_format=port.input_format.wire_token(),
                video_send_format=port.input_format.wire_token(), video_receive_format=port.output_format.wire_token(),
                camera_send_authorized=bool(camera and send),
                video_failure_reason="" if video or not requested else "video_disabled")
            source = leg.driver.bound_source if isinstance(leg.driver, WebLegDriver) else None
            if source is not None:
                preserve(source, "caller_video_send")
                source.caller_video_send = bool(camera and send)
            from .hold import adopt_document_media

            adopt_document_media(leg.driver)
        self.session.state_changed()

    async def enable(self):
        """A failure here changes only optional video, never the audio receipt."""
        component = None
        previous_components = ()
        try:
            if not self.current:
                return False
            left, right, _video, _camera = self._directions()
            for leg in (self.left_leg, self.right_leg):
                if document_video_port(leg) is None:
                    bind_document_video(leg, FrameVideoPort())
            component = FrameVideoConnection(document_video_port(self.left_leg),
                document_video_port(self.right_leg),
                left_direction=left, right_direction=right, is_current=lambda: self.current)
            await component.prepare()
            if not self.current:
                await component.rollback()
                return False
            registry = self.session.state_runtime
            snapshots = tuple(dict(value) for value in (self.left_descriptor, self.right_descriptor))
            try:
                with SessionHandoff(registry, self.session) as handoff:
                    handoff.preserve(self, "component")
                    self.audio_connection.preserve_video_connection(handoff)
                    component.commit()
                    previous_components = self.audio_connection.publish_video_connection(video_attachment=component)
                    self.component = component
                    self._publish()
            except BaseException:
                component.rollback_activation()
                if self.current:
                    for descriptor, previous in zip((self.left_descriptor, self.right_descriptor), snapshots):
                        descriptor.clear()
                        descriptor.update(previous)
                raise
            for previous in previous_components:
                if previous is not component:
                    self.session.create_cleanup_task(previous.stop(),
                        name=f"document-video-retire:{id(previous):x}")
            return True
        except asyncio.CancelledError:
            if component is not None and component is not self.component:
                await component.rollback()
            raise
        except Exception:
            if component is not None and component is not self.component:
                await component.rollback()
            if self.current:
                for descriptor in (self.left_descriptor, self.right_descriptor):
                    descriptor.update(native_video_pending=False, video_active=False,
                        video_direction="inactive", video_failure_reason="document_video_unavailable")
                self.session.state_changed()
            _LOGGER.debug("Optional document video unavailable call_id=%s", self.session.call_id,
                exc_info=True)
            return False

    def apply_camera(
        self,
        endpoint_id: str,
        enabled: bool,
        authorization: CameraPermission,
    ) -> CameraIntentOutcome:
        """Change camera intent on the same relation while audio stays attached."""
        if not self.current or self.component is None or not self.component.connected:
            return CameraIntentOutcome(False)
        if endpoint_id not in {self.left_leg.endpoint_id, self.right_leg.endpoint_id}:
            return CameraIntentOutcome(False)
        preserve(self, "left_send", "right_send")
        authorized = authorization.apply()
        if endpoint_id == self.left_leg.endpoint_id:
            self.left_send = bool(enabled and authorized)
        elif endpoint_id == self.right_leg.endpoint_id:
            self.right_send = bool(enabled and authorized)
        else:
            return CameraIntentOutcome(False)
        left, right, _video, _camera = self._directions()
        self.component.set_directions(left, right)
        self._publish()
        return CameraIntentOutcome(True)
