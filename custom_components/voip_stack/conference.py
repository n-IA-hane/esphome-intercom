"""HA-anchored SIP conference rooms for VoIP Stack."""

from __future__ import annotations


import asyncio
from dataclasses import dataclass, field
import logging
import secrets
import time
from typing import Any

import numpy as np

from homeassistant.core import HomeAssistant

from .core.audio_format import AudioFormat, PcmFormat
from .call_control import CallControl
from .endpoint_lifecycle import call_registry
from .endpoint_termination import EndpointTerminationHandler
from .endpoint_session import CleanupStage, TerminationInitiator
from .endpoint_registry import EndpointBusyError
from .fsm import CallState, TerminalReason
from .groups import GROUP_TYPE_CONFERENCE
from .media_ports import RtpPortReservation, attach_leg_media
from .audio_media_leg import AudioMediaLeg, acquire_client_audio
from .frame_audio_port import FrameAudioPort
from .media_leg import PcmAudioPort
from .core.sdp import build_answer_directional
from .session_cleanup import async_wait_for_cleanup
from .runtime_data import (
    browser_phone,
    conference_component,
    endpoint_directory,
    sip_endpoint_runtime,
)
from .sip_listener import SipInvite, SipInviteResult
from .call_events import fire_call_occurrence
from .phone_endpoint import EndpointAvailability

_LOGGER = logging.getLogger(__name__)

