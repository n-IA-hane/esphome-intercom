"""Home Assistant adapter for browser-to-browser logical phone calls."""

from __future__ import annotations

import logging
import secrets
import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback

from .call_projection import (
    observe_phone_leg_projection,
    publish_phone_projection,
    stage_phone_termination_projection,
)
from .core.audio_format import HA_SIP_PCM_FORMATS
from .core.media.negotiator import browser_media_contract
from .endpoint_lifecycle import call_registry
from .endpoint_termination import EndpointTerminationHandler
from .endpoint_session import TerminationInitiator, TerminationIntent
from .fsm import TerminalReason
from .local_softphone_bridge import (
    LocalBridgeEvent,
    LocalBridgeEventType,
    LocalCallEndReason,
    LocalCallSnapshot,
    LocalCallState,
    LocalSoftphoneBridge,
)
from .runtime_data import endpoint_directory, require_runtime_data, runtime_data

if TYPE_CHECKING:
    from .phone_endpoint import PhoneEndpoint


_LOGGER = logging.getLogger(__name__)
LOCAL_ROUTE_KIND = "local"
LOCAL_VIDEO_FORMAT = "VP8/90000"
LOCAL_AUDIO_FORMAT = HA_SIP_PCM_FORMATS[0]
LOCAL_RTP_HOST = "127.0.0.1"


def local_softphone_bridge(hass: HomeAssistant) -> LocalSoftphoneBridge | None:
    """Return the configured in-memory bridge, if logical phones are enabled."""
    runtime = runtime_data(hass)
    bridge = runtime.local_bridge if runtime is not None else None
    return bridge if isinstance(bridge, LocalSoftphoneBridge) else None


@callback
def start_local_softphone_call(
    hass: HomeAssistant,
    caller_endpoint_id: str,
    callee_endpoint_id: str,
    *,
    call_id: str = "",
    request_video: bool = False,
    enable_caller_video_send: bool = False,
    caller_owner_id: str = "",
    context: object | None = None,
    preserve_controller: bool = False,
    policy_endpoint_ids: tuple[str, ...] | None = None,
    outbound_trunk_id: str | None = None,
    answered_owner_id: str | None = None,
) -> LocalCallSnapshot:
    """Create one local call with HA provenance bound before its first event."""
    bridge = local_softphone_bridge(hass)
    if bridge is None:
        raise RuntimeError("local softphone bridge is unavailable")
    call_id = str(call_id or "").strip() or f"local-{secrets.token_hex(16)}"
    registry = call_registry(hass)
    registry.upsert(
        call_id,
        state="connecting",
        owner="local_bridge",
        endpoint_id=caller_endpoint_id,
        source_endpoint_id=caller_endpoint_id,
        dest_endpoint_id=callee_endpoint_id,
        local_bridge=True,
        **({"policy_endpoint_ids": policy_endpoint_ids} if policy_endpoint_ids is not None else {}),
        **({"outbound_trunk_id": outbound_trunk_id} if outbound_trunk_id is not None else {}),
    )
    if not preserve_controller:
        registry.bind_controller(
            call_id,
            context=context,
            endpoint_id=caller_endpoint_id,
        )
    try:
        return bridge.start_call(
            caller_endpoint_id,
            callee_endpoint_id,
            call_id=call_id,
            request_video=request_video,
            enable_caller_video_send=enable_caller_video_send,
            caller_owner_id=caller_owner_id,
            answered_owner_id=answered_owner_id,
        )
    except BaseException:
        EndpointTerminationHandler(hass).request_reason(
            call_id,
            "local_bridge_start_failed",
            TerminationInitiator.RUNTIME,
        )
        raise


def _endpoint(hass: HomeAssistant, endpoint_id: str) -> PhoneEndpoint | None:
    return endpoint_directory(hass).get(endpoint_id)


def _device_id(endpoint: PhoneEndpoint | None) -> str:
    return str(getattr(endpoint, "device_id", "") or "")


def _name(endpoint: PhoneEndpoint | None, fallback: str) -> str:
    return str(getattr(endpoint, "name", "") or fallback).strip()


def _state_value(state: LocalCallState) -> str:
    return state.value


def _terminal_state(
    snapshot: LocalCallSnapshot,
    endpoint_id: str,
) -> str:
    if snapshot.end_reason is LocalCallEndReason.DECLINED:
        return "declined"
    return "idle"


def _reason(snapshot: LocalCallSnapshot, endpoint_id: str) -> str:
    """Return the terminal reason from one endpoint's point of view."""
    if snapshot.end_reason is LocalCallEndReason.DECLINED:
        return "declined"
    if snapshot.end_reason is LocalCallEndReason.SHUTDOWN:
        return "shutdown"
    is_caller = endpoint_id == snapshot.caller_endpoint_id
    ended_locally = (
        is_caller and snapshot.end_reason is LocalCallEndReason.CALLER_HANGUP
    ) or (not is_caller and snapshot.end_reason is LocalCallEndReason.CALLEE_HANGUP)
    return "local_hangup" if ended_locally else "remote_hangup"


def _origin(snapshot: LocalCallSnapshot, endpoint_id: str) -> str:
    """Return whether a terminal transition originated at this endpoint."""
    if snapshot.end_reason is LocalCallEndReason.SHUTDOWN:
        return "system"
    is_caller = endpoint_id == snapshot.caller_endpoint_id
    if snapshot.end_reason is LocalCallEndReason.DECLINED:
        return "remote" if is_caller else "self"
    return "self" if _reason(snapshot, endpoint_id) == "local_hangup" else "remote"


