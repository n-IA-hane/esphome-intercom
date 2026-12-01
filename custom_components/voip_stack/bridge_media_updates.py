"""Committed media updates for outbound SIP bridge dialogs."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
import logging
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.core import HomeAssistant

from .endpoint_lifecycle import call_registry
from .endpoint_session import TerminationIntent
from .media_offer_answer import validate_bridged_video_reoffer
from .media_ports import release_sip_rtp_port_pair, reserve_sip_video_relay_media
from .runtime_data import sip_endpoint_manager
from .session_cleanup import async_wait_for_cleanup
from .core import sdp, sip
from .sip_bridge import (
    dialog_rtp_peer,
    dialog_video_rtp_peer,
    build_pending_invite_video_relay,
    configure_answered_invite_video_relay,
    invite_video_rtp_peer,
    video_bridge_offer_formats,
)
from .sip_client import PreparedDialogMediaUpdate
from .sip_rtp_bridge import discard_peer_reconfiguration

if TYPE_CHECKING:
    from .sip_client import SipCallClient


_LOGGER = logging.getLogger(__name__)


def _source_video_offer_kwargs(kwargs, local_sdp):
    """Build JPEG offers from current local SDP, not directional stream contracts."""
    if "video_formats" not in kwargs or not local_sdp:
        return kwargs
    offered = {(fmt.payload_type, fmt.encoding, fmt.clock_rate): fmt
               for fmt in sdp.offered_video_formats(local_sdp)}
    # A missing attribute in an accepted local format is authoritative after
    # optional imageattr fallback, including when a stale snapshot has limits.
    formats = tuple(replace(fmt, image_attributes=local.image_attributes)
        if fmt.encoding == "JPEG" and (local := offered.get(
            (fmt.payload_type, fmt.encoding, fmt.clock_rate))) is not None else fmt
        for fmt in kwargs["video_formats"])
    return {**kwargs, "video_formats": formats}


async def _prepare_source_video_update(hass, call_id, *, source_client=None, **kwargs):
    """Prepare one offer through the retained SIP dialog's existing owner."""
    if source_client is None:
        endpoint = sip_endpoint_manager(hass)
        if endpoint is None:
            return None
        prepared = await endpoint.async_prepare_video_reinvite(call_id,
            **_source_video_offer_kwargs(kwargs, endpoint.local_sdp_for_call(call_id)))
        if prepared is not None:
            prepared.video_offer_formats_for_restore = lambda formats: _source_video_offer_kwargs(
                {"video_formats": formats}, endpoint.local_sdp_for_call(call_id))["video_formats"]
        return prepared
    from .sip_endpoint import PreparedEndpointVideoReinvite

    previous = source_client.dialog
    if previous is None or previous.call_id != source_client.dialog_ids.call_id:
        return None
    candidate = await source_client.async_prepare_video_reinvite(expected_dialog=previous,
        **_source_video_offer_kwargs(kwargs, previous.local_sdp_body))
    if candidate is None:
        return None
    return PreparedEndpointVideoReinvite(source_client, None, previous, candidate,
        video_offer_formats_for_restore=lambda formats: _source_video_offer_kwargs(
            {"video_formats": formats}, source_client.dialog.local_sdp_body
            if source_client.dialog is not None else "")["video_formats"])


