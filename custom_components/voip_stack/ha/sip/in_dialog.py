"""Deliver in-dialog SIP INFO and RFC 4733 digits to the current Call and relay."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Protocol

from homeassistant.core import HomeAssistant

from ...core.dtmf import parse_sip_info_digit, parse_sip_info_duration
from ...core.sip import is_picture_fast_update
from ...drivers.sip import calls as sip_calls
from ...pbx.call.dtmf import DtmfSource
from ...pbx.call.session import CallSession
from ...pbx.runtime.registry import CallRegistry
from ..runtime.entry import integration_services

_LOGGER = logging.getLogger(__name__)


class DigitProjection(Protocol):
    def __call__(self, hass: HomeAssistant, registry: CallRegistry, session: CallSession, *,
                 call_id: str, dest_call_id: str, caller: str, callee: str, side: str,
                 digit: str, transport: str) -> None: ...


def call_digits(hass: HomeAssistant) -> CallDigits:
    receiver = integration_services(hass).get("call_digits")
    if receiver is None:
        raise RuntimeError("The Call digit receiver is unavailable")
    return receiver


@dataclass(frozen=True, slots=True)
class BridgeDigits:
    """One current media attachment observes RTP events and translates bounded SIP INFO digits."""

    current: Callable[[], bool]
    observe: Callable[[str, str, str], None]
    relay: Callable[..., object]

    def __call__(self, side: str, digit: str, transport: str, *, duration_ms: int = 160) -> None:
        if self.current():
            self.observe(side, digit, transport)
            if transport == "sip_info":
                self.relay(side, digit, duration_ms=duration_ms)


@dataclass(frozen=True, slots=True)
class CallDigits:
    """One runtime's bridge callbacks, Call input and public observation sink."""

    hass: HomeAssistant
    registry: CallRegistry
    publish: DigitProjection

    def receive(self, *, call_id: str, dest_call_id: str, caller: str, callee: str,
                side: str, digit: str, transport: str) -> None:
        session = self.registry.get_session(self.registry.resolve_session_id(call_id))
        if session is None or not session.live or session.absorbed_into_call_id:
            return
        session.dtmf_input.feed(digit, source=DtmfSource.CALLER if side == "left" else DtmfSource.CALLEE)
        self.publish(self.hass, self.registry, session, call_id=call_id, dest_call_id=dest_call_id,
            caller=caller, callee=callee, side=side, digit=digit, transport=transport)

    async def request_video_refresh(self, call_id):
        """Use the existing opposite media/signaling owner for one refresh request."""
        registry = self.registry
        session_id = registry.resolve_session_id(call_id)
        session = registry.get_session(session_id)
        if session is not None and (call_id in session.retired_signaling_ids or session.absorbed_into_call_id):
            return
        leg = session.legs.get(call_id) if session is not None else None
        side = "left" if session_id == call_id or leg is not None and leg.role == "caller" else "right"
        relay = registry.resource_for(session_id, "relay")
        video = getattr(relay, "video_relay", None)
        if video is None:
            return
        destination = "left" if side == "right" else "right"
        if video is not None and video.request_keyframe(destination):
            return
        target = session_id if destination == "left" else registry.bridge_link_for(session_id)
        client = sip_calls.sip_client_for(registry, target)
        if client is not None:
            await client.request_video_keyframe()
        else:
            from ..runtime.entry import require_runtime_data
            from ..sip.signaling import inbound_sip_dialog
            manager, target, _uri = inbound_sip_dialog(require_runtime_data(self.hass), target)
            if manager is not None:
                request = getattr(manager, "async_request_video_keyframe", None) or getattr(manager, "request_video_keyframe", None)
                if request is not None:
                    await request(target)

    async def handle_sip_info(
        self,
        request,
        _addr,
        transport,
    ) -> None:
        """Route one in-dialog SIP INFO digit to its active media owner."""

        if is_picture_fast_update(request.header("Content-Type"), request.body):
            await self.request_video_refresh(request.header("Call-ID"))
            return

        digit = parse_sip_info_digit(request.header("Content-Type"), request.body)
        if not digit:
            _LOGGER.info(
                "SIP INFO ignored call_id=%s content_type=%s",
                request.header("Call-ID"),
                request.header("Content-Type") or "-",
            )
            return
        call_id = request.header("Call-ID")
        registry = self.registry
        session_id = registry.resolve_session_id(call_id)
        session = registry.get_session(session_id)
        if session is not None and (call_id in session.retired_signaling_ids or session.absorbed_into_call_id):
            return
        leg = session.legs.get(call_id) if session is not None else None
        side = "left" if session_id == call_id or leg is not None and leg.role == "caller" else "right"
        relay = registry.resource_for(session_id, "relay")
        callback = getattr(relay, "on_dtmf", None)
        if callback is not None:
            if getattr(relay, "private_dtmf", False):
                callback(side, digit, "sip_info")
                return
            duration = parse_sip_info_duration(request.body)
            if isinstance(callback, BridgeDigits):
                callback(side, digit, "sip_info", duration_ms=duration)
            elif (event := getattr(relay, "on_info_dtmf", None)) is not None:
                event(side, digit, duration)
            else:
                callback(side, digit, "sip_info")
            _LOGGER.info(
                "SIP in-call INFO DTMF RX call_id=%s digit=%s transport=%s",
                call_id,
                digit,
                transport,
            )
            return
        if relay is not None or registry.resource_for(session_id, "softphone_media"):
            session = registry.sessions.get(registry.resolve_session_id(call_id))
            self.receive(
                call_id=session_id,
                dest_call_id=registry.bridge_link_for(session_id),
                caller=session.caller if session is not None else "",
                callee=session.callee if session is not None else "",
                side=side,
                digit=digit,
                transport="sip_info",
            )
            _LOGGER.info(
                "SIP local in-call INFO DTMF RX call_id=%s digit=%s transport=%s",
                call_id,
                digit,
                transport,
            )
            return
        _LOGGER.info(
            "SIP INFO DTMF arrived outside active call call_id=%s digit=%s",
            call_id,
            digit,
        )

    def bind_bridge(
        self,
        relay,
        *,
        call_id: str,
        dest_call_id: str,
        caller: str,
        callee: str,
        client=None,
        source_client=None,
        source_leg_id: str = "",
    ):
        """Publish negotiated DTMF and translate legacy SIP INFO to RFC 4733."""

        registry = self.registry
        session = registry.get_session(call_id)

        def current() -> bool:
            return (session is not None and session.live and registry.get_session(call_id) is session
                    and registry.resource_for(call_id, "relay") is relay)

        def observe(side: str, digit: str, transport: str) -> None:
            self.receive(call_id=call_id, dest_call_id=dest_call_id, caller=caller, callee=callee,
                         side=side, digit=digit, transport=transport)

        receive = BridgeDigits(current, observe, relay.relay_dtmf)
        relay.on_dtmf = receive

        async def _fallback(source_side: str, digit: str, duration_ms: int) -> bool:
            if source_side == "left" and client is not None:
                return bool(await client.send_dtmf_info(digit, duration_ms=duration_ms))
            if source_side == "right" and source_client is not None:
                return bool(await source_client.send_dtmf_info(digit, duration_ms=duration_ms))
            target = (dest_call_id if source_side == "left" else
                      (source_leg_id or call_id) if source_side == "right" else "")
            if not target:
                return False
            from ..runtime.entry import require_runtime_data
            from ..sip.signaling import send_inbound_dtmf
            return await send_inbound_dtmf(require_runtime_data(self.hass), target, digit, duration_ms=duration_ms)

        relay.on_dtmf_fallback = _fallback
        return {
            side: (lambda digit, duration_ms, side=side: receive(side, digit, "sip_info", duration_ms=duration_ms),
                lambda wire_id=wire_id: self.request_video_refresh(wire_id))
            for side, wire_id in (("left", source_leg_id or call_id), ("right", dest_call_id))
        }
