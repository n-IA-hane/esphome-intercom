"""Translate Contact-scoped SDP evidence into the media engine's directional offer."""

from __future__ import annotations

from dataclasses import dataclass

from ...core import sdp
from ...core.sip_contacts import ContactMedia
from ...core.audio_format import AudioFormat
from ...core.codec_policy import CodecPolicy
from ...core.media import negotiator
from ...core.media.bridge import plan_bridge_offer
from ...core.rtp_capabilities import PeerEvidence
from ...pbx.plan.peer_media_profile import legacy_pcm_compatibility, resolve_peer_media_profile


@dataclass(frozen=True, slots=True)
class SipAudioCapabilityProfile:
    """Projection of the media engine's ordered local offer capabilities."""

    send_formats: tuple[AudioFormat, ...]
    recv_formats: tuple[AudioFormat, ...]
    send_rtp_formats: tuple[sdp.RtpPcmFormat, ...]
    recv_rtp_formats: tuple[sdp.RtpPcmFormat, ...]
    evidence: PeerEvidence | None = None
    codec_policy: CodecPolicy | None = None
    include_dahua_pcm: bool = False
    match_received_codec: bool = False

    @classmethod
    def from_plan(cls, plan, *, evidence=None, codec_policy=None):
        return cls(
            send_formats=tuple(dict.fromkeys(fmt.audio_format for fmt in plan.send_formats)),
            recv_formats=tuple(dict.fromkeys(fmt.audio_format for fmt in plan.receive_formats)),
            send_rtp_formats=plan.send_formats, recv_rtp_formats=plan.receive_formats,
            evidence=evidence, codec_policy=codec_policy,
            include_dahua_pcm=("PCM", 16000, 1) in plan.compatibility.optional_mappings, match_received_codec=plan.match_received_codec)


def sip_target_rtp_audio_profile(entry, *, codec_policy=None, peer_user_agent=None, trunk=False):
    """Plan a directional offer from the selected physical Contact's immutable evidence."""
    media = entry.sip_contacts.media if entry is not None else ContactMedia()
    evidence = media.audio
    profile = resolve_peer_media_profile(media, user_agent_override=peer_user_agent)
    plan = negotiator.sip_offer_plan(evidence, codec_policy=codec_policy,
        compatibility=profile.audio_compatibility,
        symmetric_preferences=trunk or profile.is_dahua or profile.include_dahua_pcm,
        match_received_codec=profile.match_received_codec)
    return SipAudioCapabilityProfile.from_plan(plan, evidence=evidence, codec_policy=codec_policy)


def bridge_audio_profile(invite, profile):
    """Project the bridge planner's destination offer without another selection."""
    plan = plan_bridge_offer(profile.send_formats, profile.recv_formats, invite.recv_format,
        send_rtp_formats=profile.send_rtp_formats,
        receive_rtp_formats=profile.recv_rtp_formats,
        evidence=profile.evidence, codec_policy=profile.codec_policy,
        common=False, compatibility=legacy_pcm_compatibility(profile.include_dahua_pcm),
        match_received_codec=profile.match_received_codec)
    return SipAudioCapabilityProfile.from_plan(plan,
        evidence=profile.evidence, codec_policy=profile.codec_policy)