@callback
def _publish_leg(
    hass: HomeAssistant,
    snapshot: LocalCallSnapshot,
    endpoint_id: str,
    *,
    terminal: bool = False,
    event_type: str = "",
) -> None:
    """Project one local bridge leg into the existing softphone contract."""
    caller_endpoint = _endpoint(hass, snapshot.caller_endpoint_id)
    callee_endpoint = _endpoint(hass, snapshot.callee_endpoint_id)
    caller_name = _name(caller_endpoint, snapshot.caller_endpoint_id)
    callee_name = _name(callee_endpoint, snapshot.callee_endpoint_id)
    is_caller = endpoint_id == snapshot.caller_endpoint_id
    peer_endpoint = callee_endpoint if is_caller else caller_endpoint
    local_name = caller_name if is_caller else callee_name
    peer_name = callee_name if is_caller else caller_name
    state = (
        _terminal_state(snapshot, endpoint_id)
        if terminal
        else _state_value(snapshot.state_for(endpoint_id))
    )
    video_direction = (
        snapshot.video_direction_for(endpoint_id) if state == "in_call" else "inactive"
    )
    extra: dict[str, object] = {
        "local_name": local_name,
        "role": "caller" if is_caller else "callee",
        "route_kind": LOCAL_ROUTE_KIND,
        "media_transport": "websocket",
        "source_endpoint_id": snapshot.caller_endpoint_id,
        "dest_endpoint_id": snapshot.callee_endpoint_id,
        "source_device_id": _device_id(caller_endpoint),
        "dest_device_id": _device_id(callee_endpoint),
        "target_device_id": _device_id(peer_endpoint),
        "video_offered": bool(snapshot.video_requested),
        "video_active": bool(state == "in_call" and video_direction != "inactive"),
        "video_format": LOCAL_VIDEO_FORMAT if snapshot.video_enabled else "",
        "video_send_format": LOCAL_VIDEO_FORMAT if snapshot.video_enabled else "",
        "video_receive_format": LOCAL_VIDEO_FORMAT if snapshot.video_enabled else "",
        "video_direction": video_direction,
        "last_sip_event": (
            "LOCAL_CALL_ENDED"
            if terminal
            else "LOCAL_ANSWER"
            if state == "in_call"
            else "LOCAL_INVITE"
        ),
    }
    if state == "in_call":
        extra.update(
            {
                "selected_tx_format": LOCAL_AUDIO_FORMAT.wire_token(),
                "selected_rx_format": LOCAL_AUDIO_FORMAT.wire_token(),
                "audio_mode": "full_duplex",
                "audio_direction": "sendrecv",
                "sip_status_code": 200,
            }
        )
    elif state == "ringing":
        extra["sip_status_code"] = 180
    if event_type:
        extra["event_type"] = event_type
    if terminal:
        terminal_reason = _reason(snapshot, endpoint_id)
        extra.update(
            {
                "reason": terminal_reason,
                "terminal_reason": terminal_reason,
                "origin": _origin(snapshot, endpoint_id),
            }
        )
    session = call_registry(hass).get_session(snapshot.call_id)
    if session is None:
        return
    if terminal:
        registry = call_registry(hass)
        registry.observe_leg(
            snapshot.call_id,
            f"local:{endpoint_id}",
            role="local_phone",
            state=state,
            endpoint_id=endpoint_id,
            generation=session.generation,
        )
        stage_phone_termination_projection(
            session,
            endpoint_id,
            peer_name=peer_name,
            direction="outgoing" if is_caller else "incoming",
            **extra,
        )
        return
    publish_phone_projection(
        hass,
        session,
        endpoint_id,
        leg_id=f"local:{endpoint_id}",
        peer_name=peer_name,
        direction="outgoing" if is_caller else "incoming",
        **extra,
    )


