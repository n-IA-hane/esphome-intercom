"""HA-anchored SIP conference rooms for VoIP Stack."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import logging
import secrets
import time
from typing import Any

import numpy as np

from homeassistant.core import HomeAssistant

from .call_projection import (
    observe_phone_leg_projection,
    stage_phone_termination_projection,
)
from .core.audio_format import AudioFormat, PcmFormat
from .core.audio_pcm import PcmFrameConverter
from .endpoint_lifecycle import call_registry
from .endpoint_termination import EndpointTerminationHandler
from .endpoint_session import CleanupStage, TerminationInitiator
from .endpoint_registry import EndpointBusyError
from .fsm import CallState, TerminalReason
from .groups import GROUP_TYPE_CONFERENCE
from .media_ports import RtpPortReservation, attach_leg_media
from .audio_media_leg import AudioMediaLeg, acquire_client_audio
from .core.sdp import build_answer_directional
from .core import sdp
from .session_cleanup import async_wait_for_cleanup
from .runtime_data import (
    browser_phone,
    conference_component,
    endpoint_directory,
    sip_endpoint_runtime,
)
from .sip_listener import SipInvite, SipInviteResult
from .call_events import fire_call_event as _fire_call_event
from .phone_endpoint import EndpointAvailability

_LOGGER = logging.getLogger(__name__)

CONFERENCE_FORMAT = AudioFormat(16000, PcmFormat.S16LE, 1, 20)
CONFERENCE_FRAME_BYTES = CONFERENCE_FORMAT.nominal_frame_bytes
CONFERENCE_TICK_S = CONFERENCE_FORMAT.frame_ms / 1000.0
MAX_CONFERENCE_LEGS = 8
CONFERENCE_RTP_FORMAT = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
_CONFERENCE_SILENCE = b"\x00" * CONFERENCE_FRAME_BYTES


def _silence() -> bytes:
    return _CONFERENCE_SILENCE


def mix_frames(frames: list[bytes]) -> list[bytes]:
    """Return an N-1 mix for each input 16 kHz s16le mono frame."""
    if not frames:
        return []
    normalized = [frame if len(frame) == CONFERENCE_FRAME_BYTES else _silence() for frame in frames]
    decoded = np.stack([np.frombuffer(frame, dtype="<i2") for frame in normalized]).astype(np.int32)
    mixed = decoded.sum(axis=0, dtype=np.int32)[None, :] - decoded
    peaks = np.maximum(mixed.max(axis=1), -mixed.min(axis=1) - 1)
    outputs: list[bytes] = []
    for row, peak in zip(mixed, peaks, strict=True):
        if peak > 32767:
            row = (row.astype(np.int64) * 32767) // int(peak)
        outputs.append(np.clip(row, -32768, 32767).astype("<i2").tobytes())
    return outputs


@dataclass(slots=True)
class _ConferenceLeg:
    """A mixer membership; transport and codec state stay on the SIP leg."""

    call_id: str
    caller: str
    role: str
    endpoint_id: str = ""
    media: AudioMediaLeg | None = None
    attachment: Any = None
    local_out: asyncio.Queue[bytes] | None = None
    in_fifo: list[bytes] = field(default_factory=list)
    local_rx_packets: int = 0
    local_tx_packets: int = 0
    dropped_frames: int = 0
    tx_suppressed: int = 0
    input_converter: PcmFrameConverter = field(default_factory=lambda:
        PcmFrameConverter(CONFERENCE_FORMAT, CONFERENCE_FORMAT))

    @property
    def rx_packets(self):
        return self.media.counters["rtp_rx"] if self.media is not None else self.local_rx_packets

    @property
    def tx_packets(self):
        return self.media.counters["rtp_tx"] if self.media is not None else self.local_tx_packets

    @property
    def can_receive(self):
        return self.media.can_receive if self.media is not None else True

    @property
    def can_send(self):
        return self.media.can_send if self.media is not None else True

    @property
    def connection_held(self):
        return bool(self.media is not None and self.media.contract.remote_audio_connection_held)

    @property
    def rx_suppressed(self):
        return self.media.counters["drop_direction"] if self.media is not None else 0

    @property
    def remote_port(self):
        return self.media.remote_port if self.media is not None else 0


class ConferenceRoom:
    """One active conference focus. Endpoints call the room as a normal SIP URI."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        name: str,
        local_ip: str,
    ) -> None:
        self.hass = hass
        self.name = name
        self.local_ip = local_ip
        self.legs: dict[str, _ConferenceLeg] = {}
        self._task: asyncio.Task | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._closed = False
        self._ha_softphone_announced: dict[str, str] = {}

    def _session_for(self, call_id: str):
        registry = call_registry(self.hass)
        session = registry.get_session(registry.resolve_session_id(call_id))
        if session is None:
            session = registry.upsert(call_id, state=CallState.IN_CALL.value,
                owner="bridge", callee=self.name, route_kind=GROUP_TYPE_CONFERENCE,
                conference_room=self.name)
        if not session.live:
            raise RuntimeError("The conference call ended during media preparation")
        return session

    def _own_media(self, call_id: str, media: AudioMediaLeg, *, client=None) -> None:
        """Publish the signaling leg, then give its lifetime the media owner."""
        registry = call_registry(self.hass)
        session = self._session_for(call_id)
        if client is not None:
            registry.attach_sip_client(session.call_id, call_id, client,
                role="callee", state=CallState.IN_CALL.value)
            owner_leg_id = registry.client_leg_for(client, call_id=session.call_id).leg_id
        elif not registry.observe_leg(session.call_id, call_id, role="caller",
                sip_call_id=call_id, state=CallState.IN_CALL.value,
                generation=session.generation):
            raise RuntimeError("The conference participant no longer owns its call")
        else:
            owner_leg_id = call_id
        attach_leg_media(self.hass, session.call_id, owner_leg_id, "audio", media)

    def _connect_member(self, leg: _ConferenceLeg) -> None:
        """The mixer consumes PCM; the signaling leg keeps every RTP resource."""
        if leg.media is None:
            raise ValueError("A SIP conference member requires its media leg")
        from .media_leg import MediaConnection
        prepared = leg.media.prepare_consumer(leg,
            on_pcm=lambda pcm, _format: self._receive_pcm(leg, pcm),
            pcm_format=CONFERENCE_FORMAT,
            on_discontinuity=lambda: self._clear_input(leg))
        from .media_signaling import prepare_application_strategy
        prepared.attachment.signaling = prepare_application_strategy(
            self.hass, self._session_for(leg.call_id).call_id, leg.media)
        connection = MediaConnection(prepared)
        previous = self.legs.get(leg.call_id)
        try:
            connection.commit(flush=False)
            leg.attachment = prepared.attachment
            self.legs[leg.call_id] = leg
            if self._task is None or self._task.done():
                self._task = self.hass.async_create_task(self._mix_loop())
            connection.flush()
        except BaseException:
            connection.rollback()
            if self.legs.get(leg.call_id) is leg:
                if previous is None:
                    self.legs.pop(leg.call_id, None)
                else:
                    self.legs[leg.call_id] = previous
            raise

    async def join(
        self,
        invite: SipInvite,
        *,
        ring_endpoints: tuple[tuple[str, str], ...] = (),
    ) -> SipInviteResult:
        if self._closed or len(self.legs) >= MAX_CONFERENCE_LEGS or invite.call_id in self.legs:
            return SipInviteResult(486, "Busy Here", to_tag="", decline_reason=TerminalReason.BUSY.value)
        from .media_connections import acquire_incoming_endpoint

        media = None
        leg = None
        owned = False
        try:
            session = self._session_for(invite.call_id)
            endpoint = await acquire_incoming_endpoint(self.hass, session.call_id,
                invite, already_answered=session.answer_committed)
            media = endpoint.audio_leg
            self._own_media(invite.call_id, media)
            owned = True
            await media.start()
            if self._closed or len(self.legs) >= MAX_CONFERENCE_LEGS or invite.call_id in self.legs:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    invite.call_id, TerminalReason.BUSY.value, TerminationInitiator.INTERNAL)
                return SipInviteResult(486, "Busy Here", to_tag="", decline_reason=TerminalReason.BUSY.value)
            was_empty = not self.legs
            leg = _ConferenceLeg(call_id=invite.call_id, caller=invite.caller,
                role="owner" if was_empty else "manual", media=media)
            self._connect_member(leg)
            for endpoint_id, call_id in ring_endpoints:
                self._set_softphone_ringing(invite, endpoint_id=endpoint_id, call_id=call_id)
            if was_empty:
                self._fire("conference_started", invite.call_id, count=1)
            self._fire("conference_participant_joined", invite.call_id, caller=invite.caller, count=len(self.legs))
            answer = build_answer_directional(
                self.local_ip, self.local_ip, media.local_port,
                invite.send_format, invite.recv_format,
                recv_formats=invite.recv_formats, send_formats=invite.send_formats,
                audio_rtcp=invite.audio_rtcp_min_interval > 0,
                remote_sdp=invite.remote_sdp,
                dtmf_direction=getattr(invite, "dtmf_direction", None))
            return SipInviteResult(200, "OK", answer_sdp=answer, to_tag="", media_contract=invite)
        except BaseException:
            if leg is not None and self.legs.get(invite.call_id) is leg:
                self.legs.pop(invite.call_id, None)
                if leg.attachment is not None:
                    leg.attachment.detach()
            if owned:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    invite.call_id, TerminalReason.TRANSPORT_UNREACHABLE.value,
                    TerminationInitiator.MEDIA)
            elif media is not None:
                await media.close()
            raise

    async def add_client_leg(
        self,
        *,
        call_id: str,
        caller: str,
        client: Any,
        port_reservation: RtpPortReservation,
        role: str = "manual",
    ) -> bool:
        dialog = getattr(client, "dialog", None)
        if self._closed or len(self.legs) >= MAX_CONFERENCE_LEGS or call_id in self.legs or dialog is None:
            port_reservation.release()
            return False
        media = None
        leg = None
        owned = False
        try:
            session = self._session_for(call_id)
            call_registry(self.hass).attach_sip_client(session.call_id, call_id, client,
                role="callee", state=CallState.IN_CALL.value)
            owned = True
            media = acquire_client_audio(self.hass, client, call_id=session.call_id,
                reservation=port_reservation)
            self._own_media(call_id, media, client=client)
            owned = True
            port_reservation.release()
            await media.start()
            if self._closed or len(self.legs) >= MAX_CONFERENCE_LEGS or call_id in self.legs:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    call_id, TerminalReason.BUSY.value, TerminationInitiator.INTERNAL)
                return False
            was_empty = not self.legs
            leg = _ConferenceLeg(call_id=call_id, caller=caller, role=role, media=media)
            self._connect_member(leg)
            if was_empty:
                self._fire("conference_started", call_id, count=1)
            self._fire("conference_participant_joined", call_id, caller=caller, count=len(self.legs))
            return True
        except BaseException:
            if leg is not None and self.legs.get(call_id) is leg:
                self.legs.pop(call_id, None)
                if leg.attachment is not None:
                    leg.attachment.detach()
            if owned:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    call_id, TerminalReason.TRANSPORT_UNREACHABLE.value,
                    TerminationInitiator.MEDIA)
            elif media is not None:
                await media.close()
            raise
        finally:
            port_reservation.release()

    def _clear_input(self, leg: _ConferenceLeg) -> None:
        leg.dropped_frames += len(leg.in_fifo)
        leg.in_fifo.clear()

    def _receive_pcm(self, leg: _ConferenceLeg, pcm: bytes) -> None:
        if self.legs.get(leg.call_id) is not leg or self._closed:
            return
        if len(leg.in_fifo) >= 3:
            leg.in_fifo.pop(0)
            leg.dropped_frames += 1
        leg.in_fifo.append(pcm)

    def handle_rtp(self, call_id: str, data: bytes, addr) -> None:
        """Feed diagnostic packets through the same permanent leg admission."""
        leg = self.legs.get(call_id)
        if leg is not None and leg.media is not None:
            leg.media.stream.receive(data, addr)

    async def leave(self, call_id: str, reason: str = "remote_hangup") -> bool:
        leg = self.legs.pop(call_id, None)
        if leg is None:
            return False
        origin = asyncio.current_task()
        cleanup = asyncio.create_task(
            self._finish_leave(leg, reason=reason, origin=origin),
            name=f"voip-conference-leave-{self.name}-{call_id}",
        )
        # A service-call or shutdown waiter may be cancelled repeatedly, but
        # ownership has already left the room. Complete teardown first so the
        # detached leg cannot become unreachable.
        await async_wait_for_cleanup(cleanup)
        return True

    async def _finish_leave(
        self,
        leg: _ConferenceLeg,
        *,
        reason: str,
        origin: asyncio.Task[Any] | None,
    ) -> None:
        await self._dispose_leg(leg, reason=reason)
        self._fire(
            "conference_participant_left",
            leg.call_id,
            caller=leg.caller,
            count=len(self.legs),
            reason=reason,
        )
        if not self.legs:
            await self.close(reason=reason, _origin=origin)

    async def close(
        self,
        reason: str = "idle",
        *,
        _origin: asyncio.Task[Any] | None = None,
    ) -> None:
        origin = _origin or asyncio.current_task()
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._close(reason=reason, origin=origin),
                name=f"voip-conference-close-{self.name}",
            )
        elif origin is self._task:
            # An existing closer joins the mixer; its final tick must return.
            return
        await async_wait_for_cleanup(self._close_task)

    async def _close(
        self,
        *,
        reason: str,
        origin: asyncio.Task[Any] | None,
    ) -> None:
        self._closed = True
        legs = list(self.legs.values())
        self.legs.clear()
        if legs:
            await asyncio.gather(*(self._dispose_leg(leg, reason=reason) for leg in legs))
        task = self._task
        if task is not None and task is not origin and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._task = None
        self._set_softphone_idle(reason)
        self._fire("conference_ended", "", count=0, reason=reason)
        manager = conference_component(self.hass)
        if isinstance(manager, ConferenceManager) and manager.rooms.get(self.name) is self:
            manager.rooms.pop(self.name, None)

    async def _dispose_leg(self, leg: _ConferenceLeg, *, reason: str) -> None:
        # Removing a connection never closes its transport. The authoritative
        # signaling lifetime drains codecs, sockets and leases after signaling.
        if leg.attachment is not None:
            leg.attachment.detach()
            leg.attachment = None
        self._clear_input(leg)
        await EndpointTerminationHandler(self.hass).terminate_reason(
            leg.call_id, reason, TerminationInitiator.RUNTIME)

    def _input_frame(self, leg):
        """The media engine supplies CN on the mixer's existing pacing tick."""
        if not leg.in_fifo and leg.media is not None:
            leg.media.tick_pcm()
        return leg.in_fifo.pop(0) if leg.in_fifo else _silence()

    async def _mix_loop(self) -> None:
        next_deadline = time.monotonic()
        try:
            while self.legs:
                now = time.monotonic()
                if now < next_deadline:
                    await asyncio.sleep(next_deadline - now)
                else:
                    await asyncio.sleep(0)
                    if now - next_deadline > CONFERENCE_TICK_S:
                        # Never replay missed mixer ticks as a burst. Late audio
                        # is less useful than current audio in a live room.
                        next_deadline = now
                next_deadline += CONFERENCE_TICK_S
                leg_items = list(self.legs.items())
                input_frames = [self._input_frame(leg) for _call_id, leg in leg_items]
                for (_call_id, leg), mixed in zip(leg_items, mix_frames(input_frames), strict=True):
                    if leg.local_out is not None:
                        if leg.local_out.full():
                            with contextlib.suppress(asyncio.QueueEmpty):
                                leg.local_out.get_nowait()
                            leg.dropped_frames += 1
                        leg.local_out.put_nowait(mixed)
                        leg.local_tx_packets += 1
                    elif leg.media is not None and leg.attachment is not None and leg.attachment.current:
                        if not leg.media.can_send:
                            leg.tx_suppressed += 1
                        try:
                            leg.media.send_pcm(mixed, CONFERENCE_FORMAT)
                        except Exception as err:
                            leg.dropped_frames += 1
                            _LOGGER.debug("Conference media send failed room=%s call_id=%s: %s",
                                self.name, leg.call_id, err)
        except asyncio.CancelledError:
            raise
        finally:
            if not self._closed and not self.legs:
                await self.close(reason="idle")

    def snapshot(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "legs": len(self.legs),
            "leg_stats": {
                call_id: {
                    "caller": leg.caller,
                    "role": leg.role,
                    "rx_packets": leg.rx_packets,
                    "tx_packets": leg.tx_packets,
                    "dropped_frames": leg.dropped_frames,
                    "can_receive": leg.can_receive,
                    "can_send": leg.can_send,
                    "connection_held": leg.connection_held,
                    "rx_suppressed": leg.rx_suppressed,
                    "tx_suppressed": leg.tx_suppressed,
                }
                for call_id, leg in self.legs.items()
            },
        }

    def add_ha_softphone_leg(
        self,
        *,
        call_id: str,
        endpoint_id: str,
    ) -> asyncio.Queue[bytes] | None:
        existing = self.legs.get(call_id)
        if existing is not None and existing.local_out is not None:
            return existing.local_out
        if len(self.legs) >= MAX_CONFERENCE_LEGS:
            return None
        was_empty = not self.legs
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)
        self.legs[call_id] = _ConferenceLeg(
            call_id=call_id,
            caller="HA",
            role="ha",
            endpoint_id=endpoint_id,
            local_out=queue,
        )
        if self._task is None or self._task.done():
            self._task = self.hass.async_create_task(self._mix_loop())
        if was_empty:
            self._fire("conference_started", call_id, count=1)
        self._fire("conference_participant_joined", call_id, caller="HA", count=len(self.legs))
        self._ha_softphone_announced[call_id] = endpoint_id
        return queue

    async def remove_ha_softphone_leg(
        self,
        call_id: str,
        *,
        reason: str = "local_hangup",
    ) -> None:
        endpoint_id = self._ha_softphone_announced.get(call_id, "")
        removed = await self.leave(call_id, reason=reason)
        if removed and not self._closed:
            self._set_softphone_idle(reason, call_id=call_id)
        elif endpoint_id:
            self._set_softphone_idle(reason, call_id=call_id)
        await call_registry(self.hass).terminate_call_wait(
            call_id,
            reason=reason,
        )

    def push_ha_audio(self, call_id: str, pcm: bytes) -> None:
        leg = self.legs.get(call_id)
        if leg is None:
            return
        leg.local_rx_packets += 1
        for frame in leg.input_converter.convert(pcm):
            if len(leg.in_fifo) >= 3:
                leg.in_fifo.pop(0)
                leg.dropped_frames += 1
            leg.in_fifo.append(frame)

    def _set_softphone_ringing(
        self,
        invite: SipInvite | None = None,
        *,
        endpoint_id: str,
        call_id: str,
        caller: str = "",
        target: str = "",
    ) -> None:
        endpoint = endpoint_directory(self.hass).get(endpoint_id)
        if endpoint is None or not endpoint.supports_ha_client:
            raise ValueError(f"endpoint {endpoint_id!r} is not a browser phone")
        self._ha_softphone_announced[call_id] = endpoint_id
        registry = call_registry(self.hass)
        session = registry.transition(
            call_id,
            state=CallState.RINGING.value,
            caller=str(caller or getattr(invite, "caller", "") or self.name),
            callee=str(target or getattr(invite, "target", "") or self.name),
        )
        if session is None:
            return
        leg_id = f"browser:{endpoint_id}"
        observe_phone_leg_projection(
            self.hass, registry, session, endpoint_id, CallState.RINGING.value,
            leg_id=leg_id,
            peer_name=session.caller, direction="incoming",
            route_kind=GROUP_TYPE_CONFERENCE, sip_status_code=180,
            last_sip_event="INVITE",
        )

    def _set_softphone_idle(
        self,
        reason: str,
        *,
        call_id: str = "",
    ) -> None:
        selected = (
            {call_id: self._ha_softphone_announced.get(call_id, "")}
            if call_id
            else dict(self._ha_softphone_announced)
        )
        endpoint_registry = endpoint_directory(self.hass)
        registry = call_registry(self.hass)
        for softphone_call_id, endpoint_id in selected.items():
            if not endpoint_id:
                continue
            endpoint = endpoint_registry.get(endpoint_id)
            if endpoint is None or not endpoint.supports_ha_client:
                continue
            session = registry.get_session(softphone_call_id)
            if session is None:
                continue
            leg_id = f"browser:{endpoint_id}"
            registry.observe_leg(
                softphone_call_id,
                leg_id,
                role="ha_softphone",
                state=CallState.IDLE.value,
                endpoint_id=endpoint_id,
                generation=session.generation,
            )
            stage_phone_termination_projection(
                session,
                endpoint_id,
                peer_name=self.name,
                direction="incoming",
                reason=reason,
                route_kind=GROUP_TYPE_CONFERENCE,
                last_sip_event="BYE",
            )
            EndpointTerminationHandler(self.hass).request_reason(
                softphone_call_id,
                reason,
                TerminationInitiator.RUNTIME,
            )

    def _fire(self, event: str, call_id: str, **extra: Any) -> None:
        _fire_call_event(
            self.hass,
            {
                "event": event,
                "state": event,
                "scope": "conference",
                "room": self.name,
                "call_id": call_id,
                **extra,
            },
            "sip",
        )


