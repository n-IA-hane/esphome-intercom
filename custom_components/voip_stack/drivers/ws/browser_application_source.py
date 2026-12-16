# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""A document's native PCM participation when a plan starts an application.

No local SIP offer or RTP loopback is needed to attach an application to a
browser. The call owns one leg and PCM port; the current document owns its
authorized WebSocket lease. Applications use the shared connection transaction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Self, TYPE_CHECKING

from .frame_ports import document_audio_port
from .web_participation_driver import WebLegDriver

if TYPE_CHECKING:
    from ...core.audio_format import AudioFormat
    from ...pbx.account.phone_endpoint import PhoneEndpoint
    from ...pbx.call.media_capabilities import SourceMediaCapabilities
    from ...pbx.call.application import ApplicationMedia, PreparedApplication
    from ...pbx.call.session import CallSession
    from ...pbx.call.termination import TerminationIntent

from .browser_playback import BROWSER_MEDIA_START_TIMEOUT, BrowserPlayback
from .frame_audio_port import FrameAudioPort
from ...core.transactions import preserve, on_rollback
from ...pbx.call.phases import LegPhase
from ...pbx.call.session import SessionHandoff
from ...core.media.application_source import ApplicationCallSource


@dataclass(frozen=True, slots=True)
class BrowserSourceIdentity:
    call_id: str
    caller_endpoint_id: str
    callee_endpoint_id: str
    caller_media_owner_id: str


@dataclass(slots=True)
class PreparedBrowserApplication:
    source: BrowserApplicationSource
    prepared: PreparedApplication[ApplicationMedia]

    @property
    def media(self) -> ApplicationMedia:
        return self.prepared.media

    @property
    def committed(self) -> bool:
        return self.prepared.committed

    def validate(self) -> None:
        self.source.validate()
        self.prepared.validate()

    def commit(self, *, publish: Callable[[ApplicationMedia], None] | None = None) -> ApplicationMedia:
        self.validate()
        source = self.source

        def publish_source(media: ApplicationMedia) -> None:
            source.commit(keep_media=True)
            if publish is not None:
                publish(media)

        with SessionHandoff(source.registry, source.session) as handoff:
            source.preserve_handoff(handoff)
            return self.prepared.commit(publish=publish_source)

    async def rollback(self) -> None:
        await self.prepared.rollback()

