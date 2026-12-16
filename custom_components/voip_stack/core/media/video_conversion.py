# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Supported RTP video codec conversions and negotiated JPEG geometry."""

from .. import sdp
from ..sdp import RtpVideoFormat


FFMPEG_INPUT_ENCODINGS = frozenset(
    {"H263", "H263P", "H264", "H265", "JPEG", "VP8", "VP9", "AV1"}
)
_FFMPEG_OUTPUT_ENCODINGS = frozenset({"H264", "JPEG", "VP8"})


class VideoTranscoderError(RuntimeError):
    """The optional video transcoder could not be started or used."""


def video_transcode_supported(
    input_format: RtpVideoFormat,
    output_format: RtpVideoFormat,
) -> bool:
    """Return whether the bounded FFmpeg bridge can convert one RTP stream."""

    input_encoding = str(input_format.encoding or "").upper()
    output_encoding = str(output_format.encoding or "").upper()
    return bool(
        input_encoding in FFMPEG_INPUT_ENCODINGS
        and output_encoding in _FFMPEG_OUTPUT_ENCODINGS
        and int(input_format.clock_rate) == 90000
        and int(output_format.clock_rate) == 90000
        and (
            output_encoding != "H264"
            or int(output_format.packetization_mode) == 1
        )
    )


def jpeg_size_transcode_required(source: RtpVideoFormat | None, destination: RtpVideoFormat | None,
                                 *, dimensions: tuple[int, int] | None = None) -> bool:
    """Compare admitted frame geometry, or initial SDP hints, with the receiver.

    Actual RTP dimensions override source hints. An unconstrained receiver
    needs no resize; absent source hints alone never start a converter.
    """
    if source is None or destination is None or source.encoding != "JPEG" or destination.encoding != "JPEG":
        return False
    receiving = destination.image_attributes.recv if destination.image_attributes is not None else None
    if receiving is None or receiving.wildcard:
        return False
    if dimensions is not None:
        plan = sdp.jpeg_image_plan(destination, *dimensions)
        if plan is None:
            raise VideoTranscoderError("JPEG receiver has no usable image size")
        return (plan.width, plan.height) != dimensions
    incoming = source.image_attributes.recv if source.image_attributes is not None else None
    if incoming is None or incoming.wildcard:
        return False
    for alternative in incoming.sets:
        width, height = alternative.x.maximum, alternative.y.maximum
        plan = sdp.jpeg_image_plan(destination, width, height)
        if plan is None:
            raise VideoTranscoderError("JPEG receiver has no usable image size")
        if (plan.width, plan.height) != (width, height):
            return True
    return False
