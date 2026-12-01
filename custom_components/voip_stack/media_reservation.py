"""Pure ownership helpers for media reservations and reserved sockets."""

from __future__ import annotations

from typing import Any


def release_video_media_reservation(item: Any) -> None:
    """Release only video resources stored in runtime dict metadata."""

    if not isinstance(item, dict):
        return
    stream = item.get("video_stream")
    for key, name in (("video_rtp_socket", "rtp_socket"), ("video_rtcp_socket", "rtcp_socket")):
        video_socket = item.pop(key, None)
        # A published signaling leg owns these descriptors until its end.
        # Descriptor retirement merely removes a consumer's borrowed handles.
        if (video_socket is not None and hasattr(video_socket, "close")
                and (stream is None or video_socket is not getattr(stream, name, None))):
            video_socket.close()
    reservation = item.pop("video_rtp_reservation", None)
    if reservation is not None and hasattr(reservation, "release"):
        reservation.release()


def release_media_reservation(item: Any) -> None:
    """Release all owned RTP resources stored in runtime dict metadata."""

    if not isinstance(item, dict):
        return
    release_video_media_reservation(item)
    reservation = item.pop("rtp_reservation", None)
    if reservation is not None and hasattr(reservation, "release"):
        reservation.release()