class BrowserApplicationSource:
    """One native frame endpoint, selected and owned by the call core."""

    def __init__(
        self, driver: WebLegDriver, descriptor: dict[str, object], endpoint: PhoneEndpoint, *,
        peer_key: str = "",
    ) -> None:
        session = driver.session
        leg = driver.leg
        self.services = driver.services
        self.registry = driver.registry
        send_video = descriptor.get("camera_send_authorized", False)
        accept_video = descriptor.get("video_receive_authorized", False)
        self.session = session
        self.token = session.token
        self.endpoint_id = leg.endpoint_id
        self.leg = leg
        self.owner_leg_id = leg.leg_id
        self.session_call_id = session.call_id
        self.call = BrowserSourceIdentity(session.call_id, leg.endpoint_id, "", leg.media_client_id)
        grant = session.controllers.document_grant_for(leg.leg_id)
        if grant is None or grant.leg is not leg or grant.document_id != leg.media_client_id:
            raise RuntimeError("The document participation has no controller grant")
        self.document_user_id = grant.user_id
        self.snapshot = None
        self.outgoing = session.participants.source_endpoint_id == self.endpoint_id
        self.established = self.committed = leg.phase in {LegPhase.ANSWERED, LegPhase.HELD}
        self.paused = False
        if not isinstance(send_video, bool) or not isinstance(accept_video, bool):
            raise ValueError("Document video authorization must be boolean")
        self.caller_video_send = send_video
        self.caller_video_receive = accept_video
        self.video_requested = send_video or accept_video
        self.peer_key = peer_key
        audio, playback = document_audio_port(leg), descriptor.get("browser_playback")
        if (not isinstance(audio, FrameAudioPort) or descriptor.get("frame_audio") is not audio
                or not isinstance(playback, BrowserPlayback)):
            raise RuntimeError("The selected document has no permanent frame media")
        self.audio_leg = audio
        self.playback = playback
        self.media = descriptor
        self.invite: ApplicationCallSource[AudioFormat] = ApplicationCallSource(call_id=session.call_id,
            caller=endpoint.name, routing_caller=endpoint.sip_uri_user,
            target=session.callee, remote_rtp_host="", remote_rtp_port=0,
            send_format=self.audio_leg.output_format, recv_format=self.audio_leg.input_format,
            send_formats=(self.audio_leg.output_format,), recv_formats=(self.audio_leg.input_format,),
            local_audio_direction=self.audio_leg.direction, audio_rtcp_allowed=False)
        if not isinstance(leg.driver, WebLegDriver):
            raise RuntimeError("The document participation has no composed permanent driver")
        leg.driver.bind_source(self)
        self.validate()
        if "invite" not in descriptor:
            captured = self.invite
            def withdraw_invite() -> None:
                if descriptor.get("invite") is captured:
                    del descriptor["invite"]
            on_rollback(withdraw_invite)
            descriptor["invite"] = captured

    @classmethod
    def from_leg(cls, driver: WebLegDriver) -> Self:
        """Use the already admitted document, port and grant; allocate nothing."""
        from .browser_media_descriptor import browser_media_descriptor

        session = driver.session
        leg = driver.leg
        if session.legs.get(leg.leg_id) is not leg or not leg.media_client_id:
            raise RuntimeError("The selected document participation has no media grant")
        registry = driver.registry
        descriptor = browser_media_descriptor(registry, session.call_id,
            leg.endpoint_id, document_id=leg.media_client_id)
        endpoint = driver.services.endpoint(leg.endpoint_id)
        if (endpoint is None or not isinstance(descriptor, dict)
                or descriptor.get("frame_audio") is not document_audio_port(leg)
                or document_audio_port(leg) is None
                or descriptor.get("media_client_id") != leg.media_client_id
                or descriptor.get("browser_playback") is None):
            raise RuntimeError("The selected document has no permanent frame media")
        with SessionHandoff(registry, session):
            return cls(driver, descriptor, endpoint)

    def reparent(self, session: CallSession) -> None:
        if session.legs.get(self.leg.leg_id) is not self.leg:
            raise RuntimeError("Only the membership owner may move a document source")
        preserve(self, "session", "token", "session_call_id", "call", "invite")
        previous_invite = self.invite
        self.session = session
        self.token = session.token
        self.session_call_id = session.call_id
        self.call = replace(self.call, call_id=session.call_id)
        self.invite = replace(self.invite, call_id=session.call_id)
        if self.media.get("invite") is previous_invite:
            current_invite = self.invite
            on_rollback(lambda: self.media.update(invite=previous_invite)
                if self.media.get("invite") is current_invite else None)
            self.media["invite"] = current_invite

    @property
    def media_capabilities(self) -> SourceMediaCapabilities:
        from .frame_video_port import FrameVideoFormat
        from ...pbx.call.media_capabilities import SourceMediaCapabilities

        enabled, camera_enabled = self.services.video_permissions(self.endpoint_id)
        formats = tuple(FrameVideoFormat(encoding) for encoding in ("VP8", "H264", "JPEG"))
        return SourceMediaCapabilities((self.audio_leg.input_format,), (self.audio_leg.output_format,),
            video_send=formats if enabled and self.caller_video_send
                and camera_enabled else (),
            video_receive=formats if enabled and self.caller_video_receive else ())

    @property
    def local_port(self) -> int:
        return 0

    def validate(self) -> CallSession:
        session = self.session
        grant = session.controllers.document_grant_for(self.owner_leg_id)
        if (self.registry.get_session(session.call_id, generation=self.token.generation) is not session
                or not session.live or session.legs.get(self.owner_leg_id) is not self.leg
                or self.leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or document_audio_port(self.leg) is not self.audio_leg
                or self.leg.media_client_id != self.call.caller_media_owner_id
                or session.media_owner_for(self.endpoint_id) != self.call.caller_media_owner_id
                or grant is None or grant.leg is not self.leg
                or grant.document_id != self.call.caller_media_owner_id
                or grant.user_id != self.document_user_id
                or not isinstance(self.leg.driver, WebLegDriver) or self.leg.driver.bound_source is not self
                or self.registry.get_leg_media(session.call_id, self.owner_leg_id) is not self.leg.media
                or self.leg.media is None or self.leg.media.audio is not self.audio_leg
                or self.endpoint_id not in session.endpoint_claims):
            raise RuntimeError("The browser application source changed")
        self.audio_leg.validate_binding()
        return session

    validate_application_source = validate

    def pause(self) -> None:
        self.validate()
        preserve(self, "paused")
        self.paused = True

    def preserve_handoff(self, handoff: SessionHandoff) -> None:
        handoff.preserve(self, "paused", "committed", "established")

    def commit(self, *, keep_media: bool = False) -> None:
        self.validate()
        preserve(self, "committed")
        self.committed = True

    async def prepare_application(self, on_complete: Callable[[TerminationIntent], Awaitable[None]], *,
                                  caller: str | None = None) -> PreparedBrowserApplication:
        self.validate()
        prepared = await self.services.prepare_application(self, on_complete, caller=caller)
        try:
            await self.prepare_answer()
            return PreparedBrowserApplication(self, prepared)
        except BaseException:
            await prepared.rollback()
            raise

    async def prepare_answer(self) -> None:
        self.validate()
        if not self.session.answer_committed:
            async with asyncio.timeout(BROWSER_MEDIA_START_TIMEOUT):
                await self.playback.wait_ready(fail_on_detach=True)
        self.validate()

    def connected(self, destination: str, route_kind: str) -> None:
        self.validate()
        preserve(self, "established")
        self.established = True
        self.registry.observe_leg(self.session_call_id, self.leg,
            role=self.leg.role, state="in_call", endpoint_id=self.endpoint_id,
            generation=self.token.generation)