@callback
def _bridge_event(hass: HomeAssistant, event: LocalBridgeEvent) -> None:
    snapshot = event.call
    registry = call_registry(hass)
    if event.event_type is LocalBridgeEventType.REDIRECTED:
        session = registry.get_session(snapshot.call_id)
        if session is None:
            return
        observe_phone_leg_projection(
            hass, registry, session, event.endpoint_id, "idle",
            leg_id=f"local:{event.endpoint_id}", role="local_phone",
            peer_name=_name(_endpoint(hass, snapshot.caller_endpoint_id), snapshot.caller_endpoint_id),
            direction="incoming", reason="forwarded", last_sip_event="ROUTE_FORWARD",
        )
        registry.remove_leg(snapshot.call_id, f"local:{event.endpoint_id}")
        if event.endpoint_id not in {snapshot.caller_endpoint_id, snapshot.callee_endpoint_id}:
            registry.release_endpoint_claim(snapshot.call_id, event.endpoint_id)
    if event.event_type in {LocalBridgeEventType.STARTED, LocalBridgeEventType.REDIRECTED}:
        registry.upsert(
            snapshot.call_id,
            state=snapshot.callee_state.value,
            owner="local_bridge",
            caller=_name(
                _endpoint(hass, snapshot.caller_endpoint_id),
                snapshot.caller_endpoint_id,
            ),
            callee=_name(
                _endpoint(hass, snapshot.callee_endpoint_id),
                snapshot.callee_endpoint_id,
            ),
            route_kind=LOCAL_ROUTE_KIND,
            endpoint_id=snapshot.caller_endpoint_id,
            source_endpoint_id=snapshot.caller_endpoint_id,
            dest_endpoint_id=snapshot.callee_endpoint_id,
            target_endpoint_id=snapshot.callee_endpoint_id,
            media_client_id=snapshot.caller_media_owner_id,
            source_media_client_id=snapshot.caller_media_owner_id,
            local_bridge=True,
        )
        registry.claim_endpoint(snapshot.call_id, snapshot.caller_endpoint_id, role="source")
        registry.claim_endpoint(snapshot.call_id, snapshot.callee_endpoint_id, role="destination")
        registry.add_leg(
            snapshot.call_id,
            f"local:{snapshot.caller_endpoint_id}",
            role="local_phone",
            state=snapshot.caller_state.value,
            endpoint_id=snapshot.caller_endpoint_id,
        )
        registry.add_leg(
            snapshot.call_id,
            f"local:{snapshot.callee_endpoint_id}",
            role="local_phone",
            state=snapshot.callee_state.value,
            endpoint_id=snapshot.callee_endpoint_id,
        )
        media = {
            "local_bridge": True,
            "endpoint_ids": (
                snapshot.caller_endpoint_id,
                snapshot.callee_endpoint_id,
            ),
        }
        if event.event_type is LocalBridgeEventType.REDIRECTED:
            registry.update_media(snapshot.call_id, **media)
        else:
            registry.attach_media(snapshot.call_id, media)
        _publish_leg(hass, snapshot, snapshot.caller_endpoint_id)
        _publish_leg(hass, snapshot, snapshot.callee_endpoint_id)
        return

    if event.event_type is LocalBridgeEventType.ANSWERED:
        registry.transition(
            snapshot.call_id,
            state="in_call",
            owner="local_bridge",
        )
        registry.add_leg(
            snapshot.call_id,
            f"local:{snapshot.caller_endpoint_id}",
            role="local_phone",
            state="in_call",
        )
        registry.add_leg(
            snapshot.call_id,
            f"local:{snapshot.callee_endpoint_id}",
            role="local_phone",
            state="in_call",
        )
        _publish_leg(hass, snapshot, snapshot.caller_endpoint_id)
        _publish_leg(hass, snapshot, snapshot.callee_endpoint_id)
        return

    if event.event_type is LocalBridgeEventType.VIDEO_UPDATED:
        _publish_leg(hass, snapshot, snapshot.caller_endpoint_id, event_type="state_changed")
        _publish_leg(hass, snapshot, snapshot.callee_endpoint_id, event_type="state_changed")
        return

    if event.event_type is LocalBridgeEventType.ENDED:
        _publish_leg(
            hass,
            snapshot,
            snapshot.caller_endpoint_id,
            terminal=True,
        )
        _publish_leg(
            hass,
            snapshot,
            snapshot.callee_endpoint_id,
            terminal=True,
        )
        reason = (
            TerminalReason.DECLINED.value
            if snapshot.end_reason is LocalCallEndReason.DECLINED
            else TerminalReason.LOCAL_HANGUP.value
        )
        EndpointTerminationHandler(hass).request(
            snapshot.call_id,
            TerminationIntent(reason, TerminationInitiator.RUNTIME),
        )


@callback
def async_setup_local_softphone_bridge(
    hass: HomeAssistant,
) -> LocalSoftphoneBridge | None:
    """Install one local bridge over the configured endpoint registry."""
    runtime = runtime_data(hass)
    if runtime is None:
        return None
    existing = local_softphone_bridge(hass)
    if existing is not None:
        return existing
    endpoint_registry = endpoint_directory(hass)
    bridge = LocalSoftphoneBridge(endpoint_registry)
    runtime.local_bridge = bridge
    runtime.local_bridge_unsub = bridge.subscribe(
        lambda event: _bridge_event(hass, event)
    )
    return bridge


@callback
def async_shutdown_local_softphone_bridge(hass: HomeAssistant) -> None:
    """End every local call and detach its state adapter."""
    runtime = runtime_data(hass)
    if runtime is None:
        return
    bridge = local_softphone_bridge(hass)
    if bridge is not None:
        bridge.close()
    unsubscribe = runtime.local_bridge_unsub
    if unsubscribe is not None:
        unsubscribe()
    runtime.local_bridge = None
    runtime.local_bridge_unsub = None


@dataclass(frozen=True, slots=True)
class BrowserSourceIdentity:
    """The existing browser caller and its current destination, not a new phone."""

    call_id: str
    caller_endpoint_id: str
    callee_endpoint_id: str
    caller_media_owner_id: str


