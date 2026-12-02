"""A routing capability for an established SIP leg attached to a browser.

The capability chooses who retains the dialog. Media resources remain on its
permanent CallLeg; attaching an application or peer replaces consumers only.
"""

from __future__ import annotations
from .fsm import TerminalReason


import asyncio
from dataclasses import dataclass, replace

from .endpoint_session import CleanupStage, SessionHandoff, TerminationIntent
from .local_call_media import ApplicationCallSource
from .runtime_data import require_runtime_data
from .session_cleanup import async_wait_for_cleanup
from .browser_media_descriptor import browser_media_descriptor


@dataclass(slots=True)
class OwnedSipSource:
    hass: object
    session: object
    endpoint_id: str
    invite: object
    client: object
    server: object
    descriptor: object
    active: object
    dialog: object
    reservation: object
    local_port: int
    sender: object
    generation: int
    audio_leg: object
    wire_id: str
    source_attachment: object = None
    adopted: bool = False
    successor: object = None
    previous_watcher: object = None
    peer_endpoint_id: str = ""
    source_connection: object = None
    previous_connection: object = None
    retired_descriptor: object = None
    retire_task: object = None
    source_preanswered: object = None
    retired_preanswered: object = None
    retired_media_owners: tuple = ()
    descriptor_resource: str = ""
    client_leg: object = None

    @property
    def owner_leg_id(self):
        return self.client_leg.leg_id if self.client_leg is not None else self.wire_id

    @property
    def session_call_id(self):
        return self.session.call_id

    @classmethod
    def capture(cls, hass, session, endpoint_id=""):
        """Capture references only; keep the WS, descriptor and claims untouched."""
        if session is None or not session.live:
            return None
        runtime = require_runtime_data(hass)
        registry = runtime.sip
        if endpoint_id:
            endpoint = runtime.endpoints.get(endpoint_id)
            if endpoint is None or not endpoint.supports_ha_client:
                return None
        existing = registry.resource_for(session.call_id, "owned_sip_source")
        if isinstance(existing, cls) and not existing.adopted:
            if endpoint_id and endpoint_id != existing.endpoint_id:
                raise RuntimeError("The card no longer owns this SIP call")
            try:
                existing.validate(media_idle=False)
            except RuntimeError:
                registry = runtime.sip
                registry.release_resource(session.call_id, f"owned_sip_source:{session.call_id}",
                    value=existing, generation=existing.generation)
            else:
                return existing
        if session.control.application is not None or session.state != "in_call":
            return None
        # A physical SIP peer also supports HA as an account capability. The
        # committed phone identity, not that capability, selects this card.
        card_owner = str(session.metadata.get("endpoint_id") or "")
        if endpoint_id and card_owner and endpoint_id != card_owner:
            raise RuntimeError("The card no longer owns this SIP call")
        if not endpoint_id:
            candidates = [key for key in session.endpoint_claims
                if (not card_owner or key == card_owner)
                and (session.browser_participant(key) is not None
                    or browser_media_descriptor(registry, session.call_id, key) is not None)
                and (endpoint := runtime.endpoints.get(key)) is not None and endpoint.supports_ha_client]
            if not candidates:
                return None
            if len(candidates) > 1:
                raise RuntimeError("The retained SIP call has no unique card owner")
            endpoint_id = candidates[0]
        if endpoint_id not in session.endpoint_claims:
            raise RuntimeError("The card no longer owns this SIP call")
        if (session.browser_participant(endpoint_id) is None
                and browser_media_descriptor(registry, session.call_id, endpoint_id) is None):
            return None
        from .sip_leg_control import inbound_sip_dialog

        client = registry.source_sip_client_for(session.call_id) or registry.sip_client_for(session.call_id)
        server, inbound_wire_id, _ = inbound_sip_dialog(runtime, session.call_id)
        descriptor = browser_media_descriptor(registry, session.call_id, endpoint_id)
        active = runtime.media.sessions_for("audio").get((session.call_id, endpoint_id))
        ws_owner = runtime.media.owners_for("audio").get(f"{endpoint_id}|{session.call_id}")
        if active is None and ws_owner is not None and not ws_owner.released.is_set():
            raise RuntimeError("The card's RTP owner is still acquiring its socket")
        dialog = client.dialog if client is not None else None
        retained_id = next((key for key in session.endpoint_claims if key != endpoint_id), "")
        retained_endpoint = runtime.endpoints.get(retained_id) if retained_id else None
        caller = (retained_endpoint.name if retained_endpoint is not None else session.callee
                  if session.metadata.get("source_endpoint_id") == endpoint_id else session.caller)
        source = (ApplicationCallSource.from_client(client, call_id=session.call_id,
            caller=caller, trunk_id=str(session.metadata.get("inbound_trunk_id") or ""), allow_video=True)
            if dialog is not None else server.invite_for_call(inbound_wire_id) if server is not None else None)
        if source is None:
            raise RuntimeError("The retained SIP dialog ended before transfer")
        if client is None:
            dialog = source
        if client is None and (descriptor or {}).get("local_video_rtp_port") == 0:
            source = replace(source, video_format=None, local_video_format=None, video_answer_format=None,
                remote_video_rtp_port=0, remote_video_rtcp_port=0, remote_video_payload_types=())
        wire_id = client.dialog_ids.call_id if client is not None else source.call_id
        client_leg = registry.client_leg_for(client, call_id=session.call_id)
        if client is not None and client_leg is None:
            raise RuntimeError("The retained SIP client has no current signaling leg")
        leg = registry.get_leg_media(session.call_id, client_leg.leg_id if client_leg is not None else wire_id)
        if leg is None or leg.audio is None or leg.audio.closed:
            raise RuntimeError("The retained SIP dialog has no live media leg")
        reservation = (descriptor or {}).get("rtp_reservation") or getattr(client, "media_reservation", None)
        result = cls(hass, session, endpoint_id, source, client, server, descriptor,
            active, dialog, reservation, leg.audio.local_port, leg.audio.sender,
            session.generation, audio_leg=leg.audio, wire_id=wire_id, client_leg=client_leg)
        result.source_attachment = leg.audio.attachment
        result.source_connection = registry.resource_for(session.call_id, "relay")
        result.source_preanswered = registry.resource_for(session.call_id, "preanswered")
        result.descriptor_resource = (f"softphone_media_endpoint:{endpoint_id}:{session.call_id}"
            if descriptor is not None and registry.resource_for(session.call_id,
                f"softphone_media_endpoint:{endpoint_id}") is descriptor
            else f"softphone_media:{session.call_id}")
        result.peer_endpoint_id = retained_id
        registry.own_resource(session.call_id, f"owned_sip_source:{session.call_id}", result,
            result.close, stage=CleanupStage.MEDIA, generation=session.generation)
        return result

    def validate(self, *, media_idle=True):
        registry = require_runtime_data(self.hass).sip
        if media_idle and self.session.video_intent_lock.locked():
            raise RuntimeError("The source media negotiation is still pending")
        owner = registry.get_leg_media(self.session.call_id, self.owner_leg_id)
        if (self.adopted or not registry.is_generation_current(self.session.call_id, self.generation)
                or registry.resource_for(self.session.call_id, "owned_sip_source") is not self
                or self.endpoint_id not in self.session.endpoint_claims
                or browser_media_descriptor(registry, self.session.call_id, self.endpoint_id) is not self.descriptor
                or registry.resource_for(self.session.call_id, "relay") is not self.source_connection
                or registry.resource_for(self.session.call_id, "preanswered") is not self.source_preanswered
                or owner is None or owner.audio is not self.audio_leg or self.audio_leg.closed
                or self.audio_leg.attachment is not self.source_attachment
                or (self.client is not None and (self.client.dialog is not self.dialog
                    or registry.client_leg_for(self.client, call_id=self.session.call_id) is not self.client_leg))
                or (self.client is None and self.server.invite_for_call(self.wire_id) is not self.dialog)):
            raise RuntimeError("The retained SIP source changed during destination preparation")

    def _refresh_dialog(self):
        self.dialog = self.client.dialog if self.client is not None else self.server.invite_for_call(self.wire_id)
        self.invite = (ApplicationCallSource.from_client(self.client, call_id=self.session.call_id,
            caller=self.invite.caller, trunk_id=str(self.session.metadata.get("inbound_trunk_id") or ""),
            allow_video=True) if self.client is not None else self.dialog)

    def owns_video_handoff(self, video):
        owner = require_runtime_data(self.hass).sip.get_leg_media(self.session.call_id, self.owner_leg_id)
        return bool(self.session.live and owner is not None and owner.video is not None
            and (getattr(video, "stream", None) is owner.video
                 or getattr(video, "left_stream", None) is owner.video))

    def _commit_resources(self):
        """Publish routing metadata without reassigning any RTP resource."""
        runtime = require_runtime_data(self.hass)
        registry = runtime.sip
        # A successor may readmit this endpoint after the synchronous cutover.
        # Retirement owns these exact documents, never a later owner found by
        # the same endpoint/call key when its worker finally gets to run.
        self.retired_media_owners = tuple(owner for kind in ("audio", "video")
            if (owner := runtime.media.owners_for(kind).get(f"{self.endpoint_id}|{self.session.call_id}")) is not None)
        self.previous_connection = self.source_connection
        self.retired_descriptor = self.descriptor
        if self.descriptor is not None:
            if not registry.release_resource(self.session.call_id, self.descriptor_resource,
                    value=self.descriptor, generation=self.generation):
                raise RuntimeError("The source browser descriptor changed before publication")
        self.retired_preanswered = registry.take_media(self.session.call_id, provisional=True)
        registry.set_pending_invite(self.session.call_id, self.invite)
        registry.attach_media(self.session.call_id, {
            "local_rtp_port": self.audio_leg.local_port, "audio_leg": self.audio_leg,
            "final_response_sent": True, "audio_rtp_source": self.audio_leg.sender,
        }, provisional=True)
        self.session.update_metadata(source_endpoint_id=self.peer_endpoint_id,
            endpoint_id=self.peer_endpoint_id, media_client_id="", source_media_client_id="")
        self.session.caller = self.invite.caller
        # A retained UAS dialog is a permanent signaling participant as well.
        # Promote its pending MediaLeg when the source becomes the caller;
        # future park/pickup operations select this same exact CallLeg.
        registry.add_leg(self.session.call_id, self.owner_leg_id, role="caller", state="in_call",
            sip_call_id=self.wire_id, endpoint_id=self.peer_endpoint_id)
        if self.client is not None:
            from .bridge_manager import async_watch_owned_sip_dialog
            self.previous_watcher = registry.task_for(self.session.call_id, f"client_watcher:{self.wire_id}")
            if self.previous_watcher is not None:
                self.session.release_task(self.previous_watcher)
            watcher = self.hass.async_create_task(async_watch_owned_sip_dialog(
                registry, self.session.call_id, self.client, self.generation), eager_start=False)
            registry.attach_client_watcher(self.wire_id, watcher)

    async def _retire_browser_connection(self):
        """Release the retired UI consumers after the new connection is live."""
        if self.retire_task is None:
            self.retire_task = asyncio.create_task(self._finish_retire_browser_connection(),
                name="voip-retire-source-connection")
        await async_wait_for_cleanup(self.retire_task)

    async def _finish_retire_browser_connection(self):
        runtime = require_runtime_data(self.hass)
        previous_watcher, self.previous_watcher = self.previous_watcher, None
        if previous_watcher is not None and not previous_watcher.done():
            previous_watcher.cancel()
        owners, self.retired_media_owners = self.retired_media_owners, ()
        try:
            for owner in owners:
                if owner is not None:
                    owner.revoke()
            for owner in owners:
                if owner is not None:
                    await owner.released.wait()
            previous, self.previous_connection = self.previous_connection, None
            if previous is not None:
                if self.session.live and runtime.sip.resource_for(self.session.call_id, "relay") is previous:
                    raise RuntimeError("The previous connection has not been replaced")
                await previous.stop()
        finally:
            if previous_watcher is not None:
                await asyncio.gather(previous_watcher, return_exceptions=True)
            from .media_reservation import release_media_reservation
            release_media_reservation(self.retired_descriptor)
            if self.retired_preanswered is not self.retired_descriptor:
                release_media_reservation(self.retired_preanswered)
            self.retired_descriptor = None
            self.retired_preanswered = None

    async def adopt_application(self, on_complete, *, connected_party=None, defer_release=False,
                                publish=None, on_publish_failure=None):
        from .media_connections import prepare_source_application

        self.validate(media_idle=False)
        registry = require_runtime_data(self.hass).sip
        prepared = None
        try:
            prepared = await prepare_source_application(self, on_complete,
                validate_source=lambda: self.validate(media_idle=False))
            def publish_connection(media):
                self._commit_resources()
                if self.source_connection is not None:
                    registry.release_resource(self.session.call_id, f"relay:{self.session.call_id}",
                        value=self.source_connection, generation=self.generation)
                registry.attach_relay(self.session.call_id, media)
                if publish is not None:
                    publish(media)
            with SessionHandoff(registry, self.session) as handoff:
                handoff.preserve(self, "previous_watcher", "previous_connection", "retired_descriptor",
                    "retired_preanswered", "retired_media_owners")
                media = prepared.commit(publish=publish_connection)
            self.adopted, self.successor = True, media
            await self._retire_browser_connection()
            if not defer_release:
                self.release_to_session(media, connected_party=connected_party)
            return media
        except BaseException:
            async def discard():
                try:
                    if prepared is not None:
                        if self.adopted:
                            await prepared.media.stop()
                        else:
                            await prepared.rollback()
                finally:
                    if self.adopted:
                        require_runtime_data(self.hass).sip.request_termination(self.session.call_id,
                            TerminationIntent(TerminalReason.MEDIA_ERROR, detail='source_connection_failed'), generation=self.generation)
                    else:
                        registry.release_resource(self.session.call_id,
                            f"owned_sip_source:{self.session.call_id}", value=self, generation=self.generation)
            try:
                # Withdraw external policy before asynchronous cleanup can
                # admit another request. For a failed commit, SessionHandoff
                # has already restored the previous session/consumer owner.
                if on_publish_failure is not None:
                    on_publish_failure()
            finally:
                await async_wait_for_cleanup(asyncio.create_task(discard(),
                    name="voip-discard-source-application"))
            raise

    def release_to_session(self, successor, *, connected_party=None):
        registry = require_runtime_data(self.hass).sip
        if (not self.adopted or self.successor is not successor
                or registry.resource_for(self.session.call_id, "relay") is not successor):
            raise RuntimeError("The SIP source connection has not been adopted by its session")
        if not registry.release_resource(self.session.call_id,
                f"owned_sip_source:{self.session.call_id}", value=self, generation=self.generation):
            raise RuntimeError("The SIP routing capability changed before release")
        self.successor = None
        from .participant_control import release_browser_participant
        release_browser_participant(self.hass, self.session,
            endpoint_id=self.endpoint_id, cause=TerminalReason.FORWARDED,
            destination=connected_party or self.session.callee)
        registry.release_endpoint_claim(self.session.call_id, self.endpoint_id)

    async def close(self, _reason):
        if self.adopted:
            try:
                if self.successor is not None:
                    await self.successor.stop()
            finally:
                await self._retire_browser_connection()
