# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Pure ownership helpers for media reservations and reserved sockets."""

from __future__ import annotations

from typing import Any


def promote_video_media_reservation(item: Any, stream: Any) -> bool:
    """Consume staging handles after their exact stream has a permanent owner.

    Descriptor changes share the outer publication journal. Releasing the
    captured allocation is irreversible, so it happens only after that journal
    commits; a later descriptor's allocation is never looked up by the callback.
    """
    if not isinstance(item, dict) or stream is None or item.get("video_stream") is not stream:
        return False
    from ..transactions import after_commit, on_rollback

    keys = ("video_rtp_reservation", "video_rtp_socket", "video_rtcp_socket")
    saved = {key: item[key] for key in keys if key in item}
    if not saved:
        return False
    for key, name in (("video_rtp_socket", "rtp_socket"), ("video_rtcp_socket", "rtcp_socket")):
        handle = saved.get(key)
        if handle is not None and handle is not getattr(stream, name, None):
            raise RuntimeError("The staged video handles do not belong to the permanent stream")
    on_rollback(lambda: item.update(saved))
    for key in saved:
        item.pop(key)
    reservation = saved.get("video_rtp_reservation")
    if reservation is not None:
        after_commit(reservation.release)
    return True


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
