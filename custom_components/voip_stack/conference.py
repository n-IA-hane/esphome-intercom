"""HA-anchored SIP conference rooms for VoIP Stack."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import logging
import random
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
from .media_ports import RtpPortReservation
from .core.rtp import RtpPacket, build_packet, next_sequence, next_timestamp, parse_packet
from .core.sdp import build_answer_directional
from .core import rtp, sdp
from .session_cleanup import async_wait_for_cleanup
from .runtime_data import (
    browser_phone,
    conference_component,
    endpoint_directory,
    sip_endpoint_runtime,
)
from .core.rtp_payload import RtpPayloadEncoder
from .rtp_audio_receiver import RtpAudioReceiver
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
    call_id: str
    caller: str
    role: str
    remote_host: str
    remote_port: int
    in_converter: PcmFrameConverter
    out_converter: PcmFrameConverter
    endpoint_id: str = ""
    local_ports: tuple[int, int] = (0, 0)
    transport: asyncio.DatagramTransport | None = None
    decoder: RtpAudioReceiver | None = None
    dtmf_decoder: Any = None
    encoder: RtpPayloadEncoder | None = None
    local_out: asyncio.Queue[bytes] | None = None
    client: Any | None = None
    port_reservation: RtpPortReservation | None = None
    in_fifo: list[bytes] = field(default_factory=list)
    sequence: int = field(default_factory=lambda: random.randrange(0, 0xFFFF))
    timestamp: int = field(default_factory=lambda: random.randrange(0, 0xFFFFFFFF))
    ssrc: int = field(default_factory=lambda: random.randrange(1, 0xFFFFFFFF))
    clock_rate: int = 0
    rx_ssrc: int | None = None
    rx_packets: int = 0
    tx_packets: int = 0
    dropped_frames: int = 0
    can_receive: bool = True
    can_send: bool = True
    connection_held: bool = False
    rx_suppressed: int = 0
    tx_suppressed: int = 0
    advertised_host: str = ""
    signaling_host: str = ""


class _ConferenceRtpProtocol(asyncio.DatagramProtocol):
    def __init__(self, room: "ConferenceRoom", leg_id: str, *, paused: bool = False) -> None:
        self.room = room
        self.leg_id = leg_id
        self.paused = paused

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if self.paused:
            transport.pause_reading()

    def datagram_received(self, data: bytes, addr) -> None:
        self.room.handle_rtp(self.leg_id, data, addr)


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

    async def join(
        self,
        invite: SipInvite,
        *,
        ring_endpoints: tuple[tuple[str, str], ...] = (),
    ) -> SipInviteResult:
        if len(self.legs) >= MAX_CONFERENCE_LEGS:
            return SipInviteResult(486, "Busy Here", to_tag="", decline_reason=TerminalReason.BUSY.value)
        port_reservation = RtpPortReservation.allocate(self.hass)
        local_ports = port_reservation.ports
        transport: asyncio.DatagramTransport | None = None
        leg: _ConferenceLeg | None = None
        try:
            loop = asyncio.get_running_loop()
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _ConferenceRtpProtocol(self, invite.call_id),
                local_addr=("0.0.0.0", local_ports[0]),
            )
            # Capacity can change while the socket bind yields to the event
            # loop. Recheck before publishing the leg so concurrent joins
            # cannot exceed the fixed mixer bound.
            if self._closed or (invite.call_id not in self.legs and len(self.legs) >= MAX_CONFERENCE_LEGS):
                transport.close()
                transport = None
                port_reservation.release()
                return SipInviteResult(486, "Busy Here", to_tag="", decline_reason=TerminalReason.BUSY.value)
            was_empty = not self.legs
            leg = _ConferenceLeg(
                call_id=invite.call_id,
                caller=invite.caller,
                role="owner" if was_empty else "manual",
                endpoint_id="",
                remote_host=invite.remote_rtp_host,
                advertised_host=invite.remote_rtp_host,
                signaling_host=invite.source_host,
                remote_port=int(invite.remote_rtp_port),
                local_ports=local_ports,
                transport=transport,
                port_reservation=port_reservation,
                decoder=RtpAudioReceiver(invite.recv_format, tuple(getattr(invite, "recv_formats", ()))),
                encoder=RtpPayloadEncoder(invite.send_format),
                in_converter=PcmFrameConverter(invite.recv_format.audio_format, CONFERENCE_FORMAT),
                out_converter=PcmFrameConverter(CONFERENCE_FORMAT, invite.send_format.audio_format),
                can_receive=invite.local_audio_direction in {"recvonly", "sendrecv"},
                can_send=(
                    invite.local_audio_direction in {"sendonly", "sendrecv"}
                    and not invite.remote_audio_connection_held
                ),
                connection_held=invite.remote_audio_connection_held,
            )
            self._bind_receive_callback(leg)
            self._bind_dtmf(leg, invite)
            self.legs[invite.call_id] = leg
            if self._task is None or self._task.done():
                self._task = self.hass.async_create_task(self._mix_loop())
            if was_empty:
                for endpoint_id, call_id in ring_endpoints:
                    self._set_softphone_ringing(
                        invite,
                        endpoint_id=endpoint_id,
                        call_id=call_id,
                    )
            if was_empty:
                self._fire("conference_started", invite.call_id, count=1)
            self._fire("conference_participant_joined", invite.call_id, caller=invite.caller, count=len(self.legs))
            answer = build_answer_directional(
                self.local_ip,
                self.local_ip,
                local_ports[0],
                invite.send_format,
                invite.recv_format,
                recv_formats=invite.recv_formats, send_formats=invite.send_formats,
                audio_rtcp=invite.audio_rtcp_min_interval > 0, remote_sdp=invite.remote_sdp, dtmf_direction=getattr(invite, "dtmf_direction", None),
            )
            return SipInviteResult(200, "OK", answer_sdp=answer, to_tag="", media_contract=invite)
        except BaseException:
            if leg is not None and self.legs.get(invite.call_id) is leg:
                self.legs.pop(invite.call_id, None)
            if transport is not None:
                transport.close()
            port_reservation.release()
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
        if self._closed:
            port_reservation.release()
            return False
        if call_id not in self.legs and len(self.legs) >= MAX_CONFERENCE_LEGS:
            port_reservation.release()
            return False
        dialog = getattr(client, "dialog", None)
        if dialog is None:
            port_reservation.release()
            return False
        local_ports = port_reservation.ports
        transport: asyncio.DatagramTransport | None = None
        leg: _ConferenceLeg | None = None
        bound_socket = None
        try:
            loop = asyncio.get_running_loop()
            bound_socket = port_reservation.take_audio_socket(int(dialog.local_rtp_port))
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _ConferenceRtpProtocol(self, call_id, paused=True),
                **({"sock": bound_socket} if bound_socket is not None
                   else {"local_addr": ("0.0.0.0", int(dialog.local_rtp_port))}),
            )
            bound_socket = None
            if self._closed or (call_id not in self.legs and len(self.legs) >= MAX_CONFERENCE_LEGS):
                transport.close()
                transport = None
                port_reservation.release()
                return False
            was_empty = not self.legs
            leg = _ConferenceLeg(
                call_id=call_id,
                caller=caller,
                role=role,
                endpoint_id="",
                remote_host=dialog.remote_rtp_host,
                advertised_host=dialog.remote_rtp_host,
                signaling_host=dialog.signaling_host or dialog.remote_host,
                remote_port=int(dialog.remote_rtp_port),
                local_ports=local_ports,
                transport=transport,
                port_reservation=port_reservation,
                decoder=RtpAudioReceiver(dialog.recv_format, tuple(getattr(dialog, "recv_formats", ()))),
                encoder=RtpPayloadEncoder(dialog.send_format, send_formats=dialog.send_formats, match_received_codec=dialog.match_received_codec),
                in_converter=PcmFrameConverter(dialog.recv_format.audio_format, CONFERENCE_FORMAT),
                out_converter=PcmFrameConverter(CONFERENCE_FORMAT, dialog.send_format.audio_format),
                client=client,
                can_receive=dialog.local_audio_direction in {"recvonly", "sendrecv"},
                can_send=(
                    dialog.local_audio_direction in {"sendonly", "sendrecv"}
                    and not dialog.remote_audio_connection_held
                ),
                connection_held=dialog.remote_audio_connection_held,
            )
            self._bind_receive_callback(leg)
            self._bind_dtmf(leg, dialog)
            self.legs[call_id] = leg
            transport.resume_reading()
            if self._task is None or self._task.done():
                self._task = self.hass.async_create_task(self._mix_loop())
            if was_empty:
                self._fire("conference_started", call_id, count=1)
            self._fire("conference_participant_joined", call_id, caller=caller, count=len(self.legs))
            return True
        except BaseException:
            if bound_socket is not None:
                bound_socket.close()
            if leg is not None and self.legs.get(call_id) is leg:
                self.legs.pop(call_id, None)
            if transport is not None:
                transport.close()
            port_reservation.release()
            raise

    def _bind_dtmf(self, leg, negotiated):
        from .dtmf import RtpDtmfDecoder
        from .local_call_media import source_dtmf_formats

        formats = source_dtmf_formats(negotiated)
        if formats:
            leg.dtmf_decoder = RtpDtmfDecoder(formats, audio_receiver=leg.decoder)

    def _bind_receive_callback(self, leg):
        if leg.decoder is not None:
            leg.decoder.set_reorder_callback(
                lambda frames: self._receive_pcm(leg, frames),
                lambda error: self._receive_error(leg, error))

    def _receive_error(self, leg, error):
        if self.legs.get(leg.call_id) is leg and not self._closed:
            leg.dropped_frames += 1
            _LOGGER.debug("Deferred conference RTP audio drop room=%s call_id=%s: %s", self.name, leg.call_id, error)

    def _receive_pcm(self, leg, pcm_frames):
        if self.legs.get(leg.call_id) is not leg or self._closed:
            return
        if leg.decoder.last_source_changed or leg.decoder.last_gap_ms:
            leg.in_converter = PcmFrameConverter(leg.in_converter.src, leg.in_converter.dst)
            leg.dropped_frames += len(leg.in_fifo)
            leg.in_fifo.clear()
        for frame in (frame for pcm in pcm_frames for frame in leg.in_converter.convert(pcm)):
            if len(leg.in_fifo) >= 3:
                leg.in_fifo.pop(0)
                leg.dropped_frames += 1
            leg.in_fifo.append(frame)

    def handle_rtp(self, call_id: str, data: bytes, addr) -> None:
        leg = self.legs.get(call_id)
        if leg is None:
            return
        if leg.decoder is None:
            return
        if not leg.can_receive:
            leg.rx_suppressed += 1
            return
        if not rtp.accepts_source_host(
            str(addr[0]), current_host=leg.remote_host,
            advertised_host=leg.advertised_host, signaling_host=leg.signaling_host,
        ):
            return
        try:
            packet = parse_packet(data)
            if leg.dtmf_decoder is not None and leg.dtmf_decoder.accepts(packet.payload_type):
                report = leg.dtmf_decoder.decode_report(data)
                if report is not None and report.shared_audio:
                    if report.source_changed:
                        leg.decoder.reset_source()
                        leg.in_converter = PcmFrameConverter(leg.in_converter.src, leg.in_converter.dst)
                        leg.in_fifo.clear()
                    leg.decoder.observe_non_audio_sequence(packet.sequence)
                    leg.rx_ssrc, leg.remote_port = report.ssrc, int(addr[1])
                    leg.remote_host = str(addr[0])
                return
            if leg.decoder.format_for(packet.payload_type) is None:
                raise ValueError(
                    f"unnegotiated payload type {packet.payload_type}"
                )
            pcm_frames = leg.decoder.decode_rtp(packet,
                normalize_frames=leg.in_converter.requires_fixed_input)
            if not leg.decoder.last_packet_accepted:
                return
            leg.rx_ssrc = leg.decoder.source_ssrc
            leg.remote_host, leg.remote_port = str(addr[0]), int(addr[1])
            leg.rx_packets += 1
            if leg.encoder is not None:
                leg.encoder.follow_received(leg.decoder.format_for(packet.payload_type))
            self._receive_pcm(leg, pcm_frames)
        except Exception as err:
            _LOGGER.debug("Conference RTP frame ignored room=%s call_id=%s: %s", self.name, call_id, err)
            return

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
        # Detach the socket from the mixer immediately, but keep the reserved
        # port until dialog teardown has completed.  A late 2xx/RTP packet must
        # never land on a port already reassigned to an unrelated call.
        transport = leg.transport
        leg.transport = None
        if transport is not None:
            transport.close()
        for resource in (leg.decoder, leg.encoder):
            close = getattr(resource, "close", None)
            if close is not None:
                close()
        reservation = leg.port_reservation
        leg.port_reservation = None
        client = leg.client
        leg.client = None
        if client is None:
            try:
                await EndpointTerminationHandler(self.hass).terminate_reason(
                    leg.call_id, reason, TerminationInitiator.RUNTIME)
            finally:
                if reservation is not None:
                    reservation.release()
            return

        async def close_client() -> None:
            if reason != "remote_hangup":
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await client.terminate()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await client.close()

        async def close_client_and_release() -> None:
            try:
                await close_client()
            finally:
                if reservation is not None:
                    reservation.release()

        cleanup = asyncio.create_task(
            close_client_and_release(),
            name=f"voip-conference-client-close-{self.name}-{leg.call_id}",
        )
        await async_wait_for_cleanup(cleanup)

    def _input_frame(self, leg):
        """Use the existing mixer tick to continue a negotiated CN period."""
        if not leg.in_fifo and leg.decoder is not None and leg.decoder.comfort_noise_active:
            for pcm in leg.decoder.take_comfort_noise():
                leg.in_fifo.extend(leg.in_converter.convert(pcm))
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
                    for out_frame in leg.out_converter.convert(mixed):
                        if leg.local_out is not None:
                            if leg.local_out.full():
                                with contextlib.suppress(asyncio.QueueEmpty):
                                    leg.local_out.get_nowait()
                                leg.dropped_frames += 1
                            leg.local_out.put_nowait(out_frame)
                            leg.tx_packets += 1
                            continue
                        if leg.transport is None or leg.encoder is None:
                            continue
                        if not leg.can_send or leg.connection_held:
                            leg.tx_suppressed += 1
                            leg.timestamp = next_timestamp(
                                leg.timestamp,
                                leg.encoder.fmt.rtp_timestamp_step,
                            )
                            continue
                        try:
                            payload = leg.encoder.encode(out_frame)
                            rtp.use_audio_clock(leg, leg.encoder.fmt.rtp_clock_rate)
                            packet = RtpPacket(
                                payload_type=leg.encoder.fmt.payload_type,
                                sequence=leg.sequence,
                                timestamp=leg.timestamp,
                                ssrc=leg.ssrc,
                                payload=payload,
                            )
                            leg.transport.sendto(build_packet(packet), (leg.remote_host, leg.remote_port))
                            leg.sequence = next_sequence(leg.sequence)
                            leg.tx_packets += 1
                        except Exception as err:
                            _LOGGER.debug("Conference RTP send failed room=%s call_id=%s: %s", self.name, leg.call_id, err)
                        finally:
                            # RTP timestamps describe the media clock, not the
                            # number of successfully emitted packets. Preserve
                            # wall-clock audio time across an encode/send drop.
                            leg.timestamp = next_timestamp(
                                leg.timestamp,
                                leg.encoder.fmt.rtp_timestamp_step,
                            )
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
            remote_host="",
            remote_port=0,
            in_converter=PcmFrameConverter(CONFERENCE_FORMAT, CONFERENCE_FORMAT),
            out_converter=PcmFrameConverter(CONFERENCE_FORMAT, CONFERENCE_FORMAT),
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
        leg.rx_packets += 1
        for frame in leg.in_converter.convert(pcm):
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
