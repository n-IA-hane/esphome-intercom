# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Commit native frame directions without inventing RTP or a remote keypad."""

from __future__ import annotations

from .frame_ports import document_audio_port, document_video_port


from .frame_audio_port import FrameAudioPort
from .frame_video_port import FrameVideoPort
from ...pbx.call.leg_driver import LegDriver
from ...pbx.call.media import AcceptedLegMedia, AcceptedMediaFlow, MediaDirection
from ...pbx.call.media_receipt import HoldReceipt
from ...pbx.hold import adopt_installed_media
from ...pbx.call.operations import OperationRevoked


def _opposite(direction: MediaDirection) -> MediaDirection:
    if direction is MediaDirection.SEND:
        return MediaDirection.RECEIVE
    if direction is MediaDirection.RECEIVE:
        return MediaDirection.SEND
    return direction


class _InstalledDocumentMedia:
    """Exact already-admitted native ports; their lease remains independent."""

    def __init__(self, audio: FrameAudioPort, video: FrameVideoPort | None) -> None:
        self.audio = audio
        self.video = video
        self.audio_revision = (
            audio.media_generation, audio.direction, audio.input_format, audio.output_format
        )
        self.video_revision = (
            (video.media_generation, video.direction, video.input_format, video.output_format)
            if video is not None else None
        )
        remote_video = MediaDirection(video.direction) if video is not None else None
        self.accepted = AcceptedLegMedia(
            AcceptedMediaFlow(
                MediaDirection(audio.direction), MediaDirection(audio.document_direction)
            ),
            AcceptedMediaFlow(_opposite(remote_video), remote_video)
            if remote_video is not None else None,
            audio_send_format=audio.output_format.wire_token(),
            audio_receive_format=audio.input_format.wire_token(),
            video_send_format=video.output_format.wire_token() if video is not None else "",
            video_receive_format=video.input_format.wire_token() if video is not None else "",
            codec_details=tuple(str(value) for value in (
                audio.output_format, audio.input_format,
                video.output_format if video is not None else None,
                video.input_format if video is not None else None,
            )),
        )

    @property
    def applied_current(self) -> bool:
        """A later configure or replacement cannot renew this observation."""
        audio, video = self.audio, self.video
        return (
            not audio.closed
            and not audio.quiesced
            and self.audio_revision == (
                audio.media_generation, audio.direction, audio.input_format, audio.output_format
            )
            and (video is None or (
                not video.closed
                and not video.quiesced
                and self.video_revision == (
                    video.media_generation, video.direction,
                    video.input_format, video.output_format,
                )
            ))
        )

    def validate(self) -> None:
        """Verify the native contract before the common synchronous commit."""
        if not self.applied_current:
            raise OperationRevoked("The accepted document frame contract changed")

    def discard(self) -> None:
        """The permanent participant retains its exact frame ports."""

    async def retire(self) -> None:
        """An installed frame contract does not create codec predecessors."""


def adopt_document_media(driver: LegDriver) -> HoldReceipt:
    """Commit native port facts within the current descriptor transaction."""
    driver.require_current()
    audio, video = document_audio_port(driver.leg), document_video_port(driver.leg)
    if not isinstance(audio, FrameAudioPort):
        raise ValueError("The document has no permanent native audio port")
    if video is not None and not isinstance(video, FrameVideoPort):
        raise ValueError("The document has an incompatible native video port")
    return adopt_installed_media(driver, _InstalledDocumentMedia(audio, video))