CONFERENCE_FORMAT = AudioFormat(16000, PcmFormat.S16LE, 1, 20)
CONFERENCE_FRAME_BYTES = CONFERENCE_FORMAT.nominal_frame_bytes
CONFERENCE_TICK_S = CONFERENCE_FORMAT.frame_ms / 1000.0
MAX_CONFERENCE_LEGS = 8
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
    """A mixer membership; its participant retains the PCM/RTP transport."""

    call_id: str
    caller: str
    role: str
    media: PcmAudioPort
    control: CallControl
    endpoint_id: str = ""
    attachment: Any = None
    in_fifo: list[bytes] = field(default_factory=list)
    dropped_frames: int = 0
    tx_suppressed: int = 0

    @property
    def session(self):
        return self.control.session

    @property
    def rx_packets(self):
        return self.media.rx_packets

    @property
    def tx_packets(self):
        return self.media.tx_packets

    @property
    def can_receive(self):
        return self.media.can_receive

    @property
    def can_send(self):
        return self.media.can_send

    @property
    def connection_held(self):
        return self.media.connection_held

    @property
    def rx_suppressed(self):
        return self.media.rx_suppressed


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
        self._ha_softphone_announced: dict[str, tuple[str, CallControl]] = {}

    def _admit_session(self, call_id: str):
        """Admit once at entry; resumed media work never calls this method."""
        registry = call_registry(self.hass)
        session = registry.get_session(registry.resolve_session_id(call_id))
        if session is None:
            session = registry.upsert(call_id, state=CallState.IN_CALL.value,
                owner="bridge", callee=self.name, route_kind=GROUP_TYPE_CONFERENCE,
                conference_room=self.name)
        if not session.live:
            raise RuntimeError("The conference call ended during media preparation")
        return session

    def _current(self, control: CallControl) -> bool:
        session = control.session
        return (call_registry(self.hass).get_session(session.call_id) is session
            and session.live and session.control is control)

    def _own_media(self, call_id: str, media: AudioMediaLeg, *, control: CallControl, client=None) -> None:
        """Publish the signaling leg, then give its lifetime the media owner."""
        registry = call_registry(self.hass)
        if not self._current(control):
            raise RuntimeError("The conference participant no longer owns its call")
        session = control.session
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
        """All participants use the same PCM connection and mixer lifecycle."""
        from .media_leg import MediaConnection
        if not self._current(leg.control):
            raise RuntimeError("The conference participant no longer owns its call")
        prepared = leg.media.prepare_application_consumer(leg,
            hass=self.hass, call_id=leg.session.call_id,
            on_pcm=lambda pcm, _format: self._receive_pcm(leg, pcm),
            pcm_format=CONFERENCE_FORMAT,
            on_discontinuity=lambda: self._clear_input(leg))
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
            return SipInviteResult(486, "Busy Here", to_tag="", decline_reason=TerminalReason.BUSY)
        from .media_connections import acquire_incoming_endpoint

        media = None
        leg = None
        owned = False
        session = self._admit_session(invite.call_id)
        control = session.control
        try:
            endpoint = await acquire_incoming_endpoint(self.hass, session.call_id,
                invite, already_answered=session.answer_committed)
            media = endpoint.audio_leg
            if not self._current(control):
                return SipInviteResult(487, "Request Terminated", to_tag="",
                    decline_reason=TerminalReason.CANCELLED)
            self._own_media(invite.call_id, media, control=control)
            owned = True
            await media.start()
            if not self._current(control):
                return SipInviteResult(487, "Request Terminated", to_tag="",
                    decline_reason=TerminalReason.CANCELLED)
            if self._closed or len(self.legs) >= MAX_CONFERENCE_LEGS or invite.call_id in self.legs:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    session.call_id, TerminalReason.BUSY, TerminationInitiator.INTERNAL,
                    generation=session.generation)
                return SipInviteResult(486, "Busy Here", to_tag="", decline_reason=TerminalReason.BUSY)
            was_empty = not self.legs
            leg = _ConferenceLeg(call_id=invite.call_id, caller=invite.caller,
                role="owner" if was_empty else "manual", media=media, control=control)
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
            if owned and session.control is control:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    session.call_id, TerminalReason.TRANSPORT_UNREACHABLE,
                    TerminationInitiator.MEDIA, generation=session.generation)
            elif not owned and media is not None and not session.live:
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
        control: CallControl | None = None,
    ) -> bool:
        dialog = getattr(client, "dialog", None)
        if self._closed or len(self.legs) >= MAX_CONFERENCE_LEGS or call_id in self.legs or dialog is None:
            port_reservation.release()
            return False
        if control is None:
            session = (call_registry(self.hass).get_session(call_id)
                if role == "auto_invited" else self._admit_session(call_id))
            control = session.control if session is not None else None
        if control is None or not self._current(control):
            port_reservation.release()
            return False
        session = control.session
        media = None
        leg = None
        owned = False
        try:
            call_registry(self.hass).attach_sip_client(session.call_id, call_id, client,
                role="callee", state=CallState.IN_CALL.value)
            owned = True
            media = acquire_client_audio(self.hass, client, call_id=session.call_id,
                reservation=port_reservation)
            self._own_media(call_id, media, control=control, client=client)
            owned = True
            port_reservation.release()
            await media.start()
            if not self._current(control):
                return False
            if self._closed or len(self.legs) >= MAX_CONFERENCE_LEGS or call_id in self.legs:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    session.call_id, TerminalReason.BUSY, TerminationInitiator.INTERNAL,
                    generation=session.generation)
                return False
            was_empty = not self.legs
            leg = _ConferenceLeg(call_id=call_id, caller=caller, role=role, media=media, control=control)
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
            if owned and session.control is control:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    session.call_id, TerminalReason.TRANSPORT_UNREACHABLE,
                    TerminationInitiator.MEDIA, generation=session.generation)
            elif not owned and media is not None:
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

    async def leave(self, call_id: str, reason: TerminalReason = TerminalReason.REMOTE_HANGUP,
                    *, control: CallControl | None = None) -> bool:
        leg = self.legs.get(call_id)
        if leg is None or (control is not None and leg.control is not control):
            return False
        self.legs.pop(call_id)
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
        reason: TerminalReason,
        origin: asyncio.Task[Any] | None,
    ) -> None:
        await self._dispose_leg(leg, reason=reason)
        self._fire(
            "conference_participant_left",
            leg.call_id,
            generation=leg.session.generation,
            caller=leg.caller,
            count=len(self.legs),
            reason=reason,
        )
        if not self.legs:
            await self.close(reason=reason, _origin=origin)

    async def close(
        self,
        reason: TerminalReason = TerminalReason.COMPLETED,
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
        reason: TerminalReason,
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

    async def _dispose_leg(self, leg: _ConferenceLeg, *, reason: TerminalReason) -> None:
        # Removing a connection never closes its transport. The authoritative
        # signaling lifetime drains codecs, sockets and leases after signaling.
        if leg.attachment is not None:
            leg.attachment.detach()
            leg.attachment = None
        self._clear_input(leg)
        if leg.session.control is leg.control:
            await EndpointTerminationHandler(self.hass).terminate_reason(
                leg.session.call_id, reason, TerminationInitiator.RUNTIME,
                detail="idle" if reason is TerminalReason.COMPLETED else "",
                generation=leg.session.generation)

    def _input_frame(self, leg):
        """The media engine supplies CN on the mixer's existing pacing tick."""
        if leg.attachment is None or not leg.attachment.current:
            self._clear_input(leg)
            return _silence()
        if not leg.in_fifo:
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
                    if leg.attachment is not None and leg.attachment.current:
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
                await self.close(reason=TerminalReason.COMPLETED)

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
                    "dropped_frames": leg.dropped_frames + getattr(leg.media, "dropped_frames", 0),
                    "can_receive": leg.can_receive,
                    "can_send": leg.can_send,
                    "connection_held": leg.connection_held,
                    "rx_suppressed": leg.rx_suppressed,
                    "tx_suppressed": leg.tx_suppressed,
                }
                for call_id, leg in self.legs.items()
            },
        }

    def add_browser_leg(
        self,
        *,
        call_id: str,
        endpoint_id: str,
    ) -> FrameAudioPort | None:
        existing = self.legs.get(call_id)
        if existing is not None:
            return existing.media if existing.endpoint_id == endpoint_id else None
        if self._closed or len(self.legs) >= MAX_CONFERENCE_LEGS:
            return None
        was_empty = not self.legs
        registry = call_registry(self.hass)
        session = self._admit_session(call_id)
        leg_id = f"browser:{endpoint_id}"
        if not registry.observe_leg(session.call_id, leg_id, role="ha_softphone",
                endpoint_id=endpoint_id, state=CallState.IN_CALL.value, generation=session.generation):
            raise RuntimeError("The browser participant no longer owns its call")
        participant = session.legs[leg_id]
        media = participant.frame_transport
        if media is None:
            media = participant.frame_transport = FrameAudioPort(
                input_format=CONFERENCE_FORMAT, output_format=CONFERENCE_FORMAT)
        leg = _ConferenceLeg(
            call_id=call_id,
            caller="HA",
            role="ha",
            endpoint_id=endpoint_id,
            media=media,
            control=session.control,
        )
        self._connect_member(leg)
        if was_empty:
            self._fire("conference_started", call_id, count=1)
        self._fire("conference_participant_joined", call_id, caller="HA", count=len(self.legs))
        self._ha_softphone_announced[call_id] = (endpoint_id, session.control)
        return media

    async def remove_ha_softphone_leg(
        self,
        call_id: str,
        *,
        reason: TerminalReason = TerminalReason.LOCAL_HANGUP,
    ) -> None:
        announced = self._ha_softphone_announced.get(call_id)
        control = announced[1] if announced is not None else None
        session = control.session if control is not None else None
        removed = await self.leave(call_id, reason=reason, control=control)
        if removed and not self._closed:
            self._set_softphone_idle(reason, call_id=call_id)
        elif announced is not None:
            self._set_softphone_idle(reason, call_id=call_id)
        if session is not None and session.control is control:
            await call_registry(self.hass).terminate_call_wait(
                session.call_id, reason=reason, generation=session.generation)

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
        registry = call_registry(self.hass)
        session = registry.transition(
            call_id,
            state=CallState.RINGING.value,
            caller=str(caller or getattr(invite, "caller", "") or self.name),
            callee=str(target or getattr(invite, "target", "") or self.name),
        )
        if session is None:
            return
        self._ha_softphone_announced[call_id] = (endpoint_id, session.control)
        leg_id = f"browser:{endpoint_id}"
        registry.observe_leg(session.call_id, leg_id, role='ha_softphone', endpoint_id=endpoint_id, state=CallState.RINGING.value, generation=session.generation)

    def _set_softphone_idle(
        self,
        reason: TerminalReason,
        *,
        call_id: str = "",
        detail: str = "",
    ) -> None:
        selected = (
            {call_id: self._ha_softphone_announced.get(call_id)}
            if call_id
            else dict(self._ha_softphone_announced)
        )
        endpoint_registry = endpoint_directory(self.hass)
        registry = call_registry(self.hass)
        for softphone_call_id, announced in selected.items():
            if announced is None:
                continue
            endpoint_id, control = announced
            endpoint = endpoint_registry.get(endpoint_id)
            if endpoint is None or not endpoint.supports_ha_client:
                continue
            session = control.session
            if registry.get_session(session.call_id) is not session or session.control is not control:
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
            EndpointTerminationHandler(self.hass).request_reason(
                softphone_call_id,
                reason,
                TerminationInitiator.RUNTIME, detail=detail,
                generation=session.generation,
            )

    def _fire(self, event: str, call_id: str, *, generation: int | None = None, **extra: Any) -> None:
        fire_call_occurrence(self.hass, event, scope="conference", call_id=call_id,
            generation=generation, details={"room": self.name, **extra})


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
        control: CallControl | None = None,
    ) -> bool:
        """Bind one room participant to its authoritative call lifetime."""

        room_name = str(room_name or "").strip()
        call_id = str(call_id or "").strip()
        registry = call_registry(self.hass)
        session = registry.get_session(registry.resolve_session_id(call_id))
        control = control or (session.control if session is not None else None)
        if (session is None or control is None or session is not control.session
                or not session.live or session.control is not control):
            return False
        membership = (room_name, ha_softphone, control)
        owned_room = self.rooms.get(room_name)
        if registry.resource_for(call_id, "conference_membership") == membership:
            return True

        async def _leave(reason: TerminalReason) -> None:
            room = owned_room or self.rooms.get(room_name)
            if room is not None:
                await room.leave(call_id, reason=reason, control=control)
                announced = room._ha_softphone_announced.get(call_id)
                if announced is not None and announced[1] is control:
                    room._ha_softphone_announced.pop(call_id, None)
                if room._closed and self.rooms.get(room_name) is room:
                    self.rooms.pop(room_name, None)
            current = registry.get_session(session.call_id)
            if ha_softphone and (current is None or current is session):
                self.forget_ha_call(call_id)

        return registry.own_resource(
            session.call_id,
            f"conference_membership:{call_id}",
            membership,
            _leave,
            stage=CleanupStage.MEDIA,
            generation=session.generation,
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
        session = registry.upsert(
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
            if not registry.observe_leg(candidate, f"browser:{endpoint_id}", role="ha_softphone",
                    endpoint_id=endpoint_id, state=state, generation=session.generation):
                raise RuntimeError("The conference participant ended during admission")
            registry.claim_endpoint(candidate, endpoint_id, role="ha_softphone")
        except BaseException:
            EndpointTerminationHandler(self.hass).request_reason(
                candidate,
                TerminalReason.TRANSPORT_UNREACHABLE,
                TerminationInitiator.RUNTIME,
            )
            raise
        self.ha_calls[candidate] = (room_name, endpoint_id)
        if not self._own_membership(
            room_name,
            candidate,
            ha_softphone=True,
            control=session.control,
        ):
            EndpointTerminationHandler(self.hass).request_reason(
                candidate,
                TerminalReason.TRANSPORT_UNREACHABLE,
                TerminationInitiator.RUNTIME,
            )
            raise RuntimeError(f"conference call {candidate!r} is no longer active")
        return candidate

    def _release_ha_reservations(
        self,
        reservations: list[tuple[str, str]] | tuple[tuple[str, str], ...],
        *,
        room: ConferenceRoom | None = None,
        reason: TerminalReason = TerminalReason.TRANSPORT_UNREACHABLE,
        detail: str = "",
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
                    room._set_softphone_idle(reason, call_id=call_id, detail=detail)
                else:
                    EndpointTerminationHandler(self.hass).request_reason(
                        call_id,
                        reason,
                        TerminationInitiator.RUNTIME, detail=detail,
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
                control=room.legs[invite.call_id].control,
            ):
                await room.leave(
                    invite.call_id,
                    reason=TerminalReason.CANCELLED,
                )
                return SipInviteResult(
                    487,
                    "Request Terminated",
                    to_tag="",
                    decline_reason=TerminalReason.CANCELLED,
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
                reason=result.terminal_reason, detail=result.terminal_detail,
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
        control: CallControl | None = None,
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
            control=control,
        )
        if joined and not self._own_membership(
            room_key,
            call_id,
            ha_softphone=False,
            control=room.legs[call_id].control,
        ):
            await room.leave(call_id, reason=TerminalReason.CANCELLED)
            return False
        return joined

    async def leave_call(self, call_id: str, reason: TerminalReason = TerminalReason.REMOTE_HANGUP) -> bool:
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
    ) -> tuple[str, FrameAudioPort] | None:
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
            media = room.add_browser_leg(
                call_id=resolved_call_id,
                endpoint_id=resolved_endpoint_id,
            )
        except BaseException:
            self._release_ha_reservations(reservation, room=room)
            raise
        if media is None:
            self._release_ha_reservations(
                reservation,
                room=room,
                reason=TerminalReason.BUSY,
                state=CallState.BUSY.value,
            )
            return None
        return resolved_call_id, media

    def start_ha_softphone(
        self,
        room_name: str,
        *,
        endpoint_id: str = "",
        call_id: str = "",
    ) -> tuple[str, FrameAudioPort] | None:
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

    async def leave_ha_softphone(
        self,
        room_name: str,
        *,
        call_id: str,
        reason: TerminalReason = TerminalReason.LOCAL_HANGUP,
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
        reason: TerminalReason = TerminalReason.DECLINED,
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

    async def close(self, reason: TerminalReason = TerminalReason.LOCAL_HANGUP) -> None:
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._close(reason=reason),
                name="voip-conference-manager-close",
            )
        cleanup = self._close_task
        await async_wait_for_cleanup(cleanup)

    async def _close(self, *, reason: TerminalReason) -> None:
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