class ConferenceManager:
    def __init__(
        self,
        hass: HomeAssistant,
        *,
        local_ip: str,
    ) -> None:
        self.hass = hass
        self.local_ip = local_ip
        self.rooms: dict[str, ConferenceRoom] = {}
        self.ha_calls: dict[str, tuple[str, str]] = {}
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._closed = False

    def _own_membership(
        self,
        room_name: str,
        call_id: str,
        *,
        ha_softphone: bool,
    ) -> bool:
        """Bind one room participant to its authoritative call lifetime."""

        room_name = str(room_name or "").strip()
        call_id = str(call_id or "").strip()
        registry = call_registry(self.hass)
        if registry.get_session(call_id) is None:
            registry.upsert(
                call_id,
                state=CallState.IN_CALL.value,
                owner="bridge",
                callee=room_name,
                route_kind=GROUP_TYPE_CONFERENCE,
                conference_room=room_name,
            )
        membership = (room_name, ha_softphone)
        owned_room = self.rooms.get(room_name)
        if registry.resource_for(call_id, "conference_membership") == membership:
            return True

        async def _leave(reason: str) -> None:
            room = owned_room or self.rooms.get(room_name)
            if room is not None:
                await room.leave(call_id, reason=reason)
                room._ha_softphone_announced.pop(call_id, None)
                if room._closed and self.rooms.get(room_name) is room:
                    self.rooms.pop(room_name, None)
            if ha_softphone:
                self.forget_ha_call(call_id)

        return registry.own_resource(
            call_id,
            f"conference_membership:{call_id}",
            membership,
            _leave,
            stage=CleanupStage.MEDIA,
        )

    def _reserve_ha_call(
        self,
        room_name: str,
        endpoint_id: str,
        *,
        call_id: str = "",
        state: str = CallState.RINGING.value,
    ) -> str:
        endpoint = browser_phone(self.hass, endpoint_id)
        if endpoint is None:
            raise ValueError("a Home Assistant phone is required")
        endpoint_id = endpoint.endpoint_id
        room_name = str(room_name or "").strip()
        registry = call_registry(self.hass)
        candidate = str(call_id or "").strip()
        if not candidate:
            candidate = f"conference:{secrets.token_hex(16)}"
        existing = self.ha_calls.get(candidate)
        if existing is not None:
            if existing != (room_name, endpoint_id):
                raise ValueError(f"conference call_id {candidate!r} is already bound")
            return candidate
        registry.upsert(
            candidate,
            state=state,
            owner="ha_softphone",
            caller=room_name,
            callee=endpoint.name,
            route_kind=GROUP_TYPE_CONFERENCE,
            endpoint_id=endpoint_id,
            conference_room=room_name,
            session_device_id=endpoint.device_id,
        )
        try:
            registry.claim_endpoint(candidate, endpoint_id, role="ha_softphone")
        except BaseException:
            EndpointTerminationHandler(self.hass).request_reason(
                candidate,
                TerminalReason.TRANSPORT_UNREACHABLE.value,
                TerminationInitiator.RUNTIME,
            )
            raise
        self.ha_calls[candidate] = (room_name, endpoint_id)
        if not self._own_membership(
            room_name,
            candidate,
            ha_softphone=True,
        ):
            EndpointTerminationHandler(self.hass).request_reason(
                candidate,
                TerminalReason.TRANSPORT_UNREACHABLE.value,
                TerminationInitiator.RUNTIME,
            )
            raise RuntimeError(f"conference call {candidate!r} is no longer active")
        return candidate

    def _release_ha_reservations(
        self,
        reservations: list[tuple[str, str]] | tuple[tuple[str, str], ...],
        *,
        room: ConferenceRoom | None = None,
        reason: str = TerminalReason.TRANSPORT_UNREACHABLE.value,
        state: str = CallState.TRANSPORT_UNREACHABLE.value,
    ) -> None:
        """Release provisional browser legs even when publication failed.

        Conference setup spans the endpoint registry, the call registry and
        the browser state adapter.  Keep teardown idempotent so an exception
        at any point cannot leave a logical phone busy forever.
        """
        for _endpoint_id, call_id in reservations:
            try:
                if room is not None and call_id in room._ha_softphone_announced:
                    room._set_softphone_idle(reason, call_id=call_id)
                else:
                    EndpointTerminationHandler(self.hass).request_reason(
                        call_id,
                        reason,
                        TerminationInitiator.RUNTIME,
                    )
            except Exception:  # pragma: no cover - defensive state adapter isolation
                _LOGGER.exception(
                    "Failed to publish conference browser cleanup call_id=%s",
                    call_id,
                )

    def resolve_ha_call(self, call_id: str) -> tuple[str, str] | None:
        return self.ha_calls.get(str(call_id or "").strip())

    def forget_ha_call(self, call_id: str) -> None:
        self.ha_calls.pop(str(call_id or "").strip(), None)

    def ring_ha_endpoints(
        self,
        room_name: str,
        endpoint_ids: tuple[str, ...],
        *,
        caller: str,
    ) -> tuple[str, ...]:
        room_key = str(room_name or "").strip()
        room = self.rooms.get(room_key)
        if room is None or room._closed:
            return ()
        endpoint_registry = endpoint_directory(self.hass)
        call_ids: list[str] = []
        reservations: list[tuple[str, str]] = []
        try:
            for endpoint_id in endpoint_ids:
                endpoint = endpoint_registry.get(endpoint_id)
                if endpoint is None or (
                    not endpoint.supports_ha_client
                    or endpoint.dnd
                    or endpoint.availability
                    is not EndpointAvailability.AVAILABLE
                ):
                    continue
                try:
                    call_id = self._reserve_ha_call(room_key, endpoint_id)
                except EndpointBusyError:
                    continue
                reservations.append((endpoint_id, call_id))
                room._set_softphone_ringing(
                    endpoint_id=endpoint_id,
                    call_id=call_id,
                    caller=caller,
                    target=room_key,
                )
                call_ids.append(call_id)
        except BaseException:
            self._release_ha_reservations(reservations, room=room)
            raise
        return tuple(call_ids)

    async def join(
        self,
        invite: SipInvite,
        entry: Any,
        *,
        ring_endpoint_ids: tuple[str, ...] = (),
    ) -> SipInviteResult:
        if self._closing or self._closed:
            return SipInviteResult(503, "Service Unavailable", to_tag="")
        room_name = str(getattr(entry, "name", "") or getattr(entry, "id", "") or invite.target)
        room = self.rooms.get(room_name)
        if room is None or room._closed:
            room = ConferenceRoom(
                self.hass,
                name=room_name,
                local_ip=self.local_ip,
            )
            self.rooms[room_name] = room
        endpoint_registry = endpoint_directory(self.hass)
        ring_endpoints: list[tuple[str, str]] = []
        try:
            for endpoint_id in ring_endpoint_ids:
                endpoint = endpoint_registry.get(endpoint_id)
                if endpoint is None or (
                    not endpoint.supports_ha_client
                    or endpoint.dnd
                    or endpoint.availability
                    is not EndpointAvailability.AVAILABLE
                ):
                    continue
                try:
                    call_id = self._reserve_ha_call(room_name, endpoint_id)
                except EndpointBusyError:
                    continue
                ring_endpoints.append((endpoint_id, call_id))
            result = await room.join(
                invite,
                ring_endpoints=tuple(ring_endpoints),
            )
            if result.status == 200 and not self._own_membership(
                room_name,
                invite.call_id,
                ha_softphone=False,
            ):
                await room.leave(
                    invite.call_id,
                    reason=TerminalReason.CANCELLED.value,
                )
                return SipInviteResult(
                    487,
                    "Request Terminated",
                    to_tag="",
                    decline_reason=TerminalReason.CANCELLED.value,
                )
        except BaseException:
            self._release_ha_reservations(ring_endpoints, room=room)
            if not room.legs and self.rooms.get(room_name) is room:
                self.rooms.pop(room_name, None)
            raise
        if result.status != 200:
            self._release_ha_reservations(
                ring_endpoints,
                room=room,
                reason=result.decline_reason
                or TerminalReason.TRANSPORT_UNREACHABLE.value,
            )
            if not room.legs and self.rooms.get(room_name) is room:
                self.rooms.pop(room_name, None)
        return result

    async def add_client_leg(
        self,
        room_name: str,
        *,
        call_id: str,
        caller: str,
        client: Any,
        port_reservation: RtpPortReservation,
        role: str = "manual",
    ) -> bool:
        if self._closing or self._closed:
            port_reservation.release()
            return False
        room_key = str(room_name or "").strip()
        room = self.rooms.get(room_key)
        if room is None or room._closed:
            if role == "auto_invited":
                port_reservation.release()
                return False
            room = ConferenceRoom(
                self.hass,
                name=room_key,
                local_ip=self.local_ip,
            )
            self.rooms[room_key] = room
        joined = await room.add_client_leg(
            call_id=call_id,
            caller=caller,
            client=client,
            port_reservation=port_reservation,
            role=role,
        )
        if joined and not self._own_membership(
            room_key,
            call_id,
            ha_softphone=False,
        ):
            await room.leave(call_id, reason=TerminalReason.CANCELLED.value)
            return False
        return joined

    async def leave_call(self, call_id: str, reason: str = "remote_hangup") -> bool:
        for name, room in list(self.rooms.items()):
            if await room.leave(call_id, reason=reason):
                if room._closed:
                    self.rooms.pop(name, None)
                return True
        return False

    def join_ha_softphone(
        self,
        room_name: str,
        *,
        endpoint_id: str = "",
        call_id: str = "",
    ) -> tuple[str, asyncio.Queue[bytes]] | None:
        if self._closing or self._closed:
            return None
        room = self.rooms.get(str(room_name or "").strip())
        if room is None or room._closed:
            return None
        try:
            resolved_call_id = self._reserve_ha_call(
                room_name,
                endpoint_id,
                call_id=call_id,
                state=CallState.IN_CALL.value,
            )
        except EndpointBusyError:
            return None
        resolved_endpoint_id = self.ha_calls[resolved_call_id][1]
        reservation = [(resolved_endpoint_id, resolved_call_id)]
        try:
            queue = room.add_ha_softphone_leg(
                call_id=resolved_call_id,
                endpoint_id=resolved_endpoint_id,
            )
        except BaseException:
            self._release_ha_reservations(reservation, room=room)
            raise
        if queue is None:
            self._release_ha_reservations(
                reservation,
                room=room,
                reason=TerminalReason.BUSY.value,
                state=CallState.BUSY.value,
            )
            return None
        return resolved_call_id, queue

    def start_ha_softphone(
        self,
        room_name: str,
        *,
        endpoint_id: str = "",
        call_id: str = "",
    ) -> tuple[str, asyncio.Queue[bytes]] | None:
        if self._closing or self._closed:
            return None
        room_key = str(room_name or "").strip()
        room = self.rooms.get(room_key)
        if room is None or room._closed:
            room = ConferenceRoom(self.hass, name=room_key, local_ip=self.local_ip)
            self.rooms[room_key] = room
        try:
            joined = self.join_ha_softphone(room_key, endpoint_id=endpoint_id, call_id=call_id)
        except BaseException:
            if not room.legs and self.rooms.get(room_key) is room:
                self.rooms.pop(room_key, None)
            raise
        if joined is None and not room.legs and self.rooms.get(room_key) is room:
            self.rooms.pop(room_key, None)
        return joined

    def push_ha_audio(self, call_id: str, pcm: bytes) -> None:
        resolved = self.resolve_ha_call(call_id)
        room = self.rooms.get(resolved[0]) if resolved is not None else None
        if room is not None and not room._closed:
            room.push_ha_audio(call_id, pcm)

    async def leave_ha_softphone(
        self,
        room_name: str,
        *,
        call_id: str,
        reason: str = "local_hangup",
    ) -> None:
        try:
            await EndpointTerminationHandler(self.hass).terminate_reason(
                call_id,
                reason,
                TerminationInitiator.LOCAL_USER,
            )
        finally:
            self.forget_ha_call(call_id)

    async def decline_ha_softphone(
        self,
        call_id: str,
        endpoint_id: str,
        *,
        reason: str = TerminalReason.DECLINED.value,
    ) -> bool:
        resolved = self.resolve_ha_call(call_id)
        if resolved is None or resolved[1] != endpoint_id:
            return False
        await EndpointTerminationHandler(self.hass).terminate_reason(
            call_id,
            reason,
            TerminationInitiator.LOCAL_USER,
        )
        return True

    async def close(self, reason: str = "local_hangup") -> None:
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._close(reason=reason),
                name="voip-conference-manager-close",
            )
        cleanup = self._close_task
        await async_wait_for_cleanup(cleanup)

    async def _close(self, *, reason: str) -> None:
        try:
            rooms = list(self.rooms.values())
            self.rooms.clear()
            if rooms:
                await asyncio.gather(*(room.close(reason=reason) for room in rooms))
        finally:
            self._closed = True
            self.ha_calls.clear()

    def snapshot(self) -> dict[str, Any]:
        return {name: room.snapshot() for name, room in self.rooms.items()}


def conference_manager(
    hass: HomeAssistant,
    *,
    local_ip: str,
) -> ConferenceManager:
    manager = conference_component(hass)
    if not isinstance(manager, ConferenceManager) or manager.local_ip != local_ip:
        manager = ConferenceManager(
            hass,
            local_ip=local_ip,
        )
        pbx_runtime = sip_endpoint_runtime(hass)
        if pbx_runtime is None:
            raise RuntimeError("VoIP Stack SIP runtime is unavailable")
        pbx_runtime.adopt_component(
            "conference_manager",
            manager,
            closer=manager.close,
        )
    return manager
