"""Call-owned local media shared by Automation and mailbox applications."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, ClassVar

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .browser_playback import BrowserPlayback
from .endpoint_lifecycle import call_registry
from .endpoint_session import CleanupStage, EndpointCallSession, SessionHandoff, TerminationIntent
from .inbound_answer import async_commit_runtime_answer
from .local_call_media import ApplicationCallSource, LocalCallMedia
from .media_ports import RtpPortReservation, take_delayed_offer_ports
from .core.sdp import RemoteMediaTarget, build_answer_directional, parse_video_sdp
from .sip_runtime import send_final_response

if TYPE_CHECKING:
    from .local_softphone_runtime import PendingLocalSource
    from .roster import RosterEntry
    from .sip_listener import SipInvite


@dataclass(frozen=True, slots=True)
class ApplicationRef:
    kind: str
    identity: str


@dataclass(slots=True)
class LocalCallApplication:
    """Use the session's media resources; application subclasses own policy."""

    owner: ClassVar[str] = "application"
    resource_prefix: ClassVar[str] = ""
    cleanup_stage: ClassVar[CleanupStage] = CleanupStage.MEDIA
    hass: HomeAssistant
    session: EndpointCallSession
    invite: SipInvite | ApplicationCallSource | None
    contact: RosterEntry
    local_ip: str
    media: LocalCallMedia | None = None
    playback: BrowserPlayback | None = None
    answered: bool = False
    outgoing: bool = False
    local_source: PendingLocalSource | None = None
    source_client: object | None = None
    resource_key: str = ""
    _answer_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    async def before_route(self):
        """Suspend application output, if this application produces any."""

    async def retire_for_route(self, *, pending_browser=False):
        await self.close("forwarded")
        call_registry(self.hass).release_resource(self.session.call_id,
            self.resource_name, value=self)

    def authorizes_browser_answer(self, session, endpoint_id):
        return False

    async def reenter_route(self, decision, invite, local_ip):
        """Return a reused successor only when this application owns reentry."""
        return None

    def queue_admission(self, manager, queue_id):
        return manager.admission_rejection(queue_id)

    def record_queue_continuation(self, destination):
        """An application without a queue ticket has no queue departure to edit."""

    @property
    def ref(self):
        return ApplicationRef(self.owner, str(self.contact.metadata.get("queue_id")
            or self.contact.metadata.get("paging_group_id") or self.contact.id))

    @property
    def resource_name(self):
        kind = self.resource_prefix or self.owner
        return self.resource_key or f"{kind}:{self.session.call_id}"

    def require_current(self, generation: int | None = None) -> None:
        registry = call_registry(self.hass)
        if (
            not registry.is_generation_current(
                self.session.call_id, self.session.generation
            )
            or self.session.control.application is not self
            or (generation is not None and generation != self.session.generation)
            or (self.resource_key and not any(resource.name == self.resource_name and resource.value is self
                                             for resource in self.session.resources))
        ):
            raise ServiceValidationError(
                "This call has ended or changed owner"
            )

    def speech_stream(self, message, entity_id, language=None, options=None):
        from homeassistant.components import tts

        stream = tts.async_create_stream(self.hass, entity_id, language,
                                        {**(options or {}), **self.media._tts_audio_output()})
        stream.async_set_message(message)
        return stream.async_stream_result()

    def handle_dtmf(self, side, digit, transport):
        from .dtmf_events import publish_dtmf_event

        publish_dtmf_event(self.hass, call_id=self.session.call_id, dest_call_id="",
                           caller=self.session.caller, callee=self.session.callee,
                           side="right" if self.outgoing else side, digit=digit, transport=transport)

    async def send_dtmf_info(self, digit: str, *, duration_ms: int) -> bool:
        """Use the actual peer dialog, including a retargeted outgoing leg."""
        self.require_current()
        registry = call_registry(self.hass)
        media = self.media
        if media is None or registry.resource_for(self.session.call_id, "relay") is not media:
            return False
        client = (registry.sip_client_for(media.invite.call_id) if self.outgoing else self.source_client)
        if client is not None:
            return bool(await client.send_dtmf_info(digit, duration_ms=duration_ms))
        from .runtime_data import sip_endpoint_manager

        manager = sip_endpoint_manager(self.hass)
        return bool(manager is not None and await manager.async_send_dtmf_info(
            media.invite.call_id, digit, duration_ms=duration_ms))

    async def release_media_for_forward(self) -> None:
        """Retire the application's consumer without releasing its signaling leg."""
        if self.media is None:
            return
        media = self.media
        await media.stop()
        call_registry(self.hass).release_resource(
            self.session.call_id, f"relay:{self.session.call_id}", value=media,
            generation=self.session.generation,
        )
        self.media = None

    async def answer(self) -> None:
        """Connect one application when the runner and forwarder both await it."""
        async with self._answer_lock:
            await self._answer_media()

    async def _answer_media(self) -> None:
        self.require_current()
        if self.answered and self.media is not None:
            return
        if self.outgoing:
            raise ServiceValidationError("The outgoing automation call is not ready")
        registry = call_registry(self.hass)
        owned_source = registry.resource_for(self.session.call_id, "owned_sip_source")
        owned_source = owned_source if owned_source is not None and not owned_source.adopted else None
        if self.source_client is not None and owned_source is None:
            self.invite = ApplicationCallSource.from_client(self.source_client,
                call_id=self.session.call_id, caller=self.session.caller, target=self.contact.id,
                trunk_id=str(self.session.metadata.get("inbound_trunk_id") or ""))
        preanswered = registry.resource_for(self.session.call_id, "preanswered")
        if (self.source_client is None and self.local_source is None
                and isinstance(preanswered, dict) and preanswered.get("invite") is not None):
            self.invite = preanswered["invite"]
        async def complete(intent: TerminationIntent) -> None:
            registry.request_termination(
                self.session.call_id,
                intent,
                generation=self.session.generation,
            )

        retained = (preanswered or {}).get("retained_source_media")
        if owned_source is not None:
            self.invite = owned_source.invite
            self.source_client = owned_source.client
            media = await owned_source.adopt_application(complete,
                                                        connected_party=self.contact.display_name)
            preanswered = registry.resource_for(self.session.call_id, "preanswered")
            self.answered = True
        elif retained is not None:
            media = await retained.adopt_for_application(self.hass, registry, complete)
        elif self.local_source is not None:
            from .media_connections import prepare_local_application, publish_application_connection
            from .inbound_answer import claim_runtime_answer

            previous_connection = registry.resource_for(self.session.call_id, "relay")
            prepared = await prepare_local_application(self.local_source, complete)
            media = prepared.media

            def publish_local(accepted):
                self.require_current()
                self.media, self.invite = accepted, accepted.invite
                accepted.bind_application(self)
                publish_application_connection(self.hass, self.session, accepted,
                    previous_connection=previous_connection)
                def claim():
                    return claim_runtime_answer(registry, self.session, owner=self.owner,
                        caller=accepted.invite.caller, callee=self.contact.display_name,
                        route_kind=self.owner, endpoint_id=self.local_source.call.caller_endpoint_id,
                        source_endpoint_id=self.local_source.call.caller_endpoint_id,
                        media_client_id=self.local_source.call.caller_media_owner_id)
                if not (claim() if self.session.answer_committed
                        else self.session.claim_answer(self.session.token, claim)):
                    raise ServiceValidationError("The caller ended before the application could start")
                self.answered = True

            try:
                with SessionHandoff(registry, self.session) as handoff:
                    handoff.preserve(self, "media", "invite", "answered")
                    prepared.commit(publish=publish_local)
            except BaseException:
                await prepared.rollback()
                raise
            self.local_source.connected(self.contact.display_name, self.owner)
            return
        else:
            from .audio_media_leg import acquire_client_audio
            from .sip_bridge import acquire_leg_audio

            if self.source_client is not None:
                source_leg = registry.client_leg_for(self.source_client, call_id=self.session.call_id)
                if source_leg is None:
                    raise ServiceValidationError("The application source signaling leg changed")
                owner_leg_id = source_leg.leg_id
                audio_leg = acquire_client_audio(self.hass, self.source_client,
                    call_id=self.session.call_id)
            else:
                owner_leg_id = self.invite.call_id
                owner = registry.get_leg_media(self.session.call_id, owner_leg_id)
                audio_leg = owner.audio if owner is not None else None
                if audio_leg is None:
                    reservation = ((preanswered or {}).get("rtp_reservation")
                        or take_delayed_offer_ports(registry, self.session.call_id)
                        or RtpPortReservation.allocate(self.hass))
                    try:
                        local_port = int((preanswered or {}).get("local_rtp_port")
                            or reservation.ports[0])
                        audio_leg = acquire_leg_audio(self.hass, self.invite, local_port,
                            call_id=self.session.call_id, leg_id=owner_leg_id,
                            reservation=reservation,
                            sender=(preanswered or {}).get("audio_rtp_source"))
                    finally:
                        reservation.release()
            from .media_connections import LocalMediaEndpoint, connect_source_application
            endpoint = LocalMediaEndpoint(self.hass, self.session.call_id,
                owner_leg_id, audio_leg, self.invite)
            media = await connect_source_application(endpoint, complete,
                validate_source=self.require_current)
            self.invite = media.invite
        media.bind_application(self)
        try:
            await media.start()
            self.require_current()
            if retained is None and owned_source is None:
                registry.attach_relay(self.session.call_id, media)
            self.media = media
            answer = "" if self.source_client is not None else build_answer_directional(
                self.local_ip,
                self.local_ip,
                media.local_rtp_port,
                self.invite.send_format,
                self.invite.recv_format,
                recv_formats=self.invite.recv_formats, send_formats=self.invite.send_formats,
                audio_rtcp=self.invite.audio_rtcp_min_interval > 0, remote_sdp=self.invite.remote_sdp, dtmf_direction=getattr(self.invite, "dtmf_direction", None),
            )
            result = await async_commit_runtime_answer(
                registry,
                self.session.call_id,
                answer,
                send_final_response=send_final_response,
                response_context=self.hass,
                owner=self.owner,
                caller=self.invite.caller,
                callee=self.contact.display_name,
                route_kind=self.owner,
                response_already_sent=self.answered or self.local_source is not None,
                media_contract=self.invite,
                **({
                    "endpoint_id": self.local_source.call.caller_endpoint_id,
                    "source_endpoint_id": self.local_source.call.caller_endpoint_id,
                    "media_client_id": self.local_source.call.caller_media_owner_id,
                } if self.local_source is not None else {}),
            )
            if not result.committed:
                raise ServiceValidationError(
                    "The caller ended before the announcement could start"
                )
            if result.response_sent and parse_video_sdp(answer) is None:
                # This application's new final answer declined video. Retain
                # the accepted media contract, not the caller's video offer.
                # Previously answered/retained video keeps its existing owner.
                media.update_source(replace(media.invite, video_format=None,
                    local_video_format=None, video_answer_format=None,
                    **RemoteMediaTarget().as_remote_video_fields()))
            self.answered = True
            if preanswered is None:
                registry.attach_media(
                    self.session.call_id,
                    {
                        "audio_leg": media.audio_leg,
                        "local_rtp_port": media.local_rtp_port,
                        "final_response_sent": True,
                        "early_answer_sdp": answer,
                        "audio_rtp_source": media.rtp_source,
                    },
                    provisional=True,
                )
            else:
                registry.update_media(
                    self.session.call_id,
                    provisional=True,
                    final_response_sent=True,
                    early_answer_sdp=answer,
                    audio_rtp_source=media.rtp_source,
                    audio_leg=media.audio_leg,
                    local_rtp_port=media.local_rtp_port,
                )
            if self.local_source is not None:
                self.local_source.connected(self.contact.display_name, self.owner)
        except BaseException:
            await media.stop()
            raise


