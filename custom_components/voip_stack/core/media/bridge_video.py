# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Plan directional video offers from exact accepted formats and codec capabilities."""

from __future__ import annotations

from dataclasses import dataclass, replace

from .. import sdp
from .video_conversion import video_transcode_supported


@dataclass(frozen=True, slots=True)
class VideoBridgeAnswer:
    """Video contract that can be committed to the inbound answer."""

    video_format: sdp.RtpVideoFormat
    direction: str


@dataclass(frozen=True, slots=True)
class RetainedVideoOffer:
    """Immutable encoded constraints; planning has no signaling or media I/O."""

    send: sdp.RtpVideoFormat
    receive: sdp.RtpVideoFormat
    direction: str

    def formats(
        self,
        *,
        target_codec: str | None,
        enable_transcoding: bool,
        prefer_constrained_baseline: bool | None = None,
    ) -> tuple[sdp.RtpVideoFormat, ...]:
        """Use the common retained-source planner with both exact directions."""
        return video_bridge_offer_formats(
            replace(self.send, direction=self.direction),
            source_receive=replace(self.receive, direction=self.direction),
            enable_transcoding=enable_transcoding,
            target_codec=target_codec,
            prefer_constrained_baseline=prefer_constrained_baseline,
        )


def video_bridge_offer_formats(
    source_send: sdp.RtpVideoFormat,
    *,
    source_receive: sdp.RtpVideoFormat | None = None,
    enable_transcoding: bool,
    target_codec: str | None = None,
    prefer_constrained_baseline: bool | None = None,
) -> tuple[sdp.RtpVideoFormat, ...]:
    """Offer what the source can receive, with bounded transcoding fallbacks."""

    source = source_receive or source_send
    # This offer's receive recommendation constrains the opposite camera.
    # The original receiver is source_send, independently of local caller RX.
    source = replace(source, max_framerate=source_send.max_framerate)
    if source.encoding == "JPEG" and source.image_attributes is not None:
        attributes = source.image_attributes
        if attributes.send is None and attributes.recv is None:
            source = replace(source, image_attributes=(
                sdp.ANY_IMAGE_ATTRIBUTES if enable_transcoding else None))
    if target_codec == "":
        return ()

    if not enable_transcoding:
        if source_send.encoding != source.encoding:
            return ()
        return (source,)
    normalized_target = str(target_codec or "").strip().upper()
    if normalized_target in {"H264", "JPEG"}:
        target_profile = "RTP/AVP"
        if normalized_target == source.encoding:
            original = replace(source, transport_profile=target_profile, rtcp_feedback=())
            if prefer_constrained_baseline is not None and normalized_target == "H264":
                return _h264_offer_formats(original, prefer_constrained_baseline)
            return (original,)
        candidate = sdp.video_offer_formats_for_target_codec(normalized_target)[0]
        return (
            replace(
                candidate,
                direction=source.direction,
                transport_profile=target_profile,
                rtcp_feedback=(),
                max_framerate=source.max_framerate,
            ),
        )

    return _with_fallbacks(
        source, (sdp.CONSTRAINED_BASELINE_H264_FORMAT, sdp.DEFAULT_VIDEO_FORMATS[3])
    )


def _h264_offer_formats(source: sdp.RtpVideoFormat, prefer_conversion: bool) -> tuple[sdp.RtpVideoFormat, ...]:
    """Keep the original payload available to receivers that accept Baseline."""
    candidate = sdp.CONSTRAINED_BASELINE_H264_FORMAT
    if (
        source.direction != "sendonly"
        or source.packetization_mode != 1
        or sdp.h264_subprofile(source.profile_level_id) != "baseline"
        or not video_transcode_supported(source, candidate)
    ):
        return (source,)

    # Some receivers select the first mode-1 payload before checking the
    # subprofile. Give the converted stream its own PT ahead of the original.
    original, converted = _with_fallbacks(source, (candidate,))
    return (converted, original) if prefer_conversion else (original, converted)


def _with_fallbacks(
    source: sdp.RtpVideoFormat, candidates: tuple[sdp.RtpVideoFormat, ...]
) -> tuple[sdp.RtpVideoFormat, ...]:
    formats = [source]
    used_payloads = {int(source.payload_type)}
    for candidate in candidates:
        if candidate.encoding == source.encoding and (
            candidate.encoding != "H264"
            or candidate.profile_level_id == source.profile_level_id
        ):
            continue
        payload_type = int(candidate.payload_type)
        if payload_type in used_payloads:
            payload_type = next(
                item for item in range(96, 128) if item not in used_payloads
            )
        used_payloads.add(payload_type)
        formats.append(
            replace(
                candidate,
                payload_type=payload_type,
                direction=source.direction,
                transport_profile=source.transport_profile,
                rtcp_feedback=(
                    candidate.rtcp_feedback
                    if source.transport_profile == "RTP/AVPF"
                    else ()
                ),
                max_framerate=source.max_framerate,
            )
        )
    return tuple(formats)


def video_pair_passthrough_compatible(
    left_recv: sdp.RtpVideoFormat | None, right_send: sdp.RtpVideoFormat | None,
    right_recv: sdp.RtpVideoFormat | None, left_send: sdp.RtpVideoFormat | None,
) -> bool:
    """Require compatible wire formats for each direction of the bridge."""
    return (
        sdp.video_formats_passthrough_compatible(left_recv, right_send)
        and sdp.video_formats_passthrough_compatible(right_recv, left_send)
    )
