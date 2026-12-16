# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate a complete accepted SIP contract into the common hold owner."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import TypeVar

from .audio_media_leg import AudioAttachment, AudioMediaLeg
from ...core.audio_pcm import PcmFrameConverter
from ...core.sdp import local_direction_for_remote
from ...core.sip_dialog import AcceptedMediaSuperseded
from ...core.transactions import after_commit
from ...pbx.call.leg_driver import LegDriver
from ...core.media.audio_contract import LocalAudioContract
from .audio_contract import audio_contract_from_negotiated
from ...pbx.call.media import AcceptedLegMedia, AcceptedMediaFlow, MediaDirection
from ...pbx.call.media_receipt import HoldReceipt
from ...pbx.hold import PreparedHold, adopt_installed_media, commit_hold_updates
from ...pbx.call.operations import OperationRevoked
from ...core.media.rtp_audio_receiver import RtpAudioReceiver
from .sip_client_types import SipDialog
from .sip_server_state import SipInvite


T = TypeVar("T")
SipMediaContract = SipDialog | SipInvite


def accepted_leg_media(contract: SipMediaContract) -> AcceptedLegMedia:
    """Translate both directions; do not infer local intention from an answer."""
    audio = AcceptedMediaFlow(
        MediaDirection(contract.local_audio_direction),
        MediaDirection(contract.remote_audio_direction),
        contract.remote_audio_connection_held,
    )
    video = None
    if contract.video_format is not None:
        local = (
            contract.local_video_direction
            if isinstance(contract, SipDialog)
            else local_direction_for_remote(contract.video_format.direction)
        )
        video = AcceptedMediaFlow(
            MediaDirection(local),
            MediaDirection(contract.video_format.direction),
            contract.remote_video_connection_held,
        )
    return AcceptedLegMedia(
        audio,
        video,
        audio_send_format=contract.send_format.wire_token(),
        audio_receive_format=contract.recv_format.wire_token(),
        video_send_format=(contract.send_video_format.wire_token()
            if contract.send_video_format is not None else ""),
        video_receive_format=(contract.recv_video_format.wire_token()
            if contract.recv_video_format is not None else ""),
        codec_details=tuple(str(value) for value in (
            contract.send_format, contract.recv_format,
            contract.send_video_format, contract.recv_video_format,
        )),
    )


class _SipMediaRevision:
    """Prepared codec work and exact physical identity; no PBX policy."""

    def __init__(
        self,
        audio: AudioMediaLeg,
        contract: SipMediaContract,
        *,
        reversible: bool,
    ) -> None:
        self.accepted = accepted_leg_media(contract)
        self.prepared = audio.prepare_media_update(contract, reversible=reversible,
            defer_retirement=True)

    @property
    def applied_current(self) -> bool:
        """Recognize this exact codec contract after its synchronous cutover."""
        prepared = self.prepared
        return (
            prepared.applied
            and not prepared.leg.closed
            and prepared.leg.contract is prepared.contract
            and prepared.leg.media_generation == prepared.generation + 1
        )

    def validate(self) -> None:
        """Delegate codec, attachment and permanent socket identity validation."""
        self.prepared.validate()

    def discard(self) -> None:
        """Release only unused codec staging; never revert an accepted answer."""
        self.prepared.discard()

    async def retire(self) -> None:
        """Drain this revision's predecessor codecs once the new facts commit."""
        self.prepared.retire()


class _InstalledSipMedia:
    """A complete contract already installed by initial media admission."""

    def __init__(self, audio: AudioMediaLeg, contract: SipMediaContract) -> None:
        self.audio = audio
        self.contract = audio.contract
        self.generation = audio.media_generation
        self.accepted = accepted_leg_media(contract)
        if self.contract != audio_contract_from_negotiated(contract):
            raise ValueError("The initial SIP facts differ from the installed audio contract")

    @property
    def applied_current(self) -> bool:
        """Capture the first physical revision without fabricating an update."""
        return (
            not self.audio.closed
            and self.audio.contract is self.contract
            and self.audio.media_generation == self.generation
        )

    def validate(self) -> None:
        """An initial publication cannot borrow a replacement's codec owner."""
        if not self.applied_current:
            raise OperationRevoked("The initially accepted SIP media changed")

    def discard(self) -> None:
        """The permanent participant, not this observation, owns initial media."""

    async def retire(self) -> None:
        """Initial media has no predecessor resource to drain."""