class PendingLocalSource:
    """Adapt an existing browser source to the session-owned RTP call owners."""

    def __init__(
        self, hass: HomeAssistant, snapshot: LocalCallSnapshot | None,
        local_ip: str, sip_port: int, *, call_id: str = "", retained_endpoint_id: str = "",
        video_peer_format=None, established_client=None, established_dialog=None,
    ) -> None:
        from .core import sdp, sip
        from .sip_listener import SipInvite

        self.hass = hass
        self.registry = call_registry(hass)
        self.bridge = local_softphone_bridge(hass)
        self.snapshot = snapshot
        self.outgoing = snapshot is None
        self.retired = False
        self.established = bool(retained_endpoint_id)
        session = self.registry.get_session(snapshot.call_id if snapshot else call_id)
        if self.established and not self.outgoing:
            if (snapshot is None or snapshot.caller_state is not LocalCallState.IN_CALL
                    or snapshot.callee_state is not LocalCallState.IN_CALL
                    or retained_endpoint_id not in {snapshot.caller_endpoint_id, snapshot.callee_endpoint_id}):
                raise RuntimeError("local handoff requires an established participant")
        if session is None or (snapshot is not None and not self.established
                               and snapshot.callee_state is not LocalCallState.RINGING):
            raise RuntimeError("local call is no longer ringing")
        if self.outgoing:
            self.previous_client = established_client or self.registry.sip_client_for(call_id)
            valid = (session.owner == "ha_softphone" and session.state in {"calling", "connecting", "remote_ringing"}
                     and self.previous_client is not None and self.previous_client.dialog is None)
            if established_client is not None:
                valid = (self.established and session.live and session.state in {"in_call", "held"}
                         and session.metadata.get("source_endpoint_id") == retained_endpoint_id
                         and retained_endpoint_id in session.endpoint_claims
                         and (established_client.dialog is not None or (established_dialog is not None
                              and established_client.incoming_refer_dialog is established_dialog))
                         and self.registry.sip_client_for(established_client.dialog_ids.call_id) is established_client)
            if not valid:
                raise RuntimeError("outgoing browser call is no longer ringing")
            self.call = BrowserSourceIdentity(
                session.call_id, str(session.metadata.get("source_endpoint_id") or ""),
                str(session.metadata.get("target_endpoint_id") or ""),
                str(session.metadata.get("source_media_client_id") or session.metadata.get("media_client_id") or ""),
            )
        else:
            self.previous_client = None
            if retained_endpoint_id == snapshot.callee_endpoint_id:
                self.call = BrowserSourceIdentity(snapshot.call_id, snapshot.callee_endpoint_id,
                    snapshot.caller_endpoint_id, snapshot.callee_media_owner_id)
            else:
                self.call = BrowserSourceIdentity(snapshot.call_id, snapshot.caller_endpoint_id,
                                                  snapshot.callee_endpoint_id, snapshot.caller_media_owner_id)
        accepted_dialog = established_dialog or (self.previous_client.dialog if self.outgoing else None)
        self.video_requested = (accepted_dialog.video_format is not None if accepted_dialog is not None
                                else bool(self.previous_client.video_formats)) if self.outgoing else snapshot.video_requested
        local_video_direction = (accepted_dialog.local_video_direction if accepted_dialog is not None
                                 else self.previous_client.video_direction) if self.outgoing else (
            snapshot.video_direction_for(self.call.caller_endpoint_id) if self.established
            else "sendrecv" if snapshot.caller_video_send and snapshot.caller_video_receive
            else "sendonly" if snapshot.caller_video_send
            else "recvonly" if snapshot.caller_video_receive else "inactive")
        self.caller_video_send = self.video_requested and local_video_direction in {"sendonly", "sendrecv"}
        self.caller_video_receive = self.video_requested and local_video_direction in {"recvonly", "sendrecv"}
        if not self.outgoing and self.established:
            self.caller_video_receive = bool(snapshot.caller_video_receive
                if self.call.caller_endpoint_id == snapshot.caller_endpoint_id else snapshot.video_enabled)
        self.token = session.token
        self.media = self.registry.resource_for(session.call_id, "softphone_media")
        if self.outgoing and self.media is None:
            self.media = {}
        if not isinstance(self.media, dict):
            raise RuntimeError("local call media ownership is missing")
        self.original_media = dict(self.media)
        self.original_identity = {key: session.metadata.get(key) for key in (
            "endpoint_id", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id", "local_bridge",
            "source_device_id", "dest_device_id", "target_device_id", "session_device_id",
            "media_client_id", "source_media_client_id", "bridge_dest_call_id", "outbound_trunk_id",
        )} if self.established else {}
        self.original_parties = (session.caller, session.callee) if self.established else ("", "")
        self.paused = False
        self.committed = False
        self.video_media_owner = None
        caller = _endpoint(hass, self.call.caller_endpoint_id)
        callee = _endpoint(hass, self.call.callee_endpoint_id)
        if caller is None or (callee is None and not self.outgoing):
            raise RuntimeError("local phone disappeared during forwarding")
        audio = browser_media_contract()
        rtp_format = audio.send
        local_video_offer = (sdp.RtpVideoFormat(payload_type=103, encoding="VP8", direction=local_video_direction)
                             if not self.outgoing and self.established and self.video_requested else None)
        if (video_peer_format is not None and not self.outgoing and not self.established
                and snapshot.video_enabled and self.video_requested):
            # A ringing browser has not committed its local VP8 encoder yet.
            # Prefer the new peer's browser-sendable format (e.g. JPEG RX on
            # a native display); otherwise the existing relay may transcode VP8.
            preferred = (video_peer_format if sdp.browser_video_send_supported(video_peer_format)
                         else sdp.RtpVideoFormat(payload_type=103, encoding="VP8"))
            local_video_offer = replace(preferred, direction=local_video_direction)
        self.invite = SipInvite(
            source_host=local_ip, source_port=sip_port,
            request_uri=sip.SipUri(callee.sip_uri_user if callee else session.callee, local_ip, sip_port),
            caller_uri=sip.SipUri(caller.sip_uri_user, local_ip, sip_port),
            target=callee.name if callee else session.callee, caller=caller.name, call_id=session.call_id,
            cseq="1 INVITE", remote_sdp=b"",
            send_format=rtp_format, recv_format=audio.recv,
            send_formats=audio.send_formats, recv_formats=audio.recv_formats,
            audio_payloads=audio.payloads, dtmf_direction=audio.dtmf_direction,
            remote_rtp_host=local_ip, remote_rtp_port=0,
            video_format=(replace(accepted_dialog.send_video_format, direction=local_video_direction)
                          if self.outgoing and accepted_dialog is not None and accepted_dialog.send_video_format is not None
                          else replace(self.previous_client.video_format, direction=local_video_direction)
                          if self.outgoing and self.previous_client.video_format is not None else local_video_offer),
            local_video_format=accepted_dialog.recv_video_format if self.outgoing and accepted_dialog is not None else None,
            remote_video_rtp_host=local_ip if self.video_requested else "",
        )

    def video_rtp_peer(self):
        """Describe this owner's local browser adapter, not its advertised SIP host."""
        if self.invite.video_format is None:
            return None
        from .sip_bridge import invite_video_rtp_peer

        return replace(invite_video_rtp_peer(self.invite), host=LOCAL_RTP_HOST,
                       advertised_host=LOCAL_RTP_HOST, signaling_host=LOCAL_RTP_HOST,
                       rtcp_host=LOCAL_RTP_HOST)

    async def prepare_application_video(self, media):
        """Prepare the existing browser RTP adapter before retiring local media."""
        if self.invite.video_format is None:
            return None
        from types import SimpleNamespace
        from .media_ports import reserve_sip_video_relay_media
        from .sip_bridge import VideoBridgeAnswer
        from .sip_video_relay import SipVideoRtpRelay

        source = self.video_offer_peer()
        held = replace(source, video_format=replace(source.video_format, direction="inactive"),
                       local_video_format=replace(source.recv_format, direction="inactive"))
        reservation, sockets = reserve_sip_video_relay_media(self.hass)
        video = SipVideoRtpRelay(left=held, right=replace(held, port=0, rtcp_port=0),
            left_port=reservation.ports[0], right_port=reservation.ports[1],
            left_socket=sockets[0], left_rtcp_socket=sockets[1],
            right_socket=sockets[2], right_rtcp_socket=sockets[3], on_release=lambda _ports: reservation.release())
        media.video_relay = video
        self.video_media_owner = video
        from .config import transport_config
        from .const import CONF_VIDEO_TRANSCODING
        if transport_config(self.hass).get(CONF_VIDEO_TRANSCODING, False):
            video.configure_transcoding(self.hass, self.token.call_id)
        descriptor = self.prepare_bridge_media(
            SimpleNamespace(left_port=media.local_rtp_port, video_relay=video),
            VideoBridgeAnswer(self.invite.video_format, "inactive"))
        self.media.update((key, value) for key, value in descriptor.items()
            if key.startswith("video_") or key in {"invite", "local_video_rtp_port", "camera_send_authorized"})
        self.invite = replace(self.invite, remote_video_rtp_host=LOCAL_RTP_HOST,
            remote_video_rtp_port=video.left.port, remote_video_rtcp_host=LOCAL_RTP_HOST,
            remote_video_rtcp_port=video.left.rtcp_port,
            video_format=replace(self.invite.video_format, direction="inactive"))
        media.invite = self.invite
        self.media["invite"] = replace(self.invite, remote_rtp_port=media.local_rtp_port,
            remote_video_rtp_port=video.left_port, remote_video_rtcp_port=video.left_port + 1)
        await video.start()
        return replace(source, port=video.left.port, rtcp_port=video.left.rtcp_port)

    def video_offer_peer(self):
        """Keep receive admission independent of the browser's camera switch."""
        source = self.video_rtp_peer()
        direction = "sendrecv" if self.caller_video_receive else "sendonly"
        return replace(source, video_format=replace(source.video_format, direction=direction),
                       local_video_format=replace(source.recv_format, direction=direction))

    async def prepare_video_update(self, *, local_video_rtp_port, video_formats, video_direction, **_kwargs):
        """Stage a descriptor update under this exact browser source capability."""
        from .local_video_source import PreparedLocalVideoUpdate
        from .core import sdp

        previous = self.invite
        direction = sdp.local_direction_for_remote(video_direction)
        if direction in {"sendonly", "sendrecv"} and not self.caller_video_send:
            direction = "recvonly" if direction == "sendrecv" else "inactive"
        if direction in {"recvonly", "sendrecv"} and not self.caller_video_receive:
            direction = "sendonly" if direction == "sendrecv" else "inactive"
        offered = tuple(fmt for fmt in video_formats if fmt is not None)
        if (not offered or previous.video_format is None
                or not all(sdp.video_formats_passthrough_compatible(previous.video_format, fmt) for fmt in offered)):
            return None
        candidate = replace(previous, video_format=replace(previous.video_format, direction=direction),
            local_video_format=replace(previous.recv_video_format, direction=direction))
        return PreparedLocalVideoUpdate(self, previous, candidate, self.media.get("invite"),
            local_video_rtp_port, direction, self.registry.resource_for(self.token.call_id, "relay"))

    def prepare_bridge_media(self, relay, video_answer=None) -> dict:
        """Reserve the existing browser RTP adapter for the negotiated handoff."""
        from .core import sdp
        from .media_ports import reserve_sip_video_media
        from .media_reservation import release_video_media_reservation

        descriptor = {
            "rtp_loopback": True, "remote_rtp_host": LOCAL_RTP_HOST,
            "remote_rtp_port": relay.left_port, "send_format": self.invite.recv_format,
            "recv_format": self.invite.send_format,
            "local_ssrc": secrets.randbelow(0xFFFFFFFF) + 1,
            "endpoint_id": self.call.caller_endpoint_id,
            "media_client_id": self.call.caller_media_owner_id,
            "video_direction": "inactive",
        }
        if video_answer is None or relay.video_relay is None:
            return descriptor
        reservation, rtp_socket, rtcp_socket = reserve_sip_video_media(self.hass)
        descriptor.update(video_rtp_reservation=reservation,
                          video_rtp_socket=rtp_socket, video_rtcp_socket=rtcp_socket)
        try:
            video = relay.video_relay
            # The same reservation owns the browser socket and its relay peer.
            video.left.port = reservation.ports[1]
            video.left.rtcp_port = reservation.ports[1] + 1
            descriptor.update(
                invite=replace(self.invite, remote_video_rtp_host=LOCAL_RTP_HOST,
                    remote_video_rtp_port=video.left_port, remote_video_rtcp_host=LOCAL_RTP_HOST,
                    remote_video_rtcp_port=video.left_port + 1),
                local_video_rtp_port=reservation.ports[1],
                video_direction=sdp.local_direction_for_remote(video_answer.direction),
                camera_send_authorized=self.caller_video_send,
            )
        except BaseException:
            release_video_media_reservation(descriptor)
            raise
        return descriptor

    def pause(self) -> None:
        if not self.registry.is_generation_current(self.token.call_id, self.token.generation):
            raise RuntimeError("local source ended during forwarding")
        session = self.registry.get_session(self.token.call_id)
        if self.outgoing or self.established:
            self.paused = True
            return
        self._publish_retired_phone(session)
        self.paused = True

    def preserve_answered_local_claims(self) -> None:
        """A losing pickup cannot retire the authoritative local answer winner."""
        if self.outgoing or self.committed:
            return
        session = self.registry.get_session(self.token.call_id, generation=self.token.generation)
        current = self.bridge.get_call(self.token.call_id)
        if (session is None or not session.live or session.owner != "local_bridge"
                or session.state != "in_call" or current is None
                or current.caller_state is not LocalCallState.IN_CALL
                or current.callee_state is not LocalCallState.IN_CALL):
            return
        participants = ((current.caller_endpoint_id, "source"), (current.callee_endpoint_id, "destination"))
        if any((_endpoint(self.hass, endpoint) is None
                or _endpoint(self.hass, endpoint).active_call_id != session.call_id)
               for endpoint, _role in participants):
            return
        # These claims already belong to the same call in LocalSoftphoneBridge.
        # Adopt them into the canonical session before its losing picker claim
        # publishes a change; never manufacture a phone-state correction.
        for endpoint, role in participants:
            self.registry.claim_endpoint(session.call_id, endpoint, role=role)

    def _publish_retired_phone(self, session) -> None:
        retired = self.call.callee_endpoint_id
        if not retired:
            return
        outgoing = self.snapshot is not None and retired == self.snapshot.caller_endpoint_id
        observe_phone_leg_projection(
            self.hass, self.registry, session, retired, "idle",
            leg_id=f"local:{retired}", role="local_phone",
            peer_name=self.invite.caller, direction="outgoing" if outgoing else "incoming", reason="forwarded",
            last_sip_event="ROUTE_FORWARD",
        )

    async def retire_destination(self) -> None:
        """Close the old UAC leg through its owner before using a replacement."""
        if not self.outgoing or self.retired:
            return
        try:
            await self.registry.close_leg(self.token.call_id, self.previous_client.dialog_ids.call_id,
                                          reason="forwarded")
        finally:
            self.retired = self.registry.sip_client_for(self.previous_client.dialog_ids.call_id) is not self.previous_client
        if self.call.callee_endpoint_id:
            self.registry.release_endpoint_claim(self.token.call_id, self.call.callee_endpoint_id)

    def stage_media(self, descriptor: dict) -> None:
        self.media.clear()
        self.media.update(descriptor)
        if self.outgoing and self.registry.resource_for(self.token.call_id, "softphone_media") is not self.media:
            self.registry.attach_media(self.token.call_id, self.media)

    def stage_application_media(self, invite, source_port: int, browser_port: int):
        """Connect the existing browser RTP adapter to a local application."""
        from dataclasses import replace
        from .core.sdp import build_answer_directional

        local_ip = invite.source_host
        browser_reservation = self.media.get("rtp_reservation")
        if browser_reservation is not None:
            browser_port = browser_reservation.ports[0]
        self.stage_media({
            **({"rtp_reservation": browser_reservation} if browser_reservation is not None else {}),
            "invite": replace(
                invite, remote_rtp_port=source_port,
                remote_sdp=build_answer_directional(
                    local_ip, local_ip, source_port, invite.send_format, invite.recv_format,
                    recv_formats=invite.recv_formats, send_formats=invite.send_formats,
                ).encode(),
            ),
            "local_rtp_port": browser_port,
            "endpoint_id": self.call.caller_endpoint_id,
            "media_client_id": self.call.caller_media_owner_id,
        })
        return replace(
            invite, remote_rtp_port=browser_port,
            remote_sdp=build_answer_directional(
                local_ip, local_ip, browser_port, invite.send_format, invite.recv_format,
                recv_formats=invite.recv_formats, send_formats=invite.send_formats,
            ).encode(),
        )

    def connect_browser(self, endpoint_id: str, media_owner_id: str, *, send_video: bool,
                        accept_video: bool = True) -> None:
        """Adopt a selected browser winner without replacing the caller media."""
        if not self.registry.is_generation_current(self.token.call_id, self.token.generation):
            raise RuntimeError("local source ended during forwarding")
        if self.outgoing:
            self.redirect_browser(endpoint_id, request_video=send_video)
            self.bridge.answer(self.token.call_id, endpoint_id, media_owner_id,
                               enable_video_send=send_video, accept_video=accept_video)
            return
        current = self.bridge.require_call(self.token.call_id)
        if current.callee_state is not LocalCallState.RINGING:
            raise RuntimeError("local source was already answered")
        self.registry.release_endpoint_claim(self.token.call_id, endpoint_id)
        self.registry.take_pending_invite(self.token.call_id)
        self.bridge.redirect_ringing(self.token.call_id, endpoint_id)
        self.committed = True
        self.bridge.answer(self.token.call_id, endpoint_id, media_owner_id,
                           enable_video_send=send_video, accept_video=accept_video)

    def redirect_browser(self, endpoint_id: str, *, request_video: bool | None = None) -> None:
        """Continue the actual browser caller through the existing local bridge."""
        if not self.committed and (not self.outgoing or not self.retired):
            raise RuntimeError("previous destination has not been released")
        from .media_reservation import release_media_reservation
        media = require_runtime_data(self.hass).media
        audio_key = (self.token.call_id, self.call.caller_endpoint_id)
        owner_key = f"{self.call.caller_endpoint_id}|{self.token.call_id}"
        previous_audio = media.sessions_for("audio").get(audio_key)
        previous_owner = media.owners_for("audio").get(owner_key)
        self.registry.take_pending_invite(self.token.call_id)
        release_media_reservation(self.registry.take_media(self.token.call_id))
        release_media_reservation(self.registry.take_media(self.token.call_id, provisional=True))
        self.registry.release_endpoint_claim(self.token.call_id, endpoint_id)
        # The local bridge acquires both endpoint claims synchronously below.
        # Transfer the caller claim instead of leaving it owned by the old UAC.
        self.registry.release_endpoint_claim(self.token.call_id, self.call.caller_endpoint_id)
        start_local_softphone_call(
            self.hass, self.call.caller_endpoint_id, endpoint_id, call_id=self.token.call_id,
            caller_owner_id=self.call.caller_media_owner_id, preserve_controller=True,
            request_video=self.caller_video_receive if request_video is None else request_video,
            enable_caller_video_send=self.caller_video_send,
        )
        # The retained socket still belongs to its RTP worker. Reopen only
        # that audio lease against the now-installed local backend/HELLO.
        if (previous_audio is not None and previous_audio.call_token == self.token
                and media.sessions_for("audio").get(audio_key) is previous_audio
                and previous_owner is not None
                and media.owners_for("audio").get(owner_key) is previous_owner
                and previous_owner.client_id == self.call.caller_media_owner_id):
            previous_owner.revoke()
        self.committed = True
        self.registry.release_resource(self.token.call_id, f"browser_source:{self.token.call_id}", value=self)

    def commit(self, *, keep_media: bool = False) -> None:
        if not self.registry.is_generation_current(self.token.call_id, self.token.generation):
            raise RuntimeError("local source ended during forwarding")
        if self.outgoing:
            if not self.retired:
                raise RuntimeError("previous SIP destination is still active")
        else:
            current = self.bridge.require_call(self.token.call_id)
            expected = LocalCallState.IN_CALL if self.established else LocalCallState.RINGING
            if current.callee_state is not expected:
                raise RuntimeError("local source changed before handoff")
            if self.established and current != replace(
                self.snapshot, caller_media=current.caller_media, callee_media=current.callee_media
            ):
                raise RuntimeError("local media ownership changed before handoff")
        self.registry.claim_endpoint(self.token.call_id, self.call.caller_endpoint_id, role="source")
        if not self.outgoing:
            if self.established:
                prepared_video = (self.video_media_owner is not None and self.video_media_owner.started
                    and not self.video_media_owner.stopping
                    and getattr(self.registry.resource_for(self.token.call_id, "relay"), "video_relay", None) is self.video_media_owner
                    and bool(self.media.get("local_video_rtp_port")))
                self.bridge.detach_established(self.token.call_id, self.call.caller_endpoint_id,
                                               video_prepared=prepared_video)
            else:
                self.bridge.detach_ringing(self.token.call_id)
        self.registry.release_endpoint_claim(self.token.call_id, self.call.callee_endpoint_id)
        self.committed = True
        if not keep_media:
            self.registry.take_media(self.token.call_id)
        for endpoint in (self.call.caller_endpoint_id, self.call.callee_endpoint_id):
            self.registry.remove_leg(self.token.call_id, f"local:{endpoint}")
        session = self.registry.get_session(self.token.call_id)
        session.metadata.update(
            local_bridge=False, endpoint_id=self.call.caller_endpoint_id,
            source_endpoint_id=self.call.caller_endpoint_id,
            dest_endpoint_id="", target_endpoint_id="",
            media_client_id=self.call.caller_media_owner_id,
            source_media_client_id=self.call.caller_media_owner_id,
        )
        # Publish retirement after detaching the bridge and its endpoint claims.
        self._publish_retired_phone(session)
        self.registry.remove_leg(self.token.call_id, f"local:{self.call.callee_endpoint_id}")

    def resume(self, *, redial: bool = False, destination: str = "", trunk_id: str = "") -> None:
        if self.outgoing:
            if self.retired and redial:
                session = self.registry.get_session(self.token.call_id, generation=self.token.generation)
                previous = self.registry.task_for(self.token.call_id, "forward")

                async def retry_original_route():
                    if previous is not None and previous is not asyncio.current_task():
                        await asyncio.gather(previous, return_exceptions=True)
                    if not self.registry.is_generation_current(self.token.call_id, self.token.generation):
                        return
                    try:
                        await self.registry.forward_call(
                            call_id=self.token.call_id, destination=destination or self.invite.target, on_failure="terminate",
                            **({"trunk_id": trunk_id} if trunk_id else {}),
                        )
                    except Exception:
                        self.registry.request_termination(self.token.call_id, TerminationIntent("resume_failed"),
                                                           generation=self.token.generation)

                if session is not None and session.live:
                    session.create_task(retry_original_route(), name="browser-route-resume")
            elif self.retired:
                self.registry.request_termination(
                    self.token.call_id, TerminationIntent("route_failed", initiator=TerminationInitiator.ROUTING),
                    generation=self.token.generation,
                )
            else:
                if self.registry.artifact_for(self.token.call_id, "pending_invite") is self.invite:
                    self.registry.take_pending_invite(self.token.call_id)
                self.registry.release_resource(self.token.call_id, f"browser_source:{self.token.call_id}", value=self)
            return
        current = self.bridge.get_call(self.token.call_id)
        if current is None or not self.registry.is_generation_current(self.token.call_id, self.token.generation):
            return
        self.media.clear()
        self.media.update(self.original_media)
        self.registry.take_pending_invite(self.token.call_id)
        session = self.registry.get_session(self.token.call_id)
        if self.established:
            for key, value in self.original_identity.items():
                if value is None:
                    session.metadata.pop(key, None)
                else:
                    session.metadata[key] = value
            session.update_metadata(media_client_id=current.caller_media_owner_id,
                                    source_media_client_id=current.caller_media_owner_id)
            self.registry.transition(self.token.call_id, owner="local_bridge", state="in_call",
                caller=self.original_parties[0], callee=self.original_parties[1], route_kind="local")
            for endpoint in (self.call.caller_endpoint_id, self.call.callee_endpoint_id):
                _publish_leg(self.hass, current, endpoint, event_type="state_changed")
            return
        if session.owner != "local_bridge" or session.state != "ringing":
            self.registry.transition(
                self.token.call_id, owner="local_bridge", state="ringing",
                callee=self.invite.target, route_kind="local",
            )
        if not self.paused:
            return
        for endpoint in (self.call.caller_endpoint_id, self.call.callee_endpoint_id):
            self.registry.add_leg(
                self.token.call_id, f"local:{endpoint}", role="local_phone",
                state=self.snapshot.state_for(endpoint).value, endpoint_id=endpoint,
            )
            _publish_leg(self.hass, self.snapshot, endpoint)

    def connected(self, destination: str, route_kind: str) -> None:
        session = self.registry.get_session(self.token.call_id, generation=self.token.generation)
        if session is None or not session.live:
            return
        peer_id = str(session.metadata.get("dest_endpoint_id") or "")
        peer = _endpoint(self.hass, peer_id)
        source = _endpoint(self.hass, self.call.caller_endpoint_id)
        media = self.registry.resource_for(self.token.call_id, "softphone_media") or {}
        video = getattr(media.get("invite"), "video_format", None)
        video_direction = str(media.get("video_direction") or "inactive")
        video_fields = {
            "video_offered": video is not None,
            "video_active": video is not None and video_direction != "inactive",
            "video_format": video.wire_token() if video is not None else "",
            "video_send_format": video.wire_token() if video is not None else "",
            "video_receive_format": video.wire_token() if video is not None else "",
            "video_direction": video_direction,
        } if "video_direction" in media else {}
        session.update_metadata(target_endpoint_id=peer_id, target_device_id=_device_id(peer),
                                source_device_id=_device_id(source), dest_device_id=_device_id(peer))
        observe_phone_leg_projection(
            self.hass, self.registry, session, self.call.caller_endpoint_id, "in_call",
            leg_id=f"browser-origin:{self.call.caller_endpoint_id}",
            peer_name=destination, direction="outgoing", media_transport="rtp",
            target_device_id=_device_id(peer),
            selected_tx_format=self.invite.recv_format.audio_format.wire_token(),
            selected_rx_format=self.invite.send_format.audio_format.wire_token(),
            selected_tx_rtp_format=self.invite.recv_format.wire_token(),
            selected_rx_rtp_format=self.invite.send_format.wire_token(),
            audio_mode="full_duplex", route_kind=route_kind,
            **video_fields,
            sip_status_code=200, last_sip_event="ROUTE_FORWARD",
        )
