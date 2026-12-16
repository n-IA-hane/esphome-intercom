# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Operations supplied to a permanent SIP leg by its embedding runtime."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .audio_media_leg import AudioMediaLeg
    from .inbound_answer import RuntimeFinalSender
    from ...core.media.application_source import ApplicationCallSource
    from ...pbx.call.application import ApplicationMedia, PreparedApplication
    from ...pbx.call.termination import TerminationIntent
    from ...pbx.call.session import CallLeg
    from .sip_client_types import SipDialog
    from .sip_endpoint import SipEndpointManager
    from .sip_listener import SipUdpEndpoint
    from .sip_server_state import SipInvite


class SipMediaEndpoint[Contract: SipInvite | ApplicationCallSource | SipDialog = SipInvite | ApplicationCallSource](Protocol):
    """The current audio port and accepted source of one permanent SIP participation."""

    session_call_id: str
    owner_leg_id: str
    audio_leg: AudioMediaLeg
    invite: Contract
    initial_offer: bool

    async def prepare_application(
        self, on_complete: Callable[[TerminationIntent], Awaitable[None] | None], *,
        validate_source: Callable[[], object] | None = None, caller: str | None = None,
    ) -> PreparedApplication[ApplicationMedia]: ...


class CreateMediaEndpoint(Protocol):
    def __call__[Contract: (ApplicationCallSource, SipDialog)](
        self, call_id: str, leg_id: str, audio: AudioMediaLeg, contract: Contract, /
    ) -> SipMediaEndpoint[Contract]: ...


class AcquireIncomingEndpoint(Protocol):
    def __call__(
        self, call_id: str, contract: SipInvite, /, *,
        already_answered: bool, source_leg_id: str,
    ) -> Awaitable[SipMediaEndpoint]: ...


class SourceVideoDirection(Protocol):
    def __call__(
        self, invite: SipInvite | ApplicationCallSource, /, *, call_id: str, source_leg: CallLeg,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class SipLegPorts:
    """Current signaling owners and media adapters for this installation."""

    servers: Callable[[], Sequence[SipEndpointManager | SipUdpEndpoint]]
    send_response: RuntimeFinalSender
    create_media_endpoint: CreateMediaEndpoint
    acquire_incoming: AcquireIncomingEndpoint
    video_direction: SourceVideoDirection
    request_keyframe: Callable[[str], Awaitable[bool]]