@dataclass(slots=True)
class _PreparedInactiveVideoRetarget:
    """Compose two SIP offers while retaining their existing compensation owners."""

    call_id: str
    source_client: Any
    manager: Any
    registry: Any
    session: Any
    generation: int
    media_owner: Any
    session_owner: str
    identity: Any
    original_port: int
    new_port: int
    formats: tuple
    steps: list
    restored: bool = False
    superseded: bool = False

    @property
    def candidate(self):
        return self.steps[-1].candidate

    def current(self):
        return (self.source_client.dialog if self.source_client is not None
                else self.manager.invite_for_call(self.call_id))

    def owns(self):
        identity = ((self.source_client.dialog_ids.call_id, self.source_client.dialog_ids.local_tag,
                     self.source_client.dialog_ids.remote_tag) if self.source_client is not None
                    else self.manager.dialog_key(self.call_id))
        return (self.session.live and self.session.generation == self.generation
            and self.registry.get_session(self.session.call_id, generation=self.generation) is self.session
            and self.session.owner == self.session_owner
            and self.registry.resource_for(self.session.call_id, "relay") is self.media_owner
            and identity == self.identity)

    def commit(self):
        return bool(not self.restored and self.owns() and self.steps
            and (self.current() is self.steps[-1].previous or self.current() is self.steps[-1].candidate)
            and self.steps[-1].commit())

    async def restore(self, **_kwargs):
        if self.restored:
            return True
        if not self.owns() or not self.steps:
            self.superseded = True
            return False
        # Compensate the active offer on the new port first. Its own existing
        # owner restores the inactive candidate that preceded it.
        if len(self.steps) > 1:
            final = self.steps[-1]
            if self.current() is not final.previous and self.current() is not final.candidate:
                self.superseded = self.current() is not None
                return False
            if not await final.restore(local_video_rtp_port=self.new_port, video_formats=self.formats):
                return False
            if not self.owns():
                return False
        held = self.steps[0]
        current = self.current()
        if len(self.steps) > 1:
            # A successful compensation has a fresh SDP origin. Rebase only
            # its equivalent held media contract, never an unrelated offer.
            fields = ("call_id", "remote_video_rtp_host", "remote_video_rtp_port",
                "remote_video_rtcp_host", "remote_video_rtcp_port", "remote_video_connection_held",
                "remote_video_rtcp_mux")
            def video_contract(value):
                # JPEG/VP8 have no H264 profile fields on the wire. Preserve
                # every negotiated codec, address, payload and direction field.
                return value if value is None or value.encoding == "H264" else replace(value,
                    profile_level_id="", packetization_mode=0, level_asymmetry_allowed=False,
                    sprop_parameter_sets="")
            local_sdp = (current.local_sdp_body if self.source_client is not None and current is not None
                else self.manager.local_sdp_for_call(self.call_id) if self.manager is not None else "")
            accepted_offers = {(fmt.payload_type, fmt.encoding, fmt.clock_rate): fmt
                for fmt in sdp.offered_video_formats(local_sdp)} if local_sdp else {}
            def expected_video_contract(name):
                expected = getattr(held.candidate, name)
                accepted = getattr(final.candidate, name)
                local = accepted_offers.get((expected.payload_type, expected.encoding, expected.clock_rate)) if expected is not None else None
                # A negotiated legacy withdrawal changes this one expected
                # field. It does not relax the codec, RTP or ownership guard.
                if (getattr(final, "video_offer_formats_for_restore", None) is not None
                        and expected is not None and expected.encoding == "JPEG" and accepted is not None
                        and (accepted.payload_type, accepted.encoding, accepted.clock_rate)
                            == (expected.payload_type, expected.encoding, expected.clock_rate)
                        and accepted.image_attributes is None and local is not None
                        and local.image_attributes is None):
                    expected = replace(expected, image_attributes=accepted.image_attributes)
                return video_contract(expected)
            if (current is None or any(getattr(current, name) != getattr(held.candidate, name) for name in fields)
                    or any(video_contract(getattr(current, name)) != expected_video_contract(name)
                        for name in ("video_format", "local_video_format"))):
                return False
            if self.source_client is not None:
                local = (current.local_video_rtp_port, current.local_video_direction)
                expected = (held.candidate.local_video_rtp_port, held.candidate.local_video_direction)
            else:
                local = sdp.parse_video_sdp(self.manager.local_sdp_for_call(self.call_id))
                local = (local["media_port"], local["direction"]) if local else None
                expected = (self.new_port, "inactive")
            if local != expected:
                return False
            held = replace(held, candidate=current, committed=True)
        elif current is not held.previous and current is not held.candidate:
            self.superseded = current is not None
            return False
        restored = await held.restore(local_video_rtp_port=self.original_port, video_formats=self.formats)
        self.restored = bool(restored and self.owns())
        return self.restored


async def prepare_source_video_update(hass, call_id, *, source_client=None, local_source=None, **kwargs):
    """Retarget held SIP video before resuming it, through one offer owner."""
    if local_source is not None:
        return await local_source.prepare_video_update(**kwargs)
    manager = sip_endpoint_manager(hass) if source_client is None else None
    previous = source_client.dialog if source_client is not None else None
    local_sdp = (previous.local_sdp_body if source_client is not None and previous is not None
                 else manager.local_sdp_for_call(call_id) if manager else "")
    video = sdp.parse_video_sdp(local_sdp) if local_sdp else None
    target_port = int(kwargs.get("local_video_rtp_port") or 0)
    if (video is None or video["direction"] != "inactive" or not target_port
            or int(video["media_port"]) == target_port or kwargs.get("video_direction", "sendrecv") == "inactive"):
        return await _prepare_source_video_update(hass, call_id, source_client=source_client, **kwargs)
    registry = call_registry(hass)
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live:
        return None
    identity = ((source_client.dialog_ids.call_id, source_client.dialog_ids.local_tag,
                 source_client.dialog_ids.remote_tag) if source_client is not None else manager.dialog_key(call_id))
    update = _PreparedInactiveVideoRetarget(call_id, source_client, manager, registry,
        session, session.generation, registry.resource_for(session.call_id, "relay"), session.owner,
        identity, int(video["media_port"]), target_port, tuple(kwargs["video_formats"]), [])

    async def step(direction):
        prepared = await _prepare_source_video_update(hass, call_id, source_client=source_client,
            **{**kwargs, "video_direction": direction})
        if prepared is not None:
            update.steps.append(prepared)
        return prepared

    async def compensate():
        restored = await update.restore()
        if not restored and update.owns() and not update.superseded:
            registry.request_termination(session.call_id, TerminationIntent("video_retarget_restore_failed"),
                generation=update.generation)
        return restored

    restoring = False
    try:
        held = await async_wait_for_cleanup(asyncio.create_task(step("inactive"), name="voip-video-retarget-held"))
        if held is None:
            return None
        if not update.owns() or update.current() is not held.previous or not held.commit():
            raise RuntimeError("The retained video owner changed during retargeting")
        final = await async_wait_for_cleanup(asyncio.create_task(step(kwargs.get("video_direction", "sendrecv")),
            name="voip-video-retarget-resume"))
        if final is None:
            restoring = True
            if not await async_wait_for_cleanup(asyncio.create_task(compensate(), name="voip-video-retarget-restore")):
                raise RuntimeError("The retained video port could not be restored")
            return None
        if not update.owns() or update.current() is not final.previous:
            raise RuntimeError("The retained video owner changed before resuming")
        return update
    except BaseException:
        if update.steps and update.owns() and not restoring:
            await async_wait_for_cleanup(asyncio.create_task(compensate(), name="voip-video-retarget-restore"))
        raise


