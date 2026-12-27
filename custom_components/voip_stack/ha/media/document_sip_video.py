# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional SIP video on a committed document/PCM conversation."""

from __future__ import annotations

from ...drivers.ws.frame_ports import bind_document_video, document_audio_port, document_video_port


import asyncio
from dataclasses import replace
import logging

from ...drivers.ws.browser_media_descriptor import browser_media_descriptor
from ...core import sdp
from ...core.trace import call_progress
from ...core.transactions import on_rollback, preserve
from ...pbx.call.session import SessionHandoff
from functools import partial
from .relay_codecs import RelayCodecs
from ...drivers.ws.video_jpeg_normalizer import BrowserJpegNormalizer
from ...drivers.ws.frame_sip_video import FrameSipVideoConnection
from ...drivers.ws.frame_video_port import FrameVideoPort
from ...pbx.bridge.media_leg import StaleMediaConnection
from ...drivers.sip.media_leg_updates import prepare_accepted_leg_update
from ...drivers.ws.camera import CameraIntentOutcome, camera_send_authorized
from .media_camera_authorization import CameraSendAuthorization
from ..runtime.entry import require_runtime_data
from .sip_bridge import acquire_leg_video
from ...drivers.sip.bridge_contract import negotiated_video_rtp_peer
from ...drivers.sip.video_media_leg import VideoHoldConnection, video_leg

_LOGGER = logging.getLogger(__name__)


class PreparedInitialDocumentSipAnswer:
    """The offered SIP port's first answer, before optional frame codecs start.

    A document consumes PCM directly. Only the permanent SIP leg needs an RTP
    allocation and an accepted video peer while its frame adapter is pending.
    """

    def __init__(self, source):
        self.source, self.invite = source, source.invite
        self.registry = require_runtime_data(source.hass).sip
        self.session = self.registry.get_session(source.session_call_id)
        self.owner = self.registry.get_leg_media(source.session_call_id, source.owner_leg_id)
        self.stream = self.hold = None
        self.direction = "inactive"
        self.created_video = False
        self._rollback_task = None

    def answer_sdp(self, local_ip):
        source, invite = self.source, self.invite
        return sdp.build_answer_directional(local_ip, local_ip, source.audio_leg.local_port,
            invite.send_format, invite.recv_format,
            recv_formats=invite.recv_formats, send_formats=invite.send_formats,
            audio_rtcp=invite.audio_rtcp_min_interval > 0, remote_sdp=invite.remote_sdp,
            dtmf_direction=getattr(invite, "dtmf_direction", None),
            video_port=self.stream.local_port if self.stream is not None else 0,
            video_format=invite.answer_video_format if self.stream is not None else None,
            video_direction=self.direction)

    @classmethod
    async def prepare(cls, source, document, local_ip):
        from ...drivers.sip.sip_server_state import answered_media_contract

        result = cls(source)
        invite = source.invite
        send = bool(getattr(document, "caller_video_send", False)
            and sdp.browser_video_send_supported(invite.send_video_format))
        receive = bool(getattr(document, "caller_video_receive", False)
            and sdp.browser_video_receive_supported(invite.recv_video_format))
        if not source.initial_offer or invite.video_format is None or not (send or receive):
            return result
        result.direction = sdp.constrained_video_direction(invite.video_format.direction,
            allow_send=send and not invite.remote_video_connection_held,
            allow_receive=receive and not invite.remote_video_connection_held)
        try:
            previous = result.owner.video
            result.stream = acquire_leg_video(source.hass, source.session_call_id, source.owner_leg_id)
            if previous is None:
                result.created_video = True
            accepted = answered_media_contract(invite, result.answer_sdp(local_ip))
            result.hold = VideoHoldConnection(result.stream, negotiated_video_rtp_peer(accepted))
            await result.hold.prepare()
        except asyncio.CancelledError:
            await result.rollback()
            raise
        except Exception:
            await result.rollback()
            result.stream = result.hold = None
            result.direction = "inactive"
            _LOGGER.debug("Initial document video unavailable; preserving admitted audio", exc_info=True)
        return result

    def validate(self):
        if (self.registry.get_leg_media(self.source.session_call_id, self.source.owner_leg_id) is not self.owner
                or self.owner.audio is not self.source.audio_leg
                or self.stream is not None and self.owner.video is not self.stream):
            raise RuntimeError("The offered SIP media owner changed before answering")

    def rollback_activation(self):
        if self.hold is not None:
            self.hold.rollback_activation()

    async def rollback(self):
        from ...core.task_cleanup import async_wait_for_cleanup
        from ...drivers.sip.streams import discard_provisional_video

        async def discard():
            self.rollback_activation()
            if self.hold is not None:
                await self.hold.stop()
            if self.created_video:
                await discard_provisional_video(self.registry, self.source.session_call_id,
                    self.source.owner_leg_id, self.owner, self.stream)

        if self._rollback_task is None:
            self._rollback_task = self.session.create_cleanup_task(discard(),
                name=f"initial-document-video-discard:{id(self):x}")
        await async_wait_for_cleanup(self._rollback_task)


