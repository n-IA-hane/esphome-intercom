# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""The permanent SIP participants and attachment captured for a video re-INVITE."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .relay_codecs import RelayVideoCodecs
    from ...pbx.call.session import CallLeg, CallSession
    from ...pbx.runtime.registry import CallRegistry
    from .audio_media_leg import AudioMediaLeg
    from .sip_client import SipCallClient
    from .sip_client_types import SipDialog
    from .sip_endpoint import PreparedEndpointVideoReinvite
    from .sip_server_state import SipInvite
    from .sip_rtp_bridge import SipRtpRelay
    from .sip_video_relay import SipVideoRtpRelay
    from .sip_participation_driver import SipLegDriver
    from ...pbx.call.leg_driver import LegDriver


@dataclass(frozen=True, slots=True, kw_only=True)
class VideoBridgeBinding:
    registry: CallRegistry
    session: CallSession
    relay: SipRtpRelay
    generation: int
    source_driver: SipLegDriver
    destination_driver: LegDriver
    destination_leg: CallLeg
    source_audio: AudioMediaLeg
    destination_audio: AudioMediaLeg
    source_side: str
    destination_side: str
    destination_client: SipCallClient | None
    current_dialog: Callable[[], SipDialog | SipInvite | None]
    owns: Callable[[], bool]
    validate_source: Callable[[], bool | None] | None
    reserve_video: Callable[[str], SipVideoRtpRelay]
    codecs: RelayVideoCodecs | None
    previous_dialog: SipDialog | SipInvite
    offer_peer: Callable[..., Awaitable[PreparedEndpointVideoReinvite | None]]
    video_enabled: bool
    transcoding_enabled: bool