async def prepare_owned_video_generation(registry, session, video, *, left, right, compensate_committed=False,
                                         source_capability=None, owner_guard=None):
    """A lost converter rollback is fatal only to its still-current SIP owner."""
    from .endpoint_session import TerminationIntent
    from .sip_video_relay import VideoTranscodeRestoreError

    owner = registry.resource_for(session.call_id, "relay")
    generation = session.generation
    previous_left, previous_right = (video.left, video.right) if compensate_committed else (None, None)

    def owns_video():
        if owner_guard is not None and not owner_guard():
            return False
        if source_capability is not None:
            return source_capability.owns_video_handoff(video)
        return (registry.is_generation_current(session.call_id, generation)
            and registry.resource_for(session.call_id, "relay") is owner
            and getattr(owner, "video_relay", None) is video)

    def owns_candidate():
        return owns_video() and video.left is left and video.right is right

    def terminate_restore_failure():
        if owns_video():
            registry.request_termination(session.call_id,
                TerminationIntent("video_converter_restore_failed"), generation=generation)

    async def apply(operation):
        try:
            return await operation
        except VideoTranscodeRestoreError:
            terminate_restore_failure()
            raise

    commit, rollback = await apply(video.async_prepare_peer_generation(left=left, right=right))

    committed = False

    async def commit_owned():
        nonlocal committed
        try:
            await apply(commit())
        finally:
            committed = bool(compensate_committed and video.left is left and video.right is right)

    async def rollback_owned():
        nonlocal committed
        await apply(rollback())
        if not committed or not owns_candidate() or video._staged_peers:
            return
        committed = False
        undos, stages = [], {}
        restore_rollback = None
        try:
            for side, peer in (("left", previous_left), ("right", previous_right)):
                _, undo = video.stage_peer_reconfiguration(side, peer)
                undos.append(undo)
                stages[side] = video._staged_peers[side]
            restore_commit, restore_rollback = await video.async_prepare_peer_generation(
                left=previous_left, right=previous_right)
            if not owns_candidate() or any(video._staged_peers.get(side) is not stage
                    for side, stage in stages.items()):
                await restore_rollback()
                return
            await restore_commit()
        except BaseException as error:
            if restore_rollback is not None:
                await restore_rollback()
            if (not isinstance(error, asyncio.CancelledError) and owns_candidate()
                    and all(stages.get(side) is stage for side, stage in video._staged_peers.items())):
                terminate_restore_failure()
                raise VideoTranscodeRestoreError("Previous video generation could not be restored") from error
            raise
        finally:
            for undo in reversed(undos):
                undo()

    return commit_owned, rollback_owned