class DocumentSipVideoRelation:
    def __init__(self, hass, source, remote_leg, remote_owner, connection, destination, *, receipt):
        self.source, self.destination, self.receipt = source, destination, receipt
        self.hass, self.session, self.token = hass, source.session, source.token
        self.descriptor, self.audio = source.media, connection
        self.document_leg = source.leg
        self.remote_leg = remote_leg
        self.remote_owner = remote_owner
        self.grant = self.session.controllers.document_grant_for(source.leg.leg_id)
        self.component = None
        self.send_camera = camera_send_authorized(self.session, self.document_leg.endpoint_id,
            source.caller_video_send, owner=self.descriptor)
        self.accept_video = bool(source.caller_video_receive)

    def mark_pending(self) -> None:
        self.descriptor["native_video_pending"] = True

    @classmethod
    def from_participants(cls, hass, session, document_driver, sip_driver, connection, receipt):
        receipt.require_current()
        source = document_driver.media_source()
        remote_source = sip_driver.media_source()
        owner = require_runtime_data(hass).sip.get_leg_media(session.call_id, sip_driver.leg.leg_id)
        result = cls(hass, source, sip_driver.leg, owner, connection, remote_source.invite, receipt=receipt)
        if not result.current:
            raise RuntimeError("The document/SIP video participation changed")
        return result

    @property
    def current(self):
        session, registry = self.session, self.source.registry
        return (self.receipt.current
            and registry.get_session(session.call_id) is session and session.owns(self.token)
            and registry.resource_for(session.call_id, "relay") is self.audio and self.audio.connected
            and session.legs.get(self.document_leg.leg_id) is self.document_leg
            and session.legs.get(self.remote_leg.leg_id) is self.remote_leg
            and self.document_leg.endpoint_id in session.endpoint_claims
            and self.document_leg.driver.current()
            and document_audio_port(self.document_leg) is self.source.audio_leg
            and registry.get_leg_media(session.call_id, self.remote_leg.leg_id) is self.remote_owner
            and self.remote_owner.audio in (self.audio.left_media, self.audio.right_media)
            and session.controllers.document_grant_for(self.document_leg.leg_id) is self.grant
            and browser_media_descriptor(registry, session.call_id, self.document_leg.endpoint_id,
                document_id=self.document_leg.media_client_id) is self.descriptor)

    def _direction(self, peer):
        if peer is None:
            return "inactive"
        send = bool(self.send_camera and not peer.connection_held
            and sdp.remote_can_receive(peer.send_format)
            and sdp.browser_video_send_supported(peer.send_format))
        receive = bool(self.accept_video and not peer.connection_held
            and sdp.remote_can_send(peer.recv_format)
            and sdp.browser_video_receive_supported(peer.recv_format))
        return "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"

    def _publish(self, component=None, *, failure=""):
        if not self.current:
            raise RuntimeError("The document/SIP video audio owner changed")
        preserve(self, "send_camera")
        self.send_camera = camera_send_authorized(self.session, self.document_leg.endpoint_id,
            self.send_camera, owner=self.descriptor)
        port = document_video_port(self.document_leg)
        live = bool(component is not None and component.connected and not component.codec.removed)
        direction = port.direction if live else "inactive"
        client = self.remote_leg.dialog
        if client is not None:
            preserve(client, "video_direction", "video_receive_allowed")
            client.video_direction = ("sendrecv" if self.send_camera and self.accept_video
                else "sendonly" if self.send_camera else "recvonly" if self.accept_video else "inactive")
            client.video_receive_allowed = bool(self.accept_video and client.video_offer_formats)
        before = dict(self.descriptor)

        def restore():
            if self.current and self.descriptor.get("native_video") is self:
                self.descriptor.clear()
                self.descriptor.update(before)
        on_rollback(restore)
        self.descriptor.update(native_video=self, native_video_pending=False,
            video_requested=bool(self.send_camera or self.accept_video), video_negotiated=live,
            video_active=live and direction != "inactive", video_direction=direction,
            camera_send_authorized=self.send_camera, video_failure_reason=failure)
        if port is not None:
            self.descriptor.update(frame_video=port, video_format=port.input_format.wire_token(),
                video_send_format=port.input_format.wire_token(),
                video_receive_format=port.output_format.wire_token())
        from ...drivers.ws.hold import adopt_document_media

        adopt_document_media(self.document_leg.driver)
        self.session.state_changed()

    def _updated(self, component):
        if self.current and self.component is component:
            direction = self._direction(component.peer) if component.peer is not None else "inactive"
            preserve(component.codec, "local_direction", "camera_send_enabled")
            component.set_direction(direction)
            self._publish(component)

    async def _request_keyframe(self):
        if not self.current:
            return False
        return await self.remote_leg.driver.request_video_keyframe()

    async def enable(self):
        """Publish frame consumers only after the common audio commit exists."""
        component = None
        try:
            if not self.current:
                return False
            stream = self.remote_owner.video
            if stream is None or self.destination.video_format is None:
                if self.send_camera:
                    call_progress(_LOGGER, self.session.generation,
                        "Camera unavailable | No negotiated video stream | Audio connected")
                self._publish()
                return False
            peer = video_leg(stream).peer or negotiated_video_rtp_peer(self.destination)
            if document_video_port(self.document_leg) is None:
                bind_document_video(self.document_leg, FrameVideoPort())
            component = FrameSipVideoConnection(self.session,
                document_video_port(self.document_leg), stream, peer,
                make_jpeg_normalizer=partial(BrowserJpegNormalizer, RelayCodecs(self.hass)), is_current=lambda: self.current,
                audio_connection=self.audio, document_direction=self._direction(peer),
                request_remote_keyframe=self._request_keyframe,
                on_contract_changed=self._updated)
            await component.prepare()
            if not self.current:
                await component.rollback()
                return False
            with SessionHandoff(self.source.registry, self.session) as handoff:
                preserve(self, "component", "send_camera")
                self.audio.preserve_video_connection(handoff)
                # An OFF request revokes the current grant synchronously,
                # including while the optional consumer is starting its sockets.
                self.send_camera = camera_send_authorized(self.session,
                    self.document_leg.endpoint_id, self.send_camera, owner=self.descriptor)
                component.commit(document_direction=self._direction(peer))
                previous = self.audio.publish_video_connection(video_attachment=component)
                self.component = component
                self._publish(component)
            if component.direction == "inactive" and (self.send_camera or self.accept_video) and not peer.connection_held:
                compatible = (self.send_camera and sdp.remote_can_receive(peer.send_format)
                    or self.accept_video and sdp.remote_can_send(peer.recv_format))
                call_progress(_LOGGER, self.session.generation,
                    "Browser video inactive | %s | Peer %s, send %s, receive %s | Audio connected",
                    "Unsupported codec" if compatible else "No compatible direction",
                    peer.video_format.direction, peer.send_format.encoding, peer.recv_format.encoding)
            for old in previous:
                if old is not component:
                    self.session.create_cleanup_task(old.stop(), name=f"document-sip-video-retire:{id(old):x}")
            return True
        except asyncio.CancelledError:
            if component is not None and component is not self.component:
                await component.rollback()
            raise
        except Exception:
            if component is not None and component is not self.component:
                await component.rollback()
            if self.current:
                self._publish(failure="document_video_unavailable")
            _LOGGER.debug("Optional SIP document video unavailable call_id=%s", self.session.call_id,
                exc_info=True)
            return False

    async def _apply_committed_camera_video(self, candidate, *, enabled: bool) -> CameraIntentOutcome:
        """Apply optional frame state after accepted audio has committed."""
        from ...core.task_cleanup import async_wait_for_cleanup

        component = self.component
        if candidate.video_format is None:
            if component is not None and component.connected:
                component.frames.configure("inactive")
            failure = "video_rejected" if enabled else ""
            self._publish(failure=failure)
            return CameraIntentOutcome(not enabled, failure)

        if component is None or not component.connected:
            attached = await self.enable()
            if not self.current:
                return CameraIntentOutcome(False)
            return CameraIntentOutcome(attached, "" if attached else "document_video_unavailable")

        try:
            component.refresh_frame_contract()
        except Exception:
            # The new complete SDP already belongs to the permanent SIP leg.
            # Drain only its failed optional consumer; never compensate audio.
            _LOGGER.exception("Committed document video could not activate call_id=%s", self.session.call_id)
            await async_wait_for_cleanup(self.session.create_cleanup_task(component.stop(),
                name=f"document-camera-video-retire:{id(component):x}"))
            if not self.current or self.component is not component:
                return CameraIntentOutcome(False)
            with SessionHandoff(self.source.registry, self.session) as handoff:
                preserve(self, "component")
                self.audio.preserve_video_connection(handoff)
                self.audio.publish_video_connection()
                self.component = None
                self._publish(failure="document_video_unavailable")
            return CameraIntentOutcome(False, "document_video_unavailable")
        return CameraIntentOutcome(True)

    async def admit_remote_video(self, candidate):
        """Use the SIP participant's own sockets for a remote video addition."""
        from ...drivers.sip.media_leg_updates import decline_video_contract
        from ...drivers.sip.sip_client_types import SipDialog
        from ...drivers.sip.video_renegotiation import video_answer_endpoints

        if candidate.video_format is None:
            return candidate, None
        peer = negotiated_video_rtp_peer(candidate)
        direction = self._direction(peer)
        if not self.current or (not sdp.browser_video_receive_supported(peer.recv_format)
                and not sdp.browser_video_send_supported(peer.send_format)):
            return decline_video_contract(candidate), None
        stream = acquire_leg_video(self.hass, self.session.call_id, self.remote_leg.leg_id)
        if isinstance(candidate, SipDialog):
            endpoints = await video_answer_endpoints(self.remote_leg.dialog, stream)
            return replace(candidate, local_video_rtp_port=stream.local_port,
                local_video_direction=direction), endpoints
        return replace(candidate, video_answer_format=replace(candidate.answer_video_format,
            direction=direction)), None

    def remote_video_committed(self, contract, method):
        """Publish the wire revision before starting its optional frame consumer."""
        from ...drivers.ws.browser_media_descriptor import record_browser_media_observation
        from ...drivers.sip.sip_local_media import admit_local_offer

        if not self.current or not self.remote_leg.driver.owns_signaling_contract(contract):
            return
        self.destination = contract
        record_browser_media_observation(self.source.registry, self.session,
            self.document_leg.endpoint_id, method=method,
            video_requested=contract.video_format is not None, accepted=True)
        if contract.video_format is None:
            self._publish()
            return
        if self.component is not None and self.component.connected and not self.component.codec.removed:
            self.component.refresh_frame_contract()
            return

        async def attach():
            admission = await admit_local_offer(self.session)
            try:
                if (self.current and self.destination is contract
                        and self.remote_leg.driver.owns_signaling_contract(contract)):
                    await self.enable()
            finally:
                admission.release()

        self.session.create_task(attach(), name="document-remote-video")

    async def apply_camera(
        self,
        endpoint_id: str,
        enabled: bool,
        authorization: CameraSendAuthorization,
    ) -> CameraIntentOutcome:
        """Re-use the permanent SIP leg's complete accepted-SDP transaction."""
        from ...drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite
        from ...drivers.sip.video_renegotiation import prepare_client_video_reinvite, prepare_endpoint_video_reinvite
        from ..sip.signaling import inbound_sip_dialog
        from .source_offer import compensate_camera_offer
        from ...core.task_cleanup import async_wait_for_cleanup

        if endpoint_id != self.document_leg.endpoint_id or not self.current:
            return CameraIntentOutcome(False)
        registry, session = self.source.registry, self.session
        client = self.remote_leg.dialog
        stream = self.remote_owner.video
        prepared = update = None
        status = None
        committed = completed = False
        previous_component = self.component
        control = session.control

        def owns():
            return self.current and session.control is control and self.component is previous_component

        peer = video_leg(stream).peer if stream is not None else None
        installed = self.remote_leg.accepted_media
        if (not enabled or installed is not None and installed.video is not None
                and installed.video.local.sends and peer is not None and not peer.connection_held
                and sdp.remote_can_receive(peer.send_format)
                and sdp.browser_video_send_supported(peer.send_format)):
            # Camera consent gates this document's frames. A currently
            # admitted send direction does not require another SIP offer,
            # and OFF never withdraws the peer's accepted video capability.
            try:
                with SessionHandoff(registry, session):
                    preserve(self, "send_camera")
                    self.send_camera = bool(enabled and authorization.apply(notify_worker=False))
                    if self.component is not None and self.component.connected:
                        preserve(self.component, "direction")
                        preserve(self.component.codec, "local_direction", "camera_send_enabled")
                        self.component.set_direction(self._direction(peer))
                        self._publish(self.component)
                    else:
                        self._publish()
                if enabled and (self.component is None or not self.component.connected):
                    attached = await self.enable()
                    if not self.current:
                        return CameraIntentOutcome(False)
                    return CameraIntentOutcome(attached, "" if attached else "document_video_unavailable")
                return CameraIntentOutcome(True)
            except BaseException:
                authorization.apply(compensating=True, notify_worker=False)
                raise

        async def prepare_signaling():
            nonlocal stream, prepared, status
            if stream is None:
                stream = acquire_leg_video(self.hass, session.call_id, self.remote_leg.leg_id)
            formats = tuple(format for format in sdp.DEFAULT_VIDEO_FORMATS
                if sdp.browser_video_send_supported(format) and sdp.browser_video_receive_supported(format))
            direction = "sendrecv" if enabled and self.accept_video else "sendonly" if enabled else "recvonly" if self.accept_video else "inactive"
            retain_format = peer is not None and sdp.browser_video_send_supported(peer.send_format)
            if client is not None:
                candidate = await prepare_client_video_reinvite(client,
                    port=stream.local_port, formats=formats, direction=direction, direction_only=retain_format,
                    media_sockets={"video": stream.rtp_socket, "video_rtcp": stream.rtcp_socket}
                        if "video" not in client.media_endpoints else None)
                status = client.last_sip_status_code
                identity = client.prepared_reinvite_identity(candidate) if candidate is not None else None
                if identity is not None:
                    prepared = PreparedEndpointVideoReinvite(client, None, identity.previous, candidate)
            else:
                manager, wire_id, _uri = inbound_sip_dialog(require_runtime_data(self.hass), self.remote_leg.leg_id)
                if manager is not None:
                    prepared = await prepare_endpoint_video_reinvite(manager, wire_id,
                        port=stream.local_port, formats=formats, direction=direction, direction_only=retain_format)
                    status, _ = manager.video_reinvite_result(wire_id)

        async def prepare_media():
            nonlocal update
            update = await prepare_accepted_leg_update(registry, session.call_id,
                prepared.previous, prepared.candidate, validate_owner=owns, before_commit=publish)

        async def commit_media():
            nonlocal committed
            await update.commit()
            if update.commit_accepted is not None:
                update.commit_accepted(prepared.candidate)
            committed = True

        def publish():
            if not owns() or not prepared.commit():
                return False
            preserve(self, "send_camera")
            self.send_camera = bool(enabled and authorization.apply(notify_worker=False))
            if self.component is not None:
                preserve(self.component.codec, "camera_send_enabled")
                self.component.codec.camera_send_enabled = self.send_camera
            return True

        try:
            await async_wait_for_cleanup(session.create_task(prepare_signaling(),
                name="document-camera-signaling"))
            if prepared is None:
                reason = f"sip_{status}" if status and status >= 300 else "document_video_unavailable"
                return CameraIntentOutcome(False, reason)
            if not owns() or (client is not None and (client._closing or client._closed)):
                return CameraIntentOutcome(False)
            await async_wait_for_cleanup(session.create_task(prepare_media(),
                name="document-camera-media-prepare"))
            if not owns():
                return CameraIntentOutcome(False)
            await async_wait_for_cleanup(session.create_task(commit_media(),
                name="document-camera-media-commit"))
            # The full accepted SDP now belongs to the permanent media leg.
            # Optional frame-worker setup cannot restore the preceding SDP.
            completed = True
            if not owns():
                return CameraIntentOutcome(False)
            self.destination = prepared.candidate
            outcome = await self._apply_committed_camera_video(prepared.candidate, enabled=enabled)
            return replace(outcome, sdp_committed=True)
        except StaleMediaConnection:
            return CameraIntentOutcome(False)
        finally:
            if update is not None and not committed:
                await async_wait_for_cleanup(session.create_cleanup_task(update.rollback(),
                    name="document-camera-media-discard"))
            if not completed and owns():
                authorized = authorization.apply(compensating=True, notify_worker=False)
                self.send_camera = authorized
            if prepared is not None and not completed:
                if client is not None and (client._closing or client._closed):
                    prepared.abort()
                elif owns():
                    await compensate_camera_offer(self.hass, session=session, participation_id=self.remote_leg.leg_id,
                        prepared=prepared, owns=owns)
