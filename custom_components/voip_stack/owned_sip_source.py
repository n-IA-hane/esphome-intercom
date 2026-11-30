"""Acquire a card's real SIP source for the existing forwarding/media owners."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace

from .core import rtp
from .endpoint_session import CleanupStage, TerminationIntent
from .local_call_media import ApplicationCallSource, LocalCallMedia
from .media_ports import RtpPortReservation
from .runtime_data import require_runtime_data
from .session_cleanup import async_wait_for_cleanup


@dataclass(slots=True)
class _VideoHoldUpdate:
    """Two committed SIP offers, compensated through their existing owner."""

    source: OwnedSipSource
    original_port: int
    formats: tuple
    steps: list = field(default_factory=list)
    restored: bool = False
    identity: tuple = field(init=False)

    def __post_init__(self):
        self.identity = (self.source.client or self.source.server, self.source.dialog.call_id, self.source.generation)

    def validate(self, *, media_idle=True):
        source = self.source
        source.validate(media_idle=media_idle)
        wire_id = source.client.dialog_ids.call_id if source.client is not None else source.dialog.call_id
        if ((source.client or source.server) is not self.identity[0]
                or wire_id != self.identity[1] or source.generation != self.identity[2]):
            raise RuntimeError("The retained SIP video hold owner changed")

    @property
    def candidate(self):
        return self.steps[-1].candidate

    def commit(self):
        self.validate()
        return bool(not self.restored and self.steps and self.source.dialog is self.candidate)

    async def restore(self, **_kwargs):
        if self.restored:
            return True
        from .core import sdp

        source = self.source
        for index in range(len(self.steps) - 1, -1, -1):
            self.validate(media_idle=False)
            step = self.steps[index]
            if index < len(self.steps) - 1:
                held = self.steps[index + 1]
                current = source.dialog
                fields = ("call_id", "remote_video_rtp_host",
                    "remote_video_rtp_port", "remote_video_rtcp_host", "remote_video_rtcp_port",
                    "remote_video_connection_held", "remote_video_rtcp_mux")
                def video_contract(value):
                    # Non-H264 formats do not carry these H264 defaults on
                    # the wire. All negotiated codec and media fields remain.
                    return value if value is None or value.encoding == "H264" else replace(value,
                        profile_level_id="", packetization_mode=0, level_asymmetry_allowed=False, sprop_parameter_sets="")
                def expected_video_contract(name):
                    expected = getattr(held.previous, name)
                    accepted = getattr(held.candidate, name)
                    actual = getattr(current, name)
                    attributes = accepted.image_attributes if accepted is not None else None
                    # A held negotiation can accept an empty directional
                    # projection while its raw local offer still has caps.
                    if (getattr(held, "video_offer_formats_for_restore", None) is not None
                            and expected is not None and expected.encoding == "JPEG"
                            and accepted is not None and actual is not None
                            and expected.direction == accepted.direction == actual.direction == "inactive"
                            and (accepted.payload_type, accepted.encoding, accepted.clock_rate)
                                == (expected.payload_type, expected.encoding, expected.clock_rate)
                            and isinstance(attributes, sdp.ImageAttributes)
                            and attributes.send is None and attributes.recv is None
                            and isinstance(actual.image_attributes, sdp.ImageAttributes)
                            and actual.image_attributes == attributes):
                        expected = replace(expected, image_attributes=attributes)
                    return video_contract(expected)
                if (step.endpoint is not held.endpoint or step.call_id != held.call_id
                        or any(getattr(current, name, None) != getattr(held.previous, name, None) for name in fields)
                        or any(video_contract(getattr(current, name)) != expected_video_contract(name)
                            for name in ("video_format", "local_video_format"))):
                    return False
                if step.call_id is None:
                    local = (current.local_video_rtp_port, current.local_video_direction)
                    expected = (held.previous.local_video_rtp_port, held.previous.local_video_direction)
                else:
                    dialog = step.endpoint.active_dialogs.get(step.call_id)
                    description = sdp.parse_video_sdp(dialog.local_sdp_body) if dialog is not None else None
                    local = (int(description["media_port"]), description["direction"]) if description else (0, "inactive")
                    expected = (self.original_port if held.previous.video_format is not None else 0,
                        held.previous_video_direction or "inactive")
                if local != expected:
                    return False
                # The next compensation produced this exact, validated held
                # dialog. Restore the original offer from that new generation.
                step = replace(step, candidate=current, committed=True)
            if not await step.restore(local_video_rtp_port=self.original_port, video_formats=self.formats):
                return False
            source._refresh_dialog()
            self.validate(media_idle=False)
        self.restored = True
        return True


@dataclass(slots=True)
class _HeldVideo:
    relay: object
    source: object
    update: object
    original_port: int
    owner: str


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
    adopted: bool = False
    successor: object = None
    previous_watcher: object = None
    peer_endpoint_id: str = ""
    held_video: _HeldVideo | None = None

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
            existing.validate()
            return existing
        if session.owner != "ha_softphone" or session.state != "in_call":
            return None
        # A physical SIP peer also supports HA as an account capability. The
        # committed phone identity, not that capability, selects this card.
        card_owner = str(session.metadata.get("endpoint_id") or "")
        if endpoint_id and card_owner and endpoint_id != card_owner:
            raise RuntimeError("The card no longer owns this SIP call")
        if not endpoint_id:
            candidates = [key for key in session.endpoint_claims
                if (not card_owner or key == card_owner)
                and (endpoint := runtime.endpoints.get(key)) is not None and endpoint.supports_ha_client]
            if not candidates:
                return None
            if len(candidates) > 1:
                raise RuntimeError("The retained SIP call has no unique card owner")
            endpoint_id = candidates[0]
        if endpoint_id not in session.endpoint_claims:
            raise RuntimeError("The card no longer owns this SIP call")
        from .call_transfer import _inbound_server

        client = registry.source_sip_client_for(session.call_id) or registry.sip_client_for(session.call_id)
        server, _ = _inbound_server(runtime, session.call_id)
        descriptor = registry.resource_for(session.call_id, "softphone_media")
        active = runtime.media.sessions_for("audio").get((session.call_id, endpoint_id))
        ws_owner = runtime.media.owners_for("audio").get(f"{endpoint_id}|{session.call_id}")
        if active is None and ws_owner is not None and not ws_owner.released.is_set():
            raise RuntimeError("The card's RTP owner is still acquiring its socket")
        if active is not None and active.handoff_transport is None:
            raise RuntimeError("The card's RTP owner is not ready for handoff")
        dialog = client.dialog if client is not None else None
        retained_id = next((key for key in session.endpoint_claims if key != endpoint_id), "")
        retained_endpoint = runtime.endpoints.get(retained_id) if retained_id else None
        caller = (retained_endpoint.name if retained_endpoint is not None else session.callee
                  if session.metadata.get("source_endpoint_id") == endpoint_id else session.caller)
        source = (ApplicationCallSource.from_client(client, call_id=session.call_id,
            caller=caller, trunk_id=str(session.metadata.get("inbound_trunk_id") or ""), allow_video=True)
            if dialog is not None else server.invite_for_call(session.call_id) if server is not None else None)
        if source is None:
            raise RuntimeError("The retained SIP dialog ended before transfer")
        if client is None:
            dialog = source
        if client is None and (descriptor or {}).get("local_video_rtp_port") == 0:
            source = replace(source, video_format=None, local_video_format=None, video_answer_format=None,
                remote_video_rtp_port=0, remote_video_rtcp_port=0, remote_video_payload_types=())
        reservation = (descriptor or {}).get("rtp_reservation") or getattr(client, "media_reservation", None)
        port = int(active.local_rtp_port if active is not None else dialog.local_rtp_port if client is not None
                   else (descriptor or {}).get("local_rtp_port") or 0)
        if not port:
            raise RuntimeError("The retained SIP call has no owned RTP port")
        sender = (active.rtp_source if active is not None else getattr(client, "audio_rtp_source", None)
                  or (descriptor or {}).get("audio_rtp_source"))
        result = cls(hass, session, endpoint_id, source, client, server, descriptor, active, dialog,
                     reservation, port, sender or rtp.AudioRtpSenderState.create(), session.generation)
        result.peer_endpoint_id = retained_id
        registry.own_resource(session.call_id, f"owned_sip_source:{session.call_id}", result,
            result.close, stage=CleanupStage.MEDIA, generation=session.generation)
        return result

    def validate(self, *, media_idle=True):
        runtime = require_runtime_data(self.hass)
        registry = runtime.sip
        if (self.adopted or not registry.is_generation_current(self.session.call_id, self.generation)
                or registry.resource_for(self.session.call_id, "owned_sip_source") is not self
                or self.endpoint_id not in self.session.endpoint_claims
                or registry.resource_for(self.session.call_id, "softphone_media") is not self.descriptor
                or runtime.media.sessions_for("audio").get((self.session.call_id, self.endpoint_id)) is not self.active
                or (self.client is not None and self.client.dialog is not self.dialog)
                or (self.client is None and self.server.invite_for_call(self.session.call_id) is not self.dialog)):
            raise RuntimeError("The retained SIP source changed during destination preparation")
        if self.active is not None:
            if media_idle:
                self.active.validate_handoff()
            elif (self.active.handoff_transport is None or self.active.audio_state is None
                    or self.active.audio_state.transferred):
                raise RuntimeError("The browser media lease ended during source compensation")
        else:
            owner = runtime.media.owners_for("audio").get(f"{self.endpoint_id}|{self.session.call_id}")
            if owner is not None and not owner.released.is_set():
                raise RuntimeError("A card media connection started while preparing the transfer")

    def _refresh_dialog(self):
        self.dialog = self.client.dialog if self.client is not None else self.server.invite_for_call(self.session.call_id)
        self.invite = (ApplicationCallSource.from_client(self.client, call_id=self.session.call_id,
            caller=self.invite.caller, trunk_id=str(self.session.metadata.get("inbound_trunk_id") or ""),
            allow_video=True) if self.client is not None else self.dialog)

    def owns_video_handoff(self, video):
        """Recognize this exact held child across its one admitted successor."""
        registry = require_runtime_data(self.hass).sip
        if (not self.session.live or not registry.is_generation_current(self.session.call_id, self.generation)
                or registry.resource_for(self.session.call_id, "owned_sip_source") is not self
                or self.held_video is None or self.held_video.relay is not video):
            return False
        if self.adopted:
            return (self.successor is not None and registry.resource_for(self.session.call_id, "relay") is self.successor
                and getattr(self.successor, "video_relay", None) is video)
        if self.session.owner != self.held_video.owner:
            return False
        try:
            self.validate(media_idle=False)
        except RuntimeError:
            return False
        return True

    def refresh_restored_video_hold(self, previous):
        """Rebase only the exact held step restored by its admitted update."""
        hold = self.held_video
        registry = require_runtime_data(self.hass).sip
        if (hold is None or hold.update.candidate is not previous or self.adopted
                or self.session.owner != hold.owner
                or registry.resource_for(self.session.call_id, "owned_sip_source") is not self
                or not registry.is_generation_current(self.session.call_id, self.generation)):
            raise RuntimeError("The restored video hold changed owner")
        self._refresh_dialog()
        # PreparedEndpointVideoReinvite.restore has just negotiated this
        # previous topology. Its new dialog is the only valid next writer.
        hold.update.steps[-1] = replace(hold.update.steps[-1], candidate=self.dialog, committed=True)

    async def _prepare_video_hold_update(self, original_port, relay_port, formats):
        from .bridge_media_updates import prepare_source_video_update

        update = _VideoHoldUpdate(self, original_port, formats)
        async def step(port):
            prepared = await prepare_source_video_update(self.hass, self.session.call_id,
                source_client=self.client, local_video_rtp_port=port,
                video_formats=formats, video_direction="inactive")
            if prepared is not None:
                update.steps.append(prepared)
            update.validate()
            if prepared is None:
                raise RuntimeError("The retained SIP source rejected video hold")
            if not prepared.commit():
                raise RuntimeError("The retained SIP source rejected video hold")
            self._refresh_dialog()
            update.validate()
        try:
            # Finish each owned offer before propagating cancellation, so an
            # accepted SDP always has its compensation handle and snapshot.
            for port in (original_port, relay_port):
                await async_wait_for_cleanup(self.session.create_task(step(port), name="source-video-hold"))
            return update
        except BaseException:
            async def restore():
                if not await update.restore():
                    require_runtime_data(self.hass).sip.request_termination(self.session.call_id,
                        TerminationIntent("source_video_restore_failed"), generation=self.generation)
            await async_wait_for_cleanup(asyncio.create_task(restore(), name="source-video-hold-restore"))
            raise

    def _commit_resources(self, staged, destination_port, *, preserve_staged=False, connected_party=None):
        registry = require_runtime_data(self.hass).sip
        if self.reservation is None:
            self.reservation = (RtpPortReservation.adopt_bound_source(self.hass, self.local_port)
                if preserve_staged else RtpPortReservation.adopt_bound_source(self.hass, self.local_port,
                    reservation=staged, retained_port=destination_port))
        elif staged is not self.reservation and not preserve_staged:
            previous = self.reservation
            self.reservation = RtpPortReservation.merge(self.hass,
                (previous.ports, staged.ports), (self.local_port, destination_port))
            previous.detach()
            staged.detach()
        if self.client is not None and getattr(self.client, "media_reservation", None) is not None:
            self.client.media_reservation = None
        registry.take_media(self.session.call_id)
        registry.set_pending_invite(self.session.call_id, self.invite)
        registry.attach_media(self.session.call_id, {"rtp_reservation": self.reservation,
            "local_rtp_port": self.local_port, "final_response_sent": True,
            "audio_rtp_source": self.sender}, provisional=True)
        self.session.update_metadata(source_endpoint_id=self.peer_endpoint_id,
            endpoint_id=self.peer_endpoint_id, media_client_id="", source_media_client_id="")
        self.session.caller = self.invite.caller
        if self.client is not None:
            from .bridge_manager import async_watch_owned_sip_dialog

            wire_id = self.client.dialog_ids.call_id
            self.previous_watcher = registry.cancel_task(self.session.call_id, f"client_watcher:{wire_id}")
            registry.add_leg(self.session.call_id, wire_id, role="caller", state="in_call")
            watcher = self.hass.async_create_task(async_watch_owned_sip_dialog(
                registry, self.session.call_id, self.client, self.generation))
            registry.attach_client_watcher(wire_id, watcher)

    async def prepare_video_hold(self):
        """Reuse parking's held video child without creating a parking operation."""
        async with self.session.video_intent_lock:
            if self.held_video is not None or self.invite.video_format is None:
                return self.held_video
            from .config import transport_config
            from .const import CONF_VIDEO_TRANSCODING
            from .core import sdp
            from .media_ports import reserve_sip_video_relay_media
            from .parking import _video_peer_direction
            from .sip_bridge import invite_video_rtp_peer, dialog_video_rtp_peer
            from .sip_video_relay import SipVideoRtpRelay

            self.validate()
            runtime = require_runtime_data(self.hass)
            video = runtime.media.sessions_for("video").get((self.session.call_id, self.endpoint_id))
            original_port = int(video.local_rtp_port if video is not None else
                self.client.dialog.local_video_rtp_port if self.client is not None else
                (self.descriptor or {}).get("local_video_rtp_port") or 0)
            if not original_port:
                raise RuntimeError("The existing video contract has no owned RTP port")
            source = invite_video_rtp_peer(self.invite)
            peer_offer = (self.client.dialog.peer_offer_sdp if self.client is not None
                          else self.server.peer_offer_for_call(self.session.call_id))
            offered_video = sdp.parse_video_sdp(peer_offer) if peer_offer else None
            if offered_video is not None:
                source = _video_peer_direction(source, offered_video["direction"])
            ports, sockets = reserve_sip_video_relay_media(self.hass)
            inactive = _video_peer_direction(source, "inactive")
            relay = SipVideoRtpRelay(left=inactive, right=replace(inactive, port=0, rtcp_port=0),
                left_port=ports.ports[0], right_port=ports.ports[1], left_socket=sockets[0],
                left_rtcp_socket=sockets[1], right_socket=sockets[2], right_rtcp_socket=sockets[3],
                on_release=lambda _ports: ports.release())
            if transport_config(self.hass).get(CONF_VIDEO_TRANSCODING, False):
                relay.configure_transcoding(self.hass, self.session.call_id)
            update = None
            try:
                await relay.start()
                update = await self._prepare_video_hold_update(original_port, relay.left_port,
                    tuple(dict.fromkeys((source.recv_format, source.send_format))))
                self.validate()
                if update is None or not update.commit():
                    raise RuntimeError("The retained SIP source rejected video hold")
                self.held_video = _HeldVideo(relay, source, update, original_port, self.session.owner)
                relay.left = dialog_video_rtp_peer(update.candidate) if self.client is not None else invite_video_rtp_peer(update.candidate)
                return self.held_video
            except BaseException:
                self.held_video = None
                try:
                    if update is not None:
                        restored = await update.restore(local_video_rtp_port=original_port,
                            video_formats=tuple(dict.fromkeys((source.recv_format, source.send_format))))
                        if not restored:
                            runtime.sip.request_termination(self.session.call_id,
                                TerminationIntent("source_video_restore_failed"), generation=self.generation)
                finally:
                    await relay.stop()
                raise

    async def rollback_video(self):
        if self.adopted:
            return
        registry = require_runtime_data(self.hass).sip
        if not self.session.live or not registry.is_generation_current(self.session.call_id, self.generation):
            hold, self.held_video = self.held_video, None
            if hold is not None:
                await hold.relay.stop()
            return
        async with self.session.video_intent_lock:
            if not self.session.live or not registry.is_generation_current(self.session.call_id, self.generation):
                hold, self.held_video = self.held_video, None
                if hold is not None:
                    await hold.relay.stop()
                return
            hold = self.held_video
            try:
                if hold is None:
                    return
                if not self.owns_video_handoff(hold.relay):
                    return
                restored = await hold.update.restore(local_video_rtp_port=hold.original_port,
                    video_formats=tuple(dict.fromkeys((hold.source.recv_format, hold.source.send_format))))
                if not restored:
                    registry.request_termination(self.session.call_id,
                        TerminationIntent("source_video_restore_failed"), generation=self.generation)
                else:
                    self.dialog = (self.client.dialog if self.client is not None
                        else self.server.invite_for_call(self.session.call_id))
                    self.invite = (ApplicationCallSource.from_client(self.client, call_id=self.session.call_id,
                        caller=self.invite.caller, trunk_id=str(self.session.metadata.get("inbound_trunk_id") or ""),
                        allow_video=True) if self.client is not None else self.dialog)
            finally:
                if hold is not None:
                    if self.held_video is hold:
                        self.held_video = None
                    if getattr(registry.resource_for(self.session.call_id, "relay"), "video_relay", None) is not hold.relay:
                        await hold.relay.stop()
                # Preserve a valid compensated plan; a stale snapshot needs a
                # fresh public request, without closing the browser's audio.
                if not self.adopted:
                    try:
                        self.validate(media_idle=False)
                    except RuntimeError:
                        registry.release_resource(self.session.call_id,
                            f"owned_sip_source:{self.session.call_id}", value=self, generation=self.generation)

    async def _retire_card_video(self):
        from .media_reservation import release_video_media_reservation

        runtime = require_runtime_data(self.hass)
        owner = runtime.media.owners_for("video").get(f"{self.endpoint_id}|{self.session.call_id}")
        if owner is not None:
            owner.revoke()
            async with asyncio.timeout(5):
                await owner.released.wait()
        release_video_media_reservation(self.descriptor)
        if self.client is not None:
            for name in ("video_rtp_socket", "video_rtcp_socket"):
                sock = getattr(self.client, name, None)
                if sock is not None:
                    setattr(self.client, name, None)
                    sock.close()

    async def _adopt(self, successor, staged, destination_port, install, *, preserve_staged=False,
                     connected_party=None):
        # This is the sole adapter to the WS owner's existing identity lock.
        # It prevents a late card connection from acquiring the same UDP fd
        # while the no-WS source is prepared and committed.
        from .websocket_owner import _media_identity_guard

        runtime = require_runtime_data(self.hass)
        sock = None
        state = self.active.audio_state if self.active is not None else None
        try:
            # The camera offer settles before source ownership can move. Acquire
            # this before the WS identity guard; camera intent never takes that
            # identity lock, and remote ringing remains outside both guards.
            async with self.session.video_intent_lock, _media_identity_guard(
                    runtime.media, f"{self.endpoint_id}|{self.session.call_id}"):
                self.validate()
                self.successor = successor
                original = original_rtcp = None
                if self.active is None:
                    rtcp_resource = next((resource.value for resource in self.session.resources
                        if resource.name == f"audio_rtcp:{self.local_port}"), None)
                    if rtcp_resource is not None:
                        if hasattr(successor, "audio_rtcp"):
                            successor.audio_rtcp["left"] = rtcp_resource
                        else:
                            successor.rtcp = rtcp_resource
                    original = getattr(self.client, "audio_rtp_socket", None) if self.client is not None else None
                    if original is None and self.reservation is not None:
                        original = self.reservation.audio_socket(self.local_port)
                    original_rtcp = getattr(self.client, "audio_rtcp_socket", None) if self.client is not None else None
                    if original_rtcp is None and self.reservation is not None:
                        original_rtcp = self.reservation.audio_socket(self.local_port + 1)
                    if original_rtcp is not None:
                        rtcp_copy = original_rtcp.dup()
                        if hasattr(successor, "_pending_audio_rtcp_socket"):
                            successor._pending_audio_rtcp_socket = rtcp_copy
                        else:
                            successor._rtcp_socket = rtcp_copy
                    sock = original.dup() if original is not None else None
                    await install(None, None, sock)
                    sock = None
                else:
                    self.active.handoff_transport(install)
                # Installation succeeded. From here only the successor closes
                # media; before here the old descriptor and claims are intact.
                self.adopted = True
                if original is not None:
                    if self.client is not None and getattr(self.client, "audio_rtp_socket", None) is original:
                        self.client.audio_rtp_socket = None
                    if self.reservation is not None and self.reservation.audio_socket(self.local_port) is original:
                        self.reservation.take_audio_socket(self.local_port)
                    original.close()
                if original_rtcp is not None:
                    if self.client is not None and getattr(self.client, "audio_rtcp_socket", None) is original_rtcp:
                        self.client.audio_rtcp_socket = None
                    if self.reservation is not None and self.reservation.audio_socket(self.local_port + 1) is original_rtcp:
                        self.reservation.take_audio_socket(self.local_port + 1)
                    original_rtcp.close()
                self._commit_resources(staged, destination_port, preserve_staged=preserve_staged,
                                       connected_party=connected_party)
            if self.previous_watcher is not None:
                await asyncio.gather(self.previous_watcher, return_exceptions=True)
            await self._retire_card_video()
        except BaseException:
            if sock is not None and sock.fileno() >= 0:
                sock.close()
            await successor.stop()
            if state is not None and state.transferred:
                self.adopted = True
                if state.transport is not None and not state.transport.is_closing():
                    state.transport.close()
            if self.adopted:
                runtime.sip.request_termination(self.session.call_id,
                    TerminationIntent("source_handoff_failed"), generation=self.generation)
            else:
                self.successor = None
            raise

    async def adopt_application(self, on_complete, *, video_relay=None, staged=None, connected_party=None,
                                defer_release=False):
        """Acquire only after the real application has accepted the destination."""
        hold = await self.prepare_video_hold() if video_relay is None else None
        allocated_here = staged is None and self.reservation is None
        staged = staged or self.reservation or RtpPortReservation.allocate(self.hass)
        media = LocalCallMedia(self.hass, invite=self.invite, local_rtp_port=self.local_port,
            reservation=staged, on_complete=on_complete, rtp_source=self.sender)
        # Until adoption the attempted successor owns only a new allocation
        # made here. The retained caller and supplied staging owner keep theirs.
        media.release_reservation_on_stop = allocated_here
        media.video_relay = video_relay or (hold.relay if hold is not None else None)
        def install(transport, state, sock=None):
            if state is not None:
                commit_audio = media.prepare_audio_state(state)
                media.adopt_transport(transport)
                state.transferred, state.transport = True, transport
                commit_audio()
                for data, addr in state.pending_packets:
                    media.handle_rtp(data, addr)
                return None
            media._rtp_socket = sock
            return media.start()
        try:
            await self._adopt(media, staged, staged.ports[1], install,
                              connected_party=connected_party)
        except BaseException:
            if not self.adopted:
                await self.rollback_video()
            raise
        media.reservation = self.reservation
        media.release_reservation_on_stop = False
        require_runtime_data(self.hass).sip.attach_relay(self.session.call_id, media)
        if not defer_release:
            self.release_to_session(media, connected_party=connected_party)
        return media

    async def adopt_relay(self, relay, staged, *, preserve_staged=False):
        """Commit a staged relay without rebinding an attached WS transport."""
        from .sip_rtp_bridge import _RelayProtocol

        def install(transport, state, sock=None):
            if state is None:
                async def bind():
                    relay.left_transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                        lambda: _RelayProtocol(relay, "left"), **({"sock": sock} if sock is not None
                            else {"local_addr": ("0.0.0.0", self.local_port)}))
                return bind()
            pending, commit_audio = relay.prepare_audio_state("left", state)
            protocol = _RelayProtocol(relay, "left")
            protocol.connection_made(transport)
            transport.set_protocol(protocol)
            relay.left_transport = transport
            state.transferred, state.transport = True, transport
            commit_audio()
            if pending:
                relay._receive_deferred_pcm("left", relay.left_decoder, pending)
            for data, addr in state.pending_packets:
                relay.handle_packet("left", data, addr)
        await self._adopt(relay, staged, relay.right_port, install, preserve_staged=preserve_staged)
        if self.held_video is not None:
            relay.attach_video_relay(self.held_video.relay)
        if self.active is None:
            relay.left.sequence, relay.left.timestamp, relay.left.ssrc = (
                self.sender.sequence, self.sender.timestamp, self.sender.ssrc)
            relay.left.clock_rate = self.sender.clock_rate
        rtcp_socket, relay._pending_audio_rtcp_socket = relay._pending_audio_rtcp_socket, None
        if rtcp_socket is None:
            rtcp_socket = self.reservation.take_audio_socket(self.local_port + 1)
        await relay.async_start_audio_rtcp("left", sock=rtcp_socket)
        return relay

    def release_to_session(self, successor, *, connected_party=None):
        """Retire this closer only after the session owns the exact successor."""
        registry = require_runtime_data(self.hass).sip
        if (not self.adopted or self.successor is not successor
                or registry.resource_for(self.session.call_id, "relay") is not successor):
            raise RuntimeError("The SIP source successor has not been adopted by its session")
        released = registry.release_resource(self.session.call_id,
            f"owned_sip_source:{self.session.call_id}", value=self, generation=self.generation)
        self.successor = None
        if not released:
            raise RuntimeError("The SIP source capability changed before ownership release")
        from .browser_phone_runtime import _release_ha_softphone_claim

        # A reusable browser is published only after its exact media successor
        # and destination owner have been adopted by the session.
        _release_ha_softphone_claim(self.hass, self.session.call_id,
            endpoint_id=self.endpoint_id, destination=connected_party or self.session.callee)
        registry.release_endpoint_claim(self.session.call_id, self.endpoint_id)

    async def close(self, _reason):
        if self.adopted:
            if self.successor is not None:
                await self.successor.stop()
            return
        elif self.held_video is not None:
            if self.session.live:
                await self.rollback_video()
            else:
                hold, self.held_video = self.held_video, None
                await hold.relay.stop()