async def prepare_retained_video_handoff(hass, session, video, source, destination, *, source_client=None, local_source=None, wire_id=None,
                                 source_side="left", error_type=RuntimeError, source_capability=None, owner_guard=None):
    """Stage a retained peer change with the existing dialog and relay generations."""

    registry = call_registry(hass)
    source_owner = registry.resource_for(session.call_id, "relay")
    source_generation = session.generation

    def owns_source():
        if owner_guard is not None and not owner_guard():
            return False
        if source_capability is not None:
            return source_capability.owns_video_handoff(video)
        return (session.live and registry.is_generation_current(session.call_id, source_generation)
            and registry.resource_for(session.call_id, "relay") is source_owner
            and getattr(source_owner, "video_relay", None) is video)

    def terminate_failed_restore():
        if owns_source():
            registry.request_termination(session.call_id,
                TerminationIntent("video_handoff_restore_failed"), generation=source_generation)

    if (source_capability is not None or owner_guard is not None) and not owns_source():
        raise error_type("The retained video owner changed before preparation")

    previous_source, previous_destination = video._peers(source_side)
    source_port = getattr(video, f"{source_side}_port")
    destination_side = "right" if source_side == "left" else "left"
    previous_formats = tuple(dict.fromkeys((previous_source.recv_format, previous_source.send_format)))
    _, undo_left = video.stage_peer_reconfiguration(source_side, source)
    try:
        _, undo_right = video.stage_peer_reconfiguration(destination_side, destination)
    except BaseException:
        undo_left()
        raise
    prepared = None
    commit_video = rollback_video = None
    settled = ""

    async def rollback():
        nonlocal settled
        if settled == "rolled_back":
            return
        committed = settled == "committed"
        settled = "rolled_back"
        if committed:
            if owns_source():
                try:
                    restoring = await prepare_retained_video_handoff(hass, session, video, previous_source, previous_destination,
                        source_client=source_client, local_source=local_source, wire_id=wire_id, source_side=source_side,
                        error_type=error_type, source_capability=source_capability, owner_guard=owner_guard)
                    await restoring.commit()
                except BaseException:
                    terminate_failed_restore()
                    raise
            return
        if rollback_video is not None:
            await rollback_video()
        else:
            undo_left()
            undo_right()
        if prepared is not None and owns_source():
            if not await prepared.restore(local_video_rtp_port=source_port, video_formats=previous_formats):
                terminate_failed_restore()
                raise error_type("The retained video dialog could not be restored")
            if source_capability is not None:
                source_capability.refresh_restored_video_hold(prepared.previous)

    try:
        # Validate conversion admission before changing the retained SIP leg.
        directions = video.transcode_directions_for(
            **{source_side: source, destination_side: destination})
        if directions and video._transcode_hass is None:
            from .config import transport_config
            from .const import CONF_VIDEO_TRANSCODING
            if not transport_config(hass).get(CONF_VIDEO_TRANSCODING, False):
                raise error_type("The retained video formats require unavailable conversion")
            video.configure_transcoding(hass, session.call_id)
        async def prepare_offer():
            nonlocal prepared
            prepared = await prepare_source_video_update(hass, wire_id or session.call_id,
                source_client=source_client, local_source=local_source, local_video_rtp_port=source_port,
                video_formats=tuple(dict.fromkeys((source.recv_format, source.send_format))),
                video_direction=sdp.local_direction_for_remote(source.video_format.direction))

        if source_capability is not None or owner_guard is not None:
            await async_wait_for_cleanup(asyncio.create_task(prepare_offer(), name="voip-gateway-video-offer"))
        else:
            await prepare_offer()
        if prepared is None:
            raise error_type("The retained caller rejected the video update")
        if not owns_source():
            raise error_type("The retained video owner changed before preparation")
        actual_source = (dialog_video_rtp_peer(prepared.candidate) if source_client is not None
                         else invite_video_rtp_peer(prepared.candidate))
        video.update_staged_peer(source_side, source, actual_source)
        if local_source is None:
            # A SIP answer limits this negotiation. The local adapter's camera
            # switch only gates its sender and does not revoke peer reception.
            direction = sdp.local_direction_for_remote(sdp.constrained_video_direction(destination.video_format.direction,
                allow_send=sdp.remote_can_send(actual_source.video_format) and not destination.connection_held,
                allow_receive=sdp.remote_can_receive(actual_source.video_format, connection_held=actual_source.connection_held)))
            actual_destination = replace(destination, video_format=replace(destination.video_format, direction=direction),
                local_video_format=replace(destination.recv_format, direction=direction))
            video.update_staged_peer(destination_side, destination, actual_destination)
            destination = actual_destination
        commit_video, rollback_video = await prepare_owned_video_generation(call_registry(hass), session, video,
            **{source_side: actual_source, destination_side: destination}, source_capability=source_capability,
            owner_guard=owner_guard)
        if not owns_source() or video._stop_requested or not prepared.commit():
            raise error_type("The retained video call changed before commit")
        if source_capability is not None:
            source_capability._refresh_dialog()
    except BaseException:
        await async_wait_for_cleanup(asyncio.create_task(rollback(), name="voip-retained-video-rollback"))
        raise

    async def commit():
        if settled:
            raise error_type("The video handoff has already settled")
        if (not session.live or video._stop_requested
                or ((source_capability is not None or owner_guard is not None) and not owns_source())):
            raise error_type("The retained caller ended before video handoff")
        async def apply():
            nonlocal settled
            await commit_video()
            settled = "committed"
        await async_wait_for_cleanup(asyncio.create_task(apply(), name="voip-retained-video-settlement"))

    return PreparedDialogMediaUpdate(commit, rollback,
        answer_video_format=destination.send_format, answer_video_rtp_port=getattr(video, f"{destination_side}_port"))


