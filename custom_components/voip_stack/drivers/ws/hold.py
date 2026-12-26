# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Commit native frame directions without inventing RTP or a remote keypad."""

from __future__ import annotations

from dataclasses import dataclass

from .frame_ports import document_audio_port, document_video_port


from .frame_audio_port import FrameAudioPort
from .frame_video_port import FrameVideoPort
from ...pbx.call.leg_driver import LegDriver
from ...pbx.call.media import AcceptedLegMedia, AcceptedMediaFlow, MediaDirection
from ...pbx.call.media_receipt import HoldReceipt
from ...pbx.hold import adopt_installed_media
from ...pbx.call.operations import OperationRevoked


@dataclass(frozen=True, slots=True)
class DocumentHold:
    """Directions to restore on this participant after a successful hold."""

    audio: str
    video: str
    peer_directions: tuple[str, str] | None


def _opposite(direction: MediaDirection) -> MediaDirection:
    if direction is MediaDirection.SEND:
        return MediaDirection.RECEIVE
    if direction is MediaDirection.RECEIVE:
        return MediaDirection.SEND
    return direction


class _InstalledDocumentMedia:
    """Exact already-admitted native ports; their lease remains independent."""

    def __init__(self, audio: FrameAudioPort, video: FrameVideoPort | None,
                 hold_requested: bool | None) -> None:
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
            local_hold_requested=hold_requested,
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


def adopt_document_media(driver: LegDriver, *, hold_requested: bool | None = None) -> HoldReceipt:
    """Commit native port facts within the current descriptor transaction."""
    driver.require_current()
    audio, video = document_audio_port(driver.leg), document_video_port(driver.leg)
    if not isinstance(audio, FrameAudioPort):
        raise ValueError("The document has no permanent native audio port")
    if video is not None and not isinstance(video, FrameVideoPort):
        raise ValueError("The document has an incompatible native video port")
    if hold_requested is None and getattr(driver, "local_hold", None) is not None:
        hold_requested = True
    return adopt_installed_media(driver, _InstalledDocumentMedia(audio, video, hold_requested))


def _document_pair(session, endpoint_id):
    """Only a live, established two-party conversation can be held from a document."""
    from .participants import find_document_participant
    from .web_participation_driver import WebLegDriver
    from ...pbx.call.phases import LegPhase

    if session is None or not session.live or session.state not in {"in_call", "held"}:
        return None
    if session.control.application is not None:
        return None
    try:
        leg = find_document_participant(session, endpoint_id)
    except RuntimeError:
        return None
    if leg is None or not isinstance(leg.driver, WebLegDriver) or not leg.driver.current():
        return None
    live = [item for item in session.legs.values()
            if item.phase in {LegPhase.ANSWERED, LegPhase.HELD} and item.driver is not None]
    if len(live) != 2 or all(item is not leg for item in live):
        return None
    peer = next(item for item in live if item is not leg)
    if not peer.driver.current() or (document_audio_port(peer) is None
            and (peer.media is None or peer.media.audio is None)):
        return None
    return leg, peer


def _peer_holds_document(peer):
    from .web_participation_driver import WebLegDriver

    return isinstance(peer.driver, WebLegDriver) and peer.driver.local_hold is not None


def hold_participants(session, endpoint_id):
    """Only the initiating document may release its own hold."""
    pair = _document_pair(session, endpoint_id)
    return pair if pair is not None and not _peer_holds_document(pair[1]) else None


def document_hold_actions(session, endpoint_id):
    pair = _document_pair(session, endpoint_id)
    peer_hold = pair is not None and _peer_holds_document(pair[1])
    held = pair is not None and not peer_hold and pair[0].driver.local_hold is not None
    remote_held = peer_hold or bool(pair is not None and pair[1].accepted_media is not None
                                   and pair[1].accepted_media.remotely_held)
    return {"can_hold": pair is not None and not held and not remote_held,
            "can_resume": held, "local_held": held, "remote_held": remote_held and not held}


def commit_document_hold(leg, directions: DocumentHold | None, *, camera_allowed: bool) -> None:
    """Suspend native streams while retaining both attachments and document grants."""
    audio = document_audio_port(leg)
    video = document_video_port(leg)
    previous = leg.driver.local_hold
    if audio is not None:
        audio.set_hold_direction("inactive" if directions is not None else previous.audio)
    if video is not None:
        restored = "inactive" if directions is not None else previous.video
        if not camera_allowed:
            restored = {"sendrecv": "recvonly", "sendonly": "inactive"}.get(restored, restored)
        video.configure(restored)
    leg.driver.local_hold = directions
    if audio is not None:
        adopt_document_media(leg.driver, hold_requested=directions is not None)
    if video is not None and directions is None:
        if video.document_can_send:
            video.notify({"type": "force_key_frame", "feedback": "document"})
        if video.document_can_receive and video.document is not None:
            video.document.request_key_frame()
