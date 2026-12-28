# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admit permanent SIP audio against injected stream and Call owners."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from socket import socket as Socket
from typing import TYPE_CHECKING

from .audio_media_leg import AudioMediaLeg, SipAudioContractInput
from ...core.media.ports import RtpPortReservation
from ...core.rtp import AudioRtpSenderState
from ...pbx.call.phases import LegPhase
from .sip_client_types import SipDialog
from .streams import PermanentMediaStreams
from .audio_contract import audio_contract_from_negotiated
from .calls import client_leg_for
from .dialog_signaling import LegMediaSignaling, bind_audio_signaling

if TYPE_CHECKING:
    from ...pbx.runtime.registry import CallRegistry
    from .sip_client import SipCallClient


def bind_invite_audio(client: SipCallClient, reservation: RtpPortReservation) -> None:
    """Bind the advertised RTP port before INVITE can release the first peer packet."""
    from ...core.media.sockets import bind_sip_rtp_socket
    sock = reservation.take_audio_socket(client.local_rtp_port)
    client.audio_rtp_socket = sock if sock is not None else bind_sip_rtp_socket(
        client.local_rtp_port, dual_stack=reservation.pool.dual_stack)


def acquire_audio_leg(
    streams: PermanentMediaStreams,
    contract: SipAudioContractInput,
    local_port: int,
    *,
    reservation: RtpPortReservation | None = None,
    rtp_socket: Socket | None = None,
    rtcp_socket: Socket | None = None,
    sender: AudioRtpSenderState | None = None,
    internal_peer: tuple[str, int] | None = None,
) -> AudioMediaLeg:
    """Promote one exact RTP/RTCP allocation without replacing its engine."""
    accepted = audio_contract_from_negotiated(contract)
    stream = streams.acquire(local_port, reservation=reservation,
        rtp_socket=rtp_socket, rtcp_socket=rtcp_socket)
    current = stream.state.get("audio_leg")
    if current is not None:
        if not isinstance(current, AudioMediaLeg):
            raise TypeError("The permanent RTP stream has another audio owner")
        if internal_peer is not None and current.internal_peer != internal_peer:
            raise RuntimeError("The internal adapter names a different permanent peer")
        return current
    try:
        stream.inbound_media = getattr(contract, "inbound_media", None)
        owner = AudioMediaLeg(accepted, stream, sender=sender, internal_peer=internal_peer)
        owner.nat_traversal = stream.inbound_media is not None
        return owner
    except BaseException:
        if stream._start_task is None and not stream.state and stream.attachment is None:
            stream.discard_unstarted()
        raise


@dataclass(frozen=True, slots=True)
class SipAudioAcquisition:
    """An injected capability; streams and membership retain sole ownership."""

    streams: PermanentMediaStreams
    registry: CallRegistry
    bind_signaling: Callable[[SipCallClient], LegMediaSignaling]

    def acquire_client(
        self,
        client: SipCallClient,
        *,
        call_id: str | None = None,
        contract: SipDialog | None = None,
        local_port: int | None = None,
        reservation: RtpPortReservation | None = None,
    ) -> AudioMediaLeg:
        """Bind only this UAC's current participant and its permanent sockets."""
        negotiated = contract if contract is not None else client.dialog
        if negotiated is None:
            raise RuntimeError("The SIP dialog has not accepted an audio contract")
        accepted = audio_contract_from_negotiated(negotiated)
        session_id = call_id or client.dialog_ids.call_id
        leg = client_leg_for(self.registry, client, call_id=session_id)
        if leg is None or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
            raise RuntimeError("The SIP client has no current signaling leg")
        session = self.registry.get_session(self.registry.resolve_session_id(session_id))
        if session is None or not session.live or session.legs.get(leg.leg_id) is not leg:
            raise RuntimeError("The SIP client's current Call has ended")
        owner = client.audio_media
        registered = self.registry.get_leg_media(session.call_id, leg.leg_id)
        if registered is not None and registered.audio is not None:
            registered_audio = registered.audio
            if not isinstance(registered_audio, AudioMediaLeg):
                raise TypeError("The SIP participant has another permanent audio backend")
            if owner is not None and owner is not registered_audio:
                raise RuntimeError("The SIP client names a different permanent audio leg")
            owner = registered_audio
        if owner is not None and owner.closed:
            raise RuntimeError("The SIP audio leg has ended")
        if owner is None:
            owner = acquire_audio_leg(self.streams, accepted,
                local_port or negotiated.local_rtp_port,
                reservation=reservation or client.media_reservation,
                rtp_socket=client.audio_rtp_socket,
                rtcp_socket=client.audio_rtcp_socket,
                sender=client.audio_rtp_source)
            owner.nat_traversal = bool(client.media_endpoints.get("audio") or (
                client.prepare_media is not None and client.media_ip != client.local_ip))
            client.audio_rtp_socket = client.audio_rtcp_socket = None
        client.audio_media = owner
        self.registry.attach_leg_media(session.call_id, leg.leg_id, "audio", owner)
        bind_audio_signaling(owner, self.bind_signaling(client))
        return owner
