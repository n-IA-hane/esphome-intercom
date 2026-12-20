# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Initial video directions while the calling SIP phone is being answered."""

from dataclasses import dataclass, replace

from ...core.sdp_types import RtpVideoFormat
from ...core.sdp_video import video_offer_formats_for_target_codec
from ...pbx.call.media_capabilities import SourceMediaCapabilities


@dataclass(frozen=True, slots=True)
class CallbackVideoOffer:
    direction: str

    def formats(
        self,
        *,
        target_codec: str | None,
        enable_transcoding: bool,
        prefer_constrained_baseline: bool | None = None,
    ) -> tuple[RtpVideoFormat, ...]:
        return tuple(replace(fmt, direction=self.direction)
                     for fmt in video_offer_formats_for_target_codec(target_codec))


def callback_capabilities(*, send: bool, receive: bool) -> SourceMediaCapabilities:
    # HA's send/receive intent is relative to the calling phone. The first
    # INVITE travels in the opposite direction, from the PBX to that phone.
    if send and receive:
        direction = "sendrecv"
    elif send:
        direction = "recvonly"
    elif receive:
        direction = "sendonly"
    else:
        direction = "inactive"
    return SourceMediaCapabilities((), (), video_offer=CallbackVideoOffer(direction))