def attach_local_application(application_type, hass, session, invite, contact, local_ip, *,
                             previous=None, local_source=None, **settings):
    """Attach one application capability after its session grants ownership."""
    session.ensure_live()
    registry = call_registry(hass)
    preanswered = registry.resource_for(session.call_id, "preanswered")
    source = local_source or (previous.local_source if previous is not None else None)
    if source is not None:
        if registry.get_session(source.token.call_id, generation=source.token.generation) is not session:
            raise RuntimeError("The local application source belongs to another call generation")
        current_source = registry.resource_for(session.call_id, "browser_source")
        if current_source is not None and current_source is not source:
            raise RuntimeError("The local application source capability has changed")
    if previous is not None and "source_client" not in settings:
        settings["source_client"] = previous.source_client
    application = application_type(
        hass, session, invite, contact, local_ip,
        media=previous.media if previous is not None else None,
        answered=previous.answered if previous is not None else bool((preanswered or {}).get("final_response_sent")),
        outgoing=previous.outgoing if previous is not None else False,
        playback=previous.playback if previous is not None else registry.resource_for(session.call_id, "browser_playback"),
        local_source=source, **settings,
    )
    # The native automation action can acquire its caller directly, without
    # passing through a forward/parking route that already published this
    # capability. Keep both identities in the same synchronous inventory change.
    with SessionHandoff(registry, session) if source is not None else nullcontext() as handoff:
        if source is not None:
            handoff.preserve(source, "paused", "committed")
            if current_source is None:
                registry.own_resource(session.call_id, f"browser_source:{session.call_id}", source, None,
                    generation=session.generation)
        registry.own_resource(session.call_id, application.resource_name, application, application.close,
                              stage=application.cleanup_stage, generation=session.generation)
        session.control.bind_application(application)
        if application.media is not None:
            application.media.bind_application(application)
        if source is not None:
            if application.playback is None:
                application.playback = BrowserPlayback()
                registry.own_resource(session.call_id, f"browser_playback:{session.call_id}", application.playback,
                                      application.playback.close, stage=CleanupStage.MEDIA, generation=session.generation)
            if not source.committed:
                if not source.paused:
                    source.pause()
        elif previous is None:
            session.update_metadata(endpoint_id=str(session.metadata.get("source_endpoint_id") or ""),
                                    dest_endpoint_id="", target_endpoint_id="", ring_endpoint_ids=())
    return application
