# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read-only public state of one accepted and applied video connection."""

from dataclasses import dataclass

from ...core import sdp


@dataclass(frozen=True, slots=True)
class BridgeVideoState:
    """Keep accepted stream capability separate from an available direction.

    No camera permission is inferred here. The media owner has already
    applied the permitted directions; this value only describes that result.
    """

    negotiated: bool
    source_to_destination: bool
    destination_to_source: bool
    failure_reason: str = ""

    @property
    def active(self) -> bool:
        return self.source_to_destination or self.destination_to_source

    @property
    def projection(self) -> dict:
        reason = self.failure_reason
        status = ("degraded" if reason and (self.negotiated or reason == "local_video_resources_unavailable")
            else "rejected" if reason else "active" if self.active else "inactive")
        return {"video_active": self.active, "video_negotiated": self.negotiated,
            "video_status": status, "video_failure_reason": reason}


def committed_bridge_video_state(video, *, source_video, destination_video,
                                  failure_reason="") -> BridgeVideoState:
    """Project selected leg contracts and the current applied connection.

    Retaining an allocated relay or a configured codec is insufficient. An
    inactive accepted m-line still has a negotiated stream, and a clean
    refusal can leave both wire contracts intact while the local connection
    is unavailable. A receive-only connection remains active with camera off.
    """
    negotiated = source_video is not None and destination_video is not None
    if not negotiated or video is None or getattr(video, "_stop_requested", False):
        return BridgeVideoState(negotiated, False, False, failure_reason)
    attachments = getattr(video, "_attachments", None)
    if (not getattr(video, "started", True)
            or attachments is not None and (len(attachments) != 2
                or not all(item.current for item in attachments.values()))):
        return BridgeVideoState(negotiated, False, False, failure_reason)
    source, destination = video.left, video.right

    def flows(sender, receiver):
        return bool(sdp.remote_can_send(sender.video_format)
            and sdp.remote_can_receive(receiver.video_format,
                connection_held=receiver.connection_held))

    return BridgeVideoState(negotiated, flows(source, destination),
        flows(destination, source), failure_reason)
