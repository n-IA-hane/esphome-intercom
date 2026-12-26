# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Atomic in-memory updates for active browser media sessions."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any


def publish_document_audio_contract(descriptor, worker, audio_leg, previous, accepted) -> None:
    """Refresh only the document and worker bound to the accepted media revision."""
    if descriptor is not None and descriptor.get("invite") is previous:
        descriptor["invite"] = accepted
    if worker is not None and getattr(worker, "audio_leg", None) is audio_leg:
        event = accepted.recv_dtmf_format
        commit_audio_session_update(worker, accepted,
            dtmf_payload_type=event.payload_type if event else None,
            dtmf_events=event.events if event else frozenset())


def commit_audio_session_update(
    session: Any,
    negotiated: Any,
    *,
    dtmf_payload_type: int | None,
    dtmf_events: Collection[int],
) -> None:
    """Apply one committed audio contract, then wake its browser owner."""

    session.send_format = negotiated.send_format
    session.recv_format = negotiated.recv_format
    session.recv_formats = getattr(negotiated, "recv_formats", ())
    session.send_formats = getattr(negotiated, "send_formats", ())
    session.match_received_codec = getattr(negotiated, "match_received_codec", False)
    session.remote_rtp_host = negotiated.remote_rtp_host
    session.remote_rtp_port = int(negotiated.remote_rtp_port)
    session.remote_audio_rtcp_host = getattr(negotiated, "remote_audio_rtcp_host", "")
    session.remote_audio_rtcp_port = int(getattr(negotiated, "remote_audio_rtcp_port", 0))
    session.audio_rtcp_allowed = negotiated.audio_rtcp_allowed
    session.audio_rtcp_min_interval = negotiated.audio_rtcp_min_interval
    session.local_audio_direction = negotiated.local_audio_direction
    session.remote_audio_connection_held = bool(
        negotiated.remote_audio_connection_held
    )
    session.dtmf_payload_type = dtmf_payload_type
    recv_dtmf = getattr(negotiated, "recv_dtmf_format", None)
    session.dtmf_clock_rate = (recv_dtmf.sample_rate if recv_dtmf is not None
                               else getattr(negotiated, "dtmf_clock_rate", 8000))
    session.dtmf_events = frozenset(dtmf_events)
    session.recv_dtmf_formats = tuple(getattr(negotiated, "recv_dtmf_formats", ()))
    session.send_dtmf_formats = tuple(getattr(negotiated, "send_dtmf_formats", ()))
    # SipInvite exposes the negotiated value; SipDialog stores its directional
    # projection. Publish TX with RX in this same session-owned generation.
    send_dtmf = getattr(negotiated, "send_dtmf_format", None)
    session.send_dtmf_payload_type = (send_dtmf.payload_type if send_dtmf is not None
                                    else getattr(negotiated, "send_dtmf_payload_type", None))
    session.send_dtmf_clock_rate = (send_dtmf.sample_rate if send_dtmf is not None
                                  else getattr(negotiated, "send_dtmf_clock_rate", None) or 8000)
    session.send_dtmf_events = (send_dtmf.events if send_dtmf is not None
                              else frozenset(getattr(negotiated, "send_dtmf_events", None) or ()))
    session.media_generation += 1
    session.update_event.set()


def commit_video_session_update(
    session: Any,
    negotiated: Any,
    *,
    local_direction: str,
) -> None:
    """Apply one committed video contract, then wake its browser owner."""

    video_format = negotiated.video_format
    if video_format is None:
        raise ValueError("committed video update has no video format")
    for key, value in video_session_contract_fields(negotiated, local_direction=local_direction).items():
        setattr(session, key, value)
    session.removed = False
    stream = getattr(session, "media_stream", None)
    if stream is not None:
        from ...core.media.rtp_peer import VideoRtpPeer

        state = stream.video_leg()
        peer = VideoRtpPeer(session.remote_rtp_host, session.remote_rtp_port,
            session.remote_rtcp_port, negotiated.send_video_format,
            local_video_format=negotiated.recv_video_format, recv_formats=session.recv_video_formats,
            send_formats=session.send_video_formats,
            rtcp_host=session.remote_rtcp_host,
            signaling_host=session.signaling_host, connection_held=session.remote_connection_held)
        state.accept(state.retained_peer(peer))
    session.media_generation += 1
    session.update_event.set()


def video_session_contract_fields(negotiated, *, local_direction):
    """Immutable input for a staged browser video worker revision."""
    return {
        "remote_rtp_host": negotiated.remote_video_rtp_host,
        "remote_rtp_port": int(negotiated.remote_video_rtp_port),
        "remote_rtcp_host": negotiated.remote_video_rtcp_host or negotiated.remote_video_rtp_host,
        "remote_rtcp_port": int(negotiated.remote_video_rtcp_port or int(negotiated.remote_video_rtp_port) + 1),
        "remote_rtcp_mux": bool(negotiated.remote_video_rtcp_mux),
        "remote_video_payload_types": tuple(negotiated.remote_video_payload_types),
        "video_format": negotiated.video_format,
        "local_video_format": negotiated.recv_video_format,
        "recv_video_formats": tuple(getattr(negotiated, "recv_video_formats", ())),
        "send_video_formats": tuple(getattr(negotiated, "send_video_formats", ())),
        "active_receive_format": None,
        "local_direction": local_direction,
        "remote_connection_held": bool(negotiated.remote_video_connection_held),
        "signaling_host": str(getattr(negotiated, "signaling_host", "")
            or getattr(negotiated, "source_host", "") or negotiated.remote_video_rtp_host),
    }