@dataclass(slots=True)
class BridgeMediaUpdateBinder:
    """Bind outbound dialog re-offers to the current relay generation."""

    hass: HomeAssistant

    def attach_audio_side(self, client, relay, *, source_call_id: str, side: str) -> None:
        """Stage a retained caller's audio and existing video in one generation."""
        if side not in {"left", "right"}:
            raise ValueError("invalid relay side")

        async def prepare_media(previous, updated, _method):
            registry = call_registry(self.hass)
            session = registry.get_session(source_call_id)
            if session is None or not session.live or client.dialog is not previous:
                return None
            descriptor = registry.resource_for(source_call_id, "softphone_media")
            gateway = descriptor.get("gateway_video") if isinstance(descriptor, dict) else None
            if gateway is not None:
                if side != "left" or gateway.relay is not relay or gateway.source_client is not client:
                    return None
                return await gateway.prepare_source_update(previous, updated)
            # This retained-leg adapter changes an existing video contract.
            # Addition/removal still belongs to the full bridge offer owner.
            if (previous.video_format is None) != (updated.video_format is None):
                return None
            with ExitStack() as candidate_cleanup:
                try:
                    previous_peer = getattr(relay, side)
                    commit_peer = relay.prepare_peer_reconfiguration(side, dialog_rtp_peer(updated))
                    candidate_cleanup.callback(discard_peer_reconfiguration, commit_peer)
                except (TypeError, ValueError):
                    return None
                generation = session.generation
                video = getattr(relay, "video_relay", None)
                previous_video_left = video.left if video is not None else None
                previous_video_right = video.right if video is not None else None
                commit_video = rollback_video = None
                if updated.video_format is not None:
                    if video is None:
                        return None
                    undo_stages = []
                    try:
                        next_peer = dialog_video_rtp_peer(updated)
                        left = next_peer if side == "left" else video.left
                        right = next_peer if side == "right" else video.right
                        other = right if side == "left" else left
                        directions = video.transcode_directions_for(left, right)
                        decision = validate_bridged_video_reoffer(
                            previous.video_format, updated.video_format, updated.recv_video_format,
                            peer_send=other.send_format, peer_recv=other.recv_format,
                            peer_direction=other.video_format, peer_held=other.connection_held,
                            updated_held=updated.remote_video_connection_held,
                            caller_to_peer_transcoding=side in directions,
                            peer_to_caller_transcoding=("right" if side == "left" else "left") in directions,
                        )
                        if not decision.accepted or updated.remote_video_rtp_port <= 0:
                            return None
                        # The existing generation owner requires a staged right
                        # peer, including when only the left caller changes.
                        for staged_side, peer in (("left", left), ("right", right)):
                            _, undo = video.stage_peer_reconfiguration(staged_side, peer)
                            undo_stages.append(undo)
                        commit_video, rollback_video = await prepare_owned_video_generation(
                            registry, session, video, left=left, right=right, compensate_committed=True,
                        )
                    except BaseException:
                        for undo in reversed(undo_stages):
                            undo()
                        raise

                def require_current(*, video_committed=False):
                    if (not registry.is_generation_current(source_call_id, generation)
                            or registry.resource_for(source_call_id, "relay") is not relay
                            or client.on_media_update is not prepare or client.dialog is not previous
                            or getattr(relay, side) is not previous_peer
                            or getattr(relay, "video_relay", None) is not video
                            or (video is not None and (
                                video.left is not (left if video_committed else previous_video_left)
                                or video.right is not (right if video_committed else previous_video_right)))):
                        raise RuntimeError("bridge media ownership changed before commit")

                async def commit():
                    async with getattr(relay, "media_reconfiguration_guard", nullcontext)():
                        require_current()
                        if commit_video is not None:
                            await commit_video()
                            require_current(video_committed=True)
                        commit_peer()

                def published(actual):
                    if (registry.is_generation_current(source_call_id, generation)
                            and client.on_media_update is prepare and client.dialog is actual
                            and registry.resource_for(source_call_id, "relay") is relay):
                        session.state_changed()
                        from .call_projection import publish_bridge_projection
                        publish_bridge_projection(self.hass, session, event_type="state_changed")
                async def rollback():
                    discard_peer_reconfiguration(commit_peer)
                    if rollback_video is not None:
                        await rollback_video()

                candidate_cleanup.pop_all()
                return PreparedDialogMediaUpdate(
                    commit, rollback, on_committed=published,
                    answer_video_rtp_port=(
                        int(video.left_port if side == "left" else video.right_port)
                        if updated.video_format is not None else None
                    ),
                )
        async def prepare(previous, updated, method):
            registry = call_registry(self.hass)
            descriptor = registry.resource_for(source_call_id, "softphone_media")
            gateway = descriptor.get("gateway_video") if isinstance(descriptor, dict) else None
            if gateway is None or not getattr(client, "remote_offer_pending", False):
                return await prepare_media(previous, updated, method)
            return await gateway.prepare_remote_update(lambda: prepare_media(previous, updated, method))
        client.on_media_update = prepare

    def _attach_connected_identity(
        self, client, relay, *, source_call_id, source_client, media_callback,
    ) -> Callable[[], None] | None:
        """Relay accepted peer identity through the same call and dialog owners."""
        from .call_projection import publish_bridge_projection
        from .counterpart_display import connected_display_name

        registry = call_registry(self.hass)
        session = registry.get_session(source_call_id)
        if session is None:
            return
        generation = session.generation
        destination_call_id = client.dialog_ids.call_id
        previous_callback = client.on_connected_identity
        source_dialog = source_client.dialog if source_client is not None else None
        endpoint = sip_endpoint_manager(self.hass) if source_client is None else None
        source_key = (endpoint.dialog_key(source_call_id)
                      if source_client is None and endpoint is not None else None)
        source_was_established = source_dialog is not None or source_key is not None
        pending: tuple[str, str] | None = None
        task: asyncio.Task | None = None

        def owned() -> bool:
            return (session.live and registry.is_generation_current(source_call_id, generation)
                    and registry.resource_for(source_call_id, "relay") is relay
                    and registry.sip_client_for(destination_call_id) is client
                    and client.dialog is not None
                    and client.on_media_update is media_callback
                    and client.on_connected_identity is update)

        async def forward() -> None:
            nonlocal pending
            while pending is not None and owned():
                name, uri = pending
                pending = None
                try:
                    if source_client is not None and source_dialog is not None:
                        await source_client.async_update_connected_identity(
                            name, uri, expected_dialog=source_dialog, is_current=owned,
                        )
                    elif source_key is not None and endpoint is not None:
                        await endpoint.async_update_connected_identity(
                            source_call_id, name, uri, expected_key=source_key, is_current=owned,
                        )
                except (ConnectionError, OSError, ValueError) as error:
                    _LOGGER.debug("SIP bridge connected identity update failed: %s", error)

        def update(connected_party: str, connected_uri: str) -> None:
            nonlocal pending, task, source_key
            if not owned():
                return
            if previous_callback is not None:
                try:
                    previous_callback(connected_party, connected_uri)
                except Exception:
                    _LOGGER.exception("SIP connected identity observer failed")
            if not owned():
                return
            try:
                uri = str(sip.parse_sip_uri(connected_uri))
            except (TypeError, ValueError, sip.SipError):
                return
            name = connected_display_name(client)
            session.update_metadata(connected_party=connected_party, connected_uri=uri,
                                    connected_display_name=name)
            publish_bridge_projection(self.hass, session, event_type="state_changed",
                                      connected_party=connected_party, remote_uri=uri,
                                      last_sip_event="UPDATE")
            if source_client is None and source_key is None and endpoint is not None:
                source_key = endpoint.dialog_key(source_call_id)
            if source_dialog is None and source_key is None:
                return
            pending = name, uri
            if task is None or task.done():
                task = session.create_task(forward(), name=f"voip-bridge-identity-{destination_call_id}")

        client.on_connected_identity = update

        def publish_initial() -> None:
            if source_was_established and owned():
                uri = client.dialog.remote_uri
                update(connected_display_name(client) or sip.name_addr_identity(uri), uri)

        return publish_initial

    def attach(
        self,
        client: SipCallClient,
        relay: Any,
        *,
        source_call_id: str,
        source_client: SipCallClient | None = None,
        source_video_send_format: sdp.RtpVideoFormat | None = None,
        source_video_receive_format: sdp.RtpVideoFormat | None = None,
    ) -> Callable[[], None] | None:
        """Install the staged media-update callback on one SIP client."""

        async def prepare(previous: Any, updated: Any, method: str):
            registry = call_registry(self.hass)
            session = registry.sessions.get(registry.resolve_session_id(source_call_id))
            if session is None:
                return None
            call_generation = session.generation
            with ExitStack() as candidate_cleanup:
                try:
                    previous_audio_peer = relay.right
                    commit_audio = relay.prepare_peer_reconfiguration(
                        "right",
                        dialog_rtp_peer(updated),
                    )
                    candidate_cleanup.callback(discard_peer_reconfiguration, commit_audio)
                except (TypeError, ValueError):
                    return None

                video_relay = getattr(relay, "video_relay", None)
                previous_video_peer = video_relay.right if video_relay is not None else None
                previous_video = previous.video_format
                updated_video = updated.video_format
                adding_video = video_relay is None and updated_video is not None
                removing_video = video_relay is not None and updated_video is None
                staged_video_relay = None
                rollback_video = None
                commit_video_generation = None
                rollback_video_generation = None
                source_reinvite = None
                answer_video_format = None
                answer_media_endpoints = None
                source_video_formats = ()
                if updated_video is not None:
                    if source_client is None and sip_endpoint_manager(self.hass) is None:
                        return None
                    if adding_video and source_client is not None:
                        # UAC handoff retains an already negotiated video resource;
                        # creating a new topology remains with the full offer owner.
                        return None
                    if adding_video:
                        from .config import transport_config
                        from .const import CONF_SIP_VIDEO, CONF_VIDEO_TRANSCODING

                        cfg = transport_config(self.hass)
                        if not bool(cfg.get(CONF_SIP_VIDEO, False)):
                            return None
                        reservation = None
                        sockets = ()
                        try:
                            reservation, sockets = reserve_sip_video_relay_media(
                                self.hass
                            )
                            source_video_formats = video_bridge_offer_formats(
                                source_video_send_format or updated_video,
                                source_receive=source_video_receive_format,
                                enable_transcoding=bool(
                                    cfg.get(CONF_VIDEO_TRANSCODING, False)
                                ),
                            )
                            source_reinvite = await prepare_source_video_update(
                                self.hass, source_call_id, source_client=source_client,
                                local_video_rtp_port=int(reservation.ports[0]),
                                video_formats=source_video_formats,
                                video_direction=updated_video.direction,
                            )
                            if source_reinvite is None:
                                raise RuntimeError("source rejected video addition")
                            staged_video_relay = build_pending_invite_video_relay(
                                source_reinvite.candidate,
                                remote_host=updated.remote_host,
                                left_port=reservation.ports[0],
                                right_port=reservation.ports[1],
                                sockets=sockets,
                                on_release=lambda ports: release_sip_rtp_port_pair(
                                    self.hass, ports
                                ),
                            )
                            reservation.detach()
                            reservation = None
                            video_relay = staged_video_relay
                            configured = configure_answered_invite_video_relay(
                                source_reinvite.candidate,
                                updated,
                                video_relay,
                                hass=self.hass,
                                enable_transcoding=bool(
                                    cfg.get(CONF_VIDEO_TRANSCODING, False)
                                ),
                            )
                            if configured is None:
                                raise RuntimeError("incompatible video addition")
                            if client.media_endpoints:
                                if client.discover_media_sockets is None:
                                    raise ValueError("New video socket has no media discovery owner")
                                pending = video_relay.pending_media_sockets("right")
                                async with asyncio.timeout(3):
                                    discovered = await client.discover_media_sockets(pending)
                                if (discovered.keys() != pending.keys() or any(
                                    discovered[kind].local_port != sock.getsockname()[1]
                                    for kind, sock in pending.items())):
                                    raise ValueError("Video discovery did not bind the prepared sockets")
                                answer_media_endpoints = {**client.media_endpoints, **discovered}
                            await video_relay.start()
                        except (OSError, RuntimeError, TypeError, ValueError, asyncio.CancelledError) as err:
                            async def discard_addition():
                                try:
                                    if source_reinvite is not None:
                                        await source_reinvite.restore(
                                            local_video_rtp_port=0,
                                            video_formats=source_video_formats,
                                        )
                                finally:
                                    if staged_video_relay is not None:
                                        await staged_video_relay.stop()
                                    else:
                                        for sock in sockets:
                                            sock.close()
                                        if reservation is not None:
                                            reservation.release()
                            await async_wait_for_cleanup(asyncio.create_task(discard_addition(), name="voip-video-addition-rollback"))
                            if isinstance(err, asyncio.CancelledError):
                                raise
                            _LOGGER.warning(
                                "SIP bridge could not stage destination video addition "
                                "source_call_id=%s dest_call_id=%s: %s",
                                source_call_id,
                                client.dialog_ids.call_id,
                                err,
                            )
                            return None
                    if video_relay is None:
                        return None
                    next_video_peer = dialog_video_rtp_peer(updated)
                    _, rollback_video = (
                        video_relay.stage_peer_reconfiguration(
                            "right",
                            next_video_peer,
                        )
                    )
                    if not source_video_formats:
                        source_video_formats = tuple(
                            dict.fromkeys(
                                (
                                    video_relay.left.recv_format,
                                    video_relay.left.send_format,
                                )
                            )
                        )
                    source_video_peer = video_relay.left
                    caller_sends = sdp.remote_can_send(updated_video)
                    caller_receives = sdp.remote_can_receive(
                        updated_video,
                        connection_held=updated.remote_video_connection_held,
                    )
                    source_sends = sdp.remote_can_send(source_video_peer.video_format)
                    source_receives = sdp.remote_can_receive(
                        source_video_peer.video_format,
                        connection_held=source_video_peer.connection_held,
                    )
                    if not adding_video and ((caller_sends and not source_receives) or (
                        caller_receives and not source_sends
                    )):
                        source_reinvite = await prepare_source_video_update(
                            self.hass, source_call_id, source_client=source_client,
                            local_video_rtp_port=int(video_relay.left_port),
                            video_formats=source_video_formats,
                            video_direction=updated_video.direction,
                        )
                        if source_reinvite is None:
                            rollback_video()
                            _LOGGER.warning(
                                "SIP bridge re-offer could not prepare source dialog "
                                "source_call_id=%s source_direction=%s requested=%s",
                                source_call_id,
                                source_video_peer.video_format.direction,
                                updated_video.direction,
                            )
                            return None
                        source_video_peer = (
                            dialog_video_rtp_peer(source_reinvite.candidate)
                            if source_client is not None
                            else invite_video_rtp_peer(source_reinvite.candidate)
                        )
                        if source_video_peer is not video_relay.left:
                            _, rollback_left_video = (
                                video_relay.stage_peer_reconfiguration(
                                    "left",
                                    source_video_peer,
                                )
                            )
                            rollback_right_video = rollback_video

                            def rollback_video() -> None:
                                rollback_left_video()
                                rollback_right_video()
                    proposed_transcoding = video_relay.transcode_directions_for(
                        source_video_peer,
                        next_video_peer,
                    )
                    caller_to_peer_transcoding = "right" in proposed_transcoding
                    peer_to_caller_transcoding = "left" in proposed_transcoding
                    decision = (
                        validate_bridged_video_reoffer(
                            previous_video,
                            updated_video,
                            updated.recv_video_format,
                            peer_send=source_video_peer.send_format,
                            peer_recv=source_video_peer.recv_format,
                            peer_direction=source_video_peer.video_format,
                            peer_held=source_video_peer.connection_held,
                            updated_held=updated.remote_video_connection_held,
                            caller_to_peer_transcoding=caller_to_peer_transcoding,
                            peer_to_caller_transcoding=peer_to_caller_transcoding,
                        )
                        if video_relay is not None
                        else None
                    )
                    if (
                        decision is None
                        or not decision.accepted
                        or updated.remote_video_rtp_port <= 0
                    ):
                        rollback_video()
                        restored = bool(
                            source_reinvite is None
                            or await source_reinvite.restore(
                                local_video_rtp_port=(
                                    0 if adding_video else int(video_relay.left_port)
                                ),
                                video_formats=source_video_formats,
                            )
                        )
                        _LOGGER.warning(
                            "SIP bridge outbound %s rejected video contract change "
                            "source_call_id=%s dest_call_id=%s reason=%s relay=%s "
                            "left_tx=%s left_rx=%s remote_tx=%s remote_rx=%s "
                            "source_tx=%s source_rx=%s source_direction=%s "
                            "remote_port=%s",
                            method,
                            source_call_id,
                            client.dialog_ids.call_id,
                            decision.reason if decision is not None else "missing_relay",
                            video_relay is not None,
                            (
                                video_relay.left.send_format.wire_token()
                                if video_relay is not None
                                else "none"
                            ),
                            (
                                video_relay.left.recv_format.wire_token()
                                if video_relay is not None
                                else "none"
                            ),
                            next_video_peer.send_format.wire_token(),
                            next_video_peer.recv_format.wire_token(),
                            source_video_peer.send_format.wire_token(),
                            source_video_peer.recv_format.wire_token(),
                            source_video_peer.video_format,
                            updated.remote_video_rtp_port,
                        )
                        if not restored:
                            raise RuntimeError(
                                "SIP bridge could not compensate rejected source offer"
                            )
                        if adding_video and staged_video_relay is not None:
                            await staged_video_relay.stop()
                        return None
                    # A transcoding bridge terminates two independent codec
                    # contracts.  Keep the answer already negotiated on the
                    # destination dialog instead of projecting the source codec
                    # across the B2BUA boundary.  Projection is required only for
                    # a passthrough path, where the encoded stream contract is
                    # shared by both dialogs.
                    answer_video_format = (
                        None
                        if caller_to_peer_transcoding or peer_to_caller_transcoding
                        else sdp.video_answer_contract(
                            updated_video,
                            source_video_peer.recv_format,
                        )
                    )
                    if (
                        answer_video_format is None
                        and not caller_to_peer_transcoding
                        and not peer_to_caller_transcoding
                    ):
                        rollback_video()
                        if source_reinvite is not None and not await source_reinvite.restore(
                            local_video_rtp_port=(
                                0 if adding_video else int(video_relay.left_port)
                            ),
                            video_formats=source_video_formats,
                        ):
                            raise RuntimeError(
                                "SIP bridge could not compensate invalid video answer"
                            )
                        if adding_video and staged_video_relay is not None:
                            await staged_video_relay.stop()
                        return None
                    (
                        commit_video_generation,
                        rollback_video_generation,
                    ) = await prepare_owned_video_generation(registry, session, video_relay,
                        left=source_video_peer,
                        right=next_video_peer,
                        compensate_committed=True,
                    )
                elif removing_video:
                    if video_relay is None:
                        return None
                    source_video_formats = tuple(
                        dict.fromkeys(
                            (
                                video_relay.left.recv_format,
                                video_relay.left.send_format,
                            )
                        )
                    )
                    source_reinvite = await prepare_source_video_update(
                        self.hass, source_call_id, source_client=source_client,
                        local_video_rtp_port=0,
                        video_formats=source_video_formats,
                        video_direction="inactive",
                    )
                    if source_reinvite is None:
                        return None
                else:
                    commit_video_generation = None

                # The source peer has already accepted and ACKed this offer on the
                # wire.  It cannot be rolled back by returning an error on the
                # other dialog.  Publish that accepted dialog generation now, then
                # commit both relay peers only after the origin 2xx is sent.
                if source_reinvite is not None and not source_reinvite.commit():
                    if rollback_video_generation is not None:
                        await rollback_video_generation()
                    elif rollback_video is not None:
                        rollback_video()
                    _LOGGER.warning(
                        "SIP bridge re-offer source commit rejected source_call_id=%s",
                        source_call_id,
                    )
                    if adding_video and staged_video_relay is not None:
                        await staged_video_relay.stop()
                    return None

                def require_current(*, video_committed=False) -> None:
                    if not registry.is_generation_current(
                        source_call_id,
                        call_generation,
                    ):
                        raise RuntimeError(
                            "SIP bridge media update belongs to a terminated call"
                        )
                    if (registry.resource_for(source_call_id, "relay") is not relay
                            or client.dialog is not previous or client.on_media_update is not prepare
                            or relay.right is not previous_audio_peer
                            or getattr(relay, "video_relay", None) is not (None if adding_video else video_relay)
                            or (
                        previous_video_peer is not None
                        and video_relay.right is not (next_video_peer if video_committed else previous_video_peer)
                    )):
                        raise RuntimeError("SIP bridge media owner changed before commit")

                async def commit() -> None:
                    async with getattr(relay, "media_reconfiguration_guard", nullcontext)():
                        require_current()
                        if commit_video_generation is not None:
                            await commit_video_generation()
                            require_current(video_committed=True)
                        commit_audio()
                        if adding_video:
                            relay.attach_video_relay(video_relay)
                        if removing_video:
                            relay.video_relay = None
                            await video_relay.stop()
                        _LOGGER.info(
                            "SIP bridge outbound %s committed source_call_id=%s "
                            "dest_call_id=%s remote_rtp=%s:%s audio_direction=%s "
                            "video_direction=%s",
                            method,
                            source_call_id,
                            client.dialog_ids.call_id,
                            updated.remote_rtp_host,
                            updated.remote_rtp_port,
                            updated.remote_audio_direction,
                            (
                                updated_video.direction
                                if updated_video is not None
                                else "inactive"
                            ),
                        )

                async def rollback() -> None:
                    discard_peer_reconfiguration(commit_audio)
                    try:
                        if rollback_video_generation is not None:
                            await rollback_video_generation()
                        if source_reinvite is not None and not await source_reinvite.restore(
                            local_video_rtp_port=(
                                0 if adding_video else int(video_relay.left_port)
                            ),
                            video_formats=source_video_formats,
                        ):
                            raise RuntimeError(
                                "SIP bridge could not compensate unsent media answer"
                            )
                    finally:
                        if adding_video and staged_video_relay is not None:
                            await staged_video_relay.stop()

                def published(actual):
                    if (registry.is_generation_current(source_call_id, call_generation)
                            and client.on_media_update is prepare and client.dialog is actual
                            and registry.resource_for(source_call_id, "relay") is relay):
                        session.state_changed()
                        from .call_projection import publish_bridge_projection
                        publish_bridge_projection(self.hass, session, event_type="state_changed")

                candidate_cleanup.pop_all()
                return PreparedDialogMediaUpdate(
                    commit,
                    rollback,
                    answer_video_format=answer_video_format,
                    answer_video_rtp_port=(
                        int(video_relay.right_port) if updated_video is not None else 0
                    ),
                    on_committed=published,
                    answer_media_endpoints=answer_media_endpoints,
                )

        client.on_media_update = prepare
        return self._attach_connected_identity(
            client, relay, source_call_id=source_call_id,
            source_client=source_client, media_callback=prepare,
        )