def adopt_sip_media(driver: LegDriver, contract: SipMediaContract) -> HoldReceipt:
    """Publish initial accepted directions after the exact audio exists."""
    driver.require_current()
    media = driver.leg.media
    if media is None or not isinstance(media.audio, AudioMediaLeg):
        raise ValueError("Accepted SIP media requires its permanent audio owner")
    return adopt_installed_media(driver, _InstalledSipMedia(media.audio, contract))


class PreparedSipHold:
    """Technical audio preparation under one admitted common hold operation."""

    def __init__(
        self,
        driver: LegDriver,
        audio: AudioMediaLeg,
        contract: SipMediaContract,
        *,
        reversible: bool = False,
    ) -> None:
        if driver.leg.media is None or driver.leg.media.audio is not audio:
            raise RuntimeError("The SIP audio does not belong to this permanent driver")
        revision: _SipMediaRevision | None = None

        def prepare() -> _SipMediaRevision:
            nonlocal revision
            revision = _SipMediaRevision(audio, contract, reversible=reversible)
            return revision

        self.operation = PreparedHold(driver, prepare)
        assert revision is not None
        self.revision = revision

    @property
    def leg(self) -> AudioMediaLeg:
        """Expose the exact technical audio owner to connection preparation."""
        return self.revision.prepared.leg

    @property
    def contract(self) -> LocalAudioContract:
        """Retain every accepted audio field, including codec, target and DTMF."""
        return self.revision.prepared.contract

    @property
    def receiver(self) -> RtpAudioReceiver:
        """Expose the prepared receiver to a consumer's converter staging."""
        return self.revision.prepared.receiver

    @property
    def applied(self) -> bool:
        """Report physical application separately from the committed receipt."""
        return self.operation.applied

    @property
    def reversible(self) -> bool:
        """Distinguish an untransmitted proposal from an accepted SIP answer."""
        return self.revision.prepared.reversible

    def validate(self) -> None:
        """Check both common authority and the captured technical preparation."""
        self.operation.validate()

    def publish_attachment(
        self,
        attachment: AudioAttachment | None,
        converter: PcmFrameConverter | None,
    ) -> None:
        """Apply this audio contract together with a prepared consumer token."""
        self.operation.apply(
            lambda: self.revision.prepared.publish_attachment(attachment, converter)
        )

    def commit(self, *, notify: bool = True) -> None:
        """Apply full physical audio while retaining the accepted commit receipt."""
        self.operation.apply(lambda: self.revision.prepared.commit(notify=False))
        if notify:
            self.finish()

    def finish(self) -> None:
        """Mark the prepared audio attachment complete before fact publication."""
        self.operation.finish()

    def guarded(self, publish: Callable[[], Awaitable[T]]) -> Callable[[], Awaitable[T]]:
        """Use the permanent DTMF lock, then recheck the common operation."""
        async def commit_guarded() -> T:
            self.validate()
            return await publish()

        return self.revision.prepared.guarded(commit_guarded)

    def discard(self) -> None:
        """Withdraw only this preparation and preserve any committed successor."""
        self.operation.withdraw()

    def commit_accepted(
        self,
        actual: SipMediaContract,
        *,
        publish: Callable[[], None] | None = None,
    ) -> None:
        """Commit the exact answer after the signaling owner has installed it."""
        commit_sip_hold_updates(((self, actual),), publish=publish)

    def accept_description(self, actual: SipMediaContract) -> None:
        """Match the complete installed answer to this applied audio contract."""
        if self.contract != audio_contract_from_negotiated(actual):
            raise RuntimeError("The applied audio differs from the complete accepted answer")
        self.revision.accepted = accepted_leg_media(actual)

    async def retire(self) -> None:
        """Join the common operation's exact predecessor drain."""
        await self.operation.retire()


def commit_sip_hold_updates(
    updates: Iterable[tuple[PreparedSipHold, SipMediaContract]],
    *,
    publish: Callable[[], None] | None = None,
) -> tuple[HoldReceipt, ...]:
    """Translate coordinated actual answers into one common fact commit."""
    captured = tuple(updates)
    for update, actual in captured:
        update.accept_description(actual)
    try:
        receipts = commit_hold_updates(
            (update.operation for update, _actual in captured), publish=publish
        )
    except OperationRevoked as error:
        raise AcceptedMediaSuperseded(str(error)) from error
    # Listeners must see a coordinated audio/video revision before its caller
    # can attach a new listener or promote early media. An outer transaction
    # can still roll back this publication, so defer to its commit boundary.
    for update, _actual in captured:
        after_commit(update.revision.prepared.finish)
    return receipts
