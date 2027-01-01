# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate contact-specific compatibility into neutral media policy."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING
from dataclasses import dataclass, replace

from ...core.codec_capabilities import supports_dahua_pcm
from ...core.media.capability import AnswerOrder, MediaCompatibility
from ...core.sip_contacts import ContactMedia


if TYPE_CHECKING:
    from .peer import Peer
    from .roster import RosterEntry


def legacy_pcm_compatibility(enabled: bool) -> MediaCompatibility:
    """Preserve the existing opt-in PCM/16000 little-endian wire contract."""
    return (MediaCompatibility(
        optional_mappings=(("PCM", 16000, 1),),
        payload_preferences=((("PCM", 16000, 1), 97),),
        answer_order=AnswerOrder.PEER_IF_UNCONFIGURED,
    ) if enabled else MediaCompatibility())


@dataclass(frozen=True, slots=True)
class PeerMediaProfile:
    is_dahua: bool
    include_dahua_pcm: bool
    explicit_dahua: bool
    match_received_codec: bool = False

    @property
    def audio_compatibility(self) -> MediaCompatibility:
        return replace(legacy_pcm_compatibility(self.include_dahua_pcm),
                       match_received_codec=self.match_received_codec)


def resolve_peer_media_profile(
    metadata: ContactMedia | Mapping[str, object] | None,
    user_agent_override: str | None = None,
) -> PeerMediaProfile:
    """Keep PCM opt-in independent of the Dahua video compatibility profile.

    A selected Contact's actual User-Agent outranks a previously detected
    registration profile. Static contacts can explicitly select their profile.
    """
    media = metadata if isinstance(metadata, ContactMedia) else ContactMedia.from_record(metadata or {})
    user_agent = media.user_agent if user_agent_override is None else user_agent_override.strip()
    detected = supports_dahua_pcm(user_agent)
    configured = media.profile == "dahua"
    explicit = configured and not media.registered
    legacy = configured and user_agent_override is None and not user_agent
    is_dahua = explicit or detected or legacy
    choice = media.dahua_audio
    automatic = choice == "auto" and detected
    include_pcm = choice in {"pcm", "symmetric"} or automatic
    # A VTO lists PCMU first, speaks PCM/16000 and plays only the codec it speaks.
    return PeerMediaProfile(is_dahua, include_pcm, explicit,
                            is_dahua and choice == "symmetric" or automatic)


def peer_video_codec(peer: Peer | None, entry: RosterEntry | None = None) -> str | None:
    """Use Contact SDP or explicit account policy, never hardware diagnostics."""
    return entry.sip_contacts.media.video_codec if entry is not None else None
